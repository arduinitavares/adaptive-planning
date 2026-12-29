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
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import os
import stat
import sys
import threading
import time
from typing import Any, Callable

TYPE_CHECKING = False
if TYPE_CHECKING:
    import http.server
    import selectors
    import socket
    import socketserver

__all__ = [
    "SCHEMA_VERSION",
    "VALID_TASK_STATUSES",
    "VALID_EXECUTION_MODES",
    "VALID_STEP_STATUSES",
    "MAX_STEPS",
    "MAX_HISTORY",
    "MAX_TEXT_LEN",
    "MAX_EVIDENCE_ITEMS",
    "MAX_FILE_BYTES",
    "PUBLISHER_OWNED_FIELDS",
    "PlanValidationError",
    "RetryableStorageError",
    "FileLock",
    "validate_proposal_schema",
    "validate_plan_steps_and_graph",
    "validate_plan",
    "validate_published_snapshot",
    "read_published_snapshot",
    "prepare_publication",
    "publish",
    "recover",
    "ThreadedHTTPServer",
    "LivePlanRequestHandler",
    "serve",
    "build_cli",
    "main",
]

# Ensure package root is in sys.path when invoked directly or from outside checkout
_PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PACKAGE_ROOT not in sys.path:
    sys.path.insert(0, _PACKAGE_ROOT)

_LAZY_LOAD_LOCK = threading.RLock()
_CORE_LOADED = False
_SERVER_LOADED = False

_CORE_EXPORTS = frozenset({
    "PlanValidationError",
    "validate_proposal_schema",
    "validate_plan_steps_and_graph",
    "validate_plan",
    "_core_validate_published_snapshot",
    "prepare_publication",
    "_prepare_publication_with_bytes",
    "_validate_existing_published_snapshot_from_bytes",
})

_SERVER_EXPORTS = frozenset({
    "ThreadedHTTPServer",
    "LivePlanRequestHandler",
})

_LAZY_STDLIB_EXPORTS = frozenset({
    "gzip",
    "hashlib",
    "http",
    "json",
    "random",
    "secrets",
    "select",
    "selectors",
    "shutil",
    "socket",
    "socketserver",
    "struct",
    "urllib",
    "uuid",
})


def _ensure_stdlib(*names: str) -> None:
    """Lazily populate stdlib modules into module globals without clobbering test patches."""
    g = globals()
    missing = [name for name in names if name not in g]
    if not missing:
        return
    with _LAZY_LOAD_LOCK:
        for name in missing:
            if name in g:
                continue
            if name == "http":
                import http.server
                g.setdefault("http", sys.modules["http"])
            elif name == "urllib":
                import urllib.parse
                g.setdefault("urllib", sys.modules["urllib"])
            else:
                g.setdefault(name, __import__(name))


def _load_core() -> None:
    """Lazily import adaptive_planning.core exports on first command/attribute use."""
    global _CORE_LOADED
    if _CORE_LOADED:
        return
    with _LAZY_LOAD_LOCK:
        if _CORE_LOADED:
            return
        from adaptive_planning.core import (
            PlanValidationError as _PlanValidationError,
            validate_proposal_schema as _validate_proposal_schema,
            validate_plan_steps_and_graph as _validate_plan_steps_and_graph,
            validate_plan as _validate_plan,
            validate_published_snapshot as _core_val_pub_snap,
            prepare_publication as _prepare_publication,
            _prepare_publication_with_bytes as _prep_pub_bytes,
            _validate_existing_published_snapshot_from_bytes as _val_exist_pub_bytes,
        )
        g = globals()
        g.setdefault("PlanValidationError", _PlanValidationError)
        g.setdefault("validate_proposal_schema", _validate_proposal_schema)
        g.setdefault("validate_plan_steps_and_graph", _validate_plan_steps_and_graph)
        g.setdefault("validate_plan", _validate_plan)
        g.setdefault("_core_validate_published_snapshot", _core_val_pub_snap)
        g.setdefault("prepare_publication", _prepare_publication)
        g.setdefault("_prepare_publication_with_bytes", _prep_pub_bytes)
        g.setdefault("_validate_existing_published_snapshot_from_bytes", _val_exist_pub_bytes)
        _CORE_LOADED = True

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
        # FILE_SHARE_DELETE would let another process rename the locked file
        # and start a second publisher on a new inode at the same path.
        share_read_write = 0x00000001 | 0x00000002
        open_always = 4
        flags = cls._WIN32_FILE_ATTRIBUTE_NORMAL | cls._WIN32_FILE_FLAG_OPEN_REPARSE_POINT
        invalid_handle = ctypes.c_void_p(-1).value

        handle = create_file(lock_path, generic_rw, share_read_write, None, open_always, flags, None)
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
                    _ensure_stdlib("random")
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
                        # A replaced pathname does not release the original holder.
                        # Wait for its lock before rechecking the path below.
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


def _read_bounded_bytes(path: str, *, reject_symlink: bool = False) -> bytes:
    """Read at most the serialized limit, including when a file grows during a read."""
    _load_core()
    if reject_symlink and os.path.islink(path):
        raise PermissionError("Symlinked canonical state is forbidden")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    if reject_symlink:
        flags |= getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        content = stream.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        raise PlanValidationError(f"JSON file exceeds maximum allowed size ({MAX_FILE_BYTES} bytes)")
    return content


def _read_bounded_json(path: str, *, reject_symlink: bool = False) -> tuple[Any, bytes]:
    content = _read_bounded_bytes(path, reject_symlink=reject_symlink)
    return _decode_json(content), content


def _decode_json(content: bytes) -> Any:
    _load_core()
    _ensure_stdlib("json")
    try:
        return json.loads(content.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise PlanValidationError("Plan state corrupted or unreadable") from exc


def _utc_timestamp(value: Any) -> datetime:
    _load_core()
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
    _load_core()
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


@contextmanager
def _publication_lock(state_dir: str) -> Iterator[None]:
    """Serialize publish and recovery even if a held POSIX lock file is rotated."""
    with FileLock(os.path.join(state_dir, "live_plan.lock")):
        if os.name == "nt":
            # Our Windows handle denies rename and deletion.
            yield
            return

        import fcntl

        # Ordinary contenders already wait on FileLock. If a fresh lock file
        # let us through, the unchanged directory still identifies the writer.
        directory = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            try:
                fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RetryableStorageError("State directory busy, retry publication") from exc
            yield
        finally:
            os.close(directory)


def publish(
    state_dir: str,
    input_file: str,
    expected_revision: int,
    expected_generation: str | None = None,
    authorization_note: str | None = None,
) -> dict[str, Any]:
    """Publish a validated plan update under an exclusive lock with atomic replacement."""
    _load_core()
    _ensure_stdlib("uuid")
    if type(expected_revision) is not int or expected_revision < 0:
        raise PlanValidationError("Field 'expected-revision' must be a non-negative integer (>= 0)")

    if authorization_note is not None:
        if not isinstance(authorization_note, str) or not authorization_note.strip() or len(authorization_note) > MAX_TEXT_LEN:
            raise PlanValidationError("authorizationNote must be a bounded non-empty string <= 10000 characters")

    os.makedirs(state_dir, exist_ok=True)
    canonical_path = os.path.join(state_dir, "live_plan.json")

    if not os.path.isfile(input_file):
        raise FileNotFoundError(f"Input file not found: {input_file}")

    proposed, _ = _read_bounded_json(input_file)

    with _publication_lock(state_dir):
        existing: dict[str, Any] | None = None
        current_revision = 0

        if os.path.lexists(canonical_path):
            try:
                existing_data, existing_raw = _read_bounded_json(canonical_path, reject_symlink=True)
                existing = _validate_existing_published_snapshot_from_bytes(
                    existing_data,
                    existing_raw,
                    max_file_bytes=MAX_FILE_BYTES,
                    max_history=MAX_HISTORY,
                )
                current_revision = existing["revision"]
            except Exception as e:
                raise RuntimeError(f"Failed to read existing state at {canonical_path}: {e}") from e

        published_state, serialized = _prepare_publication_with_bytes(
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
            validate_snapshot_fn=_core_validate_published_snapshot,
            copy_proposal=False,
        )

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
    _load_core()
    _ensure_stdlib("json", "secrets", "shutil", "uuid")
    if not isinstance(recovery_note, str) or not recovery_note.strip() or len(recovery_note) > MAX_TEXT_LEN:
        raise PlanValidationError("Recovery requires a non-empty recoveryNote (<= 10000 characters)")

    if authorization_note is not None:
        if not isinstance(authorization_note, str) or not authorization_note.strip() or len(authorization_note) > MAX_TEXT_LEN:
            raise PlanValidationError("authorizationNote must be a bounded non-empty string <= 10000 characters")

    os.makedirs(state_dir, exist_ok=True)
    canonical_path = os.path.join(state_dir, "live_plan.json")

    with _publication_lock(state_dir):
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


# Clear EventSource's resume ID so even a restarted server replays a restored snapshot.
_STATE_ERROR_FRAME = (
    b'event: state-error\n'
    b'id:\n'
    b'data: {"message":"Published plan unavailable or invalid; retaining last valid snapshot."}\n\n'
)
_SSE_RETRY_FRAME = b"retry: 500\n\n"
_SSE_HEARTBEAT_FRAME = b": heartbeat\n\n"
_SSE_PROBE_FRAME = b":\n\n"
_SSE_POLL_INTERVAL_S = 0.5
_SSE_HEARTBEAT_INTERVAL_S = 15.0
_SSE_HALF_CLOSED_PROBE_INTERVAL_S = 2.0
_NEGATIVE_CACHE_GRACE_NS = 1_000_000_000
_NO_STORE_CACHE_CONTROL = "no-store, no-cache, must-revalidate"
_STATIC_ASSET_CACHE_CONTROL = "no-cache"
_MIN_GZIP_BYTES = 256


_FileKey = tuple[int, int, int, int, int, int]
_SnapshotKey = tuple[_FileKey, bytes | None]
_NegativeCacheEntry = tuple[str, _FileKey, str, str]


def _stat_key(st: os.stat_result) -> _FileKey:
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, st.st_ctime_ns, st.st_mode)


