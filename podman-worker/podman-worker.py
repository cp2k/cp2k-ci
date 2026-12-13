#!/usr/bin/env python3

# author: Ole Schuett

import os
import re
import sys
import atexit
import socket
import shutil
import tomllib
import argparse
import subprocess
from time import sleep, perf_counter
from pathlib import Path
from datetime import datetime, timezone
from typing import Any, Dict, Tuple, TypedDict, IO, List, Literal, Optional

import requests

# ======================================================================================
JobState = Literal["QUEUING", "RUNNING", "CANCELING", "CANCELED", "CI_ERROR", "DONE"]


# ======================================================================================
JobSpec = TypedDict(
    "JobSpec",
    {
        "target_name": str,
        "target_type": str,  # Literal["local", "remote", "cscs"],
        "git_branch": str,
        "git_ref": str,
        "git_repo": str,
        "report_upload_url": str,
        "artifacts_upload_url": str,
        "nodepool": str,
        "arch": str,  # Literal["x86", "arm64"],
        "cpu": float,
        "gpu": int,
        "use_cache": bool,
        "cache_from": str,
        "remote_host": str,
        "remote_cmd": str,
        "cscs_pipeline": str,
        "dockerfile": str,
        "build_path": str,
        "build_args": str,
    },
    total=False,
)


# ======================================================================================
class DiskReserve(TypedDict):
    pause_gib: int
    resume_gib: int


# ======================================================================================
def read_disk_reserves(config: Dict[str, Any]) -> Dict[str, DiskReserve]:
    reserves = config.get("disk_reserves", {})
    if not isinstance(reserves, dict):
        raise ValueError("disk_reserves must be a table")
    for path, reserve in reserves.items():
        if not Path(path).is_absolute() or not isinstance(reserve, dict):
            raise ValueError(
                f"Expected a disk reserve table for an absolute path: {path}"
            )
        low, high = reserve.get("pause_gib"), reserve.get("resume_gib")
        if type(low) is not int or type(high) is not int or not 0 < low < high:
            raise ValueError(f"Expected 0 < pause_gib < resume_gib for {path}")
    return reserves


# ======================================================================================
def disk_shortage(reserves: Dict[str, DiskReserve], paused: bool) -> Optional[str]:
    for path, reserve in reserves.items():
        limit = reserve["resume_gib"] if paused else reserve["pause_gib"]
        try:
            free = shutil.disk_usage(path).free
        except OSError as e:
            return f"Cannot check {path}: {e}"
        if free < limit * 2**30:
            return f"{path} has {free / 2**30:.1f} GiB free, below {limit} GiB"
    return None


# ======================================================================================
def main() -> None:
    # Parse command line arguments.
    parser = argparse.ArgumentParser(description="CP2K-CI Worker")
    parser.add_argument("config", type=Path)
    args = parser.parse_args()

    # Parse config file.
    with open(args.config, "rb") as f:
        config = tomllib.load(f)
    reserves = read_disk_reserves(config)
    workers: List[Worker] = []
    for name, worker_config in config["workers"].items():
        workers.append(Worker(name=name, config=worker_config, secret=config["secret"]))

    spack_cache_start()
    run_workers(workers, reserves)


# ======================================================================================
def run_workers(workers: List["Worker"], reserves: Dict[str, DiskReserve]) -> None:
    prev_num_idle_workers = -1
    last_garbage_collection = "n/a"
    paused = False
    retry_gc_at = 0.0

    # Main loop.
    while True:
        idle_workers = [w for w in workers if w.is_idle()]
        all_idle = len(idle_workers) == len(workers)
        changed = len(idle_workers) != prev_num_idle_workers
        if changed:
            print(f"{len(workers) - len(idle_workers)} / {len(workers)} workers busy")
            prev_num_idle_workers = len(idle_workers)

        # While paused there are no new jobs to trigger cleanup as cached data ages.
        if all_idle and (changed or (paused and perf_counter() >= retry_gc_at)):
            collect_garbage(workers)
            last_garbage_collection = now()
            retry_gc_at = perf_counter() + 3600

        if idle_workers and (not paused or all_idle):
            for nodepools in {w.nodepools for w in idle_workers}:
                reason = disk_shortage(reserves, paused)
                if reason:
                    if not paused:
                        print(f"Pausing new jobs: {reason}", flush=True)
                    paused = True
                    break
                if paused:
                    print("Disk space available, resuming jobs.", flush=True)
                    paused = False
                idle_worker = next(w for w in idle_workers if w.nodepools == nodepools)
                # The POST claims a job. Retry via this loop to recheck disk space.
                try:
                    r = idle_worker.api_request(
                        "POST",
                        "/api/jobs",
                        json={"idle_nodepools": nodepools},
                        retry=not reserves,
                    )
                except requests.RequestException as e:
                    print(f"Job request failed: {e}")
                    break
                if r.status_code == 200:
                    print(f"Last garbage collection: {last_garbage_collection}")
                    payload = r.json()
                    job = Job(name=payload["name"], spec=payload["spec"])
                    idle_worker.run(job)

        sleep(5)


