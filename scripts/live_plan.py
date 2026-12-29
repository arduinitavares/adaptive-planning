#!/usr/bin/env python3
"""
live_plan.py - Publisher, recovery tool, and localhost server for the Live Plan dashboard.

Standard-library only (Python 3.10+). No external dependencies.
Schema Version: 2

Bundled sibling core (adaptive_planning.core) and assets (assets/dashboard/) are required;
copied single live_plan.py without sibling core is unsupported.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import errno
import hashlib
import http.server
import json
import os
import random
import secrets
import shutil
import socketserver
import stat
import sys
import threading
import time
import urllib.parse
import uuid
from typing import Any, Callable

# Ensure package root is in sys.path when invoked directly or from outside checkout
_PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PACKAGE_ROOT not in sys.path:
    sys.path.insert(0, _PACKAGE_ROOT)

from adaptive_planning.core import (
    PlanValidationError,
    validate_proposal_schema,
    validate_plan_steps_and_graph,
    validate_plan,
    validate_published_snapshot as _core_validate_published_snapshot,
    prepare_publication,
)

SCHEMA_VERSION = 2
VALID_TASK_STATUSES = {"planning", "running", "stopped", "blocked", "complete"}
VALID_EXECUTION_MODES = {"plan-only", "first-step", "complete-task"}
VALID_STEP_STATUSES = {"pending", "in-progress", "complete", "blocked", "retired"}

MAX_STEPS = 200
MAX_HISTORY = 100
MAX_TEXT_LEN = 10000
MAX_EVIDENCE_ITEMS = 50
MAX_FILE_BYTES = 10 * 1024 * 1024  # 10 MB limit

PUBLISHER_OWNED_FIELDS = {"scope", "generation", "revision", "history", "updatedAt"}


class RetryableStorageError(Exception):
    """Raised when atomic replacement fails after exhausting bounded retries on transient errors."""

    def __init__(self, message: str, revision: int | None = None, backup_path: str | None = None) -> None:
        super().__init__(message)
        self.revision = revision
        self.backup_path = backup_path


class FileLock:
    """Cross-platform exclusive file lock with bounded timeout and thread safety."""

    _meta_lock = threading.Lock()
    _path_locks: dict[str, threading.RLock] = {}
    _BACKOFF_BASE = 0.00015
    _BACKOFF_FACTOR = 1.5
    _BACKOFF_CAP = 0.002
    _BACKOFF_LONG_WAIT = 0.04
    _BACKOFF_LONG_CAP = 0.01
    _SYMLINK_ERRNOS = frozenset(
        err
        for err in (
            getattr(errno, "ELOOP", None),
            getattr(errno, "EMLINK", None),
            getattr(errno, "EFTYPE", None),
        )
        if err is not None
    )
    _TRANSIENT_OPEN_ERRNOS = frozenset(
        err
        for err in (
            getattr(errno, "EMFILE", None),
            getattr(errno, "ENFILE", None),
            getattr(errno, "EINTR", None),
            getattr(errno, "EAGAIN", None),
            getattr(errno, "EWOULDBLOCK", None),
            getattr(errno, "ENOENT", None),
        )
        if err is not None
    )
    _WIN32_FILE_ATTRIBUTE_DIRECTORY = 0x0010
    _WIN32_FILE_ATTRIBUTE_DEVICE = 0x0040
    _WIN32_FILE_ATTRIBUTE_NORMAL = 0x0080
    _WIN32_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
    _WIN32_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _WIN32_FILE_TYPE_DISK = 0x0001
    _WIN32_TRANSIENT_ERRORS = frozenset({4, 5, 32, 33})

    def __init__(self, lock_path: str, timeout: float = 10.0, poll_interval: float = 0.05) -> None:
        self.lock_path = os.path.abspath(lock_path)
        self.timeout = timeout
        self.poll_interval = poll_interval
        self._fd: int | None = None
        with FileLock._meta_lock:
            if self.lock_path not in FileLock._path_locks:
                FileLock._path_locks[self.lock_path] = threading.RLock()
            self._thread_lock = FileLock._path_locks[self.lock_path]
        self._owner_tid: int | None = None

    @staticmethod
    def _close_fd(fd: int, *, unlock: bool, is_win32: bool) -> None:
        try:
            if unlock:
                if is_win32:
                    import msvcrt
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    @classmethod
    def _is_reparse_or_symlink(cls, path: str) -> bool:
        if os.path.islink(path):
            return True
        isjunction = getattr(os.path, "isjunction", None)
        if isjunction is not None and isjunction(path):
            return True
        try:
            st = os.lstat(path)
        except OSError:
            return False
        return bool(
            stat.S_ISLNK(st.st_mode)
            or (getattr(st, "st_file_attributes", 0) & cls._WIN32_FILE_ATTRIBUTE_REPARSE_POINT)
        )

    @classmethod
    def _open_win32_nofollow(cls, lock_path: str, msvcrt_mod: Any) -> int:
        import ctypes
        from ctypes import wintypes

        class _ByHandleFileInformation(ctypes.Structure):
            _fields_ = [
                ("dwFileAttributes", wintypes.DWORD),
                ("ftCreationTime", wintypes.FILETIME),
                ("ftLastAccessTime", wintypes.FILETIME),
                ("ftLastWriteTime", wintypes.FILETIME),
                ("dwVolumeSerialNumber", wintypes.DWORD),
                ("nFileSizeHigh", wintypes.DWORD),
                ("nFileSizeLow", wintypes.DWORD),
                ("nNumberOfLinks", wintypes.DWORD),
                ("nFileIndexHigh", wintypes.DWORD),
                ("nFileIndexLow", wintypes.DWORD),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_file = kernel32.CreateFileW
        create_file.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        create_file.restype = wintypes.HANDLE

        get_file_type = kernel32.GetFileType
        get_file_type.argtypes = [wintypes.HANDLE]
        get_file_type.restype = wintypes.DWORD

        get_file_info = kernel32.GetFileInformationByHandle
        get_file_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ByHandleFileInformation)]
        get_file_info.restype = wintypes.BOOL

        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL

        generic_rw = 0x80000000 | 0x40000000
        share_all = 0x00000001 | 0x00000002 | 0x00000004
        open_always = 4
        flags = cls._WIN32_FILE_ATTRIBUTE_NORMAL | cls._WIN32_FILE_FLAG_OPEN_REPARSE_POINT
        invalid_handle = ctypes.c_void_p(-1).value

        handle = create_file(lock_path, generic_rw, share_all, None, open_always, flags, None)
        if handle in (None, 0, invalid_handle):
            winerr = ctypes.get_last_error()
            if cls._is_reparse_or_symlink(lock_path):
                raise PermissionError(f"Symlinked lock file is forbidden: {lock_path}")
            if os.path.isdir(lock_path):
                raise PermissionError(f"Lock path must be a regular file: {lock_path}")
            win_error = getattr(ctypes, "WinError", None)
            if win_error is not None:
                raise win_error(winerr)
            err = OSError(errno.EACCES, f"CreateFileW failed with winerror {winerr}", lock_path)
            err.winerror = winerr
            raise err

        try:
            if get_file_type(handle) != cls._WIN32_FILE_TYPE_DISK:
                raise PermissionError(f"Lock path must be a regular file: {lock_path}")
            info = _ByHandleFileInformation()
            if not get_file_info(handle, ctypes.byref(info)):
                winerr = ctypes.get_last_error()
                win_error = getattr(ctypes, "WinError", None)
                if win_error is not None:
                    raise win_error(winerr)
                err = OSError(errno.EACCES, f"GetFileInformationByHandle failed with winerror {winerr}", lock_path)
                err.winerror = winerr
                raise err
            attrs = info.dwFileAttributes
            if attrs & cls._WIN32_FILE_ATTRIBUTE_REPARSE_POINT:
                raise PermissionError(f"Symlinked lock file is forbidden: {lock_path}")
            if attrs & (cls._WIN32_FILE_ATTRIBUTE_DIRECTORY | cls._WIN32_FILE_ATTRIBUTE_DEVICE):
                raise PermissionError(f"Lock path must be a regular file: {lock_path}")
            fd = msvcrt_mod.open_osfhandle(handle, os.O_RDWR)
            handle = None
            return fd
        except BaseException:
            if handle is not None:
                try:
                    close_handle(handle)
                except OSError:
                    pass
            raise

    def __enter__(self) -> FileLock:
        # Reject same-instance re-entry and perform fallible setup before
        # entering the protected acquisition block.
        tid = threading.get_ident()
        if self._owner_tid == tid:
            raise RuntimeError(f"FileLock cannot be re-entered on the same instance: {self.lock_path}")
        if self.timeout < 0 and self.timeout != -1:
            raise ValueError("timeout value must be positive")

        is_win32 = sys.platform == "win32"
        if is_win32:
            import msvcrt as lock_mod
        else:
            import fcntl as lock_mod

        short_cap = max(0.0, min(self._BACKOFF_CAP, self.poll_interval))
        long_cap = max(0.0, min(self._BACKOFF_LONG_CAP, self.poll_interval))
        delay = min(self._BACKOFF_BASE, short_cap)
        rng: random.Random | None = None
        fd: int | None = None
        locked = False
        open_flags = (
            os.O_CREAT
            | os.O_RDWR
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        start_time = time.monotonic()
        deadline = start_time + self.timeout

        def _wait_or_timeout(cause: BaseException | None) -> None:
            nonlocal delay, rng
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                if cause is not None:
                    raise TimeoutError(f"Could not acquire lock on {self.lock_path} within {self.timeout}s") from cause
                raise TimeoutError(f"Could not acquire lock on {self.lock_path} within {self.timeout}s")
            if short_cap <= 0:
                time.sleep(0)
            else:
                if rng is None:
                    rng = random.Random(os.urandom(8))
                time.sleep(min(delay * rng.uniform(0.5, 1.0), remaining))
            after = time.monotonic()
            if after >= deadline:
                if cause is not None:
                    raise TimeoutError(f"Could not acquire lock on {self.lock_path} within {self.timeout}s") from cause
                raise TimeoutError(f"Could not acquire lock on {self.lock_path} within {self.timeout}s")
            if short_cap > 0:
                cap = short_cap if (after - start_time) < self._BACKOFF_LONG_WAIT else long_cap
                delay = min(cap, delay * self._BACKOFF_FACTOR)

        try:
            acquired = (
                self._thread_lock.acquire(blocking=False)
                if self.timeout == 0
                else self._thread_lock.acquire(timeout=self.timeout)
            )
            if not acquired:
                raise TimeoutError(f"Could not acquire thread lock on {self.lock_path} within {self.timeout}s")

            if self._owner_tid == tid or self._fd is not None:
                raise RuntimeError(f"FileLock cannot be re-entered on the same instance: {self.lock_path}")

            if self.timeout != 0 and time.monotonic() >= deadline:
                raise TimeoutError(f"Lock timeout expired before acquiring OS lock on {self.lock_path}")

            while True:
                if fd is None:
                    if self._is_reparse_or_symlink(self.lock_path):
                        raise PermissionError(f"Symlinked lock file is forbidden: {self.lock_path}")
                    if is_win32:
                        try:
                            fd = self._open_win32_nofollow(self.lock_path, lock_mod)
                        except OSError as e:
                            winerr = getattr(e, "winerror", None)
                            if (
                                (winerr in self._WIN32_TRANSIENT_ERRORS or e.errno in self._TRANSIENT_OPEN_ERRNOS)
                                and not self._is_reparse_or_symlink(self.lock_path)
                                and not os.path.isdir(self.lock_path)
                            ):
                                _wait_or_timeout(e)
                                continue
                            raise
                    else:
                        try:
                            fd = os.open(self.lock_path, open_flags, 0o600)
                        except IsADirectoryError as e:
                            raise PermissionError(f"Lock path must be a regular file: {self.lock_path}") from e
                        except OSError as e:
                            if e.errno in self._SYMLINK_ERRNOS or self._is_reparse_or_symlink(self.lock_path):
                                raise PermissionError(f"Symlinked lock file is forbidden: {self.lock_path}") from e
                            if e.errno == errno.EISDIR:
                                raise PermissionError(f"Lock path must be a regular file: {self.lock_path}") from e
                            if e.errno in self._TRANSIENT_OPEN_ERRNOS:
                                _wait_or_timeout(e)
                                continue
                            raise
                    fd_stat = os.fstat(fd)
                    if not stat.S_ISREG(fd_stat.st_mode):
                        raise PermissionError(f"Lock path must be a regular file: {self.lock_path}")

                try:
                    if is_win32:
                        os.lseek(fd, 0, os.SEEK_SET)
                        lock_mod.locking(fd, lock_mod.LK_NBLCK, 1)
                    else:
                        lock_mod.flock(fd, lock_mod.LOCK_EX | lock_mod.LOCK_NB)
                    locked = True
                except (BlockingIOError, OSError, PermissionError) as e:
                    if not is_win32:
                        if not isinstance(e, BlockingIOError) and e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                            self._close_fd(fd, unlock=False, is_win32=False)
                            fd = None
                    elif not isinstance(e, (BlockingIOError, PermissionError)) and e.errno != getattr(
                        errno, "EDEADLOCK", -1
                    ):
                        self._close_fd(fd, unlock=False, is_win32=True)
                        fd = None
                    _wait_or_timeout(e)
                    continue

                fd_stat = os.fstat(fd)
                try:
                    path_stat = os.lstat(self.lock_path)
                except FileNotFoundError:
                    path_stat = None
                if path_stat is not None and (
                    stat.S_ISLNK(path_stat.st_mode)
                    or bool(getattr(path_stat, "st_file_attributes", 0) & self._WIN32_FILE_ATTRIBUTE_REPARSE_POINT)
                ):
                    raise PermissionError(f"Symlinked lock file is forbidden: {self.lock_path}")
                if path_stat is not None and not stat.S_ISREG(path_stat.st_mode):
                    raise PermissionError(f"Lock path must be a regular file: {self.lock_path}")
                if path_stat is None or (fd_stat.st_dev, fd_stat.st_ino) != (path_stat.st_dev, path_stat.st_ino):
                    stale_fd = fd
                    fd = None
                    locked = False
                    self._close_fd(stale_fd, unlock=True, is_win32=is_win32)
                    _wait_or_timeout(None)
                    continue

                if is_win32 and fd_stat.st_size < 1:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        os.write(fd, b"\x00")
                        os.fsync(fd)
                    except OSError:
                        pass

                self._fd = fd
                self._owner_tid = tid
                return self
        except BaseException:
            try:
                if fd is not None:
                    if self._fd is fd:
                        self._fd = None
                    if self._owner_tid == tid:
                        self._owner_tid = None
                    self._close_fd(fd, unlock=locked, is_win32=is_win32)
            finally:
                if self._owner_tid != tid:
                    try:
                        self._thread_lock.release()
                    except RuntimeError:
                        pass
            raise

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        fd = self._fd
        self._fd = None
        was_owner = self._owner_tid is not None
        self._owner_tid = None
        is_win32 = sys.platform == "win32"
        try:
            if fd is not None:
                self._close_fd(fd, unlock=True, is_win32=is_win32)
        finally:
            if was_owner:
                try:
                    self._thread_lock.release()
                except RuntimeError:
                    pass


def _reject_constant(val: str) -> None:
    raise ValueError(f"Constant '{val}' not allowed in JSON")


def _read_bounded_json(path: str, *, reject_symlink: bool = False) -> tuple[Any, bytes]:
    """Read at most the serialized limit, including when a file grows during a read."""
    if reject_symlink and os.path.islink(path):
        raise PermissionError("Symlinked canonical state is forbidden")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    if reject_symlink:
        flags |= getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        content = stream.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        raise PlanValidationError(f"JSON file exceeds maximum allowed size ({MAX_FILE_BYTES} bytes)")
    try:
        return json.loads(content.decode("utf-8"), parse_constant=_reject_constant), content
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise PlanValidationError("Plan state corrupted or unreadable") from exc


def _utc_timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or len(value) > 128:
        raise PlanValidationError("Published timestamps must be UTC ISO strings")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PlanValidationError("Invalid published timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise PlanValidationError("Published timestamps must include UTC timezone")
    return parsed


def validate_published_snapshot(
    data: Any,
    *,
    max_file_bytes: int | None = None,
    max_history: int | None = None,
) -> tuple[dict[str, Any], bytes]:
    """Validate a complete snapshot for reading or before any persistence side effect."""
    limit = max_file_bytes if max_file_bytes is not None else MAX_FILE_BYTES
    hist_limit = max_history if max_history is not None else MAX_HISTORY
    return _core_validate_published_snapshot(data, max_file_bytes=limit, max_history=hist_limit)


def read_published_snapshot(path: str) -> tuple[dict[str, Any], bytes]:
    """Return a bounded, schema-valid v1/v2 snapshot and deterministic served JSON."""
    data, _ = _read_bounded_json(path, reject_symlink=True)
    return validate_published_snapshot(data)


def _atomic_replace_with_retry(
    tmp_path: str,
    canonical_path: str,
    timeout: float = 2.0,
    current_revision: int | None = None,
    is_recovery: bool = False,
) -> None:
    """Atomic replacement under lock with bounded retry for transient Windows errors."""
    start_time = time.monotonic()
    delay = 0.02
    while True:
        try:
            os.replace(tmp_path, canonical_path)
            return
        except PermissionError as exc:
            winerror = getattr(exc, "winerror", None)
            if sys.platform == "win32" and winerror in (5, 32):
                elapsed = time.monotonic() - start_time
                if elapsed >= timeout:
                    if os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass
                    if is_recovery:
                        raise RetryableStorageError("retryable; canonical state unchanged") from exc
                    else:
                        rev_str = f" at revision {current_revision}" if current_revision is not None else ""
                        raise RetryableStorageError(f"retryable; state unchanged{rev_str}", revision=current_revision) from exc
                time.sleep(delay)
                delay = min(0.2, delay * 1.5)
            else:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                raise
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise


def publish(
    state_dir: str,
    input_file: str,
    expected_revision: int,
    expected_generation: str | None = None,
    authorization_note: str | None = None,
) -> dict[str, Any]:
    """Publish a validated plan update under an exclusive lock with atomic replacement."""
    if type(expected_revision) is not int or expected_revision < 0:
        raise PlanValidationError("Field 'expected-revision' must be a non-negative integer (>= 0)")

    if authorization_note is not None:
        if not isinstance(authorization_note, str) or not authorization_note.strip() or len(authorization_note) > MAX_TEXT_LEN:
            raise PlanValidationError("authorizationNote must be a bounded non-empty string <= 10000 characters")

    os.makedirs(state_dir, exist_ok=True)
    canonical_path = os.path.join(state_dir, "live_plan.json")
    lock_path = os.path.join(state_dir, "live_plan.lock")

    if not os.path.isfile(input_file):
        raise FileNotFoundError(f"Input file not found: {input_file}")

    proposed, _ = _read_bounded_json(input_file)

    with FileLock(lock_path):
        existing: dict[str, Any] | None = None
        current_revision = 0
        is_migration = False

        if os.path.lexists(canonical_path):
            try:
                existing, _ = read_published_snapshot(canonical_path)
                current_revision = existing["revision"]
            except Exception as e:
                raise RuntimeError(f"Failed to read existing state at {canonical_path}: {e}") from e

        published_state = prepare_publication(
            proposed,
            existing,
            timestamp=datetime.now(timezone.utc).isoformat(),
            generation=str(uuid.uuid4()),
            expected_revision=expected_revision,
            expected_generation=expected_generation,
            authorization_note=authorization_note,
            migrate_v1=(existing.get("schemaVersion") == 1 if existing else False),
            max_file_bytes=MAX_FILE_BYTES,
            max_history=MAX_HISTORY,
            validate_plan_fn=validate_plan,
            validate_snapshot_fn=validate_published_snapshot,
        )

        try:
            serialized = json.dumps(published_state, indent=2, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise PlanValidationError("Snapshot cannot be serialized as valid UTF-8 JSON") from exc
        if len(serialized) > MAX_FILE_BYTES:
            raise PlanValidationError(f"Published snapshot exceeds maximum allowed size ({MAX_FILE_BYTES} bytes)")

        # Atomic commit via temporary file in the same directory
        tmp_path = os.path.join(state_dir, f"live_plan.json.tmp.{os.getpid()}.{time.time_ns()}")
        try:
            with open(tmp_path, "wb") as f:
                f.write(serialized)
                f.flush()
                os.fsync(f.fileno())
            _atomic_replace_with_retry(tmp_path, canonical_path, timeout=2.0, current_revision=current_revision)
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

        return published_state


def recover(
    state_dir: str,
    input_file: str,
    recovery_note: str,
    authorization_note: str | None = None,
) -> dict[str, Any]:
    """Recover from a corrupt or unreadable canonical plan under lock."""
    if not isinstance(recovery_note, str) or not recovery_note.strip() or len(recovery_note) > MAX_TEXT_LEN:
        raise PlanValidationError("Recovery requires a non-empty recoveryNote (<= 10000 characters)")

    if authorization_note is not None:
        if not isinstance(authorization_note, str) or not authorization_note.strip() or len(authorization_note) > MAX_TEXT_LEN:
            raise PlanValidationError("authorizationNote must be a bounded non-empty string <= 10000 characters")

    os.makedirs(state_dir, exist_ok=True)
    canonical_path = os.path.join(state_dir, "live_plan.json")
    lock_path = os.path.join(state_dir, "live_plan.lock")

    with FileLock(lock_path):
        # 1. Refuse absent canonical
        if not os.path.lexists(canonical_path):
            raise PlanValidationError(f"Cannot recover: canonical state file does not exist at {canonical_path}")

        # 2. Refuse symlinked canonical
        if os.path.islink(canonical_path):
            raise PermissionError("Cannot recover: symlinked canonical state is forbidden")

        # 3. Refuse valid canonical
        is_valid = False
        try:
            read_published_snapshot(canonical_path)
            is_valid = True
        except PlanValidationError:
            is_valid = False
        if is_valid:
            raise PlanValidationError("Cannot recover: canonical state is valid; recovery is only allowed on corrupt or invalid states")

        # 4. Validate/serialize replacement first (No backup on invalid input)
        if not os.path.isfile(input_file):
            raise FileNotFoundError(f"Input file not found: {input_file}")

        proposed, _ = _read_bounded_json(input_file)
        validate_proposal_schema(proposed)
        validate_plan_steps_and_graph(proposed)

        exec_mode = proposed["executionMode"]
        if exec_mode in ("first-step", "complete-task"):
            if not authorization_note or not authorization_note.strip():
                raise PlanValidationError(f"Recovery in executing mode '{exec_mode}' requires an authorizationNote")

        # Build fresh generation / rev 1 / scope
        new_generation = str(uuid.uuid4())
        new_revision = 1
        now_utc = datetime.now(timezone.utc)
        new_updated_at = now_utc.isoformat()

        baseline = [s["id"] for s in proposed["steps"] if s["status"] == "complete"]
        if exec_mode == "plan-only":
            active = [s["id"] for s in proposed["steps"] if s["status"] == "in-progress"]
            if active:
                raise PlanValidationError(f"plan-only mode cannot have in-progress steps: {active}")
            new_complete = [s["id"] for s in proposed["steps"] if s["id"] not in baseline and s["status"] == "complete"]
            if new_complete:
                raise PlanValidationError(f"plan-only mode cannot have newly completed steps outside baseline: {new_complete}")
            claimed = None
        elif exec_mode == "first-step":
            active_or_complete = [
                s["id"] for s in proposed["steps"]
                if s["id"] not in baseline and s["status"] in ("in-progress", "complete")
            ]
            if len(active_or_complete) > 1:
                raise PlanValidationError(
                    f"first-step mode cannot have >1 active or completed step outside baseline: {sorted(active_or_complete)}"
                )
            claimed = active_or_complete[0] if active_or_complete else None
        else:
            claimed = None

        scope = {
            "mode": exec_mode,
            "sinceRevision": 1,
            "baseline": baseline,
            "claimed": claimed
        }

        hist_entry: dict[str, Any] = {
            "revision": 1,
            "timestamp": new_updated_at,
            "summary": proposed["changeSummary"],
            "recoveryNote": recovery_note.strip()
        }
        if authorization_note and authorization_note.strip():
            hist_entry["authorizationNote"] = authorization_note.strip()

        recovered_state: dict[str, Any] = {
            "schemaVersion": SCHEMA_VERSION,
            "generation": new_generation,
            "revision": 1,
            "updatedAt": new_updated_at,
            "taskId": proposed["taskId"],
            "objective": proposed["objective"],
            "status": proposed["status"],
            "executionMode": proposed["executionMode"],
            "scope": scope,
            "nextStepId": proposed.get("nextStepId"),
            "changeSummary": proposed["changeSummary"],
            "steps": proposed["steps"],
            "history": [hist_entry]
        }

        # Validate the assembled snapshot before even creating a corrupt backup.
        validate_published_snapshot(recovered_state)
        try:
            serialized = json.dumps(recovered_state, indent=2, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise PlanValidationError("Snapshot cannot be serialized as valid UTF-8 JSON") from exc
        if len(serialized) > MAX_FILE_BYTES:
            raise PlanValidationError(f"Recovered snapshot exceeds maximum allowed size ({MAX_FILE_BYTES} bytes)")

        # Create byte-for-byte corrupt backup file with O_CREAT | O_EXCL
        utc_str = now_utc.strftime("%Y%m%dT%H%M%SZ")
        backup_name = None
        for _ in range(50):
            rnd = secrets.token_hex(4)
            candidate_name = f"live_plan.corrupt.{utc_str}.{rnd}.json"
            candidate_path = os.path.join(state_dir, candidate_name)
            try:
                b_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
                fd = os.open(candidate_path, b_flags)
                try:
                    with os.fdopen(fd, "wb") as bf:
                        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
                        with os.fdopen(os.open(canonical_path, flags), "rb") as original:
                            shutil.copyfileobj(original, bf, length=64 * 1024)
                        bf.flush()
                        os.fsync(bf.fileno())
                    backup_name = candidate_name
                    break
                except Exception as exc:
                    if os.path.exists(candidate_path):
                        try:
                            os.remove(candidate_path)
                        except OSError as cleanup_error:
                            raise RuntimeError(
                                f"Recovery backup incomplete at {candidate_path}; canonical state unchanged; "
                                f"partial backup cleanup failed: {cleanup_error}"
                            ) from exc
                    raise RuntimeError("Recovery backup failed; canonical state unchanged; no completed backup") from exc
            except FileExistsError:
                continue

        if not backup_name:
            raise RuntimeError("Failed to create unique backup file for corrupt state")

        # Atomic replacement with same bounded retry
        tmp_path = os.path.join(state_dir, f"live_plan.json.tmp.{os.getpid()}.{time.time_ns()}")
        try:
            with open(tmp_path, "wb") as f:
                f.write(serialized)
                f.flush()
                os.fsync(f.fileno())
            _atomic_replace_with_retry(tmp_path, canonical_path, timeout=2.0, is_recovery=True)
        except RetryableStorageError as exc:
            backup_path = os.path.join(state_dir, backup_name)
            raise RetryableStorageError(
                f"{exc}; completed backup preserved at {backup_path}", backup_path=backup_path
            ) from exc
        except Exception as exc:
            # Failure before commit canonical unchanged; completed backup may remain and must be reported
            raise RuntimeError(f"Recovery commit failed (backup preserved at {backup_name}): {exc}") from exc
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

        recovered_state["_corruptBackup"] = backup_name
        return recovered_state


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """Multi-threaded localhost HTTP server with daemon threads."""
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], RequestHandlerClass: type[http.server.BaseHTTPRequestHandler], state_dir: str, assets_dir: str) -> None:
        if sys.platform == "win32":
            self.allow_reuse_address = False
        else:
            self.allow_reuse_address = True
        super().__init__(server_address, RequestHandlerClass)
        self.state_dir = os.path.abspath(state_dir)
        self.assets_dir = os.path.abspath(assets_dir)
        self.stop_event = threading.Event()
        self.poll_hook: Callable[[], None] | None = None

    def server_bind(self) -> None:
        if sys.platform == "win32":
            import socket
            SO_EXCLUSIVEADDRUSE = getattr(socket, "SO_EXCLUSIVEADDRUSE", -5)
            self.socket.setsockopt(socket.SOL_SOCKET, SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class LivePlanRequestHandler(http.server.BaseHTTPRequestHandler):
    """Strict localhost request handler serving dashboard assets and live SSE plan events."""
    server_version = "LivePlanDashboard/2.0"

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _validate_host(self) -> bool:
        host_hdr = self.headers.get("Host", "").strip().lower()
        port = self.server.server_address[1]
        allowed = {
            "127.0.0.1",
            "localhost",
            f"127.0.0.1:{port}",
            f"localhost:{port}",
        }
        if host_hdr not in allowed:
            self.send_error(400, "Bad Request: Invalid Host header")
            return False
        return True

    def _validate_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin or origin == "null":
            return True
        port = self.server.server_address[1]
        allowed_origins = {
            f"http://127.0.0.1:{port}",
            f"http://localhost:{port}",
        }
        if origin.rstrip("/").lower() not in allowed_origins:
            self.send_error(403, "Forbidden: Cross-origin request blocked")
            return False
        return True

    def _send_security_headers(self, content_type: str, cache_control: str = "no-store, no-cache, must-revalidate") -> None:
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache_control)
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none';"
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")

    def do_HEAD(self) -> None:
        if not self._validate_host() or not self._validate_origin():
            return
        self._route_request(send_body=False)

    def do_GET(self) -> None:
        if not self._validate_host() or not self._validate_origin():
            return
        self._route_request(send_body=True)

    def do_POST(self) -> None:
        self.send_error(405, "Method Not Allowed")

    def do_PUT(self) -> None:
        self.send_error(405, "Method Not Allowed")

    def do_DELETE(self) -> None:
        self.send_error(405, "Method Not Allowed")

    def do_PATCH(self) -> None:
        self.send_error(405, "Method Not Allowed")

    def _route_request(self, send_body: bool = True) -> None:
        url_parts = urllib.parse.urlsplit(self.path)
        path = url_parts.path

        if path in ("/", "/index.html"):
            self._serve_asset("index.html", "text/html; charset=utf-8", send_body)
        elif path == "/style.css":
            self._serve_asset("style.css", "text/css; charset=utf-8", send_body)
        elif path == "/app.js":
            self._serve_asset("app.js", "application/javascript; charset=utf-8", send_body)
        elif path == "/api/plan":
            self._serve_api_plan(send_body)
        elif path == "/events":
            self._serve_events(send_body)
        else:
            self.send_error(404, "Not Found")

    def _serve_asset(self, filename: str, content_type: str, send_body: bool) -> None:
        file_path = os.path.join(self.server.assets_dir, filename)
        asset_root = os.path.realpath(self.server.assets_dir)
        resolved_path = os.path.realpath(file_path)
        try:
            contained = os.path.commonpath((asset_root, resolved_path)) == asset_root
        except ValueError:
            contained = False
        if os.path.islink(file_path) or not contained:
            self.send_error(403, "Forbidden")
            return
        if not os.path.isfile(file_path):
            self.send_error(404, f"Asset '{filename}' not found")
            return

        try:
            with open(file_path, "rb") as f:
                content = f.read()
        except OSError:
            self.send_error(500, f"Error reading asset '{filename}'")
            return

        self.send_response(200)
        self._send_security_headers(content_type)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        if send_body:
            self.wfile.write(content)

    def _serve_api_plan(self, send_body: bool) -> None:
        canonical_path = os.path.join(self.server.state_dir, "live_plan.json")
        try:
            _, content = read_published_snapshot(canonical_path)
        except FileNotFoundError:
            self.send_error(404, "No published plan found")
            return
        except PermissionError:
            self.send_error(403, "Forbidden")
            return
        except (PlanValidationError, OSError):
            self.send_error(500, "Plan state corrupted or unreadable")
            return

        self.send_response(200)
        self._send_security_headers("application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        if send_body:
            self.wfile.write(content)

    def _serve_events(self, send_body: bool) -> None:
        if not send_body:
            self.send_response(200)
            self._send_security_headers("text/event-stream", "no-cache, no-transform")
            self.end_headers()
            return

        self.send_response(200)
        self._send_security_headers("text/event-stream", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

        last_sent_bytes: bytes | None = None
        state_unavailable = False
        last_heartbeat = time.time()
        canonical_path = os.path.join(self.server.state_dir, "live_plan.json")

        try:
            while not self.server.stop_event.is_set():
                if self.server.poll_hook is not None:
                    try:
                        self.server.poll_hook()
                    except Exception:
                        pass

                try:
                    data, content = read_published_snapshot(canonical_path)
                except (PlanValidationError, OSError):
                    if not state_unavailable:
                        self.wfile.write(b'event: state-error\ndata: {"message":"Published plan unavailable or invalid; retaining last valid snapshot."}\n\n')
                        self.wfile.flush()
                        state_unavailable = True
                else:
                    # Send when bytes change, OR when recovering from invalid/unavailable even if same content hash
                    if state_unavailable or content != last_sent_bytes:
                        # Preserve byte-change detection while framing every JSON line.
                        payload = b"\n".join(b"data: " + line for line in content.splitlines())
                        msg = f"event: plan\nid: {data['revision']}\n".encode("utf-8") + payload + b"\n\n"
                        self.wfile.write(msg)
                        self.wfile.flush()
                        last_sent_bytes = content
                        state_unavailable = False

                now = time.time()
                if now - last_heartbeat >= 15.0:
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
                    last_heartbeat = now

                self.server.stop_event.wait(0.5)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass


def serve(
    state_dir: str,
    port: int,
    ready_file: str,
    assets_dir: str | None = None,
    stop_event: threading.Event | None = None,
) -> None:
    """Start the localhost server and write ready-file upon successful bind."""
    if assets_dir is None:
        script_dir = os.path.dirname(os.path.abspath(__file__))
        repo_root = os.path.dirname(script_dir)
        assets_dir = os.path.join(repo_root, "assets", "dashboard")

    os.makedirs(state_dir, exist_ok=True)
    ready_dir = os.path.dirname(os.path.abspath(ready_file))
    if ready_dir:
        os.makedirs(ready_dir, exist_ok=True)

    server = ThreadedHTTPServer(("127.0.0.1", port), LivePlanRequestHandler, state_dir, assets_dir)
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/"
    token = secrets.token_hex(16)

    ready_data = {
        "host": "127.0.0.1",
        "port": actual_port,
        "pid": os.getpid(),
        "token": token,
        "url": url,
        "stateDir": os.path.abspath(state_dir)
    }

    ready_lock_path = os.path.join(ready_dir, "server.json.lock") if ready_dir else "server.json.lock"

    # Write ready file atomically under ready lock
    with FileLock(ready_lock_path):
        ready_tmp = f"{ready_file}.tmp.{os.getpid()}.{time.time_ns()}"
        try:
            with open(ready_tmp, "w", encoding="utf-8") as rf:
                json.dump(ready_data, rf, indent=2)
                rf.flush()
                os.fsync(rf.fileno())
            _atomic_replace_with_retry(ready_tmp, ready_file, timeout=2.0)
        except Exception as e:
            server.server_close()
            if os.path.exists(ready_tmp):
                try:
                    os.remove(ready_tmp)
                except OSError:
                    pass
            raise RuntimeError(f"Failed to write ready file {ready_file}: {e}") from e

    if stop_event is not None:
        def _stop_monitor():
            stop_event.wait()
            server.stop_event.set()
            server.shutdown()
        threading.Thread(target=_stop_monitor, daemon=True).start()

    try:
        import signal
        def _sig_term(signum: int, frame: Any) -> None:
            server.stop_event.set()
            threading.Thread(target=server.shutdown, daemon=True).start()
        signal.signal(signal.SIGTERM, _sig_term)
    except (ValueError, AttributeError):
        pass

    print(f"Live plan server listening on {url} (PID: {os.getpid()})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop_event.set()
        server.server_close()
        # Clean up ready file only if it still belongs to this server instance
        try:
            with FileLock(ready_lock_path):
                if os.path.exists(ready_file):
                    try:
                        with open(ready_file, "r", encoding="utf-8") as f:
                            stored_rf = json.load(f)
                        if stored_rf.get("token") == token:
                            os.remove(ready_file)
                    except Exception:
                        pass
        except Exception:
            pass


def build_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Live Plan dashboard publisher, recovery tool, and server.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # publish command
    p_pub = subparsers.add_parser("publish", help="Publish a validated plan update.")
    p_pub.add_argument("--state-dir", required=True, help="Directory where canonical plan state is stored.")
    p_pub.add_argument("--input", required=True, help="Path to the proposed plan JSON file.")
    p_pub.add_argument("--expected-revision", type=int, required=True, help="Expected current revision (0 to initialize).")
    p_pub.add_argument("--expected-generation", default=None, help="Expected generation UUID (or 'none' for v1 migration; omitted for revision 0).")
    p_pub.add_argument("--authorization-note", default=None, help="Authorization note quoting or paraphrasing user instructions.")

    # recover command
    p_rec = subparsers.add_parser("recover", help="Recover from corrupted or unreadable canonical plan state.")
    p_rec.add_argument("--state-dir", required=True, help="Directory where canonical plan state is stored.")
    p_rec.add_argument("--input", required=True, help="Path to the replacement plan JSON file.")
    p_rec.add_argument("--recovery-note", required=True, help="Explanation of imported, reverified, or omitted steps.")
    p_rec.add_argument("--authorization-note", default=None, help="Authorization note required for executing modes.")

    # serve command
    p_srv = subparsers.add_parser("serve", help="Start the localhost dashboard server.")
    p_srv.add_argument("--state-dir", required=True, help="Directory where canonical plan state is stored.")
    p_srv.add_argument("--port", type=int, default=0, help="Port to bind (default 0 selects ephemeral port).")
    p_srv.add_argument("--ready-file", required=True, help="Path to write readiness JSON after successful bind.")
    p_srv.add_argument("--assets-dir", default=None, help="Optional directory containing dashboard web assets.")

    return parser


def main() -> None:
    parser = build_cli()
    args = parser.parse_args()

    if args.command == "publish":
        result = None
        try:
            result = publish(
                state_dir=args.state_dir,
                input_file=args.input,
                expected_revision=args.expected_revision,
                expected_generation=args.expected_generation,
                authorization_note=args.authorization_note,
            )
            print(f"Successfully published revision {result['revision']} (generation {result['generation']}) for task '{result['taskId']}'.")
        except RetryableStorageError as e:
            sys.stderr.write(f"{e}\n")
            sys.exit(75)
        except PlanValidationError as e:
            sys.stderr.write(f"Validation error: {e}\n")
            sys.exit(1)
        except Exception as e:
            if result is not None:
                sys.stderr.write(f"Committed revision {result['revision']} (generation {result['generation']}); success reporting failed: {e}\n")
            else:
                sys.stderr.write(f"Error: {e}\n")
            sys.exit(1)

    elif args.command == "recover":
        result = None
        try:
            result = recover(
                state_dir=args.state_dir,
                input_file=args.input,
                recovery_note=args.recovery_note,
                authorization_note=args.authorization_note,
            )
            print(f"Successfully recovered to revision {result['revision']} (generation {result['generation']}). Corrupt backup: {result.get('_corruptBackup')}")
        except RetryableStorageError as e:
            sys.stderr.write(f"{e}\n")
            sys.exit(75)
        except PlanValidationError as e:
            sys.stderr.write(f"Validation error: {e}\n")
            sys.exit(1)
        except Exception as e:
            if result is not None:
                sys.stderr.write(f"Committed recovery revision {result['revision']} (generation {result['generation']}); completed backup: {result.get('_corruptBackup')}; success reporting failed: {e}\n")
            else:
                sys.stderr.write(f"Error: {e}\n")
            sys.exit(1)

    elif args.command == "serve":
        try:
            serve(args.state_dir, args.port, args.ready_file, args.assets_dir)
        except Exception as e:
            sys.stderr.write(f"Server error: {e}\n")
            sys.exit(1)


if __name__ == "__main__":
    main()