def _is_racy_stat(stat_key: _FileKey, now_ns: int) -> bool:
    """Return True when mtime or ctime is inside the racy-clean grace window (or in the future)."""
    return (
        now_ns - stat_key[2] < _NEGATIVE_CACHE_GRACE_NS
        or now_ns - stat_key[4] < _NEGATIVE_CACHE_GRACE_NS
    )


def _strong_etag(payload: bytes) -> str:
    _ensure_stdlib("hashlib")
    return f'"{hashlib.sha256(payload).hexdigest()[:32]}"'


def _gzip_deterministic(payload: bytes) -> bytes:
    _ensure_stdlib("gzip")
    return gzip.compress(payload, compresslevel=6, mtime=0)


def _negotiate_encoding(
    accept_encoding_headers: list[str] | None,
    *,
    gzip_available: bool,
) -> str | None:
    """Negotiate Content-Encoding per RFC 9110 §12.5.3.

    Returns 'gzip', 'identity', or None when no available encoding is acceptable (406).
    """
    if not accept_encoding_headers:
        return "identity"
    combined = ",".join(accept_encoding_headers).strip()
    if not combined:
        return "identity"

    explicit_gzip: float | None = None
    explicit_identity: float | None = None
    explicit_star: float | None = None

    for raw_item in combined.split(","):
        parts = [part.strip() for part in raw_item.split(";")]
        if not parts or not parts[0]:
            continue
        coding = parts[0].lower()
        qvalue = 1.0
        valid_q = True
        for param in parts[1:]:
            if "=" not in param:
                continue
            key, val = param.split("=", 1)
            if key.strip().lower() == "q":
                try:
                    parsed = float(val.strip())
                except ValueError:
                    valid_q = False
                else:
                    if 0.0 <= parsed <= 1.0:
                        qvalue = parsed
                    else:
                        valid_q = False
                break
        if not valid_q:
            continue

        if coding in ("gzip", "x-gzip"):
            explicit_gzip = qvalue if explicit_gzip is None else max(explicit_gzip, qvalue)
        elif coding == "identity":
            explicit_identity = qvalue if explicit_identity is None else max(explicit_identity, qvalue)
        elif coding == "*":
            explicit_star = qvalue if explicit_star is None else max(explicit_star, qvalue)

    gzip_q = explicit_gzip if explicit_gzip is not None else (explicit_star if explicit_star is not None else 0.0)
    identity_q = explicit_identity if explicit_identity is not None else (explicit_star if explicit_star is not None else 1.0)

    if gzip_available and gzip_q > 0.0 and (gzip_q >= identity_q or identity_q == 0.0):
        return "gzip"
    if identity_q > 0.0:
        return "identity"
    return None


def _if_none_match_matches(header_value: str | None, current_etag: str) -> bool:
    """Evaluate If-None-Match using RFC 9110 §13.1.2 weak comparison."""
    if not header_value:
        return False
    stripped = header_value.strip()
    if stripped == "*":
        return True
    target = current_etag[2:] if current_etag.startswith("W/") else current_etag
    pos = 0
    length = len(stripped)
    while pos < length:
        while pos < length and stripped[pos] in " \t,":
            pos += 1
        if pos >= length:
            break
        if stripped.startswith("W/", pos):
            pos += 2
        if pos >= length or stripped[pos] != '"':
            comma = stripped.find(",", pos)
            if comma == -1:
                break
            pos = comma + 1
            continue
        end_quote = stripped.find('"', pos + 1)
        if end_quote == -1:
            break
        candidate = stripped[pos : end_quote + 1]
        if candidate == target:
            return True
        pos = end_quote + 1
    return False


class _CachedSnapshot:
    __slots__ = (
        "path",
        "stat_key",
        "data",
        "content",
        "content_sha256",
        "revision",
        "event_id",
        "sse_frame",
        "etag_identity",
    )

    def __init__(
        self,
        *,
        path: str,
        stat_key: _SnapshotKey,
        data: dict[str, Any],
        content: bytes,
        content_sha256: bytes,
        revision: int,
        event_id: str,
        sse_frame: bytes,
        etag_identity: str,
    ) -> None:
        self.path = path
        self.stat_key = stat_key
        self.data = data
        self.content = content
        self.content_sha256 = content_sha256
        self.revision = revision
        self.event_id = event_id
        self.sse_frame = sse_frame
        self.etag_identity = etag_identity


class _CachedAsset:
    __slots__ = ("stat_key", "content", "gz_content", "etag_identity", "etag_gzip")

    def __init__(
        self,
        *,
        stat_key: _FileKey,
        content: bytes,
        gz_content: bytes | None,
        etag_identity: str,
        etag_gzip: str | None,
    ) -> None:
        self.stat_key = stat_key
        self.content = content
        self.gz_content = gz_content
        self.etag_identity = etag_identity
        self.etag_gzip = etag_gzip


def _build_cached_snapshot(
    canonical_path: str,
    stat_key: _SnapshotKey,
    data: dict[str, Any],
    content: bytes,
) -> _CachedSnapshot:
    _ensure_stdlib("hashlib")
    content_sha256 = hashlib.sha256(content).digest()
    digest_hex = content_sha256.hex()[:32]
    revision = int(data["revision"])
    event_id = f"{revision}:{digest_hex}"
    payload = b"\n".join(b"data: " + line for line in content.splitlines())
    sse_frame = f"event: plan\nid: {event_id}\n".encode("utf-8") + payload + b"\n\n"
    return _CachedSnapshot(
        path=canonical_path,
        stat_key=stat_key,
        data=data,
        content=content,
        content_sha256=content_sha256,
        revision=revision,
        event_id=event_id,
        sse_frame=sse_frame,
        etag_identity=f'"{digest_hex}"',
    )


_IN_MODIFY = 0x00000002
_IN_ATTRIB = 0x00000004
_IN_CLOSE_WRITE = 0x00000008
_IN_MOVED_FROM = 0x00000040
_IN_MOVED_TO = 0x00000080
_IN_CREATE = 0x00000100
_IN_DELETE = 0x00000200
_IN_DELETE_SELF = 0x00000400
_IN_MOVE_SELF = 0x00000800
_IN_Q_OVERFLOW = 0x00004000
_IN_IGNORED = 0x00008000
_IN_WATCH_MASK = (
    _IN_MOVED_TO
    | _IN_MOVED_FROM
    | _IN_CLOSE_WRITE
    | _IN_CREATE
    | _IN_DELETE
    | _IN_ATTRIB
    | _IN_MODIFY
    | _IN_DELETE_SELF
    | _IN_MOVE_SELF
)


def _lstat_target_sig(canonical_path: str) -> _FileKey | None:
    try:
        st = os.lstat(canonical_path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, st.st_ctime_ns, st.st_mode)


def _parse_inotify_events(
    buf: bytes,
    target_name: bytes = b"live_plan.json",
) -> tuple[bool, bool, bool]:
    """Parse raw Linux inotify_event bytes into (dir_invalidated, notify_immediate, notify_coalesce)."""
    _ensure_stdlib("struct")
    dir_invalidated = False
    notify_immediate = False
    notify_coalesce = False
    offset = 0
    total = len(buf)
    while offset + 16 <= total:
        _wd, mask, _cookie, name_len = struct.unpack_from("=iIII", buf, offset)
        offset += 16
        if offset + name_len > total:
            break
        raw_name = buf[offset : offset + name_len].split(b"\x00", 1)[0]
        offset += name_len
        if mask & (_IN_DELETE_SELF | _IN_MOVE_SELF | _IN_IGNORED):
            dir_invalidated = True
            notify_immediate = True
        elif mask & _IN_Q_OVERFLOW:
            notify_immediate = True
        elif raw_name in (target_name, b""):
            if mask & (_IN_MOVED_TO | _IN_MOVED_FROM | _IN_CLOSE_WRITE | _IN_DELETE | _IN_ATTRIB):
                notify_immediate = True
            elif mask & (_IN_CREATE | _IN_MODIFY):
                notify_coalesce = True
    return dir_invalidated, notify_immediate, notify_coalesce


