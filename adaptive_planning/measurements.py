"""Optional observations. This module never writes planning state or grants authority."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
from pathlib import Path
import platform
import sqlite3
import stat
import threading
import weakref
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import datetime, timezone

from adaptive_planning import store as _store_module
from adaptive_planning.types import DomainError

METRICS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens", "tool_calls",
           "worker_seconds", "human_seconds", "reviewer_seconds")
KINDS = {"context", "outcome", "defect", "effort", "coverage"}
VERSION_FIELDS = {"workflow_version", "skill_version", "model_id", "provider", "effort",
                  "client_name", "client_version", "client_os", "collector_version"}
MAX_ROWS = 20000

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
_INT64_MAX = (1 << 63) - 1
_INT64_MIN = -(1 << 63)
_ROLLUP_VERSION = 2
_CATCHUP_CHUNK = 1000
_READ_POOL_MAX = 8
_MAX_PENDING_CALLS = 4096
_READ_FLUSH_TIMEOUT_S = 0.025
_READ_FLUSH_BUSY_TIMEOUT_MS = 25
_FLUSH_RETRY_BACKOFF_S = 0.025
_LOG = logging.getLogger("adaptive_planning.measurements")

_LEDGERS_LOCK = threading.Lock()
_LIVE_LEDGERS: weakref.WeakSet[Ledger] = weakref.WeakSet()
_BATCHERS_LOCK = threading.Lock()
_CALL_BATCHERS: dict[tuple[int, str], _CallBatcher] = {}
# Inherited connections from a contended parent fork are parked here in the child
# so SQLite's sqlite3_close() is never invoked on a parent's active handle.
_FORK_ABANDONED: list[object] = []


class _PendingCall:
    __slots__ = ("row", "owner")

    def __init__(self, row: tuple[str, str, float, str, str], owner: weakref.ReferenceType[Ledger]) -> None:
        self.row = row
        self.owner = owner


class _CallBatcher:
    """In-process coalesced call-trace queue shared by all Ledgers for one (pid, realpath)."""

    def __init__(self, key: tuple[int, str]) -> None:
        self._key = key
        self._pid = key[0]
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._flush_lock = threading.Lock()
        self._pending_calls: deque[_PendingCall] = deque()
        self._in_flight: list[_PendingCall] = []
        self._in_flight_seq_range: tuple[int, int] | None = None
        self._recent_committed: list[tuple[int, int, list[tuple[str, str, float, str, str]]]] = []
        self._active_fold_readers = 0
        self._flush_scheduled = False
        self._flush_threads: list[threading.Thread] = []
        self._active_ledger: Ledger | None = None
        self._ledgers: weakref.WeakSet[Ledger] = weakref.WeakSet()

    def register(self, ledger: Ledger) -> None:
        with self._lock:
            self._ledgers.add(ledger)

    def _pick_ledger_locked(self) -> Ledger | None:
        for led in list(self._ledgers):
            if (
                led._pid == os.getpid()
                and not led._fork_fenced
                and not led._permanently_closed
                and not led._closing_permanent
                and led._closing_callers == 0
            ):
                return led
        return None

    def _start_flush_locked(self, *, delay_s: float = 0.0) -> None:
        """Start one coalesced background daemon flusher. Caller must hold _lock."""
        self._flush_threads = [t for t in self._flush_threads if t.is_alive()]
        thread = threading.Thread(
            target=self._flush_worker,
            args=(delay_s,),
            name="ledger-call-flush",
            daemon=True,
        )
        self._flush_scheduled = True
        try:
            thread.start()
        except BaseException:
            self._flush_scheduled = False
            raise
        self._flush_threads.append(thread)

    def _account_background_drops(self, batch: list[_PendingCall]) -> None:
        if not batch:
            return
        by_owner: dict[Ledger, int] = defaultdict(int)
        for item in batch:
            owner = item.owner()
            if owner is not None:
                by_owner[owner] += 1
        callbacks: list[tuple[object, int]] = []
        with self._lock:
            for owner, cnt in by_owner.items():
                owner._bg_dropped_calls += cnt
                cb = owner._on_background_drop
                if cb is not None:
                    callbacks.append((cb, cnt))
        _LOG.warning("Measurement call trace batch could not be retained: count=%d", len(batch))
        for cb, cnt in callbacks:
            try:
                cb(cnt)
            except Exception:
                pass

    def enqueue(self, ledger: Ledger, row: tuple[str, str, float, str, str]) -> None:
        owner_ref = weakref.ref(ledger)
        with self._lock:
            if ledger._fork_fenced:
                raise DomainError(
                    "unsupported",
                    "Measurement ledger cannot be reused after forking during an active database operation",
                )
            if ledger._permanently_closed or ledger._closing_permanent:
                raise DomainError("closed", "Measurement ledger is closed")
            if len(self._pending_calls) + len(self._in_flight) >= _MAX_PENDING_CALLS:
                ledger._sync_dropped_calls += 1
                raise DomainError("busy", "Measurement call trace queue is full")
            self._pending_calls.append(_PendingCall(row, owner_ref))
            if not self._flush_scheduled and self._pick_ledger_locked() is not None:
                self._start_flush_locked()

    def _flush_worker(self, initial_delay_s: float = 0.0) -> None:
        delay = initial_delay_s
        completed_cleanly = False
        try:
            while True:
                if delay > 0:
                    with self._cond:
                        if self._pid != os.getpid() or not self._pending_calls or self._pick_ledger_locked() is None:
                            self._flush_scheduled = False
                            completed_cleanly = True
                            return
                        self._cond.wait(timeout=delay)
                    delay = 0.0
                if self._pid != os.getpid():
                    with self._lock:
                        self._flush_scheduled = False
                        completed_cleanly = True
                    return
                with self._flush_lock:
                    with self._lock:
                        if not self._pending_calls:
                            self._flush_scheduled = False
                            completed_cleanly = True
                            return
                        led = self._pick_ledger_locked()
                        if led is None:
                            self._flush_scheduled = False
                            completed_cleanly = True
                            return
                        batch = list(self._pending_calls)
                        self._pending_calls.clear()
                        self._in_flight = batch
                        self._in_flight_seq_range = None
                        self._active_ledger = led
                    rows = [item.row for item in batch]

                    def _mark_before_commit(s_start: int, s_end: int) -> None:
                        with self._lock:
                            self._in_flight_seq_range = (s_start, s_end)

                    try:
                        max_seq = led._flush_batch_locked(rows, on_before_commit=_mark_before_commit)
                    except Exception:
                        with self._cond:
                            self._in_flight = []
                            self._in_flight_seq_range = None
                            self._active_ledger = None
                            self._cond.notify_all()
                            has_more = bool(self._pending_calls) and self._pick_ledger_locked() is not None
                            if not has_more:
                                self._flush_scheduled = False
                                completed_cleanly = True
                        self._account_background_drops(batch)
                        if not has_more:
                            return
                        delay = _FLUSH_RETRY_BACKOFF_S
                        continue
                    with self._cond:
                        if self._active_fold_readers > 0 and rows:
                            s_start = max_seq - len(rows) + 1
                            self._recent_committed.append((s_start, max_seq, rows))
                        self._in_flight = []
                        self._in_flight_seq_range = None
                        self._active_ledger = None
                        self._cond.notify_all()
                        if not self._pending_calls or self._pick_ledger_locked() is None:
                            self._flush_scheduled = False
                            completed_cleanly = True
                            return
        finally:
            if not completed_cleanly:
                with self._cond:
                    self._in_flight = []
                    self._in_flight_seq_range = None
                    self._active_ledger = None
                    self._flush_scheduled = False
                    self._cond.notify_all()
                    if (
                        self._pid == os.getpid()
                        and self._pending_calls
                        and self._pick_ledger_locked() is not None
                    ):
                        try:
                            self._start_flush_locked(delay_s=_FLUSH_RETRY_BACKOFF_S)
                        except Exception:
                            pass

    def _flush_pending_locked(
        self,
        ledger: Ledger,
        *,
        suppress_errors: bool = False,
        drop_on_error: bool = True,
        busy_timeout_ms: int | None = None,
    ) -> bool:
        """Drain and commit all queued call traces. Caller must hold _flush_lock and ledger._write_lock.

        Returns True if the queue was completely flushed, False if contention/error prevented flushing.
        """
        while True:
            with self._lock:
                if not self._pending_calls:
                    return True
                batch = list(self._pending_calls)
                self._pending_calls.clear()
                self._in_flight = batch
                self._in_flight_seq_range = None
                self._active_ledger = ledger
            rows = [item.row for item in batch]

            def _mark_before_commit(s_start: int, s_end: int) -> None:
                with self._lock:
                    self._in_flight_seq_range = (s_start, s_end)

            try:
                max_seq = ledger._flush_batch_locked(
                    rows,
                    busy_timeout_ms=busy_timeout_ms,
                    on_before_commit=_mark_before_commit,
                )
            except Exception:
                with self._cond:
                    self._in_flight = []
                    self._in_flight_seq_range = None
                    self._active_ledger = None
                    if not drop_on_error:
                        self._pending_calls.extendleft(reversed(batch))
                        if not self._flush_scheduled and self._pick_ledger_locked() is not None:
                            try:
                                self._start_flush_locked(delay_s=_FLUSH_RETRY_BACKOFF_S)
                            except Exception:
                                pass
                    self._cond.notify_all()
                if drop_on_error:
                    self._account_background_drops(batch)
                if not suppress_errors:
                    raise
                return False
            with self._cond:
                if self._active_fold_readers > 0 and rows:
                    s_start = max_seq - len(rows) + 1
                    self._recent_committed.append((s_start, max_seq, rows))
                self._in_flight = []
                self._in_flight_seq_range = None
                self._active_ledger = None
                self._cond.notify_all()

    def try_flush_for_read(self, ledger: Ledger) -> bool:
        """Best-effort short-timeout flush before a read; never drops traces or stalls on lock contention."""
        with self._lock:
            if not self._pending_calls and not self._in_flight and not self._flush_scheduled:
                return True
        if not self._flush_lock.acquire(timeout=_READ_FLUSH_TIMEOUT_S):
            return False
        try:
            if not ledger._write_lock.acquire(timeout=_READ_FLUSH_TIMEOUT_S):
                return False
            try:
                return self._flush_pending_locked(
                    ledger,
                    suppress_errors=True,
                    drop_on_error=False,
                    busy_timeout_ms=_READ_FLUSH_BUSY_TIMEOUT_MS,
                )
            finally:
                ledger._write_lock.release()
        finally:
            self._flush_lock.release()

    @contextmanager
    def fold_read_scope(self):
        with self._lock:
            self._active_fold_readers += 1
        try:
            yield
        finally:
            with self._lock:
                self._active_fold_readers -= 1
                if self._active_fold_readers == 0:
                    self._recent_committed.clear()

    def uncommitted_after_seq(self, db_max_seq: int) -> list[tuple[int, tuple[str, str, float, str, str]]]:
        """Return rows committed after db_max_seq plus currently in-flight and queued rows (oldest first)."""
        with self._lock:
            if not self._recent_committed and not self._in_flight and not self._pending_calls:
                return []
            extra: list[tuple[int, tuple[str, str, float, str, str]]] = []
            last_seq = db_max_seq
            for s_start, s_end, rows in self._recent_committed:
                if s_end <= db_max_seq:
                    continue
                for offset, row in enumerate(rows):
                    seq = s_start + offset
                    if seq > db_max_seq:
                        extra.append((seq, row))
                        if seq > last_seq:
                            last_seq = seq
            next_seq = last_seq + 1
            if self._in_flight:
                if self._in_flight_seq_range is not None:
                    s_start, s_end = self._in_flight_seq_range
                    if s_end > db_max_seq:
                        for offset, item in enumerate(self._in_flight):
                            seq = s_start + offset
                            if seq > db_max_seq:
                                extra.append((seq, item.row))
                                if seq > last_seq:
                                    last_seq = seq
                        next_seq = last_seq + 1
                else:
                    for item in self._in_flight:
                        extra.append((next_seq, item.row))
                        next_seq += 1
            for item in self._pending_calls:
                extra.append((next_seq, item.row))
                next_seq += 1
            return extra


def _get_call_batcher(path: Path, ledger: Ledger, *, pid: int | None = None) -> _CallBatcher:
    actual_pid = os.getpid() if pid is None else pid
    key = (actual_pid, os.path.realpath(path))
    with _BATCHERS_LOCK:
        batcher = _CALL_BATCHERS.get(key)
        if batcher is None:
            batcher = _CallBatcher(key)
            _CALL_BATCHERS[key] = batcher
        batcher.register(ledger)
    return batcher


def _maybe_evict_batcher(key: tuple[int, str], batcher: _CallBatcher) -> None:
    with _BATCHERS_LOCK:
        if _CALL_BATCHERS.get(key) is not batcher:
            return
        with batcher._lock:
            if (
                not batcher._ledgers
                and not batcher._pending_calls
                and not batcher._in_flight
                and not batcher._flush_scheduled
            ):
                del _CALL_BATCHERS[key]


def _at_fork_before() -> None:
    """Close idle SQLite connections in the parent before fork without ever blocking."""
    if not _LEDGERS_LOCK.acquire(blocking=False):
        return
    try:
        ledgers = list(_LIVE_LEDGERS)
    finally:
        _LEDGERS_LOCK.release()
    for led in ledgers:
        led._close_idle_before_fork()


def _at_fork_after_in_child() -> None:
    """Reset inherited locks and abandon any in-flight parent handles in the child."""
    global _LEDGERS_LOCK, _BATCHERS_LOCK
    # Single-threaded right after fork: never acquire any inherited lock.
    _LEDGERS_LOCK = threading.Lock()
    _BATCHERS_LOCK = threading.Lock()
    _CALL_BATCHERS.clear()
    if _store_module._UMASK_LOCK.locked():
        _store_module._UMASK_LOCK = threading.Lock()
    child_pid = os.getpid()
    for led in list(_LIVE_LEDGERS):
        led._reset_after_fork(child_pid)


if hasattr(os, "register_at_fork"):
    os.register_at_fork(before=_at_fork_before, after_in_child=_at_fork_after_in_child)


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError()
        return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError, AttributeError):
        raise DomainError("invalid", "A timezone-aware timestamp is required") from None


def _timestamp_us(value: str) -> int:
    delta = timestamp(value) - _EPOCH_UTC
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def _encode_num(val):
    if type(val) is int and not (_INT64_MIN <= val <= _INT64_MAX):
        return f"I:{val}"
    return val


def _decode_num(val):
    if isinstance(val, str) and val.startswith("I:"):
        return int(val[2:])
    return val


def _encode_json_optional(val) -> str | None:
    if val is None:
        return None
    return json.dumps(val, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _decode_json_optional(raw: str | None):
    if raw is None:
        return None
    return json.loads(raw)


def _text(value, maximum=2000):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\0" in value:
        raise DomainError("invalid", "A bounded nonblank string is required")


def _number(value):
    if type(value) not in (float, int) or value < 0 or value > 1e15 or not math.isfinite(value):
        raise DomainError("invalid", "A finite nonnegative measured value is required")


def validate_observation(value):
    allowed = {"source_record_id", "epoch", "plan_id", "kind", "observed_at", "step_id", "attempt_id",
               "checkpoint_sequence", "data"}
    if (not isinstance(value, dict) or set(value) != allowed or not isinstance(value["kind"], str)
            or value["kind"] not in KINDS):
        raise DomainError("invalid", "Unsupported observation fields or kind")
    for name in ("source_record_id", "epoch", "plan_id"):
        _text(value[name], 160)
    for name in ("step_id", "attempt_id"):
        if value[name] is not None:
            _text(value[name], 160)
    if value["checkpoint_sequence"] is not None and (type(value["checkpoint_sequence"]) is not int or value["checkpoint_sequence"] < 1):
        raise DomainError("invalid", "Checkpoint sequence must be a positive integer")
    if value["checkpoint_sequence"] is not None and value["attempt_id"] is None:
        raise DomainError("invalid", "Checkpoint attribution requires its attempt")
    timestamp(value["observed_at"])
    data, kind = value["data"], value["kind"]
    fields = {
        "context": VERSION_FIELDS | {"case_kind", "evidence"},
        "outcome": {"status", "independent", "verifier", "evidence", "result_version"},
        "defect": {"defect_id", "stage", "status", "cause", "evidence"},
        "effort": {"activity_kind", "corrective_rework", "cause_id", "metrics", "source", "evidence",
                   "started_at", "ended_at", "time_kind", "billing_amount", "estimated_amount", "currency", "billing_scope"},
        "coverage": {"metrics", "evidence"},
    }[kind]
    if not isinstance(data, dict) or not data or set(data) - fields:
        raise DomainError("invalid", "Unsupported measurement data")
    if len(json.dumps(data, allow_nan=True)) > 12000:
        raise DomainError("limit_exceeded", "Observation is too large")
    if kind == "context":
        for name, item in data.items():
            _text(item, 500)
        if "case_kind" in data and (data["case_kind"] not in ("operational", "fixture", "unknown") or value["attempt_id"] is not None or value["step_id"] is not None):
            raise DomainError("invalid", "Classification is plan scoped")
    else:
        _text(data.get("evidence"))
    if kind == "outcome":
        if not value["step_id"] or data.get("status") not in ("verified", "failed", "blocked", "unresolved"):
            raise DomainError("invalid", "Outcome requires a step and an explicit status")
        if "independent" in data and type(data["independent"]) is not bool:
            raise DomainError("invalid", "Independence must be explicit")
        if data["status"] == "verified":
            if not data.get("independent") or not value["attempt_id"] or not value["checkpoint_sequence"]:
                raise DomainError("invalid", "Verified outcomes require independent evidence and exact checkpoint")
            _text(data.get("verifier"), 500)
            _text(data.get("result_version"), 160)
    if kind == "defect":
        for name in ("defect_id", "cause"):
            _text(data.get(name))
        if data.get("stage") not in ("caught", "escaped") or data.get("status") not in ("open", "resolved"):
            raise DomainError("invalid", "Defect stage and status are required")
    if kind == "coverage":
        metrics = data.get("metrics")
        if (not isinstance(metrics, list) or not metrics or any(not isinstance(m, str) for m in metrics)
                or len(set(metrics)) != len(metrics) or set(metrics) - set(METRICS) - {"regressions"}):
            raise DomainError("invalid", "Coverage must name supported metrics")
        if value["step_id"] or value["attempt_id"]:
            raise DomainError("invalid", "Complete coverage is a plan-level attestation")
    if kind == "effort":
        if data.get("activity_kind") not in ("plan", "implement", "verify", "review", "debug", "recover"):
            raise DomainError("invalid", "Activity category is required")
        if "corrective_rework" not in data or data["corrective_rework"] is not None and type(data["corrective_rework"]) is not bool:
            raise DomainError("invalid", "Corrective rework must be true, false or explicitly unknown")
        if data["corrective_rework"]:
            _text(data.get("cause_id"), 2000)
        elif data.get("cause_id") is not None:
            raise DomainError("invalid", "A rework cause requires corrective rework")
        if data.get("source") not in ("provider_receipt", "client_measured", "estimate"):
            raise DomainError("invalid", "Measurement source is required")
        metrics = data.get("metrics", {})
        if not isinstance(metrics, dict) or set(metrics) - set(METRICS):
            raise DomainError("invalid", "Unsupported resource metric")
        for metric, amount in metrics.items():
            _number(amount)
            if metric.endswith("tokens") or metric == "tool_calls":
                if type(amount) is not int:
                    raise DomainError("invalid", "Token and call counts must be integers")
        for subset, whole in (("cached_input_tokens", "input_tokens"), ("reasoning_tokens", "output_tokens")):
            if subset in metrics and whole in metrics and metrics[subset] > metrics[whole]:
                raise DomainError("invalid", "Subset token counts exceed their total")
        for name in ("billing_amount", "estimated_amount"):
            if name in data:
                _number(data[name])
                currency = data.get("currency")
                if not isinstance(currency, str) or len(currency) != 3 or not currency.isascii() or not currency.isupper() or not currency.isalpha():
                    raise DomainError("invalid", "Use a three-letter currency code")
                if data.get("billing_scope") not in ("isolated", "shared"):
                    raise DomainError("invalid", "Billing allocation must be explicit")
                if name == "billing_amount" and data["source"] != "provider_receipt":
                    raise DomainError("invalid", "Actual billing requires a provider receipt")
        spans = [name in data for name in ("started_at", "ended_at", "time_kind")]
        if any(spans):
            if not all(spans) or data["time_kind"] not in ("active", "wait", "blocked"):
                raise DomainError("invalid", "A complete measured interval is required")
            if timestamp(data["ended_at"]) < timestamp(data["started_at"]):
                raise DomainError("invalid", "Interval end precedes its start")
        if not metrics and not any(spans) and "billing_amount" not in data and "estimated_amount" not in data:
            raise DomainError("invalid", "Effort requires a measured quantity")


def fingerprint():
    root = Path(__file__).parent
    digest = hashlib.sha256()
    for path in sorted(root.glob("*.py")):
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return {"code": digest.hexdigest(), "measurement_schema": 1, "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version}


def _merge_us_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not intervals:
        return []
    points = sorted(intervals)
    merged: list[list[int]] = [[points[0][0], points[0][1]]]
    for start, stop in points[1:]:
        if start <= merged[-1][1]:
            if stop > merged[-1][1]:
                merged[-1][1] = stop
        else:
            merged.append([start, stop])
    return [(s, e) for s, e in merged]


def _merged_us_seconds(merged: list[tuple[int, int]]) -> float:
    total_us = 0
    for start, stop in merged:
        total_us += stop - start
    return total_us / 1_000_000


def union_seconds(intervals):
    if not intervals:
        return 0.0
    merged = _merge_us_intervals([(_timestamp_us(a), _timestamp_us(b)) for a, b in intervals])
    return _merged_us_seconds(merged)


class _PlanAccumulator:
    """Single-pass per-plan rollup state shared by in-memory report() and SQLite rollups."""
    __slots__ = (
        "last_sequence", "observation_count", "case_kind", "defect_max_seq",
        "versions", "covered", "metrics", "money", "defects", "defect_summary",
        "intervals_raw", "intervals_seconds", "outcomes_by_step",
        "_new_contexts", "_new_outcomes", "_dirty_coverage", "_dirty_metrics",
        "_dirty_money", "_dirty_defects", "_dirty_intervals", "_loaded_intervals",
    )

    def __init__(self) -> None:
        self.last_sequence: int = 0
        self.observation_count: int = 0
        self.case_kind: str = "unknown"
        self.defect_max_seq: int = 0
        self.versions: list[dict] = []
        self.covered: dict[str, int] = {}
        # metric -> [all_count, all_sum, all_max_seq, rw_known_cnt, rw_unk_cnt, rw_sum, est_cnt, est_sum]
        self.metrics: dict[str, list] = {}
        # money_key -> [first_order, known_sum, rework_known_sum]
        self.money: dict[str, list] = {}
        self.defects: dict[str, tuple[str, str]] = {}
        self.defect_summary: tuple[int, int, int, int] | None = None
        self.intervals_raw: dict[str, list[tuple[int, int]]] = defaultdict(list)
        self.intervals_seconds: dict[str, float] = {}
        self.outcomes_by_step: dict[str, list[tuple]] = defaultdict(list)
        self._new_contexts: list[tuple[int, str]] = []
        self._new_outcomes: list[tuple] = []
        self._dirty_coverage: set[str] = set()
        self._dirty_metrics: set[str] = set()
        self._dirty_money: set[str] = set()
        self._dirty_defects: dict[str, tuple[str, str]] = {}
        self._dirty_intervals: set[str] = set()
        self._loaded_intervals: set[str] = set()

    def apply(self, seq: int, obs: dict, *, track_mutations: bool = False) -> None:
        self.observation_count += 1
        kind = obs["kind"]
        data = obs["data"]
        if kind == "context":
            if "case_kind" in data:
                self.case_kind = data["case_kind"]
            entry = {"attempt_id": obs.get("attempt_id"), "observed_at": obs["observed_at"], **data}
            if track_mutations:
                self._new_contexts.append((seq, json.dumps(entry, allow_nan=False)))
            else:
                self.versions.append(entry)
        elif kind == "coverage":
            for name in data["metrics"]:
                self.covered[name] = seq
                if track_mutations:
                    self._dirty_coverage.add(name)
        elif kind == "defect":
            if seq > self.defect_max_seq:
                self.defect_max_seq = seq
            did = data["defect_id"]
            val = (data["stage"], data["status"])
            self.defects[did] = val
            if track_mutations:
                self._dirty_defects[did] = val
        elif kind == "outcome":
            provenance = obs.get("provenance", {})
            role = provenance.get("role") if isinstance(provenance, dict) else provenance
            if role is not None and not isinstance(role, str):
                role = None
            obs_us = _timestamp_us(obs["observed_at"])
            rv = data.get("result_version")
            rec = (seq, obs_us, obs.get("attempt_id"), role, data["status"], rv)
            if track_mutations:
                self._new_outcomes.append(
                    (obs["step_id"], seq, obs_us, obs.get("attempt_id"), role, data["status"], _encode_json_optional(rv))
                )
            else:
                self.outcomes_by_step[obs["step_id"]].append(rec)
        elif kind == "effort":
            source = data["source"]
            rw = data["corrective_rework"]
            m_dict = data.get("metrics")
            if m_dict:
                if source != "estimate":
                    for name, amt in m_dict.items():
                        st = self.metrics.get(name)
                        if st is None:
                            st = [0, 0, 0, 0, 0, 0, 0, 0]
                            self.metrics[name] = st
                        st[0] += 1
                        st[1] += amt
                        if seq > st[2]:
                            st[2] = seq
                        if rw is None:
                            st[4] += 1
                        else:
                            st[3] += 1
                            if rw:
                                st[5] += amt
                        if track_mutations:
                            self._dirty_metrics.add(name)
                else:
                    for name, amt in m_dict.items():
                        st = self.metrics.get(name)
                        if st is None:
                            st = [0, 0, 0, 0, 0, 0, 0, 0]
                            self.metrics[name] = st
                        st[6] += 1
                        st[7] += amt
                        if track_mutations:
                            self._dirty_metrics.add(name)
            for idx, field in ((0, "billing_amount"), (1, "estimated_amount")):
                if field in data:
                    key = f'{field}:{data["currency"]}:{data["billing_scope"]}'
                    amt = data[field]
                    bucket = self.money.get(key)
                    if bucket is None:
                        bucket = [seq * 2 + idx, 0, 0]
                        self.money[key] = bucket
                    bucket[1] += amt
                    if rw:
                        bucket[2] += amt
                    if track_mutations:
                        self._dirty_money.add(key)
            tk = data.get("time_kind")
            if tk is not None and source != "estimate":
                span = (_timestamp_us(data["started_at"]), _timestamp_us(data["ended_at"]))
                self.intervals_raw[tk].append(span)
                if track_mutations:
                    self._dirty_intervals.add(tk)


_EMPTY_ACC = _PlanAccumulator()


def _build_plan_report(case: dict, acc: _PlanAccumulator) -> dict:
    resources = {}
    rework = {}
    estimated = {}
    for name in METRICS:
        st = acc.metrics.get(name)
        cov_seq = acc.covered.get(name)
        if st is None:
            all_count = all_sum = all_max_seq = rw_known_cnt = rw_unk_cnt = rw_sum = est_cnt = est_sum = 0
        else:
            all_count, all_sum, all_max_seq, rw_known_cnt, rw_unk_cnt, rw_sum, est_cnt, est_sum = st
        base_complete = cov_seq is not None and all_max_seq < cov_seq
        res_known = all_sum if (all_count > 0 or base_complete) else None
        resources[name] = {
            "known_sum": res_known,
            "coverage": "client_attested_complete" if base_complete else ("partial" if all_count > 0 else "none"),
        }
        rw_complete = base_complete and (rw_unk_cnt == 0)
        rw_known = rw_sum if (rw_known_cnt > 0 or rw_complete) else None
        if rw_known == 0 and not rw_complete:
            rw_known = None
        rework[name] = {
            "known_sum": rw_known,
            "coverage": "client_attested_complete" if rw_complete else ("partial" if rw_known_cnt > 0 else "none"),
        }
        if est_cnt > 0:
            estimated[name] = est_sum

    counts = dict(verified=0, accepted_without_attestation=0, failed=0, blocked=0, unresolved=0)
    elapsed = []
    created_us = None
    outcomes_by_step = acc.outcomes_by_step
    for step in case["steps"]:
        step_outcomes = outcomes_by_step.get(step["step_id"]) if outcomes_by_step else None
        best = None
        best_key = None
        accepted_at = step.get("accepted_at")
        accepted_us = _timestamp_us(accepted_at) if accepted_at else None
        if step_outcomes:
            step_attempt_id = step.get("attempt_id")
            step_state = step["state"]
            step_rv = step.get("result_version")
            for rec in step_outcomes:
                seq, obs_us, att_id, role, st_status, rv = rec
                if step_attempt_id and att_id is not None and att_id != step_attempt_id:
                    continue
                if step_state == "complete":
                    if role != "orchestrator":
                        continue
                    if st_status == "verified":
                        if rv != step_rv:
                            continue
                    elif accepted_us is not None and obs_us < accepted_us:
                        continue
                    elif rv is not None and rv != step_rv:
                        continue
                elif st_status == "verified":
                    continue
                key = (obs_us, seq)
                if best_key is None or key > best_key:
                    best_key = key
                    best = rec
        if best is not None:
            _, best_obs_us, _, _, best_status, best_rv = best
            valid = (best_status == "verified" and step["state"] == "complete"
                     and best_rv == step.get("result_version"))
            explicit = (best_status != "verified"
                        and (accepted_us is None or best_obs_us >= accepted_us))
            status = ("verified" if valid else best_status if explicit
                      else "accepted_without_attestation" if step["state"] == "complete"
                      else "blocked" if step["state"] == "blocked" else "unresolved")
        else:
            valid = False
            status = ("accepted_without_attestation" if step["state"] == "complete"
                      else "blocked" if step["state"] == "blocked" else "unresolved")
        counts[status] += 1
        if valid and accepted_us is not None:
            if created_us is None:
                created_us = _timestamp_us(case["created_at"])
            elapsed.append({"step_id": step["step_id"], "seconds": max(0, (accepted_us - created_us) / 1_000_000)})

    money = {
        key: {"known_sum": bucket[1], "rework_known_sum": bucket[2], "coverage": "partial"}
        for key, bucket in acc.money.items()
    } or None

    reg_cov = acc.covered.get("regressions")
    regression_complete = reg_cov is not None and acc.defect_max_seq < reg_cov
    if acc.defect_summary is not None:
        d_total, d_caught, d_escaped, d_open = acc.defect_summary
    else:
        d_total = len(acc.defects)
        d_caught = sum(1 for stg, _ in acc.defects.values() if stg == "caught")
        d_escaped = sum(1 for stg, _ in acc.defects.values() if stg == "escaped")
        d_open = sum(1 for _, sts in acc.defects.values() if sts == "open")
    has_defects = d_total > 0

    measured_wall = {}
    for tk in ("active", "wait", "blocked"):
        raw_spans = acc.intervals_raw.get(tk) if acc.intervals_raw else None
        if raw_spans:
            measured_wall[tk] = _merged_us_seconds(_merge_us_intervals(raw_spans))
        elif tk in acc.intervals_seconds:
            measured_wall[tk] = acc.intervals_seconds[tk]
        else:
            measured_wall[tk] = None

    return {
        "plan_id": case["plan_id"],
        "title": case.get("title", ""),
        "status": case["status"],
        "case_kind": acc.case_kind,
        "versions": list(acc.versions),
        "outcomes": {
            **counts,
            "denominator_steps": len(case["steps"]),
            "verification_basis": "canonical acceptance plus client independent-verification attestation",
        },
        "regressions": {
            "caught": d_caught if has_defects or regression_complete else None,
            "escaped": d_escaped if has_defects or regression_complete else None,
            "open": d_open if has_defects or regression_complete else None,
            "coverage": "client_attested_complete" if regression_complete else ("partial" if has_defects else "none"),
        },
        "resources": resources,
        "rework": rework,
        "money": money,
        "estimated_resources": estimated or None,
        "time": {
            "creation_to_accepted_seconds": elapsed,
            "censored_steps": len(case["steps"]) - counts["verified"],
            "measured_wall_seconds": measured_wall,
            "coverage": "reported intervals only; different time categories may overlap",
        },
        "observation_count": acc.observation_count,
    }


def _assemble_report(cases: list[dict], by_plan: dict[str, _PlanAccumulator], service_version) -> dict:
    results = [_build_plan_report(case, by_plan.get(case["plan_id"], _EMPTY_ACC)) for case in cases]
    cohort = {"total_plans": len(results), "operational_plans": 0, "fixture_plans": 0, "unknown_plans": 0}
    for item in results:
        key = f'{item["case_kind"]}_plans'
        if key in cohort:
            cohort[key] += 1
    return {
        "measurement_schema": 1,
        "service_version": service_version,
        "plans": results,
        "cohort": cohort,
        "limitations": [
            "Missing is unknown. Partial sums are lower bounds.",
            "Client versions and independent verification are attestations, not server detection.",
            "Compare operational cases with matching scope and versions; observational comparisons do not prove causation.",
            "Token subsets overlap their totals; person-seconds and elapsed seconds are distinct.",
        ],
    }


_SCHEMA_TABLES = (
    "CREATE TABLE IF NOT EXISTS observations("
    "sequence INTEGER PRIMARY KEY AUTOINCREMENT, epoch TEXT NOT NULL, plan_id TEXT NOT NULL, "
    "source_record_id TEXT NOT NULL, digest TEXT NOT NULL, payload TEXT NOT NULL, UNIQUE(epoch,source_record_id))",
    "CREATE INDEX IF NOT EXISTS observation_plan ON observations(epoch,plan_id,sequence)",
    "CREATE INDEX IF NOT EXISTS observation_epoch_seq ON observations(epoch,sequence)",
    "DROP INDEX IF EXISTS observation_plan_defect",
    "CREATE TABLE IF NOT EXISTS calls("
    "sequence INTEGER PRIMARY KEY AUTOINCREMENT, observed_at TEXT NOT NULL, tool TEXT NOT NULL, "
    "duration_ms REAL NOT NULL, outcome TEXT NOT NULL, service_code TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS call_stats("
    "id INTEGER PRIMARY KEY CHECK(id=1), total_count INTEGER NOT NULL, dirty INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS rollup_state(id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL, dirty INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS rollup_epoch(epoch TEXT PRIMARY KEY, last_sequence INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS rollup_plan("
    "epoch TEXT NOT NULL, plan_id TEXT NOT NULL, last_sequence INTEGER NOT NULL DEFAULT 0, "
    "observation_count INTEGER NOT NULL DEFAULT 0, case_kind TEXT NOT NULL DEFAULT 'unknown', "
    "defect_max_seq INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(epoch,plan_id))",
    "CREATE TABLE IF NOT EXISTS rollup_contexts("
    "epoch TEXT NOT NULL, plan_id TEXT NOT NULL, sequence INTEGER NOT NULL, entry_json TEXT NOT NULL, "
    "PRIMARY KEY(epoch,plan_id,sequence))",
    "CREATE TABLE IF NOT EXISTS rollup_coverage("
    "epoch TEXT NOT NULL, plan_id TEXT NOT NULL, metric TEXT NOT NULL, max_seq INTEGER NOT NULL, "
    "PRIMARY KEY(epoch,plan_id,metric))",
    "CREATE TABLE IF NOT EXISTS rollup_metrics("
    "epoch TEXT NOT NULL, plan_id TEXT NOT NULL, metric TEXT NOT NULL, "
    "all_count INTEGER NOT NULL DEFAULT 0, all_sum, all_max_seq INTEGER NOT NULL DEFAULT 0, "
    "rework_known_count INTEGER NOT NULL DEFAULT 0, rework_unknown_count INTEGER NOT NULL DEFAULT 0, rework_sum, "
    "est_count INTEGER NOT NULL DEFAULT 0, est_sum, PRIMARY KEY(epoch,plan_id,metric))",
    "CREATE TABLE IF NOT EXISTS rollup_money("
    "epoch TEXT NOT NULL, plan_id TEXT NOT NULL, money_key TEXT NOT NULL, first_order INTEGER NOT NULL, "
    "known_sum, rework_known_sum, PRIMARY KEY(epoch,plan_id,money_key))",
    "CREATE TABLE IF NOT EXISTS rollup_defects("
    "epoch TEXT NOT NULL, plan_id TEXT NOT NULL, defect_id TEXT NOT NULL, stage TEXT NOT NULL, status TEXT NOT NULL, "
    "PRIMARY KEY(epoch,plan_id,defect_id))",
    "CREATE TABLE IF NOT EXISTS rollup_intervals("
    "epoch TEXT NOT NULL, plan_id TEXT NOT NULL, time_kind TEXT NOT NULL, spans_json TEXT NOT NULL, "
    "total_seconds REAL NOT NULL, PRIMARY KEY(epoch,plan_id,time_kind))",
    "CREATE TABLE IF NOT EXISTS rollup_outcomes("
    "epoch TEXT NOT NULL, plan_id TEXT NOT NULL, step_id TEXT NOT NULL, sequence INTEGER NOT NULL, "
    "observed_us INTEGER NOT NULL, attempt_id TEXT, role TEXT, status TEXT NOT NULL, result_version TEXT, "
    "PRIMARY KEY(epoch,plan_id,sequence))",
    "CREATE TABLE IF NOT EXISTS defect_index_state("
    "epoch TEXT NOT NULL, plan_id TEXT NOT NULL, last_sequence INTEGER NOT NULL DEFAULT 0, "
    "PRIMARY KEY(epoch,plan_id))",
    "CREATE TABLE IF NOT EXISTS defect_index("
    "epoch TEXT NOT NULL, plan_id TEXT NOT NULL, defect_id TEXT NOT NULL, "
    "cause TEXT NOT NULL, stage TEXT NOT NULL, last_sequence INTEGER NOT NULL, "
    "PRIMARY KEY(epoch,plan_id,defect_id))",
)

_SCHEMA_TRIGGERS = (
    # Catch REPLACE on calls even from external connections with recursive_triggers=OFF.
    "CREATE TRIGGER IF NOT EXISTS calls_bi BEFORE INSERT ON calls "
    "WHEN NEW.sequence IS NOT NULL AND EXISTS(SELECT 1 FROM calls WHERE sequence = NEW.sequence) BEGIN "
    "UPDATE call_stats SET dirty = 1 WHERE id = 1; END",
    "CREATE TRIGGER IF NOT EXISTS calls_ai AFTER INSERT ON calls BEGIN "
    "UPDATE call_stats SET total_count = total_count + 1 WHERE id = 1; END",
    "CREATE TRIGGER IF NOT EXISTS calls_ad AFTER DELETE ON calls BEGIN "
    "UPDATE call_stats SET total_count = total_count - 1 WHERE id = 1; END",
    # Catch REPLACE (PK or UNIQUE), out-of-order historical inserts, updates, and deletes on observations.
    "CREATE TRIGGER IF NOT EXISTS observations_bi BEFORE INSERT ON observations "
    "WHEN EXISTS(SELECT 1 FROM observations WHERE epoch = NEW.epoch AND source_record_id = NEW.source_record_id) "
    "  OR (NEW.sequence IS NOT NULL AND EXISTS(SELECT 1 FROM observations WHERE sequence = NEW.sequence)) BEGIN "
    "UPDATE rollup_state SET dirty = 1 WHERE id = 1; END",
    "CREATE TRIGGER IF NOT EXISTS observations_ai AFTER INSERT ON observations "
    "WHEN EXISTS(SELECT 1 FROM rollup_epoch WHERE epoch = NEW.epoch AND last_sequence >= NEW.sequence) "
    "  OR EXISTS(SELECT 1 FROM rollup_plan WHERE epoch = NEW.epoch AND plan_id = NEW.plan_id AND last_sequence >= NEW.sequence) "
    "  OR EXISTS(SELECT 1 FROM defect_index_state WHERE epoch = NEW.epoch AND plan_id = NEW.plan_id AND last_sequence >= NEW.sequence) BEGIN "
    "UPDATE rollup_state SET dirty = 1 WHERE id = 1; END",
    "CREATE TRIGGER IF NOT EXISTS observations_au AFTER UPDATE ON observations BEGIN "
    "UPDATE rollup_state SET dirty = 1 WHERE id = 1; END",
    "CREATE TRIGGER IF NOT EXISTS observations_ad AFTER DELETE ON observations BEGIN "
    "UPDATE rollup_state SET dirty = 1 WHERE id = 1; END",
)

_ROLLUP_TABLES = (
    "rollup_epoch", "rollup_plan", "rollup_contexts", "rollup_coverage",
    "rollup_metrics", "rollup_money", "rollup_defects", "rollup_intervals", "rollup_outcomes",
    "defect_index_state", "defect_index",
)


class Ledger:
    def __init__(self, path, *, on_background_drop=None):
        self.path = Path(path)
        self._validate_file_security(create_main=True)
        self._enforce_sidecar_permissions()
        self._pid = os.getpid()
        self._write_lock = threading.RLock()
        self._write_conn: sqlite3.Connection | None = None
        self._write_depth = 0
        self._pool_lock = threading.Lock()
        self._read_pool: list[sqlite3.Connection] = []
        self._active_reader_conns: set[sqlite3.Connection] = set()
        self._opening_readers = 0
        self._close_gen = 0
        self._permanently_closed = False
        self._fork_fenced = False
        self._closing_callers = 0
        self._closing_permanent = False
        self._sync_dropped_calls = 0
        self._bg_dropped_calls = 0
        self._on_background_drop = on_background_drop
        self._batcher = _get_call_batcher(self.path, self, pid=self._pid)
        self._batcher_key = self._batcher._key
        with _LEDGERS_LOCK:
            _LIVE_LEDGERS.add(self)
        with self._connect() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise DomainError("schema_newer", "Measurement schema is newer")
            for stmt in _SCHEMA_TABLES:
                db.execute(stmt)
            call_cols = {r[1] for r in db.execute("PRAGMA table_info(call_stats)").fetchall()}
            if "dirty" not in call_cols:
                db.execute("ALTER TABLE call_stats ADD COLUMN dirty INTEGER NOT NULL DEFAULT 0")
            for stmt in _SCHEMA_TRIGGERS:
                db.execute(stmt)
            if db.execute("SELECT 1 FROM call_stats WHERE id=1").fetchone() is None:
                db.execute("INSERT OR IGNORE INTO call_stats(id,total_count,dirty) SELECT 1, COUNT(*), 0 FROM calls")
            state = db.execute("SELECT version FROM rollup_state WHERE id=1").fetchone()
            if state is None:
                db.execute("INSERT OR IGNORE INTO rollup_state(id,version,dirty) VALUES(1,?,0)", (_ROLLUP_VERSION,))
            elif state[0] != _ROLLUP_VERSION:
                db.execute("UPDATE rollup_state SET version=?, dirty=1 WHERE id=1", (_ROLLUP_VERSION,))
            db.execute("PRAGMA user_version=1")
        self._enforce_sidecar_permissions()

    def _sidecar_only_paths(self):
        base = str(self.path)
        return (Path(base + "-journal"), Path(base + "-wal"), Path(base + "-shm"))

    def _all_file_paths(self):
        return (self.path, *self._sidecar_only_paths())

    @staticmethod
    def _lstat_regular_unlinked(candidate: Path, *, message: str, allow_missing: bool = False) -> os.stat_result | None:
        # Use lstat() only (never open()/close() an existing SQLite DB or sidecar FD,
        # which would cancel POSIX fcntl advisory locks held by this process on that inode).
        try:
            info = os.lstat(candidate)
        except FileNotFoundError:
            if allow_missing:
                return None
            raise DomainError("invalid", message) from None
        except OSError:
            raise DomainError("invalid", message) from None
        if stat.S_ISLNK(info.st_mode):
            raise DomainError("invalid", "Measurement paths cannot be symbolic links")
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise DomainError("invalid", message)
        return info

    def _validate_file_security(self, *, create_main: bool = False) -> None:
        # Validate every existing sidecar BEFORE opening SQLite so hard-linked or
        # symlinked -wal/-shm/-journal files can never overwrite unrelated files.
        for candidate in self._sidecar_only_paths():
            self._lstat_regular_unlinked(
                candidate,
                message="Measurement sidecars must be unlinked regular files",
                allow_missing=True,
            )

        info = self._lstat_regular_unlinked(
            self.path,
            message="Measurement database must be an unlinked regular file",
            allow_missing=create_main,
        )
        if info is None:
            nofollow = getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR | nofollow, 0o600)
            except FileExistsError:
                self._lstat_regular_unlinked(
                    self.path,
                    message="Measurement database must be an unlinked regular file",
                    allow_missing=False,
                )
            except OSError:
                raise DomainError("invalid", "Measurement database must be an unlinked regular file") from None
            else:
                try:
                    created = os.fstat(fd)
                    if not stat.S_ISREG(created.st_mode) or created.st_nlink != 1:
                        raise DomainError("invalid", "Measurement database must be an unlinked regular file")
                finally:
                    os.close(fd)

    def _enforce_sidecar_permissions(self) -> None:
        if os.name == "nt":
            return
        chmod_supports_nofollow = os.chmod in getattr(os, "supports_follow_symlinks", set())
        for candidate in self._all_file_paths():
            info = self._lstat_regular_unlinked(
                candidate,
                message="Measurement files must be unlinked regular files",
                allow_missing=True,
            )
            if info is None:
                continue
            if stat.S_IMODE(info.st_mode) != 0o600:
                try:
                    if chmod_supports_nofollow:
                        os.chmod(candidate, 0o600, follow_symlinks=False)
                    else:
                        os.chmod(candidate, 0o600)
                except FileNotFoundError:
                    continue
                except OSError:
                    raise DomainError("invalid", "Failed to enforce measurement file permissions") from None
                after = self._lstat_regular_unlinked(
                    candidate,
                    message="Measurement files must be unlinked regular files",
                    allow_missing=True,
                )
                if after is not None and stat.S_IMODE(after.st_mode) != 0o600:
                    raise DomainError("invalid", "Measurement file permissions do not match 0600")

    def _open_raw_connection(self, *, readonly: bool = False) -> sqlite3.Connection:
        self._validate_file_security(create_main=False)
        conn: sqlite3.Connection | None = None
        with _store_module._UMASK_LOCK:
            old_umask = os.umask(0o077)
            try:
                conn = sqlite3.connect(self.path, timeout=2.0, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout = 2000")
                conn.execute("PRAGMA temp_store = MEMORY")
                conn.execute("PRAGMA recursive_triggers = ON")
                if readonly:
                    conn.execute("PRAGMA query_only = ON")
                else:
                    conn.execute("PRAGMA journal_mode = WAL")
                    conn.execute("PRAGMA synchronous = NORMAL")
            except Exception:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                raise
            finally:
                os.umask(old_umask)
        self._enforce_sidecar_permissions()
        return conn

    def _close_idle_before_fork(self) -> None:
        if getattr(self, "_pid", None) != os.getpid():
            return
        batcher = getattr(self, "_batcher", None)
        flushed = False
        if batcher is not None and batcher._flush_lock.acquire(blocking=False):
            try:
                if self._write_lock.acquire(blocking=False):
                    try:
                        if self._write_depth == 0:
                            if not self._permanently_closed and not self._fork_fenced:
                                if batcher._lock.acquire(blocking=False):
                                    try:
                                        batch = list(batcher._pending_calls)
                                        batcher._pending_calls.clear()
                                    finally:
                                        batcher._lock.release()
                                    if batch:
                                        try:
                                            self._flush_batch_locked([item.row for item in batch])
                                        except Exception:
                                            batcher._account_background_drops(batch)
                            if self._write_conn is not None:
                                writer = self._write_conn
                                self._write_conn = None
                                try:
                                    writer.close()
                                except Exception:
                                    pass
                            flushed = True
                    finally:
                        self._write_lock.release()
            finally:
                batcher._flush_lock.release()
        if not flushed and self._write_lock.acquire(blocking=False):
            try:
                if self._write_depth == 0 and self._write_conn is not None:
                    writer = self._write_conn
                    self._write_conn = None
                    try:
                        writer.close()
                    except Exception:
                        pass
            finally:
                self._write_lock.release()
        if self._pool_lock.acquire(blocking=False):
            try:
                readers = self._read_pool
                self._read_pool = []
                self._close_gen += 1
            finally:
                self._pool_lock.release()
            for conn in readers:
                try:
                    conn.close()
                except Exception:
                    pass

    def _reset_after_fork(self, new_pid: int) -> None:
        # Must NEVER acquire inherited locks or call sqlite3_close() on inherited handles.
        writer = self._write_conn
        readers = self._read_pool
        active_readers = list(self._active_reader_conns)
        inherited_live = (
            writer is not None
            or bool(readers)
            or bool(active_readers)
            or self._opening_readers > 0
            or self._write_depth > 0
        )
        if writer is not None:
            _FORK_ABANDONED.append(writer)
        if readers:
            _FORK_ABANDONED.extend(readers)
        if active_readers:
            _FORK_ABANDONED.extend(active_readers)
        self._write_conn = None
        self._write_depth = 0
        self._read_pool = []
        self._active_reader_conns = set()
        self._opening_readers = 0
        self._write_lock = threading.RLock()
        self._pool_lock = threading.Lock()
        self._closing_callers = 0
        self._closing_permanent = self._permanently_closed
        self._sync_dropped_calls = 0
        self._bg_dropped_calls = 0
        self._close_gen += 1
        if inherited_live:
            self._fork_fenced = True
        self._pid = new_pid
        self._batcher = _get_call_batcher(self.path, self, pid=new_pid)
        self._batcher_key = self._batcher._key

    def _check_fork(self) -> None:
        pid = os.getpid()
        if pid != self._pid:
            self._reset_after_fork(pid)

    def __enter__(self):
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def close(self, *, permanent: bool = False) -> None:
        if getattr(self, "_pid", None) != os.getpid() or getattr(self, "_fork_fenced", False):
            if permanent:
                self._permanently_closed = True
            return
        batcher = getattr(self, "_batcher", None)
        if batcher is None:
            return
        with batcher._cond:
            if self._permanently_closed:
                return
            if permanent:
                self._closing_permanent = True
                batcher._ledgers.discard(self)
            self._closing_callers += 1
            batcher._cond.notify_all()
            has_other_ledgers = any(
                other is not self
                and not other._permanently_closed
                and not other._closing_permanent
                for other in list(batcher._ledgers)
            )
        readers: list[sqlite3.Connection] = []
        writer: sqlite3.Connection | None = None
        try:
            # Wait for background flushers outside _flush_lock/_write_lock so they
            # can finish committing and release this Ledger cleanly.
            if not has_other_ledgers:
                while True:
                    with batcher._lock:
                        to_join = [
                            t for t in batcher._flush_threads
                            if t is not threading.current_thread() and t.is_alive()
                        ]
                        if not to_join:
                            batcher._flush_threads = [t for t in batcher._flush_threads if t.is_alive()]
                            break
                    for t in to_join:
                        t.join()
            else:
                with batcher._cond:
                    while batcher._active_ledger is self:
                        batcher._cond.wait()

            with batcher._flush_lock, self._write_lock:
                if not self._permanently_closed and not self._fork_fenced:
                    batcher._flush_pending_locked(
                        self,
                        suppress_errors=True,
                        drop_on_error=not has_other_ledgers,
                    )
                with self._pool_lock, batcher._lock:
                    if permanent:
                        self._permanently_closed = True
                    self._close_gen += 1
                    readers = self._read_pool
                    self._read_pool = []
                    writer = self._write_conn
                    self._write_conn = None
                    self._write_depth = 0
        finally:
            with batcher._cond:
                self._closing_callers = max(0, self._closing_callers - 1)
                if (
                    not self._closing_permanent
                    and not self._permanently_closed
                    and self._closing_callers == 0
                    and batcher._pending_calls
                    and not batcher._flush_scheduled
                    and batcher._pick_ledger_locked() is not None
                ):
                    try:
                        batcher._start_flush_locked()
                    except Exception:
                        pass
                batcher._cond.notify_all()
        for conn in readers:
            try:
                conn.close()
            except Exception:
                pass
        if writer is not None:
            try:
                writer.close()
            except Exception:
                pass
        if permanent:
            _maybe_evict_batcher(self._batcher_key, batcher)

    def _ensure_writer(self) -> sqlite3.Connection:
        if self._fork_fenced:
            raise DomainError(
                "unsupported",
                "Measurement ledger cannot be reused after forking during an active database operation",
            )
        if self._permanently_closed:
            raise DomainError("closed", "Measurement ledger is closed")
        conn = self._write_conn
        if conn is not None:
            try:
                _ = conn.in_transaction
                return conn
            except sqlite3.Error:
                try:
                    conn.close()
                except Exception:
                    pass
                self._write_conn = None
        conn = self._open_raw_connection(readonly=False)
        self._write_conn = conn
        return conn

    def _discard_writer(self) -> None:
        conn = self._write_conn
        self._write_conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    @contextmanager
    def _connect(self):
        self._check_fork()
        if self._fork_fenced:
            raise DomainError(
                "unsupported",
                "Measurement ledger cannot be reused after forking during an active database operation",
            )
        with self._write_lock:
            self._write_depth += 1
            outer = self._write_depth == 1
            conn: sqlite3.Connection | None = None
            try:
                conn = self._ensure_writer()
                yield conn
                if outer and conn.in_transaction:
                    conn.commit()
            except BaseException as exc:
                if outer and conn is not None:
                    try:
                        if conn.in_transaction:
                            conn.rollback()
                    except Exception:
                        self._discard_writer()
                    if isinstance(exc, sqlite3.Error):
                        self._discard_writer()
                raise
            finally:
                self._write_depth -= 1

    @contextmanager
    def _read_connect(self):
        self._check_fork()
        opening = False
        with self._pool_lock:
            if self._fork_fenced:
                raise DomainError(
                    "unsupported",
                    "Measurement ledger cannot be reused after forking during an active database operation",
                )
            if self._permanently_closed:
                raise DomainError("closed", "Measurement ledger is closed")
            gen = self._close_gen
            owner_pid = self._pid
            conn = self._read_pool.pop() if self._read_pool else None
            if conn is not None:
                self._active_reader_conns.add(conn)
            else:
                self._opening_readers += 1
                opening = True
        broken = False
        try:
            if conn is not None:
                try:
                    _ = conn.in_transaction
                except sqlite3.Error:
                    dead = conn
                    conn = None
                    if os.getpid() == owner_pid:
                        with self._pool_lock:
                            self._active_reader_conns.discard(dead)
                            self._opening_readers += 1
                            opening = True
                        try:
                            dead.close()
                        except Exception:
                            pass
                    else:
                        _FORK_ABANDONED.append(dead)
            if conn is None:
                new_conn = self._open_raw_connection(readonly=True)
                if os.getpid() == owner_pid:
                    with self._pool_lock:
                        self._active_reader_conns.add(new_conn)
                        if opening:
                            self._opening_readers -= 1
                            opening = False
                conn = new_conn
            conn.execute("BEGIN")
            yield conn
        except sqlite3.Error:
            broken = True
            raise
        finally:
            if conn is not None:
                try:
                    if conn.in_transaction:
                        conn.rollback()
                except Exception:
                    broken = True
            reused = False
            if os.getpid() == owner_pid:
                with self._pool_lock:
                    if conn is not None:
                        self._active_reader_conns.discard(conn)
                    if opening:
                        self._opening_readers -= 1
                        opening = False
                    if (conn is not None and not broken and not self._permanently_closed
                            and not self._fork_fenced and gen == self._close_gen
                            and len(self._read_pool) < _READ_POOL_MAX):
                        self._read_pool.append(conn)
                        reused = True
                if conn is not None and not reused:
                    try:
                        conn.close()
                    except Exception:
                        pass
            elif conn is not None and conn not in _FORK_ABANDONED:
                # Forked while this reader was active: never call sqlite3_close() in child.
                _FORK_ABANDONED.append(conn)

    @staticmethod
    def _clear_dirty_rollups(db: sqlite3.Connection) -> None:
        dirty_row = db.execute("SELECT dirty FROM rollup_state WHERE id=1").fetchone()
        if dirty_row is not None and dirty_row[0]:
            for table in _ROLLUP_TABLES:
                db.execute(f"DELETE FROM {table}")
            db.execute("UPDATE rollup_state SET dirty=0 WHERE id=1")

    @staticmethod
    def _catch_up_defect_index(db: sqlite3.Connection, epoch: str, plan_id: str, start_seq: int, max_seq: int) -> None:
        """Build per-plan defect index strictly with Python json.loads for exact duplicate-key semantics."""
        cursor_seq = start_seq
        updates: dict[str, tuple[str, str, int]] = {}
        while cursor_seq < max_seq:
            chunk = db.execute(
                "SELECT sequence,payload FROM observations "
                "WHERE epoch=? AND plan_id=? AND sequence>? AND sequence<=? ORDER BY sequence LIMIT ?",
                (epoch, plan_id, cursor_seq, max_seq, _CATCHUP_CHUNK),
            ).fetchall()
            if not chunk:
                break
            for seq, raw in chunk:
                cursor_seq = seq
                entry = json.loads(raw)
                if entry.get("kind") == "defect":
                    d = entry["data"]
                    updates[d["defect_id"]] = (d["cause"], d["stage"], seq)
        if updates:
            db.executemany(
                "INSERT OR REPLACE INTO defect_index(epoch,plan_id,defect_id,cause,stage,last_sequence) "
                "VALUES(?,?,?,?,?,?)",
                ((epoch, plan_id, did, cause, stage, seq) for did, (cause, stage, seq) in updates.items()),
            )
        db.execute(
            "INSERT OR REPLACE INTO defect_index_state(epoch,plan_id,last_sequence) VALUES(?,?,?)",
            (epoch, plan_id, max_seq),
        )

    def record(self, value, provenance, recorded_at, service_version):
        validate_observation(value)
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        epoch = value["epoch"]
        plan_id = value["plan_id"]
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT sequence,digest FROM observations WHERE epoch=? AND source_record_id=?",
                                  (epoch, value["source_record_id"])).fetchone()
            if previous:
                if previous["digest"] != digest:
                    raise DomainError("conflict", "Source record ID already has different content")
                return {"sequence": previous["sequence"], "replayed": True}

            self._clear_dirty_rollups(db)
            prev_plan_max = db.execute(
                "SELECT COALESCE(MAX(sequence),0) FROM observations WHERE epoch=? AND plan_id=?",
                (epoch, plan_id),
            ).fetchone()[0]
            idx_row = db.execute(
                "SELECT last_sequence FROM defect_index_state WHERE epoch=? AND plan_id=?",
                (epoch, plan_id),
            ).fetchone()
            idx_seq = idx_row[0] if idx_row is not None else 0

            data = value["data"]
            rework = value["kind"] == "effort" and data["corrective_rework"]
            if value["kind"] == "defect" or rework:
                if prev_plan_max > idx_seq:
                    self._catch_up_defect_index(db, epoch, plan_id, idx_seq, prev_plan_max)
                    idx_seq = prev_plan_max
                defect_id = data["cause_id"] if rework else data["defect_id"]
                found = db.execute(
                    "SELECT cause,stage FROM defect_index WHERE epoch=? AND plan_id=? AND defect_id=?",
                    (epoch, plan_id, defect_id),
                ).fetchone()
                if rework:
                    if found is None:
                        raise DomainError("invalid", "Rework must link a recorded defect in this plan")
                elif found is not None:
                    if found[0] != data["cause"] or found[1] != data["stage"]:
                        raise DomainError("conflict", "A defect's cause and stage are immutable")

            payload = {**value, "provenance": provenance, "recorded_at": recorded_at, "service_version": service_version}
            cursor = db.execute(
                "INSERT INTO observations(epoch,plan_id,source_record_id,digest,payload) VALUES(?,?,?,?,?)",
                (epoch, plan_id, value["source_record_id"], digest, json.dumps(payload, allow_nan=False)),
            )
            new_seq = cursor.lastrowid
            # Keep defect_index current without calling json.loads on ordinary efforts.
            if idx_seq == prev_plan_max:
                if value["kind"] == "defect":
                    db.execute(
                        "INSERT OR REPLACE INTO defect_index(epoch,plan_id,defect_id,cause,stage,last_sequence) "
                        "VALUES(?,?,?,?,?,?)",
                        (epoch, plan_id, data["defect_id"], data["cause"], data["stage"], new_seq),
                    )
                db.execute(
                    "INSERT OR REPLACE INTO defect_index_state(epoch,plan_id,last_sequence) VALUES(?,?,?)",
                    (epoch, plan_id, new_seq),
                )
            return {"sequence": new_seq, "replayed": False}

    def check_limit(self, epoch, plan_id=None) -> None:
        with self._read_connect() as db:
            self._check_limit_on(db, epoch, plan_id)

    @staticmethod
    def _check_limit_on(db: sqlite3.Connection, epoch, plan_id=None) -> None:
        scope = " FROM observations WHERE epoch=?"
        args = [epoch]
        if plan_id is not None:
            scope += " AND plan_id=?"
            args.append(plan_id)
        if db.execute("SELECT 1" + scope + " LIMIT 1 OFFSET ?", (*args, MAX_ROWS)).fetchone():
            raise DomainError("limit_exceeded", "Select one plan to bound measurement aggregation")

    def rows(self, epoch, plan_id=None):
        scope = " FROM observations WHERE epoch=?"
        args = [epoch]
        if plan_id is not None:
            scope += " AND plan_id=?"
            args.append(plan_id)
        with self._read_connect() as db:
            # Check the limit without fetching payloads. Both reads see the
            # same WAL snapshot even when another client appends a receipt.
            if db.execute("SELECT 1" + scope + " LIMIT 1 OFFSET ?", (*args, MAX_ROWS)).fetchone():
                raise DomainError("limit_exceeded", "Select one plan to bound measurement aggregation")
            raw_rows = db.execute("SELECT sequence,payload" + scope + " ORDER BY sequence", args).fetchall()
        return [{**json.loads(r[1]), "sequence": r[0]} for r in raw_rows]

    @property
    def dropped_calls(self) -> int:
        self._check_fork()
        with self._batcher._lock:
            return self._sync_dropped_calls + self._bg_dropped_calls

    @property
    def background_dropped_calls(self) -> int:
        self._check_fork()
        with self._batcher._lock:
            return self._bg_dropped_calls

    @property
    def _pending_calls(self) -> deque[_PendingCall]:
        return self._batcher._pending_calls

    def _flush_batch_locked(
        self,
        rows: list[tuple[str, str, float, str, str]],
        *,
        busy_timeout_ms: int | None = None,
        on_before_commit=None,
    ) -> int:
        """Commit one coalesced batch of call traces. Caller must hold _write_lock."""
        with self._connect() as db:
            if busy_timeout_ms is not None:
                db.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
            try:
                db.execute("BEGIN IMMEDIATE")
                db.executemany(
                    "INSERT INTO calls(observed_at,tool,duration_ms,outcome,service_code) VALUES(?,?,?,?,?)",
                    rows,
                )
                max_seq = db.execute("SELECT COALESCE(MAX(sequence), 0) FROM calls").fetchone()[0]
                if busy_timeout_ms is not None:
                    db.execute("PRAGMA busy_timeout = 2000")
                if on_before_commit is not None and rows:
                    on_before_commit(max_seq - len(rows) + 1, max_seq)
                return max_seq
            except BaseException:
                if busy_timeout_ms is not None:
                    try:
                        db.execute("PRAGMA busy_timeout = 2000")
                    except sqlite3.Error:
                        pass
                raise

    def _ensure_open_for_calls(self) -> None:
        self._check_fork()
        if self._fork_fenced:
            raise DomainError(
                "unsupported",
                "Measurement ledger cannot be reused after forking during an active database operation",
            )
        if self._permanently_closed:
            raise DomainError("closed", "Measurement ledger is closed")

    def call(self, tool, duration_ms, outcome, service_code):
        self._check_fork()
        if self._fork_fenced:
            raise DomainError(
                "unsupported",
                "Measurement ledger cannot be reused after forking during an active database operation",
            )
        if (
            not isinstance(tool, str)
            or not isinstance(outcome, str)
            or not isinstance(service_code, str)
            or type(duration_ms) not in (int, float)
            or not math.isfinite(duration_ms)
        ):
            raise DomainError("invalid", "Invalid call trace values")
        row = (datetime.now(timezone.utc).isoformat(), tool, float(duration_ms), outcome, service_code)
        self._batcher.enqueue(self, row)

    def _refresh_call_stats(self) -> None:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT dirty FROM call_stats WHERE id=1").fetchone()
            if row is None or row[0]:
                total = db.execute("SELECT count(*) FROM calls").fetchone()[0]
                db.execute("INSERT OR REPLACE INTO call_stats(id,total_count,dirty) VALUES(1,?,0)", (total,))

    @staticmethod
    def _calls_on(db: sqlite3.Connection, limit=20) -> tuple[dict, bool]:
        row = db.execute("SELECT total_count,dirty FROM call_stats WHERE id=1").fetchone()
        if row is not None and not row[1]:
            total = row[0]
            was_dirty = False
        else:
            total = db.execute("SELECT count(*) FROM calls").fetchone()[0]
            was_dirty = True
        rows = [dict(r) for r in db.execute("SELECT * FROM calls ORDER BY sequence DESC LIMIT ?", (limit,))]
        return {"count": total, "recent": rows, "scope": "MCP tool calls observed by this server only"}, was_dirty

    def _calls_on_folded(self, db: sqlite3.Connection, limit: int = 20) -> tuple[dict, bool]:
        result, was_dirty = self._calls_on(db, limit)
        recent = result["recent"]
        if recent:
            db_max_seq = recent[0]["sequence"]
        elif result["count"] == 0:
            db_max_seq = 0
        else:
            db_max_seq = db.execute("SELECT COALESCE(MAX(sequence), 0) FROM calls").fetchone()[0]
        extra = self._batcher.uncommitted_after_seq(db_max_seq)
        if not extra:
            return result, was_dirty
        folded = [
            {
                "sequence": seq,
                "observed_at": row[0],
                "tool": row[1],
                "duration_ms": row[2],
                "outcome": row[3],
                "service_code": row[4],
            }
            for seq, row in reversed(extra)
        ]
        if limit <= 0:
            merged_recent: list[dict] = []
        else:
            merged_recent = (folded + recent)[:limit]
        return (
            {
                "count": result["count"] + len(extra),
                "recent": merged_recent,
                "scope": result["scope"],
            },
            was_dirty,
        )

    def calls(self, limit=20):
        self._ensure_open_for_calls()
        self._batcher.try_flush_for_read(self)
        with self._batcher.fold_read_scope():
            with self._read_connect() as db:
                result, was_dirty = self._calls_on_folded(db, limit)
        if was_dirty:
            try:
                self._refresh_call_stats()
            except Exception:
                pass
        return result

    # ------------------------------------------------------------------ incremental rollups
    @staticmethod
    def _load_plan_acc_for_update(db: sqlite3.Connection, epoch: str, plan_id: str) -> _PlanAccumulator:
        acc = _PlanAccumulator()
        row = db.execute(
            "SELECT last_sequence,observation_count,case_kind,defect_max_seq FROM rollup_plan WHERE epoch=? AND plan_id=?",
            (epoch, plan_id),
        ).fetchone()
        if row is not None:
            acc.last_sequence, acc.observation_count, acc.case_kind, acc.defect_max_seq = row[0], row[1], row[2], row[3]
            for metric, max_seq in db.execute(
                "SELECT metric,max_seq FROM rollup_coverage WHERE epoch=? AND plan_id=?", (epoch, plan_id)
            ):
                acc.covered[metric] = max_seq
            for (metric, all_cnt, all_sum, all_max, rwk, rwu, rw_sum, est_cnt, est_sum) in db.execute(
                "SELECT metric,all_count,all_sum,all_max_seq,rework_known_count,rework_unknown_count,"
                "rework_sum,est_count,est_sum FROM rollup_metrics WHERE epoch=? AND plan_id=?",
                (epoch, plan_id),
            ):
                acc.metrics[metric] = [
                    all_cnt, _decode_num(all_sum), all_max, rwk, rwu,
                    _decode_num(rw_sum), est_cnt, _decode_num(est_sum),
                ]
            for key, first_order, ksum, rwsum in db.execute(
                "SELECT money_key,first_order,known_sum,rework_known_sum FROM rollup_money "
                "WHERE epoch=? AND plan_id=? ORDER BY first_order",
                (epoch, plan_id),
            ):
                acc.money[key] = [first_order, _decode_num(ksum), _decode_num(rwsum)]
        return acc

    @staticmethod
    def _flush_chunk_append_only(db: sqlite3.Connection, epoch: str, touched: dict[str, _PlanAccumulator]) -> None:
        ctx_rows = []
        out_rows = []
        for pid, acc in touched.items():
            if acc._new_contexts:
                for seq, entry_json in acc._new_contexts:
                    ctx_rows.append((epoch, pid, seq, entry_json))
                acc._new_contexts.clear()
            if acc._new_outcomes:
                for step_id, seq, obs_us, att_id, role, status, rv_json in acc._new_outcomes:
                    out_rows.append((epoch, pid, step_id, seq, obs_us, att_id, role, status, rv_json))
                acc._new_outcomes.clear()
        if ctx_rows:
            db.executemany(
                "INSERT OR REPLACE INTO rollup_contexts(epoch,plan_id,sequence,entry_json) VALUES(?,?,?,?)",
                ctx_rows,
            )
        if out_rows:
            db.executemany(
                "INSERT OR REPLACE INTO rollup_outcomes"
                "(epoch,plan_id,step_id,sequence,observed_us,attempt_id,role,status,result_version) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                out_rows,
            )

    def _catch_up(self, epoch: str, plan_id: str | None = None) -> None:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._check_limit_on(db, epoch, plan_id)
            self._clear_dirty_rollups(db)

            if plan_id is not None:
                max_seq = db.execute(
                    "SELECT COALESCE(MAX(sequence),0) FROM observations WHERE epoch=? AND plan_id=?",
                    (epoch, plan_id),
                ).fetchone()[0]
                row = db.execute(
                    "SELECT last_sequence FROM rollup_plan WHERE epoch=? AND plan_id=?", (epoch, plan_id)
                ).fetchone()
                start_seq = row[0] if row is not None else 0
                if max_seq <= start_seq:
                    return
                plan_watermarks = {plan_id: start_seq}
            else:
                max_seq = db.execute(
                    "SELECT COALESCE(MAX(sequence),0) FROM observations WHERE epoch=?", (epoch,)
                ).fetchone()[0]
                row = db.execute("SELECT last_sequence FROM rollup_epoch WHERE epoch=?", (epoch,)).fetchone()
                start_seq = row[0] if row is not None else 0
                if max_seq <= start_seq:
                    return
                plan_watermarks = {
                    pid: lseq for pid, lseq in db.execute(
                        "SELECT plan_id,last_sequence FROM rollup_plan WHERE epoch=?", (epoch,)
                    )
                }

            touched: dict[str, _PlanAccumulator] = {}
            cursor_seq = start_seq
            while cursor_seq < max_seq:
                if plan_id is not None:
                    chunk = db.execute(
                        "SELECT sequence,plan_id,payload FROM observations "
                        "WHERE epoch=? AND plan_id=? AND sequence>? AND sequence<=? ORDER BY sequence LIMIT ?",
                        (epoch, plan_id, cursor_seq, max_seq, _CATCHUP_CHUNK),
                    ).fetchall()
                else:
                    chunk = db.execute(
                        "SELECT sequence,plan_id,payload FROM observations "
                        "WHERE epoch=? AND sequence>? AND sequence<=? ORDER BY sequence LIMIT ?",
                        (epoch, cursor_seq, max_seq, _CATCHUP_CHUNK),
                    ).fetchall()
                if not chunk:
                    break
                for seq, pid, raw in chunk:
                    cursor_seq = seq
                    if seq <= plan_watermarks.get(pid, 0):
                        continue
                    acc = touched.get(pid)
                    if acc is None:
                        acc = self._load_plan_acc_for_update(db, epoch, pid)
                        touched[pid] = acc
                    obs = json.loads(raw)
                    acc.apply(seq, obs, track_mutations=True)
                    acc.last_sequence = seq
                    plan_watermarks[pid] = seq
                self._flush_chunk_append_only(db, epoch, touched)

            # Flush aggregated per-plan state once at commit
            plan_rows = []
            cov_rows = []
            metric_rows = []
            money_rows = []
            defect_rows = []
            interval_rows = []
            for pid, acc in touched.items():
                plan_rows.append((epoch, pid, acc.last_sequence, acc.observation_count, acc.case_kind, acc.defect_max_seq))
                for metric in acc._dirty_coverage:
                    cov_rows.append((epoch, pid, metric, acc.covered[metric]))
                for metric in acc._dirty_metrics:
                    st = acc.metrics[metric]
                    metric_rows.append((
                        epoch, pid, metric, st[0], _encode_num(st[1]), st[2],
                        st[3], st[4], _encode_num(st[5]), st[6], _encode_num(st[7]),
                    ))
                for key in acc._dirty_money:
                    b = acc.money[key]
                    money_rows.append((epoch, pid, key, b[0], _encode_num(b[1]), _encode_num(b[2])))
                for did, (stg, sts) in acc._dirty_defects.items():
                    defect_rows.append((epoch, pid, did, stg, sts))
                for tk in acc._dirty_intervals:
                    spans = acc.intervals_raw[tk]
                    existing = db.execute(
                        "SELECT spans_json FROM rollup_intervals WHERE epoch=? AND plan_id=? AND time_kind=?",
                        (epoch, pid, tk),
                    ).fetchone()
                    if existing is not None:
                        prior = [(s, e) for s, e in json.loads(existing[0])]
                        spans = prior + spans
                    merged = _merge_us_intervals(spans)
                    total_sec = _merged_us_seconds(merged)
                    interval_rows.append((epoch, pid, tk, json.dumps(merged, separators=(",", ":")), total_sec))

            if plan_rows:
                db.executemany(
                    "INSERT OR REPLACE INTO rollup_plan"
                    "(epoch,plan_id,last_sequence,observation_count,case_kind,defect_max_seq) VALUES(?,?,?,?,?,?)",
                    plan_rows,
                )
            if cov_rows:
                db.executemany(
                    "INSERT OR REPLACE INTO rollup_coverage(epoch,plan_id,metric,max_seq) VALUES(?,?,?,?)",
                    cov_rows,
                )
            if metric_rows:
                db.executemany(
                    "INSERT OR REPLACE INTO rollup_metrics"
                    "(epoch,plan_id,metric,all_count,all_sum,all_max_seq,rework_known_count,"
                    "rework_unknown_count,rework_sum,est_count,est_sum) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    metric_rows,
                )
            if money_rows:
                db.executemany(
                    "INSERT OR REPLACE INTO rollup_money"
                    "(epoch,plan_id,money_key,first_order,known_sum,rework_known_sum) VALUES(?,?,?,?,?,?)",
                    money_rows,
                )
            if defect_rows:
                db.executemany(
                    "INSERT OR REPLACE INTO rollup_defects(epoch,plan_id,defect_id,stage,status) VALUES(?,?,?,?,?)",
                    defect_rows,
                )
            if interval_rows:
                db.executemany(
                    "INSERT OR REPLACE INTO rollup_intervals"
                    "(epoch,plan_id,time_kind,spans_json,total_seconds) VALUES(?,?,?,?,?)",
                    interval_rows,
                )
            if plan_id is None:
                db.execute(
                    "INSERT OR REPLACE INTO rollup_epoch(epoch,last_sequence) VALUES(?,?)",
                    (epoch, max_seq),
                )

    @staticmethod
    def _load_rollups_snapshot(db: sqlite3.Connection, epoch: str, plan_id: str | None) -> dict[str, _PlanAccumulator]:
        by_plan: dict[str, _PlanAccumulator] = {}

        def get_acc(pid: str) -> _PlanAccumulator:
            acc = by_plan.get(pid)
            if acc is None:
                acc = _PlanAccumulator()
                by_plan[pid] = acc
            return acc

        where = "WHERE epoch=?" + (" AND plan_id=?" if plan_id is not None else "")
        args = (epoch, plan_id) if plan_id is not None else (epoch,)

        for pid, lseq, obs_cnt, case_kind, def_max in db.execute(
            "SELECT plan_id,last_sequence,observation_count,case_kind,defect_max_seq FROM rollup_plan " + where, args
        ):
            acc = get_acc(pid)
            acc.last_sequence = lseq
            acc.observation_count = obs_cnt
            acc.case_kind = case_kind
            acc.defect_max_seq = def_max
            acc.defect_summary = (0, 0, 0, 0)

        for pid, entry_json in db.execute(
            "SELECT plan_id,entry_json FROM rollup_contexts " + where + " ORDER BY plan_id, sequence", args
        ):
            get_acc(pid).versions.append(json.loads(entry_json))

        for pid, metric, max_seq in db.execute(
            "SELECT plan_id,metric,max_seq FROM rollup_coverage " + where, args
        ):
            get_acc(pid).covered[metric] = max_seq

        for (pid, metric, all_cnt, all_sum, all_max, rwk, rwu, rw_sum, est_cnt, est_sum) in db.execute(
            "SELECT plan_id,metric,all_count,all_sum,all_max_seq,rework_known_count,rework_unknown_count,"
            "rework_sum,est_count,est_sum FROM rollup_metrics " + where, args
        ):
            get_acc(pid).metrics[metric] = [
                all_cnt, _decode_num(all_sum), all_max, rwk, rwu,
                _decode_num(rw_sum), est_cnt, _decode_num(est_sum),
            ]

        for pid, key, first_order, ksum, rwsum in db.execute(
            "SELECT plan_id,money_key,first_order,known_sum,rework_known_sum FROM rollup_money "
            + where + " ORDER BY plan_id, first_order",
            args,
        ):
            get_acc(pid).money[key] = [first_order, _decode_num(ksum), _decode_num(rwsum)]

        for pid, total, caught, escaped, open_cnt in db.execute(
            "SELECT plan_id, COUNT(*), SUM(stage='caught'), SUM(stage='escaped'), SUM(status='open') "
            "FROM rollup_defects " + where + " GROUP BY plan_id",
            args,
        ):
            get_acc(pid).defect_summary = (total, caught or 0, escaped or 0, open_cnt or 0)

        for pid, tk, total_sec in db.execute(
            "SELECT plan_id,time_kind,total_seconds FROM rollup_intervals " + where, args
        ):
            get_acc(pid).intervals_seconds[tk] = total_sec

        for pid, step_id, seq, obs_us, att_id, role, status, rv_raw in db.execute(
            "SELECT plan_id,step_id,sequence,observed_us,attempt_id,role,status,result_version "
            "FROM rollup_outcomes " + where,
            args,
        ):
            get_acc(pid).outcomes_by_step[step_id].append(
                (seq, obs_us, att_id, role, status, _decode_json_optional(rv_raw))
            )

        return by_plan

    @staticmethod
    def _build_from_raw_snapshot(db: sqlite3.Connection, epoch: str, plan_id: str | None) -> dict[str, _PlanAccumulator]:
        """Build accumulators exclusively from raw observations (never reading stale rollup tables)."""
        by_plan: dict[str, _PlanAccumulator] = {}
        if plan_id is not None:
            cursor = db.execute(
                "SELECT sequence,plan_id,payload FROM observations "
                "WHERE epoch=? AND plan_id=? ORDER BY sequence",
                (epoch, plan_id),
            )
        else:
            cursor = db.execute(
                "SELECT sequence,plan_id,payload FROM observations "
                "WHERE epoch=? ORDER BY sequence",
                (epoch,),
            )
        for seq, pid, raw in cursor:
            acc = by_plan.get(pid)
            if acc is None:
                acc = _PlanAccumulator()
                by_plan[pid] = acc
            acc.apply(seq, json.loads(raw), track_mutations=False)
            acc.last_sequence = seq
        return by_plan

    @staticmethod
    def _fold_tail_in_snapshot(db: sqlite3.Connection, epoch: str, plan_id: str | None,
                               start_seq: int, max_seq: int, by_plan: dict[str, _PlanAccumulator]) -> None:
        if plan_id is not None:
            tail = db.execute(
                "SELECT sequence,plan_id,payload FROM observations "
                "WHERE epoch=? AND plan_id=? AND sequence>? AND sequence<=? ORDER BY sequence",
                (epoch, plan_id, start_seq, max_seq),
            ).fetchall()
        else:
            tail = db.execute(
                "SELECT sequence,plan_id,payload FROM observations "
                "WHERE epoch=? AND sequence>? AND sequence<=? ORDER BY sequence",
                (epoch, start_seq, max_seq),
            ).fetchall()
        for seq, pid, raw in tail:
            acc = by_plan.get(pid)
            if acc is None:
                acc = _PlanAccumulator()
                by_plan[pid] = acc
            if seq <= acc.last_sequence:
                continue
            obs = json.loads(raw)
            kind = obs["kind"]
            if kind == "defect" and acc.defect_summary is not None:
                for did, stg, sts in db.execute(
                    "SELECT defect_id,stage,status FROM rollup_defects WHERE epoch=? AND plan_id=?", (epoch, pid)
                ):
                    acc.defects[did] = (stg, sts)
                acc.defect_summary = None
            elif kind == "effort":
                data = obs["data"]
                tk = data.get("time_kind")
                if tk is not None and data["source"] != "estimate" and tk not in acc._loaded_intervals:
                    acc._loaded_intervals.add(tk)
                    existing = db.execute(
                        "SELECT spans_json FROM rollup_intervals WHERE epoch=? AND plan_id=? AND time_kind=?",
                        (epoch, pid, tk),
                    ).fetchone()
                    if existing is not None:
                        acc.intervals_raw[tk].extend((s, e) for s, e in json.loads(existing[0]))
            acc.apply(seq, obs, track_mutations=False)
            acc.last_sequence = seq

    def aggregate_report(self, epoch: str, cases: list[dict], service_version,
                         plan_id: str | None = None, after: int = 0, limit: int = 100) -> tuple[dict, list[dict], int | None, dict]:
        """Compute report + paginated observations + calls in one consistent WAL snapshot."""
        self._ensure_open_for_calls()
        self._batcher.try_flush_for_read(self)
        for attempt in range(2):
            need_catchup = False
            calls_dirty = False
            with self._batcher.fold_read_scope():
                with self._read_connect() as db:
                    self._check_limit_on(db, epoch, plan_id)
                    dirty_row = db.execute("SELECT dirty FROM rollup_state WHERE id=1").fetchone()
                    dirty = bool(dirty_row and dirty_row[0])
                    if plan_id is not None:
                        max_seq = db.execute(
                            "SELECT COALESCE(MAX(sequence),0) FROM observations WHERE epoch=? AND plan_id=?",
                            (epoch, plan_id),
                        ).fetchone()[0]
                        wrow = db.execute(
                            "SELECT last_sequence FROM rollup_plan WHERE epoch=? AND plan_id=?", (epoch, plan_id)
                        ).fetchone()
                    else:
                        max_seq = db.execute(
                            "SELECT COALESCE(MAX(sequence),0) FROM observations WHERE epoch=?", (epoch,)
                        ).fetchone()[0]
                        wrow = db.execute("SELECT last_sequence FROM rollup_epoch WHERE epoch=?", (epoch,)).fetchone()
                    rollup_seq = wrow[0] if wrow is not None else 0

                    if (dirty or max_seq != rollup_seq) and attempt == 0:
                        need_catchup = True
                    else:
                        if not cases:
                            by_plan: dict[str, _PlanAccumulator] = {}
                        elif dirty or max_seq < rollup_seq:
                            # Concurrent mutation/deletion invalidated rollups: rebuild purely from raw rows.
                            by_plan = self._build_from_raw_snapshot(db, epoch, plan_id)
                        else:
                            by_plan = self._load_rollups_snapshot(db, epoch, plan_id)
                            if max_seq > rollup_seq:
                                self._fold_tail_in_snapshot(db, epoch, plan_id, rollup_seq, max_seq, by_plan)

                        # Paginate observations directly in SQL inside the exact same WAL snapshot
                        if after >= _INT64_MAX:
                            page_raw = []
                        elif plan_id is not None:
                            page_raw = db.execute(
                                "SELECT sequence,payload FROM observations "
                                "WHERE epoch=? AND plan_id=? AND sequence>? ORDER BY sequence LIMIT ?",
                                (epoch, plan_id, after, limit + 1),
                            ).fetchall()
                        else:
                            page_raw = db.execute(
                                "SELECT sequence,payload FROM observations "
                                "WHERE epoch=? AND sequence>? ORDER BY sequence LIMIT ?",
                                (epoch, after, limit + 1),
                            ).fetchall()
                        mcp_calls, calls_dirty = self._calls_on_folded(db)

            if need_catchup:
                self._catch_up(epoch, plan_id)
                continue

            if calls_dirty:
                try:
                    self._refresh_call_stats()
                except Exception:
                    pass

            page_rows = [{**json.loads(r[1]), "sequence": r[0]} for r in page_raw[:limit]]
            next_after = page_rows[limit - 1]["sequence"] if len(page_raw) > limit else None
            result = _assemble_report(cases, by_plan, service_version)
            return result, page_rows, next_after, mcp_calls

        raise AssertionError("Unreachable")  # pragma: no cover


def report(cases, observations, service_version):
    by_plan: dict[str, _PlanAccumulator] = {}
    for observation in observations:
        pid = observation["plan_id"]
        acc = by_plan.get(pid)
        if acc is None:
            acc = _PlanAccumulator()
            by_plan[pid] = acc
        acc.apply(observation["sequence"], observation, track_mutations=False)
    return _assemble_report(cases, by_plan, service_version)
