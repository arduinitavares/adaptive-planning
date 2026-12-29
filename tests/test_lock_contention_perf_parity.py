from __future__ import annotations

import ctypes
import errno
import gc
import inspect
import multiprocessing as mp
import os
import random
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scripts.live_plan as lp
from scripts.live_plan import FileLock

posix_only = unittest.skipIf(sys.platform == "win32", "Requires POSIX file locking")
if sys.platform != "win32":
    import fcntl

    from adaptive_planning.store import Store, _descriptor, _flock, maintenance_ownership
    from adaptive_planning.types import DomainError
    from tests.service_fixtures import FakeClock


def _open_fd_count() -> int:
    gc.collect()
    for fd_dir in ("/dev/fd", "/proc/self/fd"):
        if os.path.isdir(fd_dir):
            return len(os.listdir(fd_dir))
    return -1


def _stop_process(proc) -> None:
    if proc.is_alive():
        proc.kill()
    proc.join(timeout=5.0)
    proc.close()


def _mp_hold_filelock(lock_path: str, ready_ev, release_ev) -> None:
    with FileLock(lock_path, timeout=5.0):
        ready_ev.set()
        release_ev.wait(timeout=10.0)


def _mp_try_acquire_filelock_zero(lock_path: str, out_q) -> None:
    try:
        with FileLock(lock_path, timeout=0):
            out_q.put("acquired")
    except TimeoutError:
        out_q.put("timeout")
    except Exception as exc:
        out_q.put(f"error:{type(exc).__name__}:{exc}")