# ======================================================================================
class Job:
    def __init__(self, name: str, spec: JobSpec):
        self.name = name
        self.spec = spec

    # ----------------------------------------------------------------------------------
    def upload_report(self, report_path: Path) -> None:
        content_type = "text/plain;charset=utf-8"
        self.upload_file(report_path, self.spec["report_upload_url"], content_type)

    # ----------------------------------------------------------------------------------
    def upload_artifacts(self, zip_file: Path) -> None:
        self.upload_file(zip_file, self.spec["artifacts_upload_url"], "application/zip")

    # ----------------------------------------------------------------------------------
    def upload_file(self, local_file: Path, url: str, content_type: str) -> None:
        headers = {"cache-control": "no-cache", "content-type": content_type}
        requests.put(url, data=local_file.read_bytes(), headers=headers, timeout=60)


# ======================================================================================
class Worker:
    def __init__(self, name: str, config: Dict[str, Any], secret: str):
        self.name: str = name
        self.secret: str = secret
        self.memory: str = config["memory"]
        self.cpuset: str = config["cpuset"]
        self.num_cpus = cpuset_size(self.cpuset)
        self.gpuset: str | None = config.get("gpuset")
        self.gpu_ids = gpu_ids(self.gpuset) if self.gpuset else []
        self.nodepools: Tuple[str] = tuple(config["nodepools"])
        self.workdir = Path(config["workdir"])
        assert (self.workdir / "cp2k" / "make_cp2k.sh").exists()
        self.tmpdir = self.workdir / "tmp"
        self.pid_path = self.workdir / "worker.pid"
        self.report_path = self.workdir / "ci_report.log"
        self.report_fh: Optional[IO[bytes]] = None

    # ----------------------------------------------------------------------------------
    def is_idle(self) -> bool:
        if not self.pid_path.exists():
            return True
        if check_pid(int(self.pid_path.read_text())):
            return False  # process exists
        print(f"Removing stale pid file: {self.pid_path}")
        self.pid_path.unlink()
        return True

    # ----------------------------------------------------------------------------------
    def run(self, job: Job) -> None:
        assert job.spec["nodepool"] in self.nodepools

        # Fork
        sys.stdout.flush()
        sys.stderr.flush()
        if os.fork() > 0:
            return
        os.setsid()
        self.pid_path.write_text(str(os.getpid()))
        atexit.register(lambda: self.pid_path.unlink())

        # Ready environment
        self.tmpdir.mkdir(exist_ok=True)
        os.environ["TMPDIR"] = str(self.tmpdir)

        # Preamble
        self.report_path.unlink(missing_ok=True)
        self.report_fh = open(self.report_path, "wb")
        self.set_job_state(job, "RUNNING")
        self.report(f"StartDate: {now()}\n")
        self.report(f"Worker: {self.name}\n")
        self.report(f"Memory: {self.memory}\n")
        self.report(f"CpuId: {self.num_cpus}x {cpu_id()}\n")
        if self.gpu_ids:
            self.report(f"GpuId: {len(self.gpu_ids)}x {self.gpu_ids[0]}\n")
            self.report(f"CudaMps: {"ready" if cuda_mps_ready() else "n/a"}\n")
        self.report(f"SpackCache: {"ready" if spack_cache_ready() else "n/a"}\n")
        job.upload_report(self.report_path)

        # Run job
        end_state = self.inner_run(job)

        # Finish
        self.report("\n")
        self.report(f"EndState: {end_state}\n")
        self.report(f"EndDate: {now()}\n")
        self.report_fh.close()
        self.send_heartbeat(job)
        job.upload_report(self.report_path)
        self.set_job_state(job, end_state)
        sys.exit(0)

    # ----------------------------------------------------------------------------------
    def inner_run(self, job: Job) -> JobState:
        # Fetch git branch.
        for i in range(3):
            p = self.popen(
                ["git", "fetch", "origin", job.spec["git_branch"]], report=False
            )
            if p.wait() == 0:
                break
            else:
                self.report(f"git fetch exited with code {p.returncode}\n")
                sleep(30)
        else:
            return "CI_ERROR"

        # Checkout git commit.
        p = self.popen(["git", "checkout", job.spec["git_ref"]], report=False)
        if p.wait() != 0:
            self.report(f"git checkout exited with code {p.returncode}\n")
            return "CI_ERROR"

        # Report git commit metadata.
        git_log_format = "--pretty=%nCommitSHA: %H%nCommitTime: %ci%nCommitAuthor: %an%nCommitSubject: %s%n"
        p = self.popen(["git", "--no-pager", "log", "-1", git_log_format])
        if p.wait() != 0:
            self.report(f"git log exited with code {p.returncode}\n")
            return "CI_ERROR"

        podman_build_oom = str(Path(__file__).parent.resolve() / "podman_build_oom.sh")
        build_command = [
            podman_build_oom,  # magic wrapper script for catching OOM events
            "--tag=" + job.name,
            "--file=." + job.spec["dockerfile"],
            "--shm-size=1g",
            f"--memory={self.memory}",
            f"--cpuset-cpus={self.cpuset}",
            f"--env=PYTHON_CPU_COUNT={self.num_cpus}",
        ]
        if self.gpuset:
            build_command.append(f"--device={self.gpuset}")
        for arg in job.spec["build_args"].strip().split():
            build_command.append(f"--build-arg={arg}")
        if not job.spec["use_cache"]:
            build_command.append("--no-cache")
        build_command.append("." + job.spec["build_path"])

        # Build container.
        build_start = perf_counter()
        p = self.popen(build_command)
        while p.poll() is None:
            self.send_heartbeat(job)
            if self.get_job_state(job) == "CANCELING":
                try:
                    print("Send SIGTERM to podman.")
                    p.terminate()
                    p.wait(timeout=3)  # let buildah release working containers
                except subprocess.TimeoutExpired:
                    print("Podman did not exit in time, sending SIGKILL.")
                    p.kill()
                    p.wait()
                return "CANCELED"
            else:
                job.upload_report(self.report_path)
                try:
                    p.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    pass
        build_duration = perf_counter() - build_start
        self.report(f"Container build took {build_duration:.0f} seconds.\n")
        partial_report = self.report_path.read_text()

        if p.returncode == 137:
            self.report("\nSummary: Container build ran out of memory.\n")
            self.report("Status: FAILED\n")
            return "DONE"

        elif p.returncode != 0:
            # Write generic failure message only when a more helpful one was not produced.
            if "\nStatus: FAILED" not in partial_report:
                self.report("\nSummary: Container build had non-zero exit status.\n")
                self.report("Status: FAILED\n")
            return "DONE"

        # Create container, so that we can copy files out.
        container = f"{job.name}_cont"
        p = self.popen(
            ["podman", "create", f"--name={container}", job.name], report=False
        )
        if p.wait() != 0:
            self.report(f"podman create exited with code {p.returncode}\n")
            return "CI_ERROR"

        # Replay report from container when build appears to have been fully cached.
        if "\nStatus:" not in partial_report:
            container_report_path = self.workdir / "container_report.log"
            p = self.popen(
                ["podman", "cp", f"{container}:report.log", f"{container_report_path}"],
                report=False,
            )
            if p.wait() == 0:
                txt = container_report_path.read_text()
                txt = re.sub(r"^(Summary:.*)$", r"\1 (cached)", txt, flags=re.MULTILINE)
                if "\nStatus:" in txt:
                    self.report("\nReplaying report from container:\n\n")
                    self.report(txt)

        # Upload artifacts.
        artifacts_path = self.workdir / "artifacts"
        shutil.rmtree(artifacts_path, ignore_errors=True)
        p = self.popen(
            ["podman", "cp", f"{container}:/workspace/artifacts", f"{self.workdir}"],
            report=False,
        )
        if p.wait() == 0:
            self.report(f"\nUploading artifacts...\n")
            self.send_heartbeat(job)
            shutil.make_archive(str(artifacts_path), "zip", artifacts_path)
            job.upload_artifacts(artifacts_path.with_suffix(".zip"))

        return "DONE"

    # ----------------------------------------------------------------------------------
    def report(self, text: str) -> None:
        assert self.report_fh
        self.report_fh.write(text.encode("utf8"))
        self.report_fh.flush()

    # ----------------------------------------------------------------------------------
    def popen(self, args: List[str], report: bool = True) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            args,
            cwd=self.workdir / "cp2k",
            stdout=self.report_fh if report else subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )

    # ----------------------------------------------------------------------------------
    def send_heartbeat(self, job: Job) -> None:
        self.api_request("PATCH", f"/api/jobs/{job.name}", json={})

    # ----------------------------------------------------------------------------------
    def get_job_state(self, job: Job) -> JobState:
        r = self.api_request("GET", f"/api/jobs/{job.name}")
        state: JobState = r.json()["state"]
        return state

    # ----------------------------------------------------------------------------------
    def set_job_state(self, job: Job, state: JobState) -> None:
        print(f"{self.name}: Setting state of {job.name} to {state}.")
        self.api_request("PATCH", f"/api/jobs/{job.name}", json={"state": state})

    # ----------------------------------------------------------------------------------
    def api_request(
        self,
        method: Literal["GET", "POST", "PATCH"],
        path: str,
        json: Optional[Dict[str, Any]] = None,
        *,
        retry: bool = True,
    ) -> requests.Response:
        url = "https://ci.cp2k.org" + path
        headers = {"Authorization": f"Bearer {self.secret}", "X-Worker-Name": self.name}
        while True:
            try:
                r = requests.request(
                    method=method, url=url, headers=headers, json=json, timeout=10
                )
                if r.status_code >= 500:
                    r.raise_for_status()
                if r.status_code >= 400:
                    print(f"Got status {r.status_code} for {method} {path}")
                return r
            except Exception as e:
                if not retry:
                    raise
                print(f"{e} - sleeping 10 seconds before trying again...")
                sleep(10)


