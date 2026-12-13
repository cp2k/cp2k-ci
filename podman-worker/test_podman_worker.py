import unittest
from functools import partial
from importlib import import_module
from unittest.mock import Mock, patch

import requests

worker = import_module("podman-worker")
reserves = {"/work": {"pause_gib": 80, "resume_gib": 100}}


def slot(pool="cpu"):
    w = Mock(nodepools=(pool,), secret="unused")
    w.is_idle.return_value = True
    w.api_request = partial(worker.Worker.api_request, w)
    return w


class DiskReserveTests(unittest.TestCase):
    def setUp(self):
        self.gc = self.enterContext(patch.object(worker, "collect_garbage"))
        self.usage = self.enterContext(patch.object(worker.shutil, "disk_usage"))
        self.post = self.enterContext(patch.object(requests, "request"))
        self.post.return_value.status_code = 204

    def run_ticks(self, slots, count, limits=reserves):
        with (
            patch.object(
                worker, "sleep", side_effect=[None] * (count - 1) + [KeyboardInterrupt]
            ),
            self.assertRaises(KeyboardInterrupt),
        ):
            worker.run_workers(slots, limits)

    def test_invalid_reserves(self):
        for bad in (
            {"work": reserves["/work"]},
            {"/work": 80},
            {"/work": {"pause_gib": 80, "resume_gib": 80}},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                worker.read_disk_reserves({"disk_reserves": bad})

    def test_all_filesystems_must_recover(self):
        limits = {**reserves, "/images": {"pause_gib": 40, "resume_gib": 50}}
        self.usage.side_effect = [Mock(free=100 * 2**30), Mock(free=49 * 2**30)]
        self.assertIn("/images", worker.disk_shortage(limits, True))
        self.usage.side_effect = OSError("unavailable")
        self.assertIn("/work", worker.disk_shortage(limits, False))

    def test_finish_running_jobs_before_cleanup_and_resume(self):
        idle, busy = slot(), slot()
        busy.is_idle.side_effect = [False, False, True, True]
        events = Mock()
        events.attach_mock(self.usage, "check")
        events.attach_mock(self.gc, "gc")
        events.attach_mock(self.post, "claim")
        self.usage.side_effect = [Mock(free=n * 2**30) for n in (79, 81, 100)]
        self.post.return_value.status_code = 200
        self.post.return_value.json.return_value = {"name": "new", "spec": {}}
        self.run_ticks([idle, busy], 4)
        self.assertEqual(
            [name for name, _, _ in events.method_calls],
            ["check", "gc", "check", "check", "claim"],
        )
        idle.run.assert_called_once()

    def test_check_each_pool(self):
        self.usage.side_effect = [Mock(free=80 * 2**30), Mock(free=79 * 2**30)]
        self.run_ticks([slot(), slot("gpu")], 1)
        self.post.assert_called_once()

    def test_recheck_before_retrying_job_request(self):
        self.post.return_value = requests.Response()
        self.post.return_value.status_code = 503
        self.usage.side_effect = [Mock(free=80 * 2**30), Mock(free=60 * 2**30)]
        self.run_ticks([slot()], 2)
        self.post.assert_called_once()
        self.assertEqual(self.usage.call_count, 2)

    def test_retry_cleanup_while_idle(self):
        self.usage.return_value.free = 0
        with patch.object(worker, "perf_counter", side_effect=[0, 3599, 3600, 3600]):
            self.run_ticks([slot()], 3)
        self.assertEqual(self.gc.call_count, 2)
        self.post.assert_not_called()

    def test_no_reserves(self):
        self.run_ticks([slot()], 1, worker.read_disk_reserves({}))
        self.usage.assert_not_called()
        self.post.assert_called_once()
