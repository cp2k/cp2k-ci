# author: Ole Schuett

import os
import jwt
import requests
from time import time, sleep
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Literal, Optional, TypedDict, cast
from base64 import b64decode

from target import Target, TargetName, parse_target_config
from repository_config import RepositoryConfig, get_repository_config_by_name

GITHUB_APP_ID = os.environ["GITHUB_APP_ID"]
GITHUB_APP_KEY = Path(os.environ["GITHUB_APP_KEY"]).read_text()
GITHUB_APP_INSTALL_ID = os.environ["GITHUB_APP_INSTALL_ID"]

HttpMethods = Literal["GET", "POST", "PATCH", "DELETE"]

GITHUB_API_VERSION = "2026-03-10"


# ======================================================================================
class PullRequestNumber(int):
    pass


# ======================================================================================
class CommitSha(str):
    pass


# ======================================================================================
class CheckRunOutput(TypedDict, total=False):
    title: str
    summary: str


# ======================================================================================
class CheckRunAction(TypedDict, total=False):
    label: str
    identifier: str
    description: str


# ======================================================================================
class CheckRunExternalId(str):
    pass


# ======================================================================================
class CheckRun(TypedDict, total=False):
    app: GithubApp
    name: str
    external_id: CheckRunExternalId
    head_sha: CommitSha
    started_at: str
    status: str
    completed_at: str
    conclusion: str
    url: str
    html_url: str
    output: CheckRunOutput
    actions: List[CheckRunAction]


# ======================================================================================
class GithubApp(TypedDict, total=False):
    owner: User


# ======================================================================================
class Commit(TypedDict, total=False):
    sha: CommitSha
    url: str
    parents: List[Any]  # Recursive types are not yet supported by MyPy.


# ======================================================================================
class Branch(TypedDict, total=False):
    ref: str
    sha: CommitSha


# ======================================================================================
class User(TypedDict, total=False):
    id: int
    login: str


# ======================================================================================
class Team(TypedDict, total=False):
    id: int
    name: str


# ======================================================================================
class PullRequest(TypedDict, total=False):
    number: PullRequestNumber
    url: str
    head: Commit
    base: Branch
    created_at: str
    commits_url: str
    html_url: str
    mergeable: bool
    user: User
    merged: bool


# ======================================================================================
class DiffEntry(TypedDict, total=False):
    filename: str


# ======================================================================================
class Repository(TypedDict, total=False):
    name: str


# ======================================================================================
class CheckSuite(TypedDict, total=False):
    check_runs_url: str


# ======================================================================================
class Reactions(TypedDict, total=False):
    url: str


# ======================================================================================
class Comment(TypedDict, total=False):
    body: str
    reactions: Reactions
    user: User
    html_url: str


# ======================================================================================
class Issue(TypedDict, total=False):
    number: int


# ======================================================================================
# TODO split into seperate events.
class GithubEvent(TypedDict, total=False):
    action: str
    changes: Dict[str, Any]
    name: str
    sender: User
    repository: Repository
    pull_request: PullRequest
    check_suite: CheckSuite
    check_run: CheckRun
    requested_action: CheckRunAction
    comment: Comment
    issue: Issue


# ======================================================================================
def assert_check_run_limits(check_run: CheckRun) -> None:
    # Checks the length limits on strings in check run actions.
    for a in check_run.get("actions", []):
        assert len(a["label"]) <= 20 and len(a["identifier"]) <= 20
        assert len(a["description"]) <= 40