# ======================================================================================
def cpu_id() -> str:
    output = subprocess.run(["cpuid", "-1"], capture_output=True).stdout.decode("utf8")
    return [line[13:] for line in output.split("\n") if "(synth)" in line][0]


# ======================================================================================
def cpuset_size(cpuset: str) -> int:
    p = subprocess.run(
        [
            "podman",
            "--transient-store",  # quick startup
            "run",
            f"--cpuset-cpus={cpuset}",
            "docker.io/ubuntu:26.04",
            "nproc",
        ],
        check=True,
        capture_output=True,
    )
    return int(p.stdout)


# ======================================================================================
def gpu_ids(gpuset: str) -> List[str]:
    p = subprocess.run(
        [
            "podman",
            "--transient-store",  # quick startup
            "run",
            f"--device={gpuset}",
            "docker.io/nvidia/cuda:13.4.3-base-ubuntu26.04",
            "nvidia-smi",
            "--query-gpu=gpu_name",
            "--format=csv,noheader",
        ],
        check=True,
        capture_output=True,
    )
    return p.stdout.decode("utf8").strip().split("\n")


# ======================================================================================
def cuda_mps_ready() -> bool:
    try:
        p = subprocess.run(
            ["nvidia-cuda-mps-control"], input="get_server_list\n", text=True
        )
        return p.returncode == 0
    except:
        return False