class _SseNotifier:
    """Non-blocking wakeable pipe notifier for a single SSE client."""

    __slots__ = ("_lock", "_r_fd", "_w_fd", "_pending", "_closed")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        r_fd, w_fd = os.pipe()
        try:
            os.set_blocking(r_fd, False)
            os.set_blocking(w_fd, False)
        except BaseException:
            os.close(r_fd)
            os.close(w_fd)
            raise
        self._r_fd: int | None = r_fd
        self._w_fd: int | None = w_fd
        self._pending = False
        self._closed = False

    @property
    def fileno_read(self) -> int | None:
        return self._r_fd

    def notify(self) -> None:
        with self._lock:
            if self._closed or self._w_fd is None or self._pending:
                return
            self._pending = True
            try:
                os.write(self._w_fd, b"\x01")
            except BlockingIOError:
                pass
            except OSError:
                self._pending = False

    def drain(self) -> None:
        with self._lock:
            self._pending = False
            r_fd = self._r_fd
            if self._closed or r_fd is None:
                return
            while True:
                try:
                    chunk = os.read(r_fd, 4096)
                    if not chunk:
                        break
                except (BlockingIOError, OSError):
                    break

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            r_fd, w_fd = self._r_fd, self._w_fd
            self._r_fd = None
            self._w_fd = None
        for fd in (w_fd, r_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


_DIR_IDENTITY_CHECK_INTERVAL_S = 0.5


class _BaseDirWatcher:
    """Common wake-pipe + daemon-thread lifecycle for platform directory watchers."""

    _thread_name = "live-plan-fs-watcher"

    def __init__(
        self,
        state_dir: str,
        on_change: Callable[[], None],
        on_degraded: Callable[[Any], None],
    ) -> None:
        self._state_dir = state_dir
        self._on_change = on_change
        self._on_degraded = on_degraded
        self._stop_event = threading.Event()
        self._wake_lock = threading.Lock()
        self._wake_r: int | None = None
        self._wake_w: int | None = None
        self._dir_identity: tuple[int, int] | None = None
        self._thread: threading.Thread | None = None

    def _init_wake_pipe(self) -> None:
        wake_r, wake_w = os.pipe()
        self._wake_r = wake_r
        self._wake_w = wake_w
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)

    def _state_dir_matches(self) -> bool:
        if self._dir_identity is None:
            return False
        try:
            cur = os.stat(self._state_dir)
        except OSError:
            return False
        return (cur.st_dev, cur.st_ino) == self._dir_identity

    def start(self) -> None:
        thread = threading.Thread(
            target=self._run,
            name=self._thread_name,
            daemon=True,
        )
        try:
            thread.start()
        except BaseException:
            self._close_all_fds()
            raise
        self._thread = thread

    def _close_wake_w(self, *, write_byte: bool) -> None:
        with self._wake_lock:
            w_fd = self._wake_w
            self._wake_w = None
            if w_fd is not None:
                if write_byte:
                    try:
                        os.write(w_fd, b"\x01")
                    except OSError:
                        pass
                try:
                    os.close(w_fd)
                except OSError:
                    pass

    def _close_extra_fds(self) -> None:
        pass

    def _close_all_fds(self) -> None:
        self._close_wake_w(write_byte=False)
        self._close_extra_fds()
        r_fd = self._wake_r
        self._wake_r = None
        if r_fd is not None:
            try:
                os.close(r_fd)
            except OSError:
                pass

    def _run(self) -> None:
        raise NotImplementedError

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        self._close_wake_w(write_byte=True)
        thread = self._thread
        if thread is not None and thread is not threading.current_thread() and thread.ident is not None:
            thread.join(timeout=timeout)
        if thread is None or not thread.is_alive():
            self._close_all_fds()


