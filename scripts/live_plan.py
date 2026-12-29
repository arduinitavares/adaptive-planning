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
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import gzip
import hashlib
import http.server
import json
import os
import secrets
import selectors
import shutil
import socket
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

    def __init__(self, lock_path: str, timeout: float = 10.0, poll_interval: float = 0.05) -> None:
        self.lock_path = os.path.abspath(lock_path)
        self.timeout = timeout
        self.poll_interval = poll_interval
        self._fd: int | None = None
        with FileLock._meta_lock:
            if self.lock_path not in FileLock._path_locks:
                FileLock._path_locks[self.lock_path] = threading.RLock()
            self._thread_lock = FileLock._path_locks[self.lock_path]
        self._thread_acquired = False

    def __enter__(self) -> FileLock:
        start_time = time.time()
        acquired = self._thread_lock.acquire(timeout=self.timeout)
        if not acquired:
            raise TimeoutError(f"Could not acquire thread lock on {self.lock_path} within {self.timeout}s")
        self._thread_acquired = True

        remaining = self.timeout - (time.time() - start_time)
        if remaining <= 0:
            self._thread_lock.release()
            self._thread_acquired = False
            raise TimeoutError(f"Lock timeout expired before acquiring OS lock on {self.lock_path}")

        while True:
            try:
                self._fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR)
                if sys.platform == "win32":
                    import msvcrt
                    try:
                        if os.fstat(self._fd).st_size < 1:
                            os.write(self._fd, b"\x00")
                            os.fsync(self._fd)
                    except OSError:
                        pass
                    os.lseek(self._fd, 0, os.SEEK_SET)
                    msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except (BlockingIOError, OSError, PermissionError) as e:
                if self._fd is not None:
                    try:
                        os.close(self._fd)
                    except OSError:
                        pass
                    self._fd = None
                if time.time() - start_time >= self.timeout:
                    if self._thread_acquired:
                        self._thread_lock.release()
                        self._thread_acquired = False
                    raise TimeoutError(f"Could not acquire lock on {self.lock_path} within {self.timeout}s") from e
                time.sleep(self.poll_interval)

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        try:
            if self._fd is not None:
                try:
                    if sys.platform == "win32":
                        import msvcrt
                        try:
                            os.lseek(self._fd, 0, os.SEEK_SET)
                            msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
                        except OSError:
                            pass
                    else:
                        import fcntl
                        try:
                            fcntl.flock(self._fd, fcntl.LOCK_UN)
                        except OSError:
                            pass
                    os.close(self._fd)
                except OSError:
                    pass
                finally:
                    self._fd = None
        finally:
            if self._thread_acquired:
                self._thread_lock.release()
                self._thread_acquired = False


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


_STATE_ERROR_FRAME = (
    b'event: state-error\n'
    b'data: {"message":"Published plan unavailable or invalid; retaining last valid snapshot."}\n\n'
)
_SSE_RETRY_FRAME = b"retry: 500\n\n"
_SSE_HEARTBEAT_FRAME = b": heartbeat\n\n"
_SSE_PROBE_FRAME = b":\n\n"
_SSE_POLL_INTERVAL_S = 0.5
_SSE_HEARTBEAT_INTERVAL_S = 15.0
_SSE_HALF_CLOSED_PROBE_INTERVAL_S = 2.0
_NO_STORE_CACHE_CONTROL = "no-store, no-cache, must-revalidate"
_STATIC_ASSET_CACHE_CONTROL = "no-cache"
_MIN_GZIP_BYTES = 256


def _stat_key(st: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, st.st_ctime_ns, st.st_mode)


def _strong_etag(payload: bytes) -> str:
    return f'"{hashlib.sha256(payload).hexdigest()[:32]}"'


def _gzip_deterministic(payload: bytes) -> bytes:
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


@dataclass(frozen=True, slots=True)
class _CachedSnapshot:
    path: str
    stat_key: tuple[int, int, int, int, int, int]
    data: dict[str, Any]
    content: bytes
    content_sha256: bytes
    revision: int
    event_id: str
    sse_frame: bytes
    etag_identity: str


