import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from consumer import tmp_hygiene as th


class WorkdirRemoval(unittest.TestCase):
    def test_removed_on_success(self):
        with th.fleet_dir("builder-") as d:
            (d / "f").write_text("x")
            self.assertTrue(d.exists())
        self.assertFalse(d.exists())

    def test_removed_on_exception(self):
        with self.assertRaises(RuntimeError):
            with th.fleet_dir("implementer-") as d:
                raise RuntimeError("boom")
        self.assertFalse(d.exists())

    def test_removed_on_timeout(self):
        import subprocess
        with self.assertRaises(subprocess.TimeoutExpired):
            with th.fleet_dir("prosecutor-") as d:
                raise subprocess.TimeoutExpired("agent", 1)
        self.assertFalse(d.exists())

    def test_agent_output_removed(self):
        with th.agent_output("closer") as p:
            p.write_text("{}")
            parent = p.parent
            self.assertTrue(parent.name.startswith("closer-output-"))
        self.assertFalse(parent.exists())


class Reaper(unittest.TestCase):
    def test_reaps_only_stale_unheld_fleet_entries(self):
        with tempfile.TemporaryDirectory() as root:
            r = Path(root)
            now = time.time()
            old = now - 3 * 86400

            def mk(name, mtime, is_dir=True):
                p = r / name
                if is_dir:
                    p.mkdir()
                    (p / "f").write_text("x" * 10)
                else:
                    p.write_text("{}")
                os.utime(p, (mtime, mtime))
                return p

            stale = mk("prosecutor-aaaa", old)
            stale_file = mk("prosecutor-live-test.json", old, False)
            out = mk("closer-output-zzzz", old)
            tmpl = mk("core-template-yyyy", old)
            held = mk("builder-held", old)
            recent = mk("implementer-new", now - 3600)
            other = mk("gate-old", old)
            n, freed = th.reap_stale(root, now=now, held={str(held / "sub")})
            self.assertEqual(n, 4)
            self.assertGreater(freed, 0)
            for p in (stale, stale_file, out, tmpl):
                self.assertFalse(p.exists())
            for p in (held, recent, other):
                self.assertTrue(p.exists())

    def test_log_line(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.object(th, "log") as lg:
            th.reap_stale(root)
            lg.assert_called_with("tmp-reap: removed 0 entries (0.0 MB)")

    def test_held_paths_sees_cwd(self):
        self.assertIn(os.path.realpath(os.getcwd()), th.held_paths())


class Headroom(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(th, "reap_stale", return_value=(0, 0))
        self.reap = p.start()
        self.addCleanup(p.stop)

    def test_guard_reclaims_then_allows(self):
        usage = iter([(90.0, 10.0), (50.0, 10.0)])
        with mock.patch.object(th, "usage_percent", side_effect=lambda *_: next(usage)), \
                mock.patch.object(th, "file_headroom_issue") as filed:
            self.assertTrue(th.guard_dispatch())
            filed.assert_not_called()
        self.reap.assert_called_once()

    def test_guard_defers_above_threshold(self):
        with mock.patch.object(th, "usage_percent", return_value=(90.0, 10.0)), \
                mock.patch.object(th, "file_headroom_issue") as filed:
            self.assertFalse(th.guard_dispatch())
            filed.assert_called_once()

    def test_guard_defers_on_inodes(self):
        with mock.patch.object(th, "usage_percent", return_value=(10.0, 86.0)), \
                mock.patch.object(th, "file_headroom_issue"):
            self.assertFalse(th.guard_dispatch())

    def test_guard_allows_below(self):
        with mock.patch.object(th, "usage_percent", return_value=(50.0, 50.0)), \
                mock.patch.object(th, "file_headroom_issue") as filed:
            self.assertTrue(th.guard_dispatch())
            filed.assert_not_called()

    def _configured(self, agents: str):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = Path(d.name) / "config.toml"
        path.write_text(f"[agents]\n{agents}\n")
        p = mock.patch.dict(os.environ, {"BIFFO_FLEET_CONFIG": str(path)})
        p.start()
        self.addCleanup(p.stop)
        return path

    def test_configured_percent_applies_to_space_and_inodes(self):
        path = self._configured("headroom_percent = 95")
        with mock.patch.object(th, "usage_percent", return_value=(92.0, 92.0)):
            self.assertTrue(th.headroom_ok()[0])
        path.write_text("[agents]\nheadroom_percent = 50.5\n")  # re-read without a restart
        with mock.patch.object(th, "usage_percent", return_value=(92.0, 10.0)):
            ok, detail = th.headroom_ok()
        self.assertFalse(ok)
        self.assertIn("(threshold 50.5%)", detail)

    def test_min_free_gb_replaces_the_space_percentage(self):
        self._configured("headroom_min_free_gb = 10")
        with mock.patch.object(th, "usage_percent", return_value=(92.0, 12.0)), \
                mock.patch.object(th, "free_gb", return_value=19.0), \
                mock.patch.object(th, "file_headroom_issue") as filed:
            self.assertTrue(th.guard_dispatch())
            filed.assert_not_called()
        with mock.patch.object(th, "usage_percent", return_value=(10.0, 12.0)), \
                mock.patch.object(th, "free_gb", return_value=9.0):
            ok, detail = th.headroom_ok()
        self.assertFalse(ok)
        self.assertIn("9.0 GB free, needs 10 GB", detail)
        self.assertIn("lower [agents] headroom_min_free_gb", detail)
        self.assertNotIn("free inodes", detail)

    def test_min_free_gb_leaves_inodes_on_the_percentage(self):
        self._configured("headroom_min_free_gb = 1")
        with mock.patch.object(th, "usage_percent", return_value=(10.0, 86.0)), \
                mock.patch.object(th, "free_gb", return_value=100.0):
            ok, detail = th.headroom_ok()
        self.assertFalse(ok)
        self.assertIn("free inodes", detail)
        self.assertNotIn("free space on it", detail)

    def test_free_gb_reads_the_filesystem(self):
        st = mock.Mock(f_bavail=5_000_000, f_frsize=4096, f_blocks=10_000_000)
        with mock.patch.object(os, "statvfs", return_value=st):
            self.assertAlmostEqual(th.free_gb("/x"), 20.48)

    def test_deferral_names_the_filesystem_and_the_remedy(self):
        path = self._configured("headroom_percent = 85")
        with tempfile.TemporaryDirectory() as root, \
                mock.patch.object(th, "usage_percent", return_value=(92.0, 12.0)), \
                mock.patch.object(th, "filesystem_of", return_value="the filesystem mounted at /data (/dev/sda1)"), \
                mock.patch.object(th, "log") as log, mock.patch.object(th, "file_headroom_issue") as filed, \
                mock.patch.object(th, "trim_caches_daily"), mock.patch.object(th, "record_fleet_tmp"), \
                mock.patch.object(th, "reap_literal_tmp_hourly"):
            self.assertFalse(th.guard_dispatch(root))
        detail = filed.call_args.args[0]
        for part in (root, "the filesystem mounted at /data (/dev/sda1)", "free space on it",
                     "headroom_min_free_gb", str(path)):
            self.assertIn(part, detail)
        log.assert_any_call(f"tmp-headroom: deferring dispatch, {detail}")

    def test_filesystem_of_picks_the_innermost_mount(self):
        mounts = ("overlay / overlay rw 0 0\n/dev/sda1 /data ext4 rw 0 0\n"
                  "shm /data\\040other shm rw 0 0\n")
        with mock.patch("builtins.open", mock.mock_open(read_data=mounts)):
            self.assertEqual(th.filesystem_of("/data/.cache/work"), "the filesystem mounted at /data (/dev/sda1)")
            self.assertEqual(th.filesystem_of("/data other/w"), "the filesystem mounted at /data other (shm)")
            self.assertEqual(th.filesystem_of("/database"), "the filesystem mounted at / (overlay)")

    def test_filesystem_of_without_proc(self):
        with mock.patch("builtins.open", side_effect=OSError):
            self.assertEqual(th.filesystem_of("/"), "the filesystem mounted at /")

    def test_poller_leaves_message_when_deferred(self):
        from consumer import poll, pool
        sqs = mock.Mock()

        def needs_agent(*a):
            with pool.agent_slot():
                raise AssertionError("the agent must not start")

        d = pool.Dispatcher(1)
        pool.set_dispatcher(d)
        self.addCleanup(pool.set_dispatcher, None)
        with mock.patch.object(th, "guard_dispatch", return_value=False), \
                mock.patch.object(poll, "route_message", side_effect=needs_agent):
            poll._process_message(sqs, "q", "s", {"Body": "{}", "ReceiptHandle": "r"})
            sqs.delete_message.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class AgentTmpEnv(unittest.TestCase):
    def test_tmpdir_in_fleet_dir_and_removed_on_exit(self):
        import subprocess
        with tempfile.TemporaryDirectory() as cache:
            with th.agent_tmp_env({"PATH": os.environ["PATH"]}, Path(cache)) as env:
                tmp = Path(env["TMPDIR"])
                self.assertEqual(env["TMP"], env["TMPDIR"])
                self.assertEqual(env["TEMP"], env["TMPDIR"])
                self.assertEqual(env["CLAUDE_CODE_TMPDIR"], env["TMPDIR"])
                self.assertEqual(env["PYTEST_DEBUG_TEMPROOT"], env["TMPDIR"])
                self.assertTrue(tmp.parent.name.startswith("agent-tmp-"))
                out = subprocess.run(["sh", "-c", "mktemp -d"], env=env, capture_output=True, text=True, check=True)
                made = Path(out.stdout.strip())
                self.assertEqual(made.parent, tmp)
                self.assertTrue(made.exists())
            self.assertFalse(made.exists())
            self.assertFalse(tmp.parent.exists())

    def test_removed_when_agent_killed(self):
        import subprocess
        from consumer import dispatch
        seen = {}
        real = dispatch._run_bounded

        def run(args, cwd, env, timeout):
            seen["tmp"] = Path(env["TMPDIR"])
            subprocess.run(["mktemp", "-d"], env=env, check=True, capture_output=True)
            return real(["sh", "-c", "mktemp -d >/dev/null; sleep 30"], cwd, env, 1)

        with mock.patch.object(dispatch, "_run_bounded", run):
            with self.assertRaises(subprocess.TimeoutExpired):
                dispatch.run_bounded(["sh", "/x/bin/run_foo.sh"], env={"PATH": os.environ["PATH"]})
        self.assertFalse(seen["tmp"].parent.exists())

    def test_caches_under_fleet_cache_root_and_trimmed(self):
        with tempfile.TemporaryDirectory() as cache:
            root = Path(cache)
            env = {"NODE_COMPILE_CACHE": "/tmp/node-compile-cache", "npm_config_store_dir": "/tmp/.pnpm-store",
                   "UV_CACHE_DIR": "/elsewhere/uv"}
            with mock.patch.object(tempfile, "gettempdir", return_value="/tmp"):
                th.cache_env(env, root)
            self.assertEqual(env["NODE_COMPILE_CACHE"], str(root / "node-compile-cache"))
            self.assertEqual(env["npm_config_store_dir"], str(root / "pnpm-store"))
            self.assertEqual(env["UV_CACHE_DIR"], "/elsewhere/uv")
            self.assertEqual(env["PIP_CACHE_DIR"], str(root / "pip"))
            store = root / "pnpm-store"
            now = time.time()
            for i in range(5):
                f = store / f"f{i}"
                f.write_bytes(b"x" * 100)
                os.utime(f, (now - 1000 + i, now - 1000 + i))
            old = store / "old"
            old.write_bytes(b"x")
            os.utime(old, (now - 30 * 86400,) * 2)
            freed = th.trim_cache(store, 250, now=now)
            left = sorted(p.name for p in store.iterdir())
            self.assertFalse(old.exists())
            self.assertEqual(left, ["f3", "f4"])
            self.assertEqual(freed, 301)

    def test_fleet_dirs_under_work_root_same_device_as_cache(self):
        with tempfile.TemporaryDirectory() as cache, mock.patch.object(th, "CACHE_ROOT", Path(cache)):
            with th.fleet_dir("builder-") as d:
                self.assertEqual(d.parent, Path(cache) / "work")
                self.assertEqual(os.stat(d).st_dev, os.stat(cache).st_dev)
            self.assertFalse(d.exists())

    def test_cache_env_sets_terraform_plugin_cache(self):
        with tempfile.TemporaryDirectory() as cache:
            env = th.cache_env({}, Path(cache))
            self.assertEqual(env["TF_PLUGIN_CACHE_DIR"], str(Path(cache) / "terraform-plugins"))
            self.assertTrue((Path(cache) / "terraform-plugins").is_dir())

    def test_deferral_names_largest_entries(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "big").mkdir()
            (Path(root) / "big" / "f").write_bytes(b"x" * 5000)
            (Path(root) / "small").write_bytes(b"x")
            self.assertEqual(th.largest_entries(root)[0], ("big", 5000))
            with mock.patch.object(th, "headroom_ok", return_value=(False, "full")), \
                    mock.patch.object(th, "reap_stale"), mock.patch.object(th, "file_headroom_issue"), \
                    mock.patch.object(th, "trim_caches_daily"), mock.patch.object(th, "log") as log:
                self.assertFalse(th.guard_dispatch(root))
            self.assertTrue(any("big" in str(c) for c in log.call_args_list))


class InstallDependenciesEnv(unittest.TestCase):
    def test_install_sees_bounded_cache_and_fleet_tmpdir(self):
        from consumer import dispatch
        seen = {}

        def fake_run(args, cwd=None, env=None, timeout=None):
            seen["env"] = dict(env)
            seen["exists"] = Path(env["TMPDIR"]).is_dir()
            return mock.Mock(returncode=0)

        with tempfile.TemporaryDirectory() as wd, tempfile.TemporaryDirectory() as cache, \
                mock.patch.object(th, "CACHE_ROOT", Path(cache)), \
                mock.patch.object(dispatch, "_run", fake_run):
            (Path(wd) / "package.json").write_text("{}")
            (Path(wd) / "package-lock.json").write_text("{}")
            env = {"PATH": os.environ["PATH"], "TMPDIR": "/tmp", "npm_config_store_dir": os.path.join(tempfile.gettempdir(), ".pnpm-store")}
            status = dispatch.install_dependencies(Path(wd), env)
        self.assertIn("succeeded", status)
        self.assertTrue(seen["exists"])
        self.assertEqual(seen["env"]["npm_config_store_dir"], str(Path(cache) / "pnpm-store"))
        self.assertEqual(Path(seen["env"]["TMPDIR"]).parent.name[:10], "agent-tmp-")
        self.assertFalse(Path(seen["env"]["TMPDIR"]).exists())


class AgentPromptTmpInstruction(unittest.TestCase):
    def test_runner_appends_tmpdir_instruction(self):
        from consumer import runner
        cmd = runner.claude_command("implementer", "brief", "/subject", Path("/home"))
        i = cmd.index("--append-system-prompt")
        self.assertIn("$TMPDIR", cmd[i + 1])
        self.assertIn("/tmp", cmd[i + 1])


class HookRunsGetPerRunTmp(unittest.TestCase):
    def test_git_push_and_commit_run_with_per_run_tmpdir(self):
        from consumer import dispatch
        seen = []

        def fake(args, cwd, env, timeout):
            seen.append((args, (env or {}).get("TMPDIR"), (env or {}).get("PYTEST_DEBUG_TEMPROOT")))
            return mock.Mock(returncode=0)

        with mock.patch.object(dispatch, "_run_bounded", side_effect=fake):
            dispatch.run_bounded(["git", "push", "origin", "HEAD:x"], env={"PATH": "/usr/bin"})
            dispatch.run_bounded(["git", "-C", "d", "commit", "-m", "x"], env={"PATH": "/usr/bin"})
            dispatch.run_bounded(["git", "fetch", "origin"], env={"PATH": "/usr/bin"})
        self.assertEqual(len(seen), 3)
        for args, tmp, pt in seen[:2]:
            self.assertIn(f"{os.sep}agent-tmp-", tmp)
            self.assertEqual(tmp, pt)
        self.assertIsNone(seen[2][1])


class LiteralTmpReaper(unittest.TestCase):
    def test_reaps_only_old_unheld_owned_non_protected_entries(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as cache:
            r = Path(root)
            now = time.time()
            old = now - 7200

            def mk(name, mtime):
                p = r / name
                p.mkdir()
                (p / "f").write_text("x")
                os.utime(p / "f", (mtime, mtime))
                os.utime(p, (mtime, mtime))
                return p

            stale = mk("up", old)
            fresh = mk("src-is", now)
            busy = mk("pm", old)
            (busy / "deep").mkdir()
            (busy / "deep" / "new").write_text("y")  # recent file deeper in the tree keeps it
            held = mk("held", old)
            sock = mk("x-unix", old)
            notours = mk("not-ours", old)  # same uid, stale, never attributed to the fleet
            fleet = {str(r / n) for n in ("up", "src-is", "pm", "held", "x-unix")}
            with mock.patch.object(th, "CACHE_ROOT", Path(cache)), mock.patch.object(th, "log") as log:
                n, _ = th.reap_literal_tmp(root, now=now, held={str(held)}, fleet_paths=fleet)
                self.assertEqual(n, 1)
                self.assertFalse(stale.exists())
                for p in (fresh, busy, held, sock, notours):
                    self.assertTrue(p.exists())
                self.assertTrue(any(str(stale) in str(c.args[0]) for c in log.call_args_list))
                # other users' entries are left alone
                theirs = mk("theirs", old)
                n, _ = th.reap_literal_tmp(root, now=now, held=set(), uid=os.getuid() + 1,
                                           fleet_paths=fleet | {str(theirs)})
                self.assertEqual(n, 0)

    def test_unattributed_entry_kept_and_recorded_entry_removed(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as cache:
            r = Path(root)
            now = time.time()
            old = now - 7200
            mine, other = r / "fleet.txt", r / "operator.txt"
            for p in (mine, other):
                p.write_text("x")
                os.utime(p, (old, old))
            with mock.patch.object(th, "CACHE_ROOT", Path(cache)), mock.patch.object(th, "log"):
                # first seen under a fleet process earlier, no longer referenced now
                th.record_fleet_tmp(r, {str(mine)}, now=old)
                n, _ = th.reap_literal_tmp(root, now=now, held=set(), fleet_paths=set())
            self.assertEqual(n, 1)
            self.assertFalse(mine.exists())
            self.assertTrue(other.exists())

    def test_never_removes_the_work_or_cache_root(self):
        with tempfile.TemporaryDirectory() as root:
            cache = Path(root) / "cache"
            work = cache / "work"
            work.mkdir(parents=True)
            old = time.time() - 7200
            os.utime(cache, (old, old))
            os.utime(work, (old, old))
            with mock.patch.object(th, "CACHE_ROOT", cache), mock.patch.object(th, "WORK_ROOT", work), \
                    mock.patch.object(th, "log"):
                self.assertEqual(th.reap_literal_tmp(root, held=set()), (0, 0))
            self.assertTrue(work.is_dir())

    def test_hourly_throttle(self):
        with mock.patch.object(th, "reap_literal_tmp") as reap, mock.patch.object(th, "_last_literal_reap", 0.0):
            th.reap_literal_tmp_hourly(now=10_000.0)
            th.reap_literal_tmp_hourly(now=10_100.0)
            self.assertEqual(reap.call_count, 1)
