"""Orphaned work dirs are reaped, live ones are not, and installs count against FLEET_MAX_CONCURRENCY."""

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from consumer import dispatch, pool
from consumer import tmp_hygiene as th


class OrphanReap(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for p in (
            mock.patch.object(th, "WORK_ROOT", self.root),
            mock.patch.object(th, "log"),
        ):
            p.start()
            self.addCleanup(p.stop)

    def orphan(self, name):
        path = self.root / name
        path.mkdir()
        (path / "f").write_text("x" * 10)
        return path

    def test_startup_reaps_fresh_orphans_of_every_prefix(self):
        orphans = [
            self.orphan(n)
            for n in (
                "prosecutor-a",
                "implementer-a",
                "agent-tmp-a",
                "planner-output-a",
                "triage-output-a",
                "decider-output-a",
            )
        ]
        self.assertEqual(th.reap_stale(min_age=0, held=set()), (6, 60))
        self.assertFalse(any(p.exists() for p in orphans))

    def test_a_leased_dir_is_kept_until_its_owner_ends(self):
        code = (
            "import sys, time; from pathlib import Path; from consumer import tmp_hygiene as th; "
            "th.WORK_ROOT = Path(sys.argv[1]); print(th.make_fleet_dir('prosecutor-'), flush=True); "
            "time.sleep(60)"
        )
        owner = subprocess.Popen(
            [sys.executable, "-c", code, str(self.root)],
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(owner.stdout.close)
        self.addCleanup(owner.wait)
        self.addCleanup(owner.kill)
        path = Path(owner.stdout.readline().strip())
        self.assertEqual(
            th.reap_stale(min_age=0, held=set())[0], 0
        )  # the lease alone holds it
        self.assertTrue(path.exists())
        owner.kill()  # SIGKILL: no atexit cleanup, as when a container restarts
        owner.wait()
        self.assertEqual(th.reap_stale(min_age=0)[0], 1)
        self.assertFalse(path.exists())

    def test_tmpdir_of_a_live_process_is_held(self):
        path = self.orphan("agent-tmp-live")
        child = subprocess.Popen(
            [sys.executable, "-c", "print(1, flush=True); import time; time.sleep(60)"],
            env={**os.environ, "TMPDIR": str(path / "tmp")},
            stdout=subprocess.PIPE,
        )
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        child.stdout.readline()
        self.assertEqual(th.reap_stale(min_age=0)[0], 0)

    def test_periodic_reaper_waits_the_grace_period_and_is_hourly(self):
        path = self.orphan("implementer-a")
        now = time.time()
        with mock.patch.object(th, "_last_stale_reap", 0.0):
            th.reap_stale_hourly(now=now)
            self.assertTrue(path.exists())
            th.reap_stale_hourly(now=now + th.REAP_INTERVAL_SECONDS - 1)
            self.assertTrue(path.exists())
            th.reap_stale_hourly(now=now + th.REAP_INTERVAL_SECONDS + 1)
        self.assertFalse(path.exists())

    def test_headroom_log_lists_largest_fleet_entries(self):
        self.orphan("prosecutor-big")
        with (
            mock.patch.object(th, "headroom_ok", return_value=(False, "full")),
            mock.patch.object(th, "reap_stale"),
            mock.patch.object(th, "file_headroom_issue"),
            mock.patch.object(th, "trim_caches_daily"),
        ):
            self.assertFalse(th.guard_dispatch(self.root))
        th.log.assert_any_call(
            "tmp-headroom: largest fleet entries: prosecutor-big 0 MB"
        )


class InstallConcurrency(unittest.TestCase):
    def test_installs_never_exceed_the_limit(self):
        lock = threading.Lock()
        running, peak = [0], [0]

        def fake_run(args, cwd=None, env=None, timeout=None):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            time.sleep(0.1)
            with lock:
                running[0] -= 1
            return mock.Mock(returncode=0)

        dispatcher = pool.Dispatcher(2)
        self.addCleanup(dispatcher.drain)
        with (
            tempfile.TemporaryDirectory() as wd,
            mock.patch.object(dispatch, "_run", fake_run),
            mock.patch.object(pool, "_DISPATCHER", dispatcher),
            mock.patch.object(th, "guard_dispatch", return_value=True),
        ):
            (Path(wd) / "package.json").write_text("{}")
            (Path(wd) / "package-lock.json").write_text("{}")
            futures = [
                dispatcher.pool.submit(dispatch.install_dependencies, Path(wd))
                for _ in range(5)
            ]
            statuses = [f.result(timeout=30) for f in futures]
        self.assertTrue(all("succeeded" in s for s in statuses), statuses)
        self.assertEqual(peak[0], 2)
        self.assertEqual(dispatcher.free(), 2)


if __name__ == "__main__":
    unittest.main()