class _KqueueDirWatcher(_BaseDirWatcher):
    """macOS/BSD kqueue vnode watcher on state_dir and live_plan.json with wake pipe."""

    _thread_name = "live-plan-kqueue-watcher"

    def __init__(
        self,
        state_dir: str,
        on_change: Callable[[], None],
        on_degraded: Callable[[Any], None],
    ) -> None:
        _ensure_stdlib("select")
        super().__init__(state_dir, on_change, on_degraded)
        self._canonical_path = os.path.join(state_dir, "live_plan.json")
        self._vnode_fflags = (
            select.KQ_NOTE_WRITE
            | select.KQ_NOTE_RENAME
            | select.KQ_NOTE_DELETE
            | select.KQ_NOTE_EXTEND
            | select.KQ_NOTE_ATTRIB
            | getattr(select, "KQ_NOTE_REVOKE", 0)
        )
        self._dir_invalidation_flags = (
            select.KQ_NOTE_DELETE
            | select.KQ_NOTE_RENAME
            | getattr(select, "KQ_NOTE_REVOKE", 0)
        )
        self._dir_fd: int | None = None
        self._file_fd: int | None = None
        self._file_identity: tuple[int, int] | None = None
        self._kq: Any = None
        self._last_sig: _FileKey | None = None

        try:
            self._init_wake_pipe()
            dir_flags = (
                getattr(os, "O_EVTONLY", os.O_RDONLY)
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            dir_fd = os.open(state_dir, dir_flags)
            self._dir_fd = dir_fd
            dir_st = os.fstat(dir_fd)
            if not stat.S_ISDIR(dir_st.st_mode):
                raise OSError(errno.ENOTDIR, "State path is not a directory", state_dir)
            self._dir_identity = (dir_st.st_dev, dir_st.st_ino)
            if not self._state_dir_matches():
                raise OSError(errno.ENOENT, "State directory changed during watch setup", state_dir)

            kq = select.kqueue()
            self._kq = kq
            kq.control(
                [
                    select.kevent(self._wake_r, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD),
                    select.kevent(
                        dir_fd,
                        filter=select.KQ_FILTER_VNODE,
                        flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                        fflags=self._vnode_fflags,
                    ),
                ],
                0,
                0,
            )
            self._last_sig = self._sync_file_watch()
        except BaseException:
            self._close_all_fds()
            raise

    def _close_file_fd(self) -> None:
        fd = self._file_fd
        self._file_fd = None
        self._file_identity = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def _close_extra_fds(self) -> None:
        self._close_file_fd()
        kq = self._kq
        self._kq = None
        if kq is not None:
            try:
                kq.close()
            except OSError:
                pass
        dir_fd = self._dir_fd
        self._dir_fd = None
        if dir_fd is not None:
            try:
                os.close(dir_fd)
            except OSError:
                pass

    def _sync_file_watch(self) -> _FileKey | None:
        try:
            st = os.lstat(self._canonical_path)
        except FileNotFoundError:
            self._close_file_fd()
            return None
        except OSError:
            self._close_file_fd()
            raise

        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            self._close_file_fd()
            return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, st.st_ctime_ns, st.st_mode)

        identity = (st.st_dev, st.st_ino)
        if self._file_fd is not None and self._file_identity == identity:
            return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, st.st_ctime_ns, st.st_mode)

        self._close_file_fd()
        file_flags = (
            getattr(os, "O_EVTONLY", os.O_RDONLY)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            fd = os.open(self._canonical_path, file_flags)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno in FileLock._SYMLINK_ERRNOS or os.path.islink(self._canonical_path):
                return _lstat_target_sig(self._canonical_path)
            raise

        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                os.close(fd)
                return (fst.st_dev, fst.st_ino, fst.st_mtime_ns, fst.st_size, fst.st_ctime_ns, fst.st_mode)
            self._kq.control(
                [
                    select.kevent(
                        fd,
                        filter=select.KQ_FILTER_VNODE,
                        flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                        fflags=self._vnode_fflags,
                    )
                ],
                0,
                0,
            )
            fst_after = os.fstat(fd)
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

        # Commit fd ownership only after open, fstat, kqueue registration, and post-check all succeed.
        self._file_fd = fd
        self._file_identity = (fst.st_dev, fst.st_ino)
        return (
            fst_after.st_dev,
            fst_after.st_ino,
            fst_after.st_mtime_ns,
            fst_after.st_size,
            fst_after.st_ctime_ns,
            fst_after.st_mode,
        )

    def _run(self) -> None:
        try:
            kq_ev_error = getattr(select, "KQ_EV_ERROR", 0)
            while not self._stop_event.is_set():
                try:
                    events = self._kq.control(None, 32, _DIR_IDENTITY_CHECK_INTERVAL_S)
                except InterruptedError:
                    continue
                except OSError:
                    if not self._stop_event.is_set():
                        self._on_degraded(self)
                    break

                if self._stop_event.is_set():
                    break

                if not events:
                    if not self._state_dir_matches():
                        self._on_degraded(self)
                        break
                    continue

                stop_hit = False
                dir_invalidated = False
                file_changed = False
                file_detached = False

                for ev in events:
                    if ev.ident == self._wake_r:
                        stop_hit = True
                        break
                    if ev.ident == self._dir_fd:
                        if (ev.fflags & self._dir_invalidation_flags) or (ev.flags & kq_ev_error):
                            dir_invalidated = True
                    elif self._file_fd is not None and ev.ident == self._file_fd:
                        file_changed = True
                        if (ev.fflags & self._dir_invalidation_flags) or (ev.flags & kq_ev_error):
                            file_detached = True

                if stop_hit or self._stop_event.is_set():
                    break
                if dir_invalidated or not self._state_dir_matches():
                    self._on_degraded(self)
                    break
                if file_detached:
                    self._close_file_fd()

                try:
                    new_sig = self._sync_file_watch()
                except OSError:
                    if not self._stop_event.is_set():
                        self._on_degraded(self)
                    break

                # Briefly coalesce the gap between O_CREAT/O_TRUNC (size 0) and write()
                # for non-atomic in-place overwrites; atomic os.replace commits with size > 0 (0 ms).
                if (
                    (file_changed or new_sig != self._last_sig)
                    and new_sig is not None
                    and new_sig[3] == 0
                    and stat.S_ISREG(new_sig[5])
                ):
                    deadline = time.monotonic() + 0.005
                    while not self._stop_event.is_set():
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            break
                        try:
                            follow = self._kq.control(None, 32, rem)
                        except InterruptedError:
                            continue
                        except OSError:
                            dir_invalidated = True
                            break
                        if not follow:
                            break
                        if any(fe.ident == self._wake_r for fe in follow):
                            stop_hit = True
                            break
                        if any(
                            fe.ident == self._dir_fd
                            and ((fe.fflags & self._dir_invalidation_flags) or (fe.flags & kq_ev_error))
                            for fe in follow
                        ) or not self._state_dir_matches():
                            dir_invalidated = True
                            break
                        if any(
                            self._file_fd is not None
                            and fe.ident == self._file_fd
                            and (fe.fflags & self._dir_invalidation_flags)
                            for fe in follow
                        ):
                            self._close_file_fd()
                        try:
                            new_sig = self._sync_file_watch()
                        except OSError:
                            dir_invalidated = True
                            break
                        if new_sig is None or new_sig[3] > 0:
                            break
                    if stop_hit or self._stop_event.is_set():
                        break
                    if dir_invalidated:
                        self._on_degraded(self)
                        break

                sig_changed = new_sig != self._last_sig
                self._last_sig = new_sig
                if file_changed or sig_changed:
                    self._on_change()
        finally:
            self._close_all_fds()


class _InotifyDirWatcher(_BaseDirWatcher):
    """Linux inotify watcher via ctypes with non-blocking O_CLOEXEC fd and wake pipe."""

    _thread_name = "live-plan-inotify-watcher"

    def __init__(
        self,
        state_dir: str,
        on_change: Callable[[], None],
        on_degraded: Callable[[Any], None],
    ) -> None:
        _ensure_stdlib("select", "struct")
        import ctypes

        super().__init__(state_dir, on_change, on_degraded)
        self._inotify_fd: int | None = None

        try:
            dir_st = os.stat(state_dir)
            if not stat.S_ISDIR(dir_st.st_mode):
                raise OSError(errno.ENOTDIR, "State path is not a directory", state_dir)
            self._dir_identity = (dir_st.st_dev, dir_st.st_ino)

            libc = ctypes.CDLL(None, use_errno=True)
            inotify_init1 = getattr(libc, "inotify_init1", None)
            if inotify_init1 is not None:
                inotify_init1.argtypes = [ctypes.c_int]
                inotify_init1.restype = ctypes.c_int
                flags = getattr(os, "O_NONBLOCK", 0x800) | getattr(os, "O_CLOEXEC", 0x80000)
                ifd = int(inotify_init1(flags))
                if ifd < 0:
                    err = ctypes.get_errno()
                    raise OSError(err, os.strerror(err))
                self._inotify_fd = ifd
            else:
                inotify_init = libc.inotify_init
                inotify_init.argtypes = []
                inotify_init.restype = ctypes.c_int
                ifd = int(inotify_init())
                if ifd < 0:
                    err = ctypes.get_errno()
                    raise OSError(err, os.strerror(err))
                self._inotify_fd = ifd
                os.set_blocking(ifd, False)
                os.set_inheritable(ifd, False)

            inotify_add_watch = libc.inotify_add_watch
            inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
            inotify_add_watch.restype = ctypes.c_int
            wd = int(inotify_add_watch(self._inotify_fd, os.fsencode(state_dir), _IN_WATCH_MASK))
            if wd < 0:
                err = ctypes.get_errno()
                raise OSError(err, os.strerror(err), state_dir)

            if not self._state_dir_matches():
                raise OSError(errno.ENOENT, "State directory changed during watch setup", state_dir)

            self._init_wake_pipe()
        except BaseException:
            self._close_all_fds()
            raise

    def _close_extra_fds(self) -> None:
        ifd = self._inotify_fd
        self._inotify_fd = None
        if ifd is not None:
            try:
                os.close(ifd)
            except OSError:
                pass

    def _drain_inotify(self) -> tuple[bool, bool, bool]:
        dir_invalidated = False
        notify_immediate = False
        notify_coalesce = False
        while True:
            try:
                buf = os.read(self._inotify_fd, 65536)
            except BlockingIOError:
                break
            except OSError:
                return True, True, False
            if not buf:
                break
            d_inv, n_imm, n_coal = _parse_inotify_events(buf)
            dir_invalidated = dir_invalidated or d_inv
            notify_immediate = notify_immediate or n_imm
            notify_coalesce = notify_coalesce or n_coal
        return dir_invalidated, notify_immediate, notify_coalesce

    def _run(self) -> None:
        try:
            poller = select.poll()
            poller.register(self._wake_r, select.POLLIN)
            poller.register(self._inotify_fd, select.POLLIN)
            err_mask = select.POLLERR | select.POLLHUP | select.POLLNVAL
            poll_timeout_ms = int(_DIR_IDENTITY_CHECK_INTERVAL_S * 1000)

            while not self._stop_event.is_set():
                try:
                    ready = poller.poll(poll_timeout_ms)
                except InterruptedError:
                    continue
                except OSError:
                    if not self._stop_event.is_set():
                        self._on_degraded(self)
                    break

                if self._stop_event.is_set():
                    break

                if not ready:
                    if not self._state_dir_matches():
                        self._on_degraded(self)
                        break
                    continue

                stop_hit = False
                ino_ready = False
                ino_err = False
                for fd, mask in ready:
                    if fd == self._wake_r:
                        stop_hit = True
                        break
                    if fd == self._inotify_fd:
                        if mask & err_mask:
                            ino_err = True
                        if mask & select.POLLIN:
                            ino_ready = True

                if stop_hit or self._stop_event.is_set():
                    break
                if ino_err:
                    self._on_degraded(self)
                    break
                if not ino_ready:
                    continue

                dir_invalidated, notify_immediate, notify_coalesce = self._drain_inotify()
                if dir_invalidated or not self._state_dir_matches():
                    self._on_degraded(self)
                    break
                if notify_immediate:
                    self._on_change()
                elif notify_coalesce:
                    deadline = time.monotonic() + 0.005
                    while not self._stop_event.is_set():
                        rem_ms = (deadline - time.monotonic()) * 1000.0
                        if rem_ms <= 0:
                            break
                        try:
                            follow = poller.poll(rem_ms)
                        except InterruptedError:
                            continue
                        except OSError:
                            dir_invalidated = True
                            break
                        if not follow:
                            break
                        if any(fd == self._wake_r for fd, _ in follow):
                            stop_hit = True
                            break
                        d2, imm2, _ = self._drain_inotify()
                        if d2 or not self._state_dir_matches():
                            dir_invalidated = True
                            break
                        if imm2:
                            break
                    if stop_hit or self._stop_event.is_set():
                        break
                    if dir_invalidated:
                        self._on_degraded(self)
                        break
                    self._on_change()
        finally:
            self._close_all_fds()


def _create_dir_watcher(
    state_dir: str,
    on_change: Callable[[], None],
    on_degraded: Callable[[Any], None],
) -> Any | None:
    """Create platform-native directory watcher (kqueue on macOS/BSD, inotify on Linux) or None."""
    if sys.platform == "win32":
        return None
    _ensure_stdlib("select")
    if sys.platform.startswith("linux"):
        try:
            return _InotifyDirWatcher(state_dir, on_change, on_degraded)
        except (OSError, AttributeError, ImportError):
            return None
    if hasattr(select, "kqueue") and hasattr(select, "KQ_FILTER_VNODE"):
        try:
            return _KqueueDirWatcher(state_dir, on_change, on_degraded)
        except (OSError, AttributeError):
            return None
    return None


class _DirWatcherManager:
    """Server-level ref-counted directory watcher fan-out to connected SSE subscribers."""

    def __init__(self, get_state_dir: Callable[[], str]) -> None:
        self._get_state_dir = get_state_dir
        self._lock = threading.Lock()
        self._subscribers: set[_SseNotifier] = set()
        self._active_watcher: Any | None = None
        self._retired_watchers: list[Any] = []
        self._closed = False

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._active_watcher is not None and not self._closed

    def _notify_all(self) -> None:
        with self._lock:
            subscribers = tuple(self._subscribers)
        for sub in subscribers:
            sub.notify()

    def _on_watcher_degraded(self, instance: Any) -> None:
        with self._lock:
            if self._active_watcher is instance:
                self._active_watcher = None
                self._retired_watchers.append(instance)
            subscribers = tuple(self._subscribers)
        for sub in subscribers:
            sub.notify()

    def subscribe(self, notifier: _SseNotifier) -> bool:
        """Register an SSE notifier and start the server watcher synchronously if needed."""
        existing_to_wake: tuple[_SseNotifier, ...] = ()
        with self._lock:
            if self._closed:
                return False
            if self._retired_watchers:
                self._retired_watchers = [
                    w
                    for w in self._retired_watchers
                    if getattr(w, "_thread", None) is not None and w._thread.is_alive()
                ]
            installed_replacement = False
            if self._active_watcher is None:
                try:
                    watcher = _create_dir_watcher(
                        self._get_state_dir(),
                        self._notify_all,
                        self._on_watcher_degraded,
                    )
                except Exception:
                    watcher = None
                if watcher is not None:
                    try:
                        watcher.start()
                    except Exception:
                        try:
                            watcher.stop()
                        except Exception:
                            pass
                        watcher = None
                if watcher is not None:
                    self._active_watcher = watcher
                    installed_replacement = True
            if self._active_watcher is None:
                return False
            if installed_replacement and self._subscribers:
                existing_to_wake = tuple(self._subscribers)
            self._subscribers.add(notifier)
        for sub in existing_to_wake:
            sub.notify()
        return True

    def unsubscribe(self, notifier: _SseNotifier) -> None:
        """Unregister an SSE notifier and stop the server watcher once no subscribers remain."""
        to_stop: list[Any] = []
        with self._lock:
            self._subscribers.discard(notifier)
            if not self._subscribers:
                if self._active_watcher is not None:
                    to_stop.append(self._active_watcher)
                    self._active_watcher = None
                if self._retired_watchers:
                    to_stop.extend(self._retired_watchers)
                    self._retired_watchers.clear()
        for watcher in to_stop:
            watcher.stop()

    def close(self) -> None:
        """Stop all watcher threads and wake any remaining subscribers."""
        to_stop: list[Any] = []
        with self._lock:
            self._closed = True
            if self._active_watcher is not None:
                to_stop.append(self._active_watcher)
                self._active_watcher = None
            if self._retired_watchers:
                to_stop.extend(self._retired_watchers)
                self._retired_watchers.clear()
            subscribers = tuple(self._subscribers)
        for sub in subscribers:
            sub.notify()
        for watcher in to_stop:
            watcher.stop()


class _WakeupEvent(threading.Event):
    """threading.Event backed by a non-blocking socketpair for instant selector wakeup."""

    def __init__(self) -> None:
        super().__init__()
        _ensure_stdlib("socket")
        self._sock_lock = threading.Lock()
        self._r: socket.socket | None = None
        self._w: socket.socket | None = None
        try:
            r_sock, w_sock = socket.socketpair()
            r_sock.setblocking(False)
            w_sock.setblocking(False)
            self._r = r_sock
            self._w = w_sock
        except OSError:
            self._r = None
            self._w = None

    @property
    def wakeup_sock(self) -> socket.socket | None:
        return self._r

    def set(self) -> None:
        super().set()
        with self._sock_lock:
            if self._w is not None:
                try:
                    self._w.send(b"\x01")
                except OSError:
                    pass

    def clear(self) -> None:
        with self._sock_lock:
            if self._r is not None:
                while True:
                    try:
                        if not self._r.recv(1024):
                            break
                    except OSError:
                        break
        super().clear()

    def close(self) -> None:
        with self._sock_lock:
            for sock in (self._w, self._r):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
            self._w = None
            self._r = None


class _ThreadedHTTPServerMixin:
    """Multi-threaded localhost HTTP server with daemon threads and stat-keyed caching."""
    daemon_threads = True
    request_queue_size = 128

    def __init__(
        self,
        server_address: tuple[str, int],
        RequestHandlerClass: type[http.server.BaseHTTPRequestHandler],
        state_dir: str,
        assets_dir: str,
    ) -> None:
        if sys.platform == "win32":
            self.allow_reuse_address = False
        else:
            self.allow_reuse_address = True
        self.state_dir = os.path.abspath(state_dir)
        self.assets_dir = os.path.abspath(assets_dir)
        self.stop_event: threading.Event = _WakeupEvent()
        self.poll_hook: Callable[[], None] | None = None
        self._sse_waiters = 0
        self._sse_waiters_cond = threading.Condition()
        self._active_sse_sockets: set[socket.socket] = set()
        self._sse_watcher = _DirWatcherManager(lambda: self.state_dir)
        self._snapshot_lock = threading.Lock()
        self._snapshot_cache: _CachedSnapshot | None = None
        self._negative_snapshot_cache: _NegativeCacheEntry | None = None
        self._snapshot_gz_cache: tuple[bytes, bytes, str] | None = None
        self._asset_lock = threading.Lock()
        self._asset_cache: dict[tuple[str, str], _CachedAsset] = {}
        self._serve_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._serving = False
        self._serve_tid: int | None = None
        self._shutdown_requested = False
        self._wakeup_loop_active = False
        self._closed = False
        self._deferred_close = False
        self._sockets_closed = False
        self._is_shut_down = threading.Event()
        self._is_shut_down.set()
        super().__init__(server_address, RequestHandlerClass)

    def _subscribe_sse(self, notifier: _SseNotifier) -> bool:
        return self._sse_watcher.subscribe(notifier)

    def _unsubscribe_sse(self, notifier: _SseNotifier) -> None:
        self._sse_watcher.unsubscribe(notifier)

    def _is_sse_watcher_active(self) -> bool:
        return self._sse_watcher.is_active

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        """Handle requests until shutdown, waking immediately via stop_event.wakeup_sock."""
        stop_ev = getattr(self, "stop_event", None)
        with self._serve_lock:
            if self._closed or self._shutdown_requested or (stop_ev is not None and stop_ev.is_set()):
                self._shutdown_requested = False
                self._is_shut_down.set()
                return
            wakeup_sock = getattr(stop_ev, "wakeup_sock", None) if stop_ev is not None else None
            selector: selectors.BaseSelector | None = None
            if wakeup_sock is not None:
                try:
                    sel = selectors.DefaultSelector()
                    try:
                        sel.register(self, selectors.EVENT_READ, data="server")
                        sel.register(wakeup_sock, selectors.EVENT_READ, data="wakeup")
                    except BaseException:
                        sel.close()
                        raise
                    selector = sel
                except (OSError, ValueError):
                    if self._closed or self._shutdown_requested or (stop_ev is not None and stop_ev.is_set()):
                        self._shutdown_requested = False
                        self._is_shut_down.set()
                        return
                    selector = None
            self._serving = True
            self._serve_tid = threading.get_ident()
            self._wakeup_loop_active = selector is not None
            self._is_shut_down.clear()

        should_close_now = False
        try:
            if selector is None:
                super().serve_forever(poll_interval=poll_interval)
            else:
                with selector:
                    while not self._closed and not self._shutdown_requested and not (stop_ev is not None and stop_ev.is_set()):
                        try:
                            ready = selector.select(poll_interval)
                        except (OSError, ValueError):
                            if self._closed or self._shutdown_requested or (stop_ev is not None and stop_ev.is_set()):
                                break
                            raise
                        if self._closed or self._shutdown_requested or (stop_ev is not None and stop_ev.is_set()):
                            break
                        if ready:
                            for key, _ in ready:
                                if key.data == "server":
                                    if self._closed or self._shutdown_requested or (stop_ev is not None and stop_ev.is_set()):
                                        break
                                    self._handle_request_noblock()
                                elif key.data == "wakeup":
                                    if self._closed or self._shutdown_requested or (stop_ev is not None and stop_ev.is_set()):
                                        break
                                    # Only drain spurious bytes when not stopping; SSE handlers
                                    # share wakeup_sock and rely on it remaining readable on stop.
                                    try:
                                        wakeup_sock.recv(1024)
                                    except OSError:
                                        pass
                        self.service_actions()
        finally:
            with self._serve_lock:
                self._serving = False
                self._serve_tid = None
                self._wakeup_loop_active = False
                self._shutdown_requested = False
                self._is_shut_down.set()
                if self._deferred_close:
                    self._deferred_close = False
                    should_close_now = True
            if should_close_now:
                self._close_sockets_and_sse()

    def shutdown(self) -> None:
        """Stop serve_forever immediately without waiting for poll_interval."""
        stop_ev = getattr(self, "stop_event", None)
        with self._serve_lock:
            self._shutdown_requested = True
            wait_for_loop = self._serving
            call_base_shutdown = self._serving and not self._wakeup_loop_active
        if stop_ev is not None:
            stop_ev.set()
        watcher_mgr = getattr(self, "_sse_watcher", None)
        if watcher_mgr is not None:
            watcher_mgr._notify_all()
        if call_base_shutdown:
            super().shutdown()
        if wait_for_loop:
            self._is_shut_down.wait()

    def server_bind(self) -> None:
        if sys.platform == "win32":
            SO_EXCLUSIVEADDRUSE = getattr(socket, "SO_EXCLUSIVEADDRUSE", -5)
            self.socket.setsockopt(socket.SOL_SOCKET, SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def _close_sockets_and_sse(self) -> None:
        close_lock = getattr(self, "_close_lock", None)
        if close_lock is not None:
            close_lock.acquire()
        try:
            if getattr(self, "_sockets_closed", False):
                return
            self._sockets_closed = True
            stop_ev = getattr(self, "stop_event", None)
            if stop_ev is not None:
                stop_ev.set()
            watcher_mgr = getattr(self, "_sse_watcher", None)
            if watcher_mgr is not None:
                watcher_mgr._notify_all()
            waiters_cond = getattr(self, "_sse_waiters_cond", None)
            if waiters_cond is not None:
                with waiters_cond:
                    active_sockets = list(getattr(self, "_active_sse_sockets", ()))
                for sock in active_sockets:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except (OSError, AttributeError):
                        pass
                with waiters_cond:
                    deadline = time.monotonic() + 2.0
                    while getattr(self, "_sse_waiters", 0) > 0:
                        pending_sockets = list(getattr(self, "_active_sse_sockets", ()))
                        for sock in pending_sockets:
                            try:
                                sock.shutdown(socket.SHUT_RDWR)
                            except (OSError, AttributeError):
                                pass
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        waiters_cond.wait(timeout=min(remaining, 0.05))
                    if watcher_mgr is not None:
                        watcher_mgr.close()
                    close_fn = getattr(stop_ev, "close", None)
                    if callable(close_fn):
                        close_fn()
            else:
                if watcher_mgr is not None:
                    watcher_mgr.close()
                if stop_ev is not None:
                    close_fn = getattr(stop_ev, "close", None)
                    if callable(close_fn):
                        close_fn()
            super().server_close()
        finally:
            if close_lock is not None:
                close_lock.release()

    def server_close(self) -> None:
        serve_lock = getattr(self, "_serve_lock", None)
        stop_ev = getattr(self, "stop_event", None)
        if serve_lock is None:
            self._close_sockets_and_sse()
            return

        defer_to_wakeup_loop = False
        mark_base_shutdown = False
        with serve_lock:
            self._closed = True
            self._shutdown_requested = True
            loop_active = self._serving
            wakeup_active = self._wakeup_loop_active
            on_serving_thread = loop_active and threading.get_ident() == self._serve_tid
            if on_serving_thread:
                if wakeup_active:
                    self._deferred_close = True
                    defer_to_wakeup_loop = True
                else:
                    # Fallback super().serve_forever() on the serving thread (e.g.
                    # called from service_actions()): tell BaseServer to exit its
                    # loop and close sockets immediately without deadlocking.
                    mark_base_shutdown = True
            call_base_shutdown = loop_active and not wakeup_active and not on_serving_thread
        if stop_ev is not None:
            stop_ev.set()
        watcher_mgr = getattr(self, "_sse_watcher", None)
        if watcher_mgr is not None:
            watcher_mgr._notify_all()
        if mark_base_shutdown:
            self._BaseServer__shutdown_request = True
        if call_base_shutdown:
            super().shutdown()
        if defer_to_wakeup_loop:
            return
        if loop_active and not on_serving_thread:
            self._is_shut_down.wait()
        self._close_sockets_and_sse()

    def _lstat_regular_snapshot(self, canonical_path: str) -> _FileKey:
        st = os.lstat(canonical_path)
        if stat.S_ISLNK(st.st_mode):
            raise PermissionError("Symlinked canonical state is forbidden")
        if not stat.S_ISREG(st.st_mode):
            raise PlanValidationError("Plan state corrupted or unreadable")
        return _stat_key(st)

    def get_published_snapshot(self) -> _CachedSnapshot:
        """Reuse a validated snapshot or POSIX corrupt-file validation error while file identity is unchanged."""
        canonical_path = os.path.join(self.state_dir, "live_plan.json")
        if sys.platform != "win32":
            cached = self._snapshot_cache
            neg_cached = self._negative_snapshot_cache
            if (cached is not None and cached.path == canonical_path) or (
                neg_cached is not None and neg_cached[0] == canonical_path
            ):
                try:
                    fast_meta = self._lstat_regular_snapshot(canonical_path)
                except (PlanValidationError, OSError):
                    fast_meta = None
                if fast_meta is not None:
                    if cached is not None and cached.path == canonical_path and cached.stat_key == (fast_meta, None):
                        return cached
                    if (
                        neg_cached is not None
                        and neg_cached[0] == canonical_path
                        and neg_cached[1] == fast_meta
                        and neg_cached[2] == "validation_error"
                    ):
                        raise PlanValidationError(neg_cached[3])

        with self._snapshot_lock:
            metadata: _FileKey | None = None
            parsed = False
            neg_hit_msg: str | None = None
            try:
                metadata = self._lstat_regular_snapshot(canonical_path)
                # Windows ctime may be creation time. Fingerprint and validate the
                # same bounded read, even if a restore is rolled back mid-request.
                raw = None
                digest = None
                if sys.platform == "win32":
                    raw = _read_bounded_bytes(canonical_path, reject_symlink=True)
                    digest = hashlib.sha256(raw).digest()
                key = metadata, digest
                cached = self._snapshot_cache
                if cached is not None and cached.path == canonical_path and cached.stat_key == key:
                    return cached
                if sys.platform != "win32":
                    neg_cached = self._negative_snapshot_cache
                    if (
                        neg_cached is not None
                        and neg_cached[0] == canonical_path
                        and neg_cached[1] == metadata
                        and neg_cached[2] == "validation_error"
                    ):
                        neg_hit_msg = neg_cached[3]
                if neg_hit_msg is None:
                    parsed = True
                    if raw is None:
                        raw = _read_bounded_bytes(canonical_path, reject_symlink=True)
                    data, content = validate_published_snapshot(_decode_json(raw))
                    snapshot = _build_cached_snapshot(canonical_path, key, data, content)
                    stable = self._lstat_regular_snapshot(canonical_path) == metadata
            except PlanValidationError as exc:
                self._snapshot_cache = None
                self._snapshot_gz_cache = None
                neg_entry: _NegativeCacheEntry | None = None
                if parsed and sys.platform != "win32" and metadata is not None:
                    try:
                        after_meta = self._lstat_regular_snapshot(canonical_path)
                    except (PlanValidationError, OSError):
                        after_meta = None
                    if (
                        after_meta is not None
                        and after_meta == metadata
                        and not _is_racy_stat(after_meta, time.time_ns())
                    ):
                        neg_entry = (canonical_path, metadata, "validation_error", str(exc))
                self._negative_snapshot_cache = neg_entry
                raise
            except OSError:
                self._snapshot_cache = None
                self._snapshot_gz_cache = None
                self._negative_snapshot_cache = None
                raise

            if neg_hit_msg is not None:
                raise PlanValidationError(neg_hit_msg)

            self._negative_snapshot_cache = None
            self._snapshot_cache = snapshot if stable else None
            if self._snapshot_gz_cache is not None and self._snapshot_gz_cache[0] != snapshot.content_sha256:
                self._snapshot_gz_cache = None
            return snapshot

    def get_snapshot_gzip(self, snapshot: _CachedSnapshot) -> tuple[bytes, str]:
        """Lazily compress with deterministic mtime=0 and return (gz_bytes, strong_etag)."""
        gz_entry = self._snapshot_gz_cache
        if gz_entry is not None and gz_entry[0] == snapshot.content_sha256:
            return gz_entry[1], gz_entry[2]
        with self._snapshot_lock:
            gz_entry = self._snapshot_gz_cache
            if gz_entry is not None and gz_entry[0] == snapshot.content_sha256:
                return gz_entry[1], gz_entry[2]
            gz_bytes = _gzip_deterministic(snapshot.content)
            etag_gzip = _strong_etag(gz_bytes)
            self._snapshot_gz_cache = (snapshot.content_sha256, gz_bytes, etag_gzip)
            return gz_bytes, etag_gzip

    def get_cached_asset(
        self,
        file_path: str,
        resolved_path: str,
        st: os.stat_result,
    ) -> _CachedAsset:
        """Return stat-validated static asset bytes, gzip representation, and strong ETags."""
        cache_key = (file_path, resolved_path)
        skey = _stat_key(st)
        cached = self._asset_cache.get(cache_key)
        if sys.platform != "win32" and cached is not None and cached.stat_key == skey:
            return cached

        with self._asset_lock:
            cached = self._asset_cache.get(cache_key)
            if sys.platform != "win32" and cached is not None and cached.stat_key == skey:
                return cached

            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(file_path, flags)
            except OSError as exc:
                if exc.errno == errno.ELOOP or os.path.islink(file_path):
                    raise PermissionError("Symlinked asset is forbidden") from exc
                raise
            with os.fdopen(fd, "rb") as stream:
                if not os.path.samestat(st, os.fstat(stream.fileno())):
                    raise OSError("Asset changed while opening")
                content = stream.read()
            if cached is not None and cached.stat_key == skey and cached.content == content:
                return cached

            etag_identity = _strong_etag(content)
            if len(content) >= _MIN_GZIP_BYTES:
                gz_content: bytes | None = _gzip_deterministic(content)
                etag_gzip: str | None = _strong_etag(gz_content)
            else:
                gz_content = None
                etag_gzip = None
            asset = _CachedAsset(
                stat_key=skey,
                content=content,
                gz_content=gz_content,
                etag_identity=etag_identity,
                etag_gzip=etag_gzip,
            )
            try:
                st_after = os.lstat(file_path)
            except OSError:
                st_after = None
            if (
                st_after is not None
                and not stat.S_ISLNK(st_after.st_mode)
                and stat.S_ISREG(st_after.st_mode)
                and _stat_key(st_after) == skey
            ):
                if len(self._asset_cache) >= 16:
                    self._asset_cache.clear()
                self._asset_cache[cache_key] = asset
            return asset

class _LivePlanRequestHandlerMixin:
    """Strict localhost request handler serving dashboard assets and live SSE plan events."""
    server_version = "LivePlanDashboard/2.0"
    protocol_version = "HTTP/1.1"
    timeout = 15.0
    disable_nagle_algorithm = True

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def handle(self) -> None:
        self.close_connection = True
        self.handle_one_request()
        while not self.close_connection and not self.server.stop_event.is_set():
            self.handle_one_request()

    def handle_one_request(self) -> None:
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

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

    def _send_security_headers(self, content_type: str, cache_control: str = _NO_STORE_CACHE_CONTROL) -> None:
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache_control)
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none';"
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")

    def _validate_request_framing(self) -> bool:
        """Prevent HTTP/1.1 keep-alive desync when GET/HEAD carries framing headers (RFC 9112 §6.3/§9.3)."""
        if self.headers.get_all("Transfer-Encoding"):
            self.send_error(400, "Bad Request: Transfer-Encoding is not supported on GET/HEAD")
            return False

        cl_headers = self.headers.get_all("Content-Length")
        if not cl_headers:
            return True

        parsed_lengths: set[int] = set()
        for raw_header in cl_headers:
            for token in raw_header.split(","):
                stripped = token.strip()
                if not stripped or not stripped.isascii() or not stripped.isdigit():
                    self.send_error(400, "Bad Request: Invalid Content-Length header")
                    return False
                parsed_lengths.add(int(stripped))

        if len(parsed_lengths) != 1:
            self.send_error(400, "Bad Request: Conflicting Content-Length headers")
            return False

        if next(iter(parsed_lengths)) > 0:
            self.close_connection = True
        return True

    def do_HEAD(self) -> None:
        if not self._validate_host() or not self._validate_origin() or not self._validate_request_framing():
            return
        self._route_request(send_body=False)

    def do_GET(self) -> None:
        if not self._validate_host() or not self._validate_origin() or not self._validate_request_framing():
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
            self._serve_asset("index.html", "text/html; charset=utf-8", send_body, _NO_STORE_CACHE_CONTROL)
        elif path == "/style.css":
            self._serve_asset("style.css", "text/css; charset=utf-8", send_body, _STATIC_ASSET_CACHE_CONTROL)
        elif path == "/app.js":
            self._serve_asset("app.js", "application/javascript; charset=utf-8", send_body, _STATIC_ASSET_CACHE_CONTROL)
        elif path == "/api/plan":
            self._serve_api_plan(send_body)
        elif path == "/events":
            self._serve_events(send_body)
        else:
            self.send_error(404, "Not Found")

    def _send_not_acceptable(self, send_body: bool) -> None:
        body = b"Not Acceptable: No supported Content-Encoding matches Accept-Encoding\n"
        self.send_response(406, "Not Acceptable")
        self._send_security_headers("text/plain; charset=utf-8", _NO_STORE_CACHE_CONTROL)
        self.send_header("Vary", "Accept-Encoding")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if send_body:
            self.wfile.write(body)

    def _send_negotiated_response(
        self,
        *,
        content_type: str,
        cache_control: str,
        etag: str,
        use_gzip: bool,
        get_body: Callable[[], bytes],
        send_body: bool,
    ) -> None:
        if _if_none_match_matches(self.headers.get("If-None-Match"), etag):
            self.send_response(304)
            self._send_security_headers(content_type, cache_control)
            self.send_header("ETag", etag)
            self.send_header("Vary", "Accept-Encoding")
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            return

        body = get_body()
        self.send_response(200)
        self._send_security_headers(content_type, cache_control)
        self.send_header("ETag", etag)
        self.send_header("Vary", "Accept-Encoding")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if send_body:
            self.wfile.write(body)

    def _serve_asset(
        self,
        filename: str,
        content_type: str,
        send_body: bool,
        cache_control: str = _STATIC_ASSET_CACHE_CONTROL,
    ) -> None:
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

        try:
            st = os.lstat(file_path)
        except FileNotFoundError:
            self.send_error(404, f"Asset '{filename}' not found")
            return
        except OSError:
            self.send_error(500, f"Error reading asset '{filename}'")
            return

        if stat.S_ISLNK(st.st_mode):
            self.send_error(403, "Forbidden")
            return
        if not stat.S_ISREG(st.st_mode):
            self.send_error(404, f"Asset '{filename}' not found")
            return

        try:
            asset = self.server.get_cached_asset(file_path, resolved_path, st)
        except PermissionError:
            self.send_error(403, "Forbidden")
            return
        except FileNotFoundError:
            self.send_error(404, f"Asset '{filename}' not found")
            return
        except OSError:
            self.send_error(500, f"Error reading asset '{filename}'")
            return

        selected = _negotiate_encoding(
            self.headers.get_all("Accept-Encoding"),
            gzip_available=asset.gz_content is not None,
        )
        if selected is None:
            self._send_not_acceptable(send_body)
            return

        use_gzip = selected == "gzip" and asset.gz_content is not None and asset.etag_gzip is not None
        etag = asset.etag_gzip if use_gzip else asset.etag_identity
        body = asset.gz_content if use_gzip else asset.content
        assert etag is not None and body is not None
        self._send_negotiated_response(
            content_type=content_type,
            cache_control=cache_control,
            etag=etag,
            use_gzip=use_gzip,
            get_body=lambda: body,
            send_body=send_body,
        )

    def _serve_api_plan(self, send_body: bool) -> None:
        try:
            snapshot = self.server.get_published_snapshot()
        except FileNotFoundError:
            self.send_error(404, "No published plan found")
            return
        except PermissionError:
            self.send_error(403, "Forbidden")
            return
        except (PlanValidationError, OSError):
            self.send_error(500, "Plan state corrupted or unreadable")
            return

        gzip_available = len(snapshot.content) >= _MIN_GZIP_BYTES
        selected = _negotiate_encoding(
            self.headers.get_all("Accept-Encoding"),
            gzip_available=gzip_available,
        )
        if selected is None:
            self._send_not_acceptable(send_body)
            return

        use_gzip = selected == "gzip"
        if use_gzip:
            gz_bytes, etag = self.server.get_snapshot_gzip(snapshot)
            body = gz_bytes
        else:
            etag = snapshot.etag_identity
            body = snapshot.content

        self._send_negotiated_response(
            content_type="application/json; charset=utf-8",
            cache_control=_NO_STORE_CACHE_CONTROL,
            etag=etag,
            use_gzip=use_gzip,
            get_body=lambda: body,
            send_body=send_body,
        )

    def _peek_client_status(self) -> str:
        """Classify client socket readability: 'closed', 'eof', 'data', or 'alive'."""
        sock = self.connection
        dontwait = getattr(socket, "MSG_DONTWAIT", 0)
        peek_flags = socket.MSG_PEEK | dontwait
        need_restore = not hasattr(socket, "MSG_DONTWAIT")
        old_timeout = None
        try:
            if need_restore:
                old_timeout = sock.gettimeout()
                sock.settimeout(0.0)
            data = sock.recv(1, peek_flags)
        except (BlockingIOError, TimeoutError):
            return "alive"
        except OSError:
            return "closed"
        finally:
            if need_restore:
                try:
                    sock.settimeout(old_timeout)
                except OSError:
                    pass
        if data == b"":
            return "eof"

        try:
            if need_restore:
                old_timeout = sock.gettimeout()
                sock.settimeout(0.0)
            drained = sock.recv(4096, dontwait)
            if drained == b"":
                return "eof"
        except (BlockingIOError, TimeoutError):
            return "alive"
        except OSError:
            return "closed"
        finally:
            if need_restore:
                try:
                    sock.settimeout(old_timeout)
                except OSError:
                    pass
        return "data"

    def _socket_has_error(self) -> bool:
        try:
            return self.connection.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) != 0
        except OSError:
            return True

    def _probe_peer_alive_after_eof(self) -> bool:
        """Distinguish TCP half-close (read side open) from full close (RST on write probe)."""
        try:
            self.wfile.write(_SSE_PROBE_FRAME)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
            return False
        for delay_s in (0.005, 0.02):
            if self.server.stop_event.wait(delay_s):
                return False
            if self._socket_has_error():
                return False
        return True

    def _wait_for_poll_or_disconnect(
        self,
        timeout: float,
        selector: selectors.BaseSelector | None,
        has_wakeup: bool,
        client_read_eof: bool,
        fs_notifier: _SseNotifier | None = None,
    ) -> tuple[bool, bool, bool]:
        """Wait up to timeout seconds, or wake immediately on filesystem/shutdown/disconnect events.

        Returns (should_continue, client_read_eof, sent_probe).
        Exits immediately on peer RST/close or server stop; keeps streaming on genuine TCP half-close.
        """
        if self.server.stop_event.is_set():
            return False, client_read_eof, False
        if client_read_eof and self._socket_has_error():
            return False, True, False
        if selector is None:
            return not self.server.stop_event.wait(timeout), client_read_eof, False

        deadline = time.monotonic() + timeout
        drained_unexpected = False
        sent_probe = False
        while not self.server.stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if client_read_eof and self._socket_has_error():
                    return False, True, sent_probe
                return True, client_read_eof, sent_probe
            if client_read_eof and not has_wakeup and fs_notifier is None:
                if self.server.stop_event.wait(remaining):
                    return False, True, sent_probe
                if self._socket_has_error():
                    return False, True, sent_probe
                return True, True, sent_probe
            wait_s = remaining if has_wakeup else min(remaining, 0.05)
            try:
                ready = selector.select(timeout=wait_s)
            except (OSError, ValueError):
                return not self.server.stop_event.is_set(), client_read_eof, sent_probe
            if not ready:
                continue
            fs_woken = False
            client_broke = False
            for key, _ in ready:
                if key.data == "wakeup":
                    if self.server.stop_event.is_set():
                        return False, client_read_eof, sent_probe
                    if self.server.stop_event.wait(min(0.05, max(0.0, deadline - time.monotonic()))):
                        return False, client_read_eof, sent_probe
                    break
                if key.data == "client":
                    status = self._peek_client_status()
                    if status == "closed":
                        return False, client_read_eof, sent_probe
                    if status == "eof":
                        try:
                            selector.unregister(self.connection)
                        except (KeyError, ValueError, OSError):
                            pass
                        client_read_eof = True
                        sent_probe = True
                        if not self._probe_peer_alive_after_eof():
                            return False, True, True
                        deadline = min(deadline, time.monotonic() + _SSE_HALF_CLOSED_PROBE_INTERVAL_S)
                        client_broke = True
                        continue
                    if status == "data":
                        if drained_unexpected:
                            if self.server.stop_event.wait(min(0.05, max(0.0, deadline - time.monotonic()))):
                                return False, client_read_eof, sent_probe
                        else:
                            drained_unexpected = True
                elif key.data == "fs":
                    if fs_notifier is not None:
                        fs_notifier.drain()
                    fs_woken = True
            if fs_woken:
                if self.server.stop_event.is_set():
                    return False, client_read_eof, sent_probe
                if client_read_eof and self._socket_has_error():
                    return False, True, sent_probe
                return True, client_read_eof, sent_probe
            if client_broke:
                continue
        return False, client_read_eof, sent_probe

    def _serve_events(self, send_body: bool) -> None:
        if _negotiate_encoding(self.headers.get_all("Accept-Encoding"), gzip_available=False) is None:
            self.close_connection = True
            self._send_not_acceptable(send_body)
            return

        if not send_body:
            self.send_response(200)
            self._send_security_headers("text/event-stream", "no-cache, no-transform")
            self.send_header("Vary", "Accept-Encoding")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return

        self.close_connection = True
        selector: selectors.BaseSelector | None = None
        has_wakeup = False
        fs_notifier: _SseNotifier | None = None
        subscribed_fs = False
        has_fs_watch = False
        registered_waiter = False
        try:
            with self.server._sse_waiters_cond:
                if self.server.stop_event.is_set():
                    return
                wakeup_sock = getattr(self.server.stop_event, "wakeup_sock", None)
                self.server._sse_waiters += 1
                self.server._active_sse_sockets.add(self.connection)
                registered_waiter = True

            self.send_response(200)
            self._send_security_headers("text/event-stream", "no-cache, no-transform")
            self.send_header("Vary", "Accept-Encoding")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True

            try:
                self.connection.settimeout(30.0)
            except OSError:
                pass

            raw_last_event_id = self.headers.get("Last-Event-ID")
            pending_last_event_id = raw_last_event_id.strip() if raw_last_event_id else None
            last_sent_bytes: bytes | None = None
            state_unavailable = False
            client_read_eof = False
            now = time.monotonic()
            last_heartbeat = now
            last_write_at = now

            self.wfile.write(_SSE_RETRY_FRAME)
            self.wfile.flush()

            try:
                sel = selectors.DefaultSelector()
                sel.register(self.connection, selectors.EVENT_READ, data="client")
                if wakeup_sock is not None:
                    try:
                        sel.register(wakeup_sock, selectors.EVENT_READ, data="wakeup")
                        has_wakeup = True
                    except (OSError, ValueError):
                        has_wakeup = False
                selector = sel
            except (OSError, ValueError):
                selector = None

            # Register directory watcher BEFORE initial snapshot read so no publish()
            # racing with startup can ever be missed.
            if selector is not None and sys.platform != "win32" and self.server.poll_hook is None:
                try:
                    notifier = _SseNotifier()
                except OSError:
                    notifier = None
                if notifier is not None:
                    fs_notifier = notifier
                    try:
                        subscribed_fs = self.server._subscribe_sse(notifier)
                    except Exception:
                        subscribed_fs = False
                    if subscribed_fs:
                        read_fd = notifier.fileno_read
                        if read_fd is not None:
                            try:
                                selector.register(read_fd, selectors.EVENT_READ, data="fs")
                                has_fs_watch = True
                            except (OSError, ValueError):
                                has_fs_watch = False
                    if not has_fs_watch:
                        if subscribed_fs:
                            self.server._unsubscribe_sse(notifier)
                            subscribed_fs = False
                        notifier.close()
                        fs_notifier = None

            while not self.server.stop_event.is_set():
                if self.server.poll_hook is not None:
                    try:
                        self.server.poll_hook()
                    except Exception:
                        pass

                try:
                    snapshot = self.server.get_published_snapshot()
                except (PlanValidationError, OSError):
                    pending_last_event_id = None
                    if not state_unavailable:
                        self.wfile.write(_STATE_ERROR_FRAME)
                        self.wfile.flush()
                        last_write_at = time.monotonic()
                        state_unavailable = True
                else:
                    resume_id = pending_last_event_id
                    pending_last_event_id = None
                    if resume_id == snapshot.event_id:
                        last_sent_bytes = snapshot.content
                    elif state_unavailable or snapshot.content != last_sent_bytes:
                        self.wfile.write(snapshot.sse_frame)
                        self.wfile.flush()
                        last_write_at = time.monotonic()
                        last_sent_bytes = snapshot.content
                        state_unavailable = False

                now = time.monotonic()
                if now - last_heartbeat >= _SSE_HEARTBEAT_INTERVAL_S:
                    self.wfile.write(_SSE_HEARTBEAT_FRAME)
                    self.wfile.flush()
                    last_heartbeat = now
                    last_write_at = now
                elif client_read_eof and now - last_write_at >= _SSE_HALF_CLOSED_PROBE_INTERVAL_S:
                    self.wfile.write(_SSE_PROBE_FRAME)
                    self.wfile.flush()
                    last_write_at = now

                use_event_push = (
                    self.server.poll_hook is None
                    and has_fs_watch
                    and fs_notifier is not None
                    and self.server._is_sse_watcher_active()
                )
                if use_event_push:
                    wait_timeout = max(0.0, _SSE_HEARTBEAT_INTERVAL_S - (now - last_heartbeat))
                    if client_read_eof:
                        probe_wait = max(0.0, _SSE_HALF_CLOSED_PROBE_INTERVAL_S - (now - last_write_at))
                        wait_timeout = min(wait_timeout, probe_wait)
                else:
                    wait_timeout = _SSE_POLL_INTERVAL_S

                should_continue, client_read_eof, sent_probe = self._wait_for_poll_or_disconnect(
                    wait_timeout,
                    selector,
                    has_wakeup,
                    client_read_eof,
                    fs_notifier if has_fs_watch else None,
                )
                if sent_probe:
                    last_write_at = time.monotonic()
                if not should_continue:
                    break
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
            pass
        finally:
            if selector is not None:
                try:
                    selector.close()
                except OSError:
                    pass
            if fs_notifier is not None:
                if subscribed_fs:
                    self.server._unsubscribe_sse(fs_notifier)
                fs_notifier.close()
            if registered_waiter:
                with self.server._sse_waiters_cond:
                    self.server._active_sse_sockets.discard(self.connection)
                    self.server._sse_waiters -= 1
                    if self.server._sse_waiters == 0:
                        self.server._sse_waiters_cond.notify_all()

