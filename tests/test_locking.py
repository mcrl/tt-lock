"""Real local file locks and subprocesses. No devices, shared markers or resets."""

import contextlib
import fcntl
import io
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import tt_lock
import tt_lock_cli
import tt_lock_gc


class Locking(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.client = cls.root / "client"
        # A test build cannot touch production locks. Replace the reset command
        # at link time, even if the test environment has TT tooling installed.
        subprocess.run([
            os.getenv("CXX", "g++"), "-std=c++17", "-Wall", "-Wextra", "-Werror",
            f'-DTT_LOCK_DIR="{cls.root}"', "tt_lock.cpp", "-x", "c++", "-",
            "-o", cls.client, "-Wl,--wrap=system,--wrap=getenv",
        ], input=r"""
            #include <cstring>
            #include <iostream>
            extern "C" void tt_lock_init();
            extern "C" void tt_lock_cleanup();
            static bool simulate_reset;
            extern "C" char* __real_getenv(const char*);
            extern "C" char* __wrap_getenv(const char* name) {
                static char enabled[] = "1";
                if (!std::strcmp(name, "TT_RESET")) return simulate_reset ? enabled : nullptr;
                return __real_getenv(name);
            }
            extern "C" int __wrap_system(const char*) {
                std::cout << "mock reset" << std::endl;
                std::cin.get();
                return 0;
            }
            int main(int argc, char**) {
                simulate_reset = argc > 1;
                tt_lock_init();
                std::cout << "ready" << std::endl;
                std::cin.get();
                tt_lock_cleanup();
            }
        """, text=True, check=True)

    def setUp(self):
        for module in (tt_lock, tt_lock_gc):
            replace = patch.object(module, "LOCK_DIR", self.root)
            replace.start()
            self.addCleanup(replace.stop)

    def tearDown(self):
        self.assertEqual(list(self.root.glob("*.lock")), [])

    @contextlib.contextmanager
    def cpp(self, devices, *, mock_reset=False):
        env = dict(os.environ, TT_VISIBLE_DEVICES=devices)
        env.pop("TT_RESET", None)
        cmd = [self.client, "mock-reset"] if mock_reset else [self.client]
        with subprocess.Popen(cmd, env=env, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as child:
            try:
                self.assertTrue(select.select([child.stdout], [], [], 5)[0])
                yield child, child.stdout.readline().strip()
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=5)

    def test_exclusion_without_pid_marker(self):
        # Reproduce two clients seeing an empty directory. Their PID-specific
        # filenames differ, but only one may own this device's inode.
        path = self.root / "tt_lock_0.guard"
        path.touch(exist_ok=True)
        with path.open("rb") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with patch.object(tt_lock.time, "sleep", side_effect=TimeoutError):
                with self.assertRaises(TimeoutError):
                    tt_lock.acquire_lock(0)
            with self.cpp("0") as (_, result):
                self.assertIn("Waiting for lock on device 0", result)
        self.assertFalse(tt_lock.guard_busy(0))

    def test_cpp_owner_blocks_python_and_preserves_disjoint_devices(self):
        with self.cpp("2") as (child, result):
            self.assertEqual(result, "ready")
            self.assertTrue(tt_lock.guard_busy(2))
            self.assertIsNone(tt_lock._try_lock(2))
            lock = tt_lock.acquire_lock(1)
            tt_lock.release_locks([lock])
            child.stdin.write("\n")
            child.stdin.flush()
            self.assertEqual(child.wait(timeout=5), 0)
        self.assertFalse(tt_lock.guard_busy(2))

    def test_waiters_return_partial_reservations_before_sleep(self):
        lock = tt_lock.acquire_lock(1)
        try:
            with self.cpp("1,0") as (_, result):
                self.assertIn("Waiting for lock on device 1", result)
                self.assertFalse(tt_lock.guard_busy(0))
            with patch.object(tt_lock.time, "sleep", side_effect=TimeoutError):
                with self.assertRaises(TimeoutError):
                    tt_lock.acquire_locks([1, 0])
            self.assertFalse(tt_lock.guard_busy(0))
            self.assertTrue(tt_lock.guard_busy(1))
            self.assertEqual(list(self.root.glob("*.lock")), [lock[0]])
        finally:
            tt_lock.release_locks([lock])

    def test_guard_is_stable_across_release_and_gc(self):
        path = self.root / "tt_lock_3.guard"
        previous = os.umask(0o077)
        try:
            lock = tt_lock.acquire_lock(3)
        finally:
            os.umask(previous)
        inode = path.stat().st_ino
        self.assertEqual(path.stat().st_mode & 0o777, 0o444)
        tt_lock.release_locks([lock])
        self.assertEqual(tt_lock_gc.garbage_collect_once()["total_locks"], 0)
        with self.cpp("3") as (_, result):
            self.assertEqual(result, "ready")
            self.assertEqual(inode, path.stat().st_ino)
        self.assertFalse(tt_lock.guard_busy(3))

    def test_legacy_marker_blocks_new_clients(self):
        marker = self.root / "tt_lock_1_12345.lock"
        marker.write_text("12345,0,legacy")
        try:
            self.assertIsNone(tt_lock._try_lock(1))
            with self.cpp("1") as (_, result):
                self.assertIn("Waiting for lock on device 1", result)
            self.assertEqual(marker.read_text(), "12345,0,legacy")
        finally:
            marker.unlink()

    def test_guard_survives_wrapper_close_and_marker_cleanup(self):
        # A child holding the inherited descriptor must still exclude waiters.
        def launch(command, pass_fds):
            return subprocess.Popen(command, pass_fds=pass_fds, stdin=subprocess.PIPE)

        with patch.object(tt_lock.subprocess, "run", side_effect=launch):
            child = tt_lock._run_locked([0], [sys.executable, "-c", "input()"])
        with child:
            try:
                self.assertTrue(tt_lock.guard_busy(0))
                self.assertIsNone(tt_lock._try_lock(0))
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    tt_lock_cli.tt_lock_show()
                self.assertIn("BUSY", output.getvalue())
            finally:
                child.communicate(b"\n", timeout=5)
        self.assertFalse(tt_lock.guard_busy(0))

    def test_reset_owns_all_devices_and_releases_on_failure(self):
        def fake_reset(command, **kwargs):
            self.assertTrue(all(tt_lock.guard_busy(i) for i in range(4)))
            self.assertEqual(len(kwargs["pass_fds"]), 4)
            raise subprocess.CalledProcessError(1, command)

        with patch.object(tt_lock.subprocess, "run", side_effect=fake_reset) as reset:
            with self.assertRaises(SystemExit):
                tt_lock_cli.tt_lock_reset()
            reset.assert_called_once()
        self.assertFalse(any(tt_lock.guard_busy(i) for i in range(4)))

    def test_cpp_reset_owns_all_devices_then_only_the_request(self):
        with self.cpp("2", mock_reset=True) as (child, result):
            self.assertEqual(result, "mock reset")
            self.assertTrue(all(tt_lock.guard_busy(i) for i in range(4)))
            child.stdin.write("\n")
            child.stdin.flush()
            self.assertTrue(select.select([child.stdout], [], [], 5)[0])
            self.assertEqual(child.stdout.readline().strip(), "ready")
            self.assertEqual([i for i in range(4) if tt_lock.guard_busy(i)], [2])

    def test_python_contenders_get_one_winner(self):
        # No PID files exist initially. Keep the winner in the critical section
        # until all contenders report the result of one nonblocking attempt.
        worker = """
import sys
from pathlib import Path
import tt_lock
tt_lock.LOCK_DIR = Path(sys.argv[1])
print('ready', flush=True)
input()
lock = tt_lock._try_lock(2)
print('held' if lock else 'busy', flush=True)
if lock:
    sys.stdin.readline()
    tt_lock.release_locks([lock])
"""
        with contextlib.ExitStack() as stack:
            children = [stack.enter_context(subprocess.Popen(
                [sys.executable, "-c", worker, self.root], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, text=True)) for _ in range(4)]
            for child in children:
                self.assertTrue(select.select([child.stdout], [], [], 5)[0])
                self.assertEqual(child.stdout.readline().strip(), "ready")
            for child in children:
                child.stdin.write("\n")
                child.stdin.flush()
            outcomes = []
            for child in children:
                self.assertTrue(select.select([child.stdout], [], [], 5)[0])
                outcomes.append(child.stdout.readline().strip())
            self.assertCountEqual(outcomes, ["held", "busy", "busy", "busy"])
        self.assertFalse(tt_lock.guard_busy(2))

    def test_invalid_input_does_not_run_unlocked(self):
        with patch.dict(os.environ, TT_VISIBLE_DEVICES=" , "):
            with self.assertRaises(RuntimeError):
                tt_lock.check_tt_visible_devices()

    def test_failed_launch_releases_locks(self):
        with self.assertRaises(FileNotFoundError):
            tt_lock._run_locked([1, 2], [self.root / "does-not-exist"])
        self.assertFalse(any(tt_lock.guard_busy(i) for i in range(4)))