# ======================================================================================
def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat(sep=" ")


# ======================================================================================
def check_pid(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError as e:
        return False
    else:
        return True


# ======================================================================================
def spack_cache_ready() -> bool:
    spack_cache_url = "http://host.containers.internal:9000/spack-cache"
    p = subprocess.run(
        [
            "podman",
            "--transient-store",  # quick startup
            "run",
            "docker.io/alpine/curl",
            "-s",
            spack_cache_url,
        ],
        stdout=subprocess.DEVNULL,
    )
    return p.returncode == 0


# ======================================================================================
def spack_cache_start() -> None:
    if spack_cache_ready():
        print("Found running spack-cache.")
    elif subprocess.run(["podman", "start", "spack-cache"]).returncode == 0:
        print("Re-started existing spack-cache.")
    else:
        print("Creating new spack-cache.")
        subprocess.run(
            [
                "podman",
                "run",
                "--name=spack-cache",
                "--replace",
                "--detach",
                "-p",
                "9000:9000",
                "quay.io/minio/minio",
                "server",
                "/data",
            ],
            check=True,
        )
        sleep(3)
        subprocess.run(["podman", "container", "logs", "spack-cache"], check=True)

        # Configure alias for localhost.
        spack_cache_exec(
            [
                "mc",
                "alias",
                "set",
                "local",
                "http://localhost:9000",
                "minioadmin",
                "minioadmin",
            ]
        )

        # Create bucket.
        spack_cache_exec(["mc", "mb", "local/spack-cache"])

        # Make bucket public.
        spack_cache_exec(["mc", "anonymous", "set", "public", "local/spack-cache"])

    # Print bucket size.
    spack_cache_exec(["mc", "du", "local/spack-cache/"])


# ======================================================================================
def spack_cache_remove_old_than(days: int) -> None:
    spack_cache_exec(
        ["mc", "rm", "-r", "--force", f"--older-than={days}d", "local/spack-cache/"]
    )


# ======================================================================================
def spack_cache_exec(args: List[str]) -> None:
    subprocess.run(["podman", "exec", "spack-cache", *args], check=True)


# ======================================================================================
def collect_garbage(workers: List[Worker]) -> None:
    print("\nCollecting garbage...")
    spack_cache_remove_old_than(days=30)
    subprocess.run(["buildah", "rm", "--all"])
    subprocess.run(["podman", "container", "prune", "-f"])  # free up locks, limit 2048
    subprocess.run(["podman", "image", "prune", "-a", "-f", "--filter=until=24h"])
    subprocess.run(["podman", "system", "renumber"])  # seems to help with locks too
    for w in workers:
        shutil.rmtree(w.tmpdir, ignore_errors=True)
    print("Garbage collection done.\n")


# ======================================================================================
if __name__ == "__main__":
    main()

# EOF