def _mp_hold_flock(lock_path: str, ready_ev, release_ev) -> None:
    fd = os.open(lock_path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    try:
        _flock(fd, fcntl.LOCK_EX, seconds=5.0)
        ready_ev.set()
        release_ev.wait(timeout=10.0)
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _mp_hold_and_replace_file(
    lock_path: str,
    replacement_kind: str,
    symlink_target: str,
    ready_ev,
    replaced_ev,
    release_ev,
) -> None:
    with FileLock(lock_path, timeout=5.0):
        ready_ev.set()
        # Wait briefly until parent has opened the original inode and entered retry loop.
        release_ev.wait(timeout=10.0)
        os.unlink(lock_path)
        if replacement_kind == "regular":
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.close(fd)
        elif replacement_kind == "symlink":
            os.symlink(symlink_target, lock_path)
        replaced_ev.set()


def _mp_filelock_counter_worker(
    lock_path: str, counter_path: str, ops: int, hold_s: float, barrier, out_q
) -> None:
    waits: list[float] = []
    barrier.wait()
    for _ in range(ops):
        t0 = time.perf_counter()
        with FileLock(lock_path, timeout=10.0):
            waits.append((time.perf_counter() - t0) * 1000.0)
            val = int(Path(counter_path).read_text(encoding="utf-8"))
            if hold_s > 0:
                time.sleep(hold_s)
            Path(counter_path).write_text(str(val + 1), encoding="utf-8")
    out_q.put(waits)


def _mp_flock_counter_worker(
    lock_path: str, counter_path: str, ops: int, hold_s: float, barrier, out_q
) -> None:
    waits: list[float] = []
    fd = os.open(lock_path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    try:
        barrier.wait()
        for _ in range(ops):
            t0 = time.perf_counter()
            _flock(fd, fcntl.LOCK_EX, seconds=10.0)
            try:
                waits.append((time.perf_counter() - t0) * 1000.0)
                val = int(Path(counter_path).read_text(encoding="utf-8"))
                if hold_s > 0:
                    time.sleep(hold_s)
                Path(counter_path).write_text(str(val + 1), encoding="utf-8")
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
    out_q.put(waits)


class TestFileLockParityAndSafety(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lock-parity-fl-")
        self.root = Path(self._tmp.name)
        self.ctx = mp.get_context("spawn")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_init_signature_and_custom_poll_interval_ceiling(self) -> None:
        sig = inspect.signature(FileLock.__init__)
        params = list(sig.parameters.values())
        self.assertEqual([p.name for p in params], ["self", "lock_path", "timeout", "poll_interval"])
        self.assertEqual(params[2].default, 10.0)
        self.assertEqual(params[3].default, 0.05)

        lock_path = self.root / "custom_poll.lock"
        lock = FileLock(str(lock_path), timeout=0.05, poll_interval=0.0004)
        self.assertEqual(lock.poll_interval, 0.0004)

        sleeps: list[float] = []
        real_sleep = time.sleep

        def record_sleep(duration: float) -> None:
            sleeps.append(duration)
            real_sleep(duration)

        ready, release = self.ctx.Event(), self.ctx.Event()
        holder = self.ctx.Process(target=_mp_hold_filelock, args=(str(lock_path), ready, release))
        holder.start()
        try:
            self.assertTrue(ready.wait(timeout=5.0))
            with patch.object(lp.time, "sleep", side_effect=record_sleep):
                with self.assertRaises(TimeoutError):
                    with FileLock(str(lock_path), timeout=0.02, poll_interval=0.0004):
                        pass
            self.assertTrue(sleeps, "Expected at least one backoff sleep")
            self.assertLessEqual(max(sleeps), 0.0004 + 1e-9)
        finally:
            release.set()
            _stop_process(holder)

    @posix_only
    def test_creates_lock_file_mode_0600_without_mutating_umask(self) -> None:
        lock_path = self.root / "perms.lock"
        before_umask = os.umask(0o022)
        os.umask(before_umask)
        try:
            with FileLock(str(lock_path), timeout=1.0):
                self.assertTrue(lock_path.exists())
                mode = stat.S_IMODE(os.lstat(lock_path).st_mode)
                self.assertEqual(mode & 0o077, 0, f"Lock file leaked group/other permissions: {oct(mode)}")
                self.assertEqual(mode, 0o600 & ~before_umask)
            after_umask = os.umask(0o022)
            os.umask(after_umask)
            self.assertEqual(after_umask, before_umask)
        finally:
            os.umask(before_umask)

    @posix_only
    def test_fd_reused_across_contention_retries(self) -> None:
        lock_path = self.root / "reuse.lock"
        ready, release = self.ctx.Event(), self.ctx.Event()
        holder = self.ctx.Process(target=_mp_hold_filelock, args=(str(lock_path), ready, release))
        holder.start()
        try:
            self.assertTrue(ready.wait(timeout=5.0))
            open_calls = 0
            flock_calls = 0
            real_open = os.open
            real_flock = fcntl.flock

            def counting_open(path, flags, mode=0o777, *args, **kwargs):
                nonlocal open_calls
                if os.path.abspath(os.fspath(path)) == os.path.abspath(str(lock_path)):
                    open_calls += 1
                return real_open(path, flags, mode, *args, **kwargs)

            def counting_flock(fd, op):
                nonlocal flock_calls
                flock_calls += 1
                try:
                    return real_flock(fd, op)
                except BlockingIOError:
                    if flock_calls >= 3:
                        release.set()
                    raise

            with patch.object(lp.os, "open", side_effect=counting_open), patch.object(
                fcntl, "flock", side_effect=counting_flock
            ):
                with FileLock(str(lock_path), timeout=2.0):
                    pass
            self.assertEqual(open_calls, 1, f"Expected single os.open across retries, saw {open_calls}")
            self.assertGreaterEqual(flock_calls, 3, f"Expected multiple flock retries, saw {flock_calls}")
        finally:
            release.set()
            _stop_process(holder)

    def test_timeout_accuracy_error_cpu_and_zero_fd_leak(self) -> None:
        lock_path = self.root / "timeout.lock"
        ready, release = self.ctx.Event(), self.ctx.Event()
        holder = self.ctx.Process(target=_mp_hold_filelock, args=(str(lock_path), ready, release))
        holder.start()
        try:
            self.assertTrue(ready.wait(timeout=5.0))
            fd_before = _open_fd_count()

            # Short timeout (0.05s) must not overshoot by legacy 50ms sleep.
            t0 = time.monotonic()
            with self.assertRaises(TimeoutError) as short_ctx:
                with FileLock(str(lock_path), timeout=0.05):
                    pass
            short_elapsed = time.monotonic() - t0
            self.assertIn("Could not acquire lock on", str(short_ctx.exception))
            self.assertIn("within 0.05s", str(short_ctx.exception))
            self.assertGreaterEqual(short_elapsed, 0.045)
            self.assertLess(short_elapsed, 0.09)

            # Standard 0.2s held-lock timeout: tight bound, low CPU, 0 FD leaks.
            cpu0 = time.process_time()
            wall0 = time.monotonic()
            lock = FileLock(str(lock_path), timeout=0.2)
            with self.assertRaises(TimeoutError) as ctx:
                with lock:
                    pass
            wall_elapsed = time.monotonic() - wall0
            cpu_elapsed = time.process_time() - cpu0

            self.assertIn(f"Could not acquire lock on {os.path.abspath(str(lock_path))} within 0.2s", str(ctx.exception))
            self.assertIsInstance(ctx.exception.__cause__, PermissionError if sys.platform == "win32" else BlockingIOError)
            self.assertIsNone(lock._fd)
            self.assertIsNone(lock._owner_tid)
            self.assertGreaterEqual(wall_elapsed, 0.19)
            self.assertLess(wall_elapsed, 0.26)
            cpu_pct = (cpu_elapsed / wall_elapsed) * 100.0
            self.assertLess(cpu_pct, 5.0, f"Unexpectedly high CPU burn during timeout wait: {cpu_pct:.2f}%")

            fd_after = _open_fd_count()
            if fd_before >= 0 and fd_after >= 0:
                self.assertEqual(fd_after, fd_before, "FD leaked after FileLock timeouts")
        finally:
            release.set()
            _stop_process(holder)

        # Verify thread lock was properly released and subsequent acquire succeeds.
        with FileLock(str(lock_path), timeout=0.5):
            pass

    def test_zero_timeout_nonblocking_uncontended_and_contended(self) -> None:
        lock_path = self.root / "zero.lock"
        # Uncontended timeout=0 succeeds immediately.
        with FileLock(str(lock_path), timeout=0):
            pass

        # Contended by another process: fails immediately without sleeping.
        ready, release = self.ctx.Event(), self.ctx.Event()
        holder = self.ctx.Process(target=_mp_hold_filelock, args=(str(lock_path), ready, release))
        holder.start()
        try:
            self.assertTrue(ready.wait(timeout=5.0))
            fd_before = _open_fd_count()
            with patch.object(lp.time, "sleep") as sleep_mock:
                t0 = time.monotonic()
                with self.assertRaises(TimeoutError) as ctx:
                    with FileLock(str(lock_path), timeout=0):
                        pass
                elapsed = time.monotonic() - t0
            sleep_mock.assert_not_called()
            self.assertLess(elapsed, 0.05)
            self.assertIn("within 0s", str(ctx.exception))
            fd_after = _open_fd_count()
            if fd_before >= 0 and fd_after >= 0:
                self.assertEqual(fd_after, fd_before)
        finally:
            release.set()
            _stop_process(holder)

        # Contended by another thread in same process: fails immediately without sleeping.
        thread_held = threading.Event()
        thread_release = threading.Event()

        def hold_in_thread() -> None:
            with FileLock(str(lock_path), timeout=2.0):
                thread_held.set()
                thread_release.wait(timeout=5.0)

        t = threading.Thread(target=hold_in_thread, daemon=True)
        t.start()
        try:
            self.assertTrue(thread_held.wait(timeout=5.0))
            with patch.object(lp.time, "sleep") as sleep_mock:
                with self.assertRaises(TimeoutError) as ctx:
                    with FileLock(str(lock_path), timeout=0):
                        pass
            sleep_mock.assert_not_called()
            self.assertIn("Could not acquire thread lock", str(ctx.exception))
        finally:
            thread_release.set()
            t.join(timeout=5.0)

    def test_rejects_live_and_dangling_symlinks_without_following_or_leaking(self) -> None:
        target = self.root / "real_target.txt"
        target.write_text("untouched", encoding="utf-8")
        live_link = self.root / "live.lock"
        dangling_target = self.root / "does_not_exist.txt"
        dangling_link = self.root / "dangling.lock"
        try:
            os.symlink(target, live_link)
            os.symlink(dangling_target, dangling_link)
        except OSError as exc:
            self.skipTest(f"OS does not permit symlinks: {exc}")

        fd_before = _open_fd_count()
        for link_path in (live_link, dangling_link):
            with patch.object(lp.time, "sleep") as sleep_mock:
                lock = FileLock(str(link_path), timeout=1.0)
                with self.assertRaises(PermissionError):
                    with lock:
                        pass
                sleep_mock.assert_not_called()
                self.assertIsNone(lock._fd)
                self.assertIsNone(lock._owner_tid)
        self.assertFalse(dangling_target.exists(), "Dangling symlink target must not be created")
        self.assertEqual(target.read_text(encoding="utf-8"), "untouched")
        fd_after = _open_fd_count()
        if fd_before >= 0 and fd_after >= 0:
            self.assertEqual(fd_after, fd_before)

    @posix_only
    def test_rejects_non_regular_lock_file_fifo(self) -> None:
        fifo_path = self.root / "fifo.lock"
        try:
            os.mkfifo(fifo_path)
        except (AttributeError, OSError) as exc:
            self.skipTest(f"mkfifo unavailable: {exc}")

        fd_before = _open_fd_count()
        lock = FileLock(str(fifo_path), timeout=0.5)
        with self.assertRaises(PermissionError):
            with lock:
                pass
        self.assertIsNone(lock._fd)
        self.assertIsNone(lock._owner_tid)
        fd_after = _open_fd_count()
        if fd_before >= 0 and fd_after >= 0:
            self.assertEqual(fd_after, fd_before)

    @posix_only
    def test_unlinked_and_replaced_lock_file_reopens_current_inode(self) -> None:
        lock_path = self.root / "replace.lock"
        ready, replaced, release = self.ctx.Event(), self.ctx.Event(), self.ctx.Event()
        holder = self.ctx.Process(
            target=_mp_hold_and_replace_file,
            args=(str(lock_path), "regular", "", ready, replaced, release),
        )
        holder.start()
        try:
            self.assertTrue(ready.wait(timeout=5.0))
            orig_ino = os.lstat(lock_path).st_ino
            real_flock = fcntl.flock
            triggered = False

            def trigger_on_contention(fd, op):
                nonlocal triggered
                try:
                    return real_flock(fd, op)
                except BlockingIOError:
                    if not triggered:
                        triggered = True
                        release.set()
                    raise

            with patch.object(fcntl, "flock", side_effect=trigger_on_contention):
                with FileLock(str(lock_path), timeout=2.0) as acquired:
                    self.assertTrue(triggered, "Parent never contended on original inode")
                    self.assertTrue(replaced.wait(timeout=5.0))
                    new_stat = os.lstat(lock_path)
                    fd_stat = os.fstat(acquired._fd)  # type: ignore[arg-type]
                    self.assertNotEqual(new_stat.st_ino, orig_ino)
                    self.assertEqual((fd_stat.st_dev, fd_stat.st_ino), (new_stat.st_dev, new_stat.st_ino))
        finally:
            release.set()
            _stop_process(holder)

    @posix_only
    def test_replacement_cannot_bypass_a_known_active_publisher(self) -> None:
        lock_path = self.root / "busy.lock"
        replacement = self.root / "replacement.lock"
        replacement.touch()
        ready, release = self.ctx.Event(), self.ctx.Event()
        holder = self.ctx.Process(target=_mp_hold_filelock, args=(str(lock_path), ready, release))
        holder.start()
        try:
            self.assertTrue(ready.wait(timeout=5))
            original = fcntl.flock

            def replace_during_wait(fd, flags):
                try:
                    return original(fd, flags)
                except BlockingIOError:
                    if replacement.exists():
                        os.replace(replacement, lock_path)
                    raise

            with patch.object(fcntl, "flock", side_effect=replace_during_wait):
                with self.assertRaises(TimeoutError):
                    with FileLock(str(lock_path), timeout=0.1):
                        self.fail("The first publisher still owns the original lock")
            self.assertFalse(replacement.exists())
        finally:
            release.set()
            _stop_process(holder)
        with FileLock(str(lock_path), timeout=0):
            pass

    @posix_only
    def test_symlink_swapped_in_while_waiting_raises_permission_error(self) -> None:
        lock_path = self.root / "swap_symlink.lock"
        target = self.root / "swap_target.txt"
        target.write_text("target", encoding="utf-8")
        ready, replaced, release = self.ctx.Event(), self.ctx.Event(), self.ctx.Event()
        holder = self.ctx.Process(
            target=_mp_hold_and_replace_file,
            args=(str(lock_path), "symlink", str(target), ready, replaced, release),
        )
        holder.start()
        try:
            self.assertTrue(ready.wait(timeout=5.0))
            fd_before = _open_fd_count()
            real_flock = fcntl.flock
            triggered = False

            def trigger_on_contention(fd, op):
                nonlocal triggered
                try:
                    return real_flock(fd, op)
                except BlockingIOError:
                    if not triggered:
                        triggered = True
                        release.set()
                    raise

            lock = FileLock(str(lock_path), timeout=2.0)
            with patch.object(fcntl, "flock", side_effect=trigger_on_contention):
                with self.assertRaises(PermissionError):
                    with lock:
                        pass
            self.assertTrue(triggered, "Parent never contended on original inode before symlink swap")
            self.assertTrue(replaced.wait(timeout=5.0))
            self.assertIsNone(lock._fd)
            self.assertIsNone(lock._owner_tid)
            fd_after = _open_fd_count()
            if fd_before >= 0 and fd_after >= 0:
                self.assertEqual(fd_after, fd_before)
        finally:
            release.set()
            _stop_process(holder)

    def test_contended_backoff_does_not_mutate_global_random_state(self) -> None:
        lock_path = self.root / "rng.lock"
        ready, release = self.ctx.Event(), self.ctx.Event()
        holder = self.ctx.Process(target=_mp_hold_filelock, args=(str(lock_path), ready, release))
        holder.start()
        try:
            self.assertTrue(ready.wait(timeout=5.0))
            random.seed(20261229)
            expected = [random.random() for _ in range(5)]
            random.seed(20261229)
            with self.assertRaises(TimeoutError):
                with FileLock(str(lock_path), timeout=0.02):
                    pass
            actual = [random.random() for _ in range(5)]
            self.assertEqual(actual, expected)
        finally:
            release.set()
            _stop_process(holder)

    @posix_only
    def test_no_resource_warning_in_subprocess(self) -> None:
        code = (
            "import fcntl, os, tempfile\n"
            "from pathlib import Path\n"
            "from scripts.live_plan import FileLock\n"
            "from adaptive_planning.store import _flock\n"
            "from adaptive_planning.types import DomainError\n"
            "def fds():\n"
            "    for p in ('/dev/fd', '/proc/self/fd'):\n"
            "        if os.path.isdir(p):\n"
            "            return len(os.listdir(p))\n"
            "    return -1\n"
            "with tempfile.TemporaryDirectory() as d:\n"
            "    p = Path(d) / 'a.lock'\n"
            "    before = fds()\n"
            "    with FileLock(str(p), timeout=0.5):\n"
            "        pass\n"
            "    with FileLock(str(p), timeout=0):\n"
            "        pass\n"
            "    sym = Path(d) / 'sym.lock'\n"
            "    os.symlink(p, sym)\n"
            "    try:\n"
            "        with FileLock(str(sym), timeout=0.5):\n"
            "            raise AssertionError('expected PermissionError')\n"
            "    except PermissionError:\n"
            "        pass\n"
            "    fd = os.open(p, os.O_RDONLY)\n"
            "    try:\n"
            "        _flock(fd, fcntl.LOCK_EX, seconds=0.5)\n"
            "        try:\n"
            "            with FileLock(str(p), timeout=0.02):\n"
            "                raise AssertionError('expected TimeoutError')\n"
            "        except TimeoutError:\n"
            "            pass\n"
            "        try:\n"
            "            with FileLock(str(p), timeout=0):\n"
            "                raise AssertionError('expected TimeoutError')\n"
            "        except TimeoutError:\n"
            "            pass\n"
            "        fd2 = os.open(p, os.O_RDONLY)\n"
            "        try:\n"
            "            try:\n"
            "                _flock(fd2, fcntl.LOCK_EX, seconds=0.02)\n"
            "                raise AssertionError('expected DomainError')\n"
            "            except DomainError:\n"
            "                pass\n"
            "        finally:\n"
            "            os.close(fd2)\n"
            "        fcntl.flock(fd, fcntl.LOCK_UN)\n"
            "    finally:\n"
            "        os.close(fd)\n"
            "    after = fds()\n"
            "    assert before == after, f'FD leak: before={before} after={after}'\n"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-W", "error::ResourceWarning", "-c", code],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def _probe_other_process_zero(self, lock_path: Path) -> str:
        out_q = self.ctx.Queue()
        proc = self.ctx.Process(target=_mp_try_acquire_filelock_zero, args=(str(lock_path), out_q))
        proc.start()
        try:
            outcome = out_q.get(timeout=5.0)
            proc.join(timeout=5.0)
            self.assertEqual(proc.exitcode, 0)
            return outcome
        finally:
            _stop_process(proc)
            out_q.close()
            out_q.join_thread()

    def _probe_other_thread_zero(self, lock_path: Path) -> str:
        result: list[str] = []

        def worker() -> None:
            try:
                with FileLock(str(lock_path), timeout=0):
                    result.append("acquired")
            except TimeoutError:
                result.append("timeout")
            except Exception as exc:
                result.append(f"error:{type(exc).__name__}:{exc}")

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        t.join(timeout=5.0)
        self.assertFalse(t.is_alive())
        return result[0]

    @posix_only
    def test_interrupted_unlock_still_closes_fd_and_releases_locks(self) -> None:
        lock_path = self.root / "interrupt_unlock.lock"
        fd_before = _open_fd_count()
        real_flock = fcntl.flock

        def interrupt_on_unlock(fd: int, op: int) -> None:
            if op == fcntl.LOCK_UN:
                raise KeyboardInterrupt("simulated interrupt during unlock")
            return real_flock(fd, op)

        lock = FileLock(str(lock_path), timeout=0.5)
        held_fd: int | None = None
        with self.assertRaises(KeyboardInterrupt):
            with patch.object(fcntl, "flock", side_effect=interrupt_on_unlock):
                with lock:
                    held_fd = lock._fd
                    self.assertIsNotNone(held_fd)

        self.assertIsNone(lock._fd)
        self.assertIsNone(lock._owner_tid)
        assert held_fd is not None
        with self.assertRaises(OSError) as fstat_ctx:
            os.fstat(held_fd)
        self.assertEqual(fstat_ctx.exception.errno, errno.EBADF)
        fd_after = _open_fd_count()
        if fd_before >= 0 and fd_after >= 0:
            self.assertEqual(fd_after, fd_before)
        self.assertEqual(self._probe_other_process_zero(lock_path), "acquired")
        self.assertEqual(self._probe_other_thread_zero(lock_path), "acquired")

    def test_interrupted_post_acquire_setup_does_not_strand_thread_lock(self) -> None:
        lock_path = self.root / "interrupt_setup.lock"
        real_monotonic = time.monotonic
        calls = 0

        def fail_right_after_acquire() -> float:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise KeyboardInterrupt("simulated interrupt right after thread lock acquire")
            return real_monotonic()

        lock = FileLock(str(lock_path), timeout=0.5)
        with patch.object(lp.time, "monotonic", side_effect=fail_right_after_acquire):
            with self.assertRaises(KeyboardInterrupt):
                with lock:
                    pass

        self.assertIsNone(lock._fd)
        self.assertIsNone(lock._owner_tid)
        self.assertEqual(self._probe_other_thread_zero(lock_path), "acquired")
        self.assertEqual(self._probe_other_process_zero(lock_path), "acquired")

    @posix_only
    def test_contended_handoff_sigint_never_strands_thread_lock(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            self.skipTest("SIGINT handoff test must run on the main thread")
        lock_path = self.root / "sigint_handoff.lock"
        fd_before = _open_fd_count()
        caught_interrupts = 0
        iterations = 25

        for i in range(iterations):
            holder_ready = threading.Event()
            signal_sent = threading.Event()

            def holder_worker(delay_idx: int = i) -> None:
                with FileLock(str(lock_path), timeout=2.0):
                    holder_ready.set()
                    time.sleep(0.001 + (delay_idx % 5) * 0.0005)
                    # Queue SIGINT right as we release FileLock so main thread
                    # receives KeyboardInterrupt at the C RLock.acquire() handoff.
                    signal.raise_signal(signal.SIGINT)
                    signal_sent.set()

            holder = threading.Thread(target=holder_worker, daemon=True)
            holder.start()
            self.assertTrue(holder_ready.wait(timeout=5.0))
            lock = FileLock(str(lock_path), timeout=2.0)
            try:
                with lock:
                    signal_sent.wait(timeout=5.0)
                    time.sleep(0.001)
                if not signal_sent.is_set():
                    signal_sent.wait(timeout=5.0)
                    time.sleep(0.001)
            except KeyboardInterrupt:
                caught_interrupts += 1
            finally:
                holder.join(timeout=5.0)
                self.assertFalse(holder.is_alive())

            self.assertIsNone(lock._fd)
            self.assertIsNone(lock._owner_tid)
            # A fresh thread must immediately be able to acquire the same path lock.
            acquired_in_fresh_thread = threading.Event()
            errors: list[BaseException] = []

            def probe_fresh_thread() -> None:
                try:
                    with FileLock(str(lock_path), timeout=0.2):
                        acquired_in_fresh_thread.set()
                except BaseException as exc:
                    errors.append(exc)

            probe = threading.Thread(target=probe_fresh_thread, daemon=True)
            probe.start()
            probe.join(timeout=5.0)
            self.assertFalse(probe.is_alive())
            self.assertEqual(errors, [], f"Fresh thread failed after SIGINT handoff iteration {i}: {errors}")
            self.assertTrue(acquired_in_fresh_thread.is_set(), f"Thread lock stranded on iteration {i}")

        self.assertEqual(caught_interrupts, iterations)
        fd_after = _open_fd_count()
        if fd_before >= 0 and fd_after >= 0:
            self.assertEqual(fd_after, fd_before)
        self.assertEqual(self._probe_other_process_zero(lock_path), "acquired")

    def test_reentering_same_instance_raises_without_leaking_outer_locks(self) -> None:
        lock_path = self.root / "reentry.lock"
        fd_before = _open_fd_count()
        lock = FileLock(str(lock_path), timeout=0.5)
        outer_fd: int | None = None
        with lock:
            outer_fd = lock._fd
            self.assertIsNotNone(outer_fd)
            with self.assertRaises(RuntimeError):
                with lock:
                    pass
            # Outer FD, OS lock, and thread lock bookkeeping must remain completely intact.
            self.assertEqual(lock._fd, outer_fd)
            self.assertEqual(lock._owner_tid, threading.get_ident())
            assert outer_fd is not None
            os.fstat(outer_fd)
            self.assertEqual(self._probe_other_process_zero(lock_path), "timeout")

        self.assertIsNone(lock._fd)
        self.assertIsNone(lock._owner_tid)
        assert outer_fd is not None
        with self.assertRaises(OSError) as fstat_ctx:
            os.fstat(outer_fd)
        self.assertEqual(fstat_ctx.exception.errno, errno.EBADF)
        fd_after = _open_fd_count()
        if fd_before >= 0 and fd_after >= 0:
            self.assertEqual(fd_after, fd_before)
        self.assertEqual(self._probe_other_process_zero(lock_path), "acquired")
        self.assertEqual(self._probe_other_thread_zero(lock_path), "acquired")

    @posix_only
    def test_filelock_does_not_acquire_after_deadline_elapses_during_sleep(self) -> None:
        lock_path = self.root / "post_deadline.lock"
        fd_before = _open_fd_count()
        clock_values = iter([100.0, 100.001, 100.002, 100.5])
        flock_calls = 0

        def busy_once_then_free(fd: int, op: int) -> None:
            nonlocal flock_calls
            flock_calls += 1
            if flock_calls == 1:
                raise BlockingIOError(errno.EAGAIN, "busy")

        lock = FileLock(str(lock_path), timeout=0.05)
        with patch.object(lp.time, "monotonic", side_effect=lambda: next(clock_values)), patch.object(
            lp.time, "sleep"
        ) as sleep_mock, patch.object(fcntl, "flock", side_effect=busy_once_then_free):
            with self.assertRaises(TimeoutError) as ctx:
                with lock:
                    pass

        self.assertEqual(flock_calls, 1, "FileLock must not attempt OS lock again after deadline elapsed")
        self.assertEqual(sleep_mock.call_count, 1)
        self.assertIsInstance(ctx.exception.__cause__, BlockingIOError)
        self.assertIsNone(lock._fd)
        self.assertIsNone(lock._owner_tid)
        self.assertEqual(self._probe_other_thread_zero(lock_path), "acquired")
        fd_after = _open_fd_count()
        if fd_before >= 0 and fd_after >= 0:
            self.assertEqual(fd_after, fd_before)

    @posix_only
    def test_transient_emfile_retries_and_recovers_or_times_out(self) -> None:
        lock_path = self.root / "emfile.lock"
        real_open = os.open
        attempts = 0

        def fail_twice_with_emfile(path, flags, mode=0o777, *args, **kwargs):
            nonlocal attempts
            if os.path.abspath(os.fspath(path)) == os.path.abspath(str(lock_path)):
                attempts += 1
                if attempts <= 2:
                    raise OSError(errno.EMFILE, "Too many open files")
            return real_open(path, flags, mode, *args, **kwargs)

        with patch.object(lp.os, "open", side_effect=fail_twice_with_emfile):
            with FileLock(str(lock_path), timeout=0.5):
                pass
        self.assertEqual(attempts, 3)

        # Persistent EMFILE times out cleanly with original OSError as __cause__.
        def always_emfile(path, flags, mode=0o777, *args, **kwargs):
            raise OSError(errno.EMFILE, "Too many open files")

        with patch.object(lp.os, "open", side_effect=always_emfile):
            with self.assertRaises(TimeoutError) as ctx:
                with FileLock(str(lock_path), timeout=0.02):
                    pass
        self.assertIsInstance(ctx.exception.__cause__, OSError)
        self.assertEqual(ctx.exception.__cause__.errno, errno.EMFILE)  # type: ignore[union-attr]
        self.assertEqual(self._probe_other_thread_zero(lock_path), "acquired")

    @posix_only
    def test_directory_and_emlink_raise_permission_error_immediately(self) -> None:
        dir_lock = self.root / "dir_as_lock"
        dir_lock.mkdir()
        with patch.object(lp.time, "sleep") as sleep_mock:
            with self.assertRaises(PermissionError):
                with FileLock(str(dir_lock), timeout=0.5):
                    pass
        sleep_mock.assert_not_called()
        self.assertEqual(self._probe_other_thread_zero(self.root / "other.lock"), "acquired")

        emlink_lock = self.root / "emlink.lock"
        emlink_err = OSError(getattr(errno, "EMLINK", errno.ELOOP), "Too many links")
        with patch.object(lp.os, "open", side_effect=emlink_err), patch.object(lp.time, "sleep") as sleep_mock:
            with self.assertRaises(PermissionError):
                with FileLock(str(emlink_lock), timeout=0.5):
                    pass
        sleep_mock.assert_not_called()
        self.assertEqual(self._probe_other_thread_zero(emlink_lock), "acquired")

    def test_windows_reparse_point_toctou_refused_without_writing_or_creating_target(self) -> None:
        lock_path = self.root / "win_reparse.lock"
        dangling_target = self.root / "never_created_target.txt"
        existing_target = self.root / "untouched_target.txt"
        existing_target.write_bytes(b"")

        opened_flags: list[int] = []
        share_modes: list[int] = []
        closed_handles: list[int] = []
        osfhandle_calls: list[int] = []

        class _FakeFn:
            def __init__(self, impl):
                self._impl = impl
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self._impl(*args)

        class _FakeKernel32:
            def __init__(self) -> None:
                self.CreateFileW = _FakeFn(self._create_file)
                self.GetFileType = _FakeFn(lambda h: FileLock._WIN32_FILE_TYPE_DISK)
                self.GetFileInformationByHandle = _FakeFn(self._get_info)
                self.CloseHandle = _FakeFn(self._close_handle)

            def _create_file(self, path, access, share, sec, disp, flags, template):
                share_modes.append(share)
                opened_flags.append(flags)
                # Simulate attacker replacing lock_path with a symlink after pre-check.
                return 0x1234

            def _get_info(self, handle, info_ptr):
                info_ptr._obj.dwFileAttributes = FileLock._WIN32_FILE_ATTRIBUTE_REPARSE_POINT
                return 1

            def _close_handle(self, handle):
                closed_handles.append(handle)
                return 1

        fake_msvcrt = types.ModuleType("msvcrt")
        fake_msvcrt.LK_NBLCK = 2  # type: ignore[attr-defined]
        fake_msvcrt.LK_UNLCK = 0  # type: ignore[attr-defined]
        fake_msvcrt.open_osfhandle = lambda h, flags: (osfhandle_calls.append(h), 999)[1]  # type: ignore[attr-defined]
        fake_msvcrt.locking = lambda fd, mode, nbytes: None  # type: ignore[attr-defined]

        lock = FileLock(str(lock_path), timeout=0.5)
        with patch.object(lp.sys, "platform", "win32"), patch.dict(sys.modules, {"msvcrt": fake_msvcrt}), patch.object(
            ctypes, "WinDLL", return_value=_FakeKernel32(), create=True
        ), patch.object(lp.os, "write") as write_mock, patch.object(lp.time, "sleep") as sleep_mock:
            with self.assertRaises(PermissionError):
                with lock:
                    pass

        self.assertEqual(len(opened_flags), 1)
        self.assertEqual(share_modes, [0x01 | 0x02], "Share reads and writes but deny rename and deletion")
        self.assertTrue(opened_flags[0] & FileLock._WIN32_FILE_FLAG_OPEN_REPARSE_POINT)
        self.assertEqual(closed_handles, [0x1234], "Win32 handle must be closed when reparse point is rejected")
        self.assertEqual(osfhandle_calls, [], "Reparse-point handle must never be wrapped into an OS fd")
        write_mock.assert_not_called()
        sleep_mock.assert_not_called()
        self.assertFalse(dangling_target.exists())
        self.assertEqual(existing_target.read_bytes(), b"")
        self.assertIsNone(lock._fd)
        self.assertIsNone(lock._owner_tid)

    @unittest.skipUnless(sys.platform == "win32", "Requires Windows handle sharing")
    def test_windows_held_lock_cannot_be_renamed_or_acquired(self) -> None:
        lock_path = self.root / "publisher.lock"
        ready, release = self.ctx.Event(), self.ctx.Event()
        holder = self.ctx.Process(target=_mp_hold_filelock, args=(str(lock_path), ready, release))
        holder.start()
        try:
            self.assertTrue(ready.wait(timeout=5))
            with self.assertRaises(PermissionError) as error:
                lock_path.rename(self.root / "rotated.lock")
            self.assertEqual(error.exception.winerror, 32)  # ERROR_SHARING_VIOLATION
            with self.assertRaises(TimeoutError):
                with FileLock(str(lock_path), timeout=0):
                    self.fail("Concurrent publisher entered the locked region")
            release.set()
            holder.join(timeout=5)
            self.assertEqual(holder.exitcode, 0)
        finally:
            release.set()
            _stop_process(holder)
        with FileLock(str(lock_path), timeout=0):
            pass

    @posix_only
    def test_windows_post_lock_symlink_swap_refused_without_writing_target(self) -> None:
        lock_path = self.root / "win_swap.lock"
        victim = self.root / "win_victim.txt"
        victim.write_bytes(b"")
        lock_path.write_bytes(b"")

        locking_ops: list[int] = []
        fake_msvcrt = types.ModuleType("msvcrt")
        fake_msvcrt.LK_NBLCK = 2  # type: ignore[attr-defined]
        fake_msvcrt.LK_UNLCK = 0  # type: ignore[attr-defined]

        def fake_locking(fd: int, mode: int, nbytes: int) -> None:
            locking_ops.append(mode)
            if mode == fake_msvcrt.LK_NBLCK:
                # Simulate attacker swapping lock_path for a symlink right as lock completes.
                os.unlink(lock_path)
                os.symlink(victim, lock_path)

        fake_msvcrt.locking = fake_locking  # type: ignore[attr-defined]
        fd_before = _open_fd_count()
        lock = FileLock(str(lock_path), timeout=0.5)
        with patch.object(lp.sys, "platform", "win32"), patch.dict(sys.modules, {"msvcrt": fake_msvcrt}), patch.object(
            FileLock,
            "_open_win32_nofollow",
            side_effect=lambda p, m: os.open(p, os.O_RDWR | getattr(os, "O_CLOEXEC", 0)),
        ), patch.object(lp.os, "write") as write_mock:
            with self.assertRaises(PermissionError):
                with lock:
                    pass

        write_mock.assert_not_called()
        self.assertEqual(victim.read_bytes(), b"")
        self.assertEqual(locking_ops, [fake_msvcrt.LK_NBLCK, fake_msvcrt.LK_UNLCK])
        self.assertIsNone(lock._fd)
        self.assertIsNone(lock._owner_tid)
        fd_after = _open_fd_count()
        if fd_before >= 0 and fd_after >= 0:
            self.assertEqual(fd_after, fd_before)


@posix_only
class TestStoreFlockParityAndSafety(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lock-parity-sf-")
        self.root = Path(self._tmp.name)
        self.ctx = mp.get_context("spawn")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_timeout_accuracy_error_cpu_and_zero_fd_leak(self) -> None:
        lock_path = self.root / "gate.lock"
        lock_path.write_bytes(b"")
        ready, release = self.ctx.Event(), self.ctx.Event()
        holder = self.ctx.Process(target=_mp_hold_flock, args=(str(lock_path), ready, release))
        holder.start()
        try:
            self.assertTrue(ready.wait(timeout=5.0))
            fd_before = _open_fd_count()
            fd = os.open(lock_path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
            try:
                cpu0 = time.process_time()
                wall0 = time.monotonic()
                with self.assertRaises(DomainError) as ctx:
                    _flock(fd, fcntl.LOCK_EX, seconds=0.2)
                wall_elapsed = time.monotonic() - wall0
                cpu_elapsed = time.process_time() - cpu0
            finally:
                os.close(fd)
            fd_after = _open_fd_count()

            self.assertEqual(ctx.exception.code, "busy")
            self.assertEqual(str(ctx.exception), "Installation coordination is busy")
            self.assertIsInstance(ctx.exception.__cause__, BlockingIOError)
            self.assertGreaterEqual(wall_elapsed, 0.19)
            self.assertLess(wall_elapsed, 0.26)
            cpu_pct = (cpu_elapsed / wall_elapsed) * 100.0
            self.assertLess(cpu_pct, 5.0, f"Unexpectedly high CPU burn during _flock wait: {cpu_pct:.2f}%")
            if fd_before >= 0 and fd_after >= 0:
                self.assertEqual(fd_after, fd_before)
        finally:
            release.set()
            _stop_process(holder)

    def test_zero_timeout_nonblocking_uncontended_and_contended(self) -> None:
        lock_path = self.root / "gate_zero.lock"
        lock_path.write_bytes(b"")

        # Uncontended seconds=0 succeeds.
        fd = os.open(lock_path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
        try:
            _flock(fd, fcntl.LOCK_EX, seconds=0)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

        # Contended seconds=0 fails immediately without sleeping.
        ready, release = self.ctx.Event(), self.ctx.Event()
        holder = self.ctx.Process(target=_mp_hold_flock, args=(str(lock_path), ready, release))
        holder.start()
        try:
            self.assertTrue(ready.wait(timeout=5.0))
            fd = os.open(lock_path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
            try:
                with patch("adaptive_planning.store.time.sleep") as sleep_mock:
                    t0 = time.monotonic()
                    with self.assertRaises(DomainError) as ctx:
                        _flock(fd, fcntl.LOCK_EX, seconds=0)
                    elapsed = time.monotonic() - t0
            finally:
                os.close(fd)
            sleep_mock.assert_not_called()
            self.assertEqual(ctx.exception.code, "busy")
            self.assertLess(elapsed, 0.05)
        finally:
            release.set()
            _stop_process(holder)

    def test_non_blocking_oserror_raises_unsupported_filesystem(self) -> None:
        lock_path = self.root / "unsupported.lock"
        lock_path.write_bytes(b"")
        fd = os.open(lock_path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
        try:
            err = OSError(errno.EOPNOTSUPP, "Operation not supported")
            with patch("adaptive_planning.store.fcntl.flock", side_effect=err), patch(
                "adaptive_planning.store.time.sleep"
            ) as sleep_mock:
                with self.assertRaises(DomainError) as ctx:
                    _flock(fd, fcntl.LOCK_EX, seconds=1.0)
            sleep_mock.assert_not_called()
            self.assertEqual(ctx.exception.code, "unsupported_filesystem")
            self.assertEqual(str(ctx.exception), "Filesystem does not support required flock coordination")
            self.assertIs(ctx.exception.__cause__, err)
        finally:
            os.close(fd)

    def test_flock_does_not_acquire_after_deadline_elapses_during_sleep(self) -> None:
        lock_path = self.root / "flock_post_deadline.lock"
        lock_path.write_bytes(b"")
        fd = os.open(lock_path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
        try:
            clock_values = iter([200.0, 200.002, 200.5])
            flock_calls = 0

            def busy_once_then_free(desc: int, mode: int) -> None:
                nonlocal flock_calls
                flock_calls += 1
                if flock_calls == 1:
                    raise BlockingIOError(errno.EAGAIN, "busy")

            with patch("adaptive_planning.store.time.monotonic", side_effect=lambda: next(clock_values)), patch(
                "adaptive_planning.store.time.sleep"
            ) as sleep_mock, patch("adaptive_planning.store.fcntl.flock", side_effect=busy_once_then_free):
                with self.assertRaises(DomainError) as ctx:
                    _flock(fd, fcntl.LOCK_EX, seconds=0.05)

            self.assertEqual(flock_calls, 1, "_flock must not attempt flock again after deadline elapsed")
            self.assertEqual(sleep_mock.call_count, 1)
            self.assertEqual(ctx.exception.code, "busy")
            self.assertIsInstance(ctx.exception.__cause__, BlockingIOError)
        finally:
            os.close(fd)

    def test_contended_backoff_does_not_mutate_global_random_state(self) -> None:
        lock_path = self.root / "rng_gate.lock"
        lock_path.write_bytes(b"")
        ready, release = self.ctx.Event(), self.ctx.Event()
        holder = self.ctx.Process(target=_mp_hold_flock, args=(str(lock_path), ready, release))
        holder.start()
        try:
            self.assertTrue(ready.wait(timeout=5.0))
            random.seed(987654)
            expected = [random.random() for _ in range(5)]
            random.seed(987654)
            fd = os.open(lock_path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
            try:
                with self.assertRaises(DomainError):
                    _flock(fd, fcntl.LOCK_EX, seconds=0.02)
            finally:
                os.close(fd)
            actual = [random.random() for _ in range(5)]
            self.assertEqual(actual, expected)
        finally:
            release.set()
            _stop_process(holder)

    def test_symlink_descriptor_and_maintenance_ownership_parity(self) -> None:
        install_dir = self.root / "installation"
        db_path = install_dir / "planning.sqlite"
        with Store(db_path, FakeClock()):
            with self.assertRaises(DomainError) as ctx:
                with maintenance_ownership(install_dir):
                    pass
            self.assertEqual(ctx.exception.code, "busy")

        # After Store closes, maintenance_ownership succeeds cleanly.
        with maintenance_ownership(install_dir):
            pass

        # Symlinked gate file is still rejected by _descriptor.
        gate_target = self.root / "elsewhere.lock"
        gate_target.write_bytes(b"")
        sym_gate = self.root / "sym_gate.lock"
        try:
            os.symlink(gate_target, sym_gate)
        except OSError as exc:
            self.skipTest(f"OS does not permit symlinks: {exc}")
        with self.assertRaises(DomainError) as sym_ctx:
            _descriptor(sym_gate)
        self.assertEqual(sym_ctx.exception.code, "invalid")


class TestMultiProcessContentionPerfAndExclusion(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lock-parity-mp-")
        self.root = Path(self._tmp.name)
        self.ctx = mp.get_context("spawn")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_mp_exclusion(self, kind: str, n_procs: int = 4, ops: int = 15, hold_s: float = 0.0005) -> tuple[float, list[float]]:
        lock_path = self.root / f"{kind}.lock"
        counter_path = self.root / f"{kind}.counter"
        counter_path.write_text("0", encoding="utf-8")
        if kind == "flock":
            lock_path.write_bytes(b"")
        barrier = self.ctx.Barrier(n_procs + 1)
        out_q = self.ctx.Queue()
        worker = _mp_filelock_counter_worker if kind == "filelock" else _mp_flock_counter_worker
        procs = [
            self.ctx.Process(target=worker, args=(str(lock_path), str(counter_path), ops, hold_s, barrier, out_q))
            for _ in range(n_procs)
        ]
        for proc in procs:
            proc.start()
        try:
            barrier.wait(timeout=15.0)
            t0 = time.perf_counter()
            waits: list[float] = []
            for _ in range(n_procs):
                waits.extend(out_q.get(timeout=20.0))
            wall_ms = (time.perf_counter() - t0) * 1000.0
            for proc in procs:
                proc.join(timeout=10.0)
                self.assertEqual(proc.exitcode, 0, f"{kind} worker exited with {proc.exitcode}")
        finally:
            for proc in procs:
                _stop_process(proc)
            out_q.close()
            out_q.join_thread()

        self.assertEqual(int(counter_path.read_text(encoding="utf-8")), n_procs * ops)
        self.assertEqual(len(waits), n_procs * ops)
        return wall_ms, waits

    def test_filelock_multiprocess_mutual_exclusion_and_low_latency(self) -> None:
        wall_ms, waits = self._run_mp_exclusion("filelock", n_procs=4, ops=15, hold_s=0.0005)
        waits_sorted = sorted(waits)
        p95_ms = waits_sorted[int(0.95 * (len(waits_sorted) - 1))]
        # Generous CI bounds that still catch any regression back to 50ms fixed polling.
        self.assertLess(wall_ms, 1500.0, f"FileLock 4p contention wall time regressed: {wall_ms:.1f}ms")
        self.assertLess(p95_ms, 150.0, f"FileLock 4p p95 wait regressed: {p95_ms:.1f}ms")

    @posix_only
    def test_flock_multiprocess_mutual_exclusion_and_low_latency(self) -> None:
        wall_ms, waits = self._run_mp_exclusion("flock", n_procs=4, ops=15, hold_s=0.0005)
        waits_sorted = sorted(waits)
        p95_ms = waits_sorted[int(0.95 * (len(waits_sorted) - 1))]
        self.assertLess(wall_ms, 1500.0, f"_flock 4p contention wall time regressed: {wall_ms:.1f}ms")
        self.assertLess(p95_ms, 150.0, f"_flock 4p p95 wait regressed: {p95_ms:.1f}ms")


if __name__ == "__main__":
    unittest.main()
