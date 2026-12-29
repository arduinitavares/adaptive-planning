from __future__ import annotations

import errno
import fcntl
import gc
import inspect
import multiprocessing as mp
import os
import random
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scripts.live_plan as lp
from adaptive_planning.store import Store, _descriptor, _flock, maintenance_ownership
from adaptive_planning.types import DomainError
from scripts.live_plan import FileLock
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
            self.assertIsInstance(ctx.exception.__cause__, BlockingIOError)
            self.assertIsNone(lock._fd)
            self.assertFalse(lock._thread_acquired)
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
                self.assertFalse(lock._thread_acquired)
        self.assertFalse(dangling_target.exists(), "Dangling symlink target must not be created")
        self.assertEqual(target.read_text(encoding="utf-8"), "untouched")
        fd_after = _open_fd_count()
        if fd_before >= 0 and fd_after >= 0:
            self.assertEqual(fd_after, fd_before)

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
        self.assertFalse(lock._thread_acquired)
        fd_after = _open_fd_count()
        if fd_before >= 0 and fd_after >= 0:
            self.assertEqual(fd_after, fd_before)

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
            self.assertFalse(lock._thread_acquired)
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

    def test_flock_multiprocess_mutual_exclusion_and_low_latency(self) -> None:
        wall_ms, waits = self._run_mp_exclusion("flock", n_procs=4, ops=15, hold_s=0.0005)
        waits_sorted = sorted(waits)
        p95_ms = waits_sorted[int(0.95 * (len(waits_sorted) - 1))]
        self.assertLess(wall_ms, 1500.0, f"_flock 4p contention wall time regressed: {wall_ms:.1f}ms")
        self.assertLess(p95_ms, 150.0, f"_flock 4p p95 wait regressed: {p95_ms:.1f}ms")


if __name__ == "__main__":
    unittest.main()