# ======================================================================================
class GithubUtil:
    def __init__(self, repo_name: str):
        self.repo_conf = get_repository_config_by_name(repo_name)
        self.repo_url = f"https://api.github.com/repos/cp2k/{repo_name}"
        self.token = self.get_installation_token()

    # --------------------------------------------------------------------------
    def get_head_commit(self, branch: str) -> Commit:
        return next(self.iterate_commits(f"/commits?sha={branch}"))

    # --------------------------------------------------------------------------
    def get_head_sha(self, branch: str) -> CommitSha:
        return self.get_head_commit(branch)["sha"]

    # --------------------------------------------------------------------------
    def get_targets(self, pr: Optional[PullRequest] = None) -> List[Target]:
        branch = f"pull/{pr['number']}/merge" if pr else "master"
        resp = self._get(f"/contents/{self.repo_conf.targets_config}?ref={branch}")
        return parse_target_config(self.repo_conf, b64decode(resp["content"]))

    # --------------------------------------------------------------------------
    def get_target_by_name(
        self, target_name: TargetName, pr: Optional[PullRequest] = None
    ) -> Target:
        matches = [t for t in self.get_targets(pr) if t.name == target_name]
        assert len(matches) == 1
        return matches[0]

    # --------------------------------------------------------------------------
    def get_installation_token(self) -> str:
        # Create App JWT token.
        now = int(time())
        payload = {
            "iat": now,
            "exp": now + 540,  # expiration, stay away from 10min limit
            "iss": GITHUB_APP_ID,
        }
        app_token = jwt.encode(payload, GITHUB_APP_KEY, algorithm="RS256")
        # Setup header for app.
        headers = {
            "Authorization": "Bearer " + app_token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
        }
        # Obtain installation access token.
        url = "https://api.github.com/app/installations/{}/access_tokens"
        r = self._http_request("POST", url.format(GITHUB_APP_INSTALL_ID), headers)
        return str(r.json()["token"])

    # --------------------------------------------------------------------------
    def now(self) -> str:
        return datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    # --------------------------------------------------------------------------
    def age(self, created_at: str) -> timedelta:
        return datetime.now(timezone.utc) - datetime.fromisoformat(created_at)

    # --------------------------------------------------------------------------
    def _http_request(
        self, method: HttpMethods, url: str, headers: Dict[str, str], body: Any = None
    ) -> requests.Response:
        if url.startswith("/"):
            url = self.repo_url + url
        r = requests.request(
            method=method, url=url, headers=headers, json=body, timeout=20
        )
        remaining = r.headers.get("X-RateLimit-Remaining", None)
        if remaining and int(remaining) < 100:
            print(f"X-RateLimit-Remaining: {remaining}")
        if r.status_code >= 400:
            print(f"Got http-status {r.status_code} with body: {r.text}")
        r.raise_for_status()
        return r

    # --------------------------------------------------------------------------
    def _authenticated_http_request(
        self,
        method: HttpMethods,
        url: str,
        body: Any = None,
        retries: int = 0,
    ) -> requests.Response:
        headers = {
            "Authorization": "token " + self.token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
        }
        # we get occasional 401 errors https://github.com/cp2k/cp2k-ci/issues/45
        for i in range(retries):
            try:
                return self._http_request(method, url, headers, body)
            except:
                print("Sleeping a bit before retrying...")
                sleep(2)
        return self._http_request(method, url, headers, body)  # final attempt

    # --------------------------------------------------------------------------
    def _get(self, url: str) -> Any:
        r = self._authenticated_http_request("GET", url, retries=5)
        if "next" in r.links:
            print("Warning: Found unexpected next link at: " + url)
        return r.json()

    # --------------------------------------------------------------------------
    def _iterate_pages(self, url: str) -> Iterator[Any]:
        r = self._authenticated_http_request("GET", url, retries=5)
        yield r.json()
        while "next" in r.links:
            url = r.links["next"]["url"]
            r = self._authenticated_http_request("GET", url, retries=5)
            yield r.json()

    # --------------------------------------------------------------------------
    def _post(self, url: str, body: Any) -> Any:
        return self._authenticated_http_request("POST", url, body).json()

    # ------------------- -------------------------------------------------------
    def _patch(self, url: str, body: Any) -> Any:
        return self._authenticated_http_request("PATCH", url, body).json()

    # --------------------------------------------------------------------------
    def get_pull_request(self, pr_number: PullRequestNumber) -> PullRequest:
        pr = self._get(f"/pulls/{pr_number}")
        return cast(PullRequest, pr)

    # --------------------------------------------------------------------------
    def get_commit(self, sha: CommitSha) -> Commit:
        commit = self._get(f"/commits/{sha}")
        return cast(Commit, commit)

    # --------------------------------------------------------------------------
    def post_check_run(self, check_run: CheckRun) -> CheckRun:
        assert_check_run_limits(check_run)
        new_check_run = self._post("/check-runs", check_run)
        return cast(CheckRun, new_check_run)

    # --------------------------------------------------------------------------
    def patch_check_run(self, check_run: CheckRun) -> None:
        assert_check_run_limits(check_run)
        self._patch(check_run["url"], check_run)

    # --------------------------------------------------------------------------
    def iterate_check_runs(self, url: str) -> Iterator[CheckRun]:
        for page in self._iterate_pages(url):
            yield from page["check_runs"]

    # --------------------------------------------------------------------------
    def iterate_commits(self, url: str) -> Iterator[Commit]:
        for page in self._iterate_pages(url):
            yield from page

    # --------------------------------------------------------------------------
    def iterate_pr_files(self, pr: PullRequest) -> Iterator[DiffEntry]:
        for page in self._iterate_pages(pr["url"] + "/files"):
            yield from page

    # --------------------------------------------------------------------------
    def iterate_pull_requests(self) -> Iterator[PullRequest]:
        for page in self._iterate_pages("/pulls"):
            yield from page

    # --------------------------------------------------------------------------
    def clear_reactions(self, url: str) -> None:
        for reaction in self._get(url):
            if reaction["user"]["login"] == "cp2k-ci[bot]":
                self._authenticated_http_request("DELETE", f"{url}/{reaction['id']}")

    # --------------------------------------------------------------------------
    def post_reaction(self, url: str, reaction: str) -> None:
        self._post(url, {"content": reaction})

    # --------------------------------------------------------------------------
    def get_team(self, slug: str) -> Team:
        return cast(Team, self._get(f"https://api.github.com/orgs/cp2k/teams/{slug}"))

    # --------------------------------------------------------------------------
    def post_invitation(self, user: User, team: Team) -> None:
        invitation = {
            "org": "cp2k",
            "role": "direct_member",
            "invitee_id": user["id"],
            "team_ids": [team["id"]],
        }
        self._post(f"https://api.github.com/orgs/cp2k/invitations", invitation)

    # --------------------------------------------------------------------------
    def is_org_member(self, user: User) -> bool:
        # Can't use pr["author_association"], it says "CONTRIBUTOR" for private members.
        try:
            url = f"https://api.github.com/orgs/cp2k/members/{user['login']}"
            r = self._authenticated_http_request("GET", url)
            return r.status_code == 204
        except:
            return False


# EOF