def _load_server() -> None:
    """Lazily import http.server/socketserver and construct HTTP server/handler classes."""
    global _SERVER_LOADED
    if _SERVER_LOADED:
        return
    with _LAZY_LOAD_LOCK:
        if _SERVER_LOADED:
            return
        _load_core()
        _ensure_stdlib("gzip", "hashlib", "http", "select", "selectors", "socket", "socketserver", "struct", "urllib")

        class ThreadedHTTPServer(_ThreadedHTTPServerMixin, socketserver.ThreadingMixIn, http.server.HTTPServer):
            """Multi-threaded localhost HTTP server with daemon threads and stat-keyed caching."""

        class LivePlanRequestHandler(_LivePlanRequestHandlerMixin, http.server.BaseHTTPRequestHandler):
            """Strict localhost request handler serving dashboard assets and live SSE plan events."""

        ThreadedHTTPServer.__qualname__ = "ThreadedHTTPServer"
        LivePlanRequestHandler.__qualname__ = "LivePlanRequestHandler"
        g = globals()
        g.setdefault("ThreadedHTTPServer", ThreadedHTTPServer)
        g.setdefault("LivePlanRequestHandler", LivePlanRequestHandler)
        _SERVER_LOADED = True


def serve(
    state_dir: str,
    port: int,
    ready_file: str,
    assets_dir: str | None = None,
    stop_event: threading.Event | None = None,
) -> None:
    """Start the localhost server and write ready-file upon successful bind."""
    _load_server()
    _ensure_stdlib("json", "secrets")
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
        _load_core()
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
        _load_core()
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
        _load_server()
        try:
            serve(args.state_dir, args.port, args.ready_file, args.assets_dir)
        except Exception as e:
            sys.stderr.write(f"Server error: {e}\n")
            sys.exit(1)


def __getattr__(name: str) -> Any:
    if name in _CORE_EXPORTS:
        _load_core()
        return globals()[name]
    if name in _SERVER_EXPORTS:
        _load_server()
        return globals()[name]
    if name in _LAZY_STDLIB_EXPORTS:
        _ensure_stdlib(name)
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | _CORE_EXPORTS | _SERVER_EXPORTS | _LAZY_STDLIB_EXPORTS)


if __name__ == "__main__":
    main()