@dataclass(frozen=True, slots=True)
class _CachedAsset:
    stat_key: tuple[int, int, int, int, int, int]
    content: bytes
    gz_content: bytes | None
    etag_identity: str
    etag_gzip: str | None


def _build_cached_snapshot(
    canonical_path: str,
    stat_key: tuple[int, int, int, int, int, int],
    data: dict[str, Any],
    content: bytes,
) -> _CachedSnapshot:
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


class _WakeupEvent(threading.Event):
    """threading.Event backed by a non-blocking socketpair for instant selector wakeup."""

    def __init__(self) -> None:
        super().__init__()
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


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """Multi-threaded localhost HTTP server with daemon threads and stat-keyed caching."""
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, server_address: tuple[str, int], RequestHandlerClass: type[http.server.BaseHTTPRequestHandler], state_dir: str, assets_dir: str) -> None:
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
        self._snapshot_lock = threading.Lock()
        self._snapshot_cache: _CachedSnapshot | None = None
        self._snapshot_gz_cache: tuple[bytes, bytes, str] | None = None
        self._last_observed_event_id: str | None = None
        self._tainted_event_ids: set[str] = set()
        self._taint_all_resumes = False
        self._asset_lock = threading.Lock()
        self._asset_cache: dict[tuple[str, str], _CachedAsset] = {}
        super().__init__(server_address, RequestHandlerClass)

    def server_bind(self) -> None:
        if sys.platform == "win32":
            SO_EXCLUSIVEADDRUSE = getattr(socket, "SO_EXCLUSIVEADDRUSE", -5)
            self.socket.setsockopt(socket.SOL_SOCKET, SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def server_close(self) -> None:
        stop_ev = getattr(self, "stop_event", None)
        if stop_ev is not None:
            stop_ev.set()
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
                close_fn = getattr(stop_ev, "close", None)
                if callable(close_fn):
                    close_fn()
        elif stop_ev is not None:
            close_fn = getattr(stop_ev, "close", None)
            if callable(close_fn):
                close_fn()
        super().server_close()

    def _taint_event_id_locked(self, event_id: str) -> None:
        if len(self._tainted_event_ids) >= 1024:
            self._taint_all_resumes = True
        else:
            self._tainted_event_ids.add(event_id)

    def _record_snapshot_error_locked(self) -> None:
        if self._last_observed_event_id is not None:
            self._taint_event_id_locked(self._last_observed_event_id)

    def taint_sse_event_id(self, event_id: str) -> None:
        """Prevent Last-Event-ID skipping for a snapshot that experienced state-error."""
        with self._snapshot_lock:
            self._taint_event_id_locked(event_id)

    def _lstat_regular_snapshot(self, canonical_path: str) -> tuple[int, int, int, int, int, int]:
        st = os.lstat(canonical_path)
        if stat.S_ISLNK(st.st_mode):
            raise PermissionError("Symlinked canonical state is forbidden")
        if not stat.S_ISREG(st.st_mode):
            raise PlanValidationError("Plan state corrupted or unreadable")
        return _stat_key(st)

    def get_published_snapshot(self) -> _CachedSnapshot:
        """Return a shared immutable validated snapshot keyed by os.lstat metadata."""
        canonical_path = os.path.join(self.state_dir, "live_plan.json")
        try:
            key = self._lstat_regular_snapshot(canonical_path)
        except (PlanValidationError, OSError):
            with self._snapshot_lock:
                self._snapshot_cache = None
                self._snapshot_gz_cache = None
                self._record_snapshot_error_locked()
            raise

        cached = self._snapshot_cache
        if cached is not None and cached.path == canonical_path and cached.stat_key == key:
            return cached

        with self._snapshot_lock:
            try:
                key_now = self._lstat_regular_snapshot(canonical_path)
            except (PlanValidationError, OSError):
                self._snapshot_cache = None
                self._snapshot_gz_cache = None
                self._record_snapshot_error_locked()
                raise

            cached = self._snapshot_cache
            if cached is not None and cached.path == canonical_path and cached.stat_key == key_now:
                return cached

            try:
                data, content = read_published_snapshot(canonical_path)
            except (PlanValidationError, OSError):
                self._snapshot_cache = None
                self._snapshot_gz_cache = None
                self._record_snapshot_error_locked()
                raise

            snapshot = _build_cached_snapshot(canonical_path, key_now, data, content)
            try:
                key_after = self._lstat_regular_snapshot(canonical_path)
            except PermissionError:
                self._snapshot_cache = None
                self._snapshot_gz_cache = None
                self._record_snapshot_error_locked()
                raise
            except (PlanValidationError, OSError):
                key_after = None

            if key_after == key_now:
                self._snapshot_cache = snapshot
            else:
                self._snapshot_cache = None
            if self._snapshot_gz_cache is not None and self._snapshot_gz_cache[0] != snapshot.content_sha256:
                self._snapshot_gz_cache = None
            self._last_observed_event_id = snapshot.event_id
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

    def can_skip_sse_initial(self, last_event_id: str, snapshot: _CachedSnapshot) -> bool:
        """Return True iff Last-Event-ID matches this snapshot's content-digest ID without error taint."""
        with self._snapshot_lock:
            if self._taint_all_resumes:
                return False
            return (
                last_event_id == snapshot.event_id
                and snapshot.event_id not in self._tainted_event_ids
            )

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
        if cached is not None and cached.stat_key == skey:
            return cached

        with self._asset_lock:
            cached = self._asset_cache.get(cache_key)
            if cached is not None and cached.stat_key == skey:
                return cached

            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(file_path, flags)
            except OSError as exc:
                if exc.errno == errno.ELOOP or os.path.islink(file_path):
                    raise PermissionError("Symlinked asset is forbidden") from exc
                raise
            with os.fdopen(fd, "rb") as stream:
                content = stream.read()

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


class LivePlanRequestHandler(http.server.BaseHTTPRequestHandler):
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
    ) -> tuple[bool, bool, bool]:
        """Wait up to timeout seconds.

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
            if client_read_eof and not has_wakeup:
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
            for key, _ in ready:
                if key.data == "wakeup":
                    if self.server.stop_event.is_set():
                        return False, client_read_eof, sent_probe
                    return not self.server.stop_event.wait(max(0.0, deadline - time.monotonic())), client_read_eof, sent_probe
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
                        break
                    if status == "data":
                        if drained_unexpected:
                            return not self.server.stop_event.wait(max(0.0, deadline - time.monotonic())), client_read_eof, sent_probe
                        drained_unexpected = True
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
            last_sent_event_id: str | None = None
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

            while not self.server.stop_event.is_set():
                if self.server.poll_hook is not None:
                    try:
                        self.server.poll_hook()
                    except Exception:
                        pass

                try:
                    snapshot = self.server.get_published_snapshot()
                except (PlanValidationError, OSError):
                    if pending_last_event_id is not None:
                        self.server.taint_sse_event_id(pending_last_event_id)
                        pending_last_event_id = None
                    if last_sent_event_id is not None:
                        self.server.taint_sse_event_id(last_sent_event_id)
                    if not state_unavailable:
                        self.wfile.write(_STATE_ERROR_FRAME)
                        self.wfile.flush()
                        last_write_at = time.monotonic()
                        state_unavailable = True
                else:
                    resume_id = pending_last_event_id
                    pending_last_event_id = None
                    if (
                        resume_id is not None
                        and not state_unavailable
                        and self.server.can_skip_sse_initial(resume_id, snapshot)
                    ):
                        last_sent_bytes = snapshot.content
                        last_sent_event_id = snapshot.event_id
                    elif state_unavailable or snapshot.content != last_sent_bytes:
                        self.wfile.write(snapshot.sse_frame)
                        self.wfile.flush()
                        last_write_at = time.monotonic()
                        last_sent_bytes = snapshot.content
                        last_sent_event_id = snapshot.event_id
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

                should_continue, client_read_eof, sent_probe = self._wait_for_poll_or_disconnect(
                    _SSE_POLL_INTERVAL_S,
                    selector,
                    has_wakeup,
                    client_read_eof,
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
            if registered_waiter:
                with self.server._sse_waiters_cond:
                    self.server._active_sse_sockets.discard(self.connection)
                    self.server._sse_waiters -= 1
                    if self.server._sse_waiters == 0:
                        self.server._sse_waiters_cond.notify_all()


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
