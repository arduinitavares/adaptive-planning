"""Read-only links from optional measurements to the canonical service."""
from __future__ import annotations

from collections import defaultdict
from contextlib import nullcontext
import copy
import json
import logging
import os
from pathlib import Path
import sqlite3
import threading

from adaptive_planning import measurements
from adaptive_planning.ownership import hash_token, _require_attempt_capability
from adaptive_planning.types import DomainError

_LEDGER_INIT_LOCK = threading.Lock()
_DROPS_LOCK = threading.Lock()
_CANONICAL_CACHE_LOCK = threading.Lock()
_SCALAR_TYPES = frozenset((str, int, float, bool, type(None)))
_CASE_KEYS = frozenset(("plan_id", "title", "status", "created_at", "steps", "lifecycle"))
_LIFE_DICT_KEYS = frozenset(("checkpoints", "reassessments"))
_LIFE_LIST_KEYS = frozenset(("closed_attempt_elapsed_seconds", "acceptance_elapsed_seconds"))


def _clone_value(value):
    t = type(value)
    if t in _SCALAR_TYPES:
        return value
    if t is dict:
        return {k: (v if type(v) in _SCALAR_TYPES else _clone_value(v)) for k, v in value.items()}
    if t is list:
        return [v if type(v) in _SCALAR_TYPES else _clone_value(v) for v in value]
    return copy.deepcopy(value)


def _is_standard_cases(cases: list[dict]) -> bool:
    for case in cases:
        if type(case) is not dict or case.keys() != _CASE_KEYS:
            return False
        for key in ("plan_id", "title", "status", "created_at"):
            if type(case[key]) not in _SCALAR_TYPES:
                return False
        steps = case["steps"]
        if type(steps) is not list:
            return False
        for step in steps:
            if type(step) is not dict or any(type(v) not in _SCALAR_TYPES for v in step.values()):
                return False
        life = case["lifecycle"]
        if type(life) is not dict:
            return False
        for k, v in life.items():
            if type(v) in _SCALAR_TYPES:
                continue
            if k in _LIFE_DICT_KEYS:
                if type(v) is not dict or any(type(x) not in _SCALAR_TYPES for x in v.values()):
                    return False
            elif k in _LIFE_LIST_KEYS:
                if type(v) is not list or any(type(x) not in _SCALAR_TYPES for x in v):
                    return False
            elif k == "trace":
                if type(v) is not list or any(
                    type(ev) is not dict or any(type(x) not in _SCALAR_TYPES for x in ev.values())
                    for ev in v
                ):
                    return False
            else:
                return False
        if not (_LIFE_DICT_KEYS <= life.keys() and _LIFE_LIST_KEYS <= life.keys() and "trace" in life):
            return False
    return True


def _fast_clone_cases(cases: list[dict]) -> list[dict]:
    out = []
    for c in cases:
        life = c["lifecycle"]
        out.append({
            "plan_id": c["plan_id"],
            "title": c["title"],
            "status": c["status"],
            "created_at": c["created_at"],
            "steps": [dict(s) for s in c["steps"]],
            "lifecycle": {
                **life,
                "checkpoints": dict(life["checkpoints"]),
                "reassessments": dict(life["reassessments"]),
                "closed_attempt_elapsed_seconds": list(life["closed_attempt_elapsed_seconds"]),
                "acceptance_elapsed_seconds": list(life["acceptance_elapsed_seconds"]),
                "trace": [dict(ev) for ev in life["trace"]],
            },
        })
    return out


def _lstat_entry(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _lstat_db_files(db_path: Path | None) -> tuple | None:
    """Inspect DB/WAL/SHM/journal metadata with lstat() only (never open()/close() live DB FDs)."""
    if db_path is None:
        return None
    try:
        db_stat = _lstat_entry(db_path)
        if db_stat is None:
            return None
        base = str(db_path)
        wal_stat = _lstat_entry(Path(base + "-wal"))
        # A 0-byte -wal (created ephemerally by Store._connect() when idle) contains zero
        # committed WAL frames; normalize empty WAL/SHM so idle reads hit the cache.
        if wal_stat is None or wal_stat[2] == 0:
            wal_token = None
            shm_token = None
        else:
            wal_token = wal_stat
            shm_token = _lstat_entry(Path(base + "-shm"))
        journal_stat = _lstat_entry(Path(base + "-journal"))
        journal_token = None if (journal_stat is None or journal_stat[2] == 0) else journal_stat
        return (db_stat, wal_token, shm_token, journal_token)
    except OSError:
        return None


def _canonical_sql_fingerprint(db: sqlite3.Connection, epoch: str, rows: list[tuple]) -> tuple[tuple, int]:
    """O(1)/small-table SQL fingerprint inside the already-open Store.read() snapshot."""
    schema_ver = db.execute("PRAGMA schema_version").fetchone()[0]
    store_seq = db.execute("SELECT COALESCE(MAX(sequence), 0) FROM events").fetchone()[0]
    plan_fp = db.execute(
        "SELECT COUNT(*), COALESCE(MAX(revision), 0), COALESCE(MAX(updated_at), '') FROM plans"
    ).fetchone()
    att_fp = db.execute("SELECT COUNT(*), COALESCE(SUM(version), 0) FROM attempts").fetchone()
    step_fp = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(state='complete'), 0), COALESCE(SUM(state='pending'), 0), "
        "COALESCE(SUM(state='retired'), 0), COALESCE(SUM(state='blocked'), 0) FROM steps"
    ).fetchone()
    counts = db.execute(
        "SELECT "
        "(SELECT COUNT(*) FROM checkpoints), "
        "(SELECT COUNT(*) FROM reviews), "
        "(SELECT COUNT(*) FROM holds WHERE active=1), "
        "(SELECT COUNT(*) FROM result_versions)"
    ).fetchone()
    fp = (epoch, schema_ver, store_seq, plan_fp, att_fp, step_fp, counts, tuple(rows))
    return fp, store_seq


def _measurement_op(service):
    store = getattr(service, "_store", None)
    op = getattr(store, "measurement_operation", None)
    return op() if op is not None else nullcontext()


def _register_on_store(store, led) -> None:
    register = getattr(store, "register_measurement_ledger", None)
    if register is not None:
        register(led)
        return
    ledgers = getattr(store, "_measurement_ledgers", None)
    if ledgers is None:
        return
    lock = getattr(store, "_lock", None)
    if lock is not None:
        with lock:
            ledgers.append(led)
    else:
        ledgers.append(led)


def ledger(service):
    existing = getattr(service, "_measurement_ledger", None)
    if existing is not None:
        return existing
    with _measurement_op(service):
        with _LEDGER_INIT_LOCK:
            existing = getattr(service, "_measurement_ledger", None)
            if existing is not None:
                return existing
            version = measurements.fingerprint()
            led = measurements.Ledger(service._store.path.parent / "measurements.sqlite")
            try:
                _register_on_store(service._store, led)
            except BaseException:
                led.close(permanent=True)
                raise
            # Set version BEFORE publishing ledger so concurrent threads never observe
            # _measurement_ledger without _measurement_version.
            service._measurement_version = version
            service._measurement_ledger = led
            return led


def record(service, observation, orchestrator_token=None, attempt_token=None):
    measurements.validate_observation(observation)
    if orchestrator_token is not None and attempt_token is not None:
        raise DomainError("invalid", "Supply one attribution capability")

    def authorize(db):
        epoch = db.execute("SELECT epoch FROM installation WHERE id=1").fetchone()[0]
        if observation["epoch"] != epoch:
            raise DomainError("stale_epoch", "Installation epoch changed")
        plan_id = observation["plan_id"]
        plan = db.execute("SELECT generation,revision FROM plans WHERE plan_id=?", (plan_id,)).fetchone()
        if plan is None:
            raise DomainError("not_found", "Plan not found")
        step_id, attempt_id = observation["step_id"], observation["attempt_id"]
        if step_id and db.execute("SELECT 1 FROM steps WHERE plan_id=? AND step_id=?", (plan_id, step_id)).fetchone() is None:
            raise DomainError("not_found", "Step not found")
        attempt = None
        if attempt_id:
            attempt = db.execute("SELECT step_id,assignee,state,payload FROM attempts WHERE plan_id=? AND attempt_id=?", (plan_id, attempt_id)).fetchone()
            if attempt is None or step_id is not None and attempt[0] != step_id:
                raise DomainError("not_found", "Attempt scope does not match")
        cp = observation["checkpoint_sequence"]
        if cp is not None:
            checkpoint = db.execute("SELECT outcome FROM checkpoints WHERE plan_id=? AND attempt_id=? AND sequence=?", (plan_id, attempt_id, cp)).fetchone()
            if checkpoint is None:
                raise DomainError("not_found", "Checkpoint scope does not match")
        role = "service_bearer_context"
        if orchestrator_token is not None:
            if not isinstance(orchestrator_token, str) or not orchestrator_token:
                raise DomainError("forbidden", "Invalid attribution capability")
            cap = db.execute("SELECT revoked,valid_until FROM capabilities WHERE epoch=? AND plan_id=? AND role='orchestrator' AND secret_hash=?", (epoch, plan_id, hash_token(orchestrator_token))).fetchone()
            if cap is None or cap[1] is not None:
                raise DomainError("forbidden", "Invalid attribution capability")
            if cap[0]:
                raise DomainError("fenced", "Attribution capability was fenced")
            role = "orchestrator"
        elif attempt_token is not None:
            _require_attempt_capability(db, plan_id, plan[0], attempt_id, attempt_token)
            if not step_id or observation["kind"] == "coverage":
                raise DomainError("forbidden", "Worker observations require exact step scope")
            role = "attempt"
        elif observation["kind"] != "context":
            raise DomainError("forbidden", "An attribution capability is required")
        if observation["kind"] == "outcome" and observation["data"]["status"] == "verified":
            data = observation["data"]
            accepted = json.loads(attempt[3]) if attempt else {}
            state = db.execute("SELECT state FROM steps WHERE plan_id=? AND step_id=?", (plan_id, step_id)).fetchone()[0]
            if (role != "orchestrator" or attempt[2] != "accepted" or state != "complete" or checkpoint[0] != "passed"
                    or accepted.get("checkpoint_sequence") != cp or accepted.get("result_version") != data["result_version"]
                    or data["verifier"] == attempt[1]):
                raise DomainError("invalid", "Independent verification must match the current accepted output")
        return {"role": role, "checked_plan_revision": plan[1]}

    provenance = service._run_read(authorize)
    try:
        with _measurement_op(service):
            store = ledger(service)
            return store.record(observation, provenance, service._clock().isoformat(), service._measurement_version)
    except sqlite3.OperationalError:
        raise DomainError("busy", "Measurement ledger unavailable") from None


def read(service, plan_id=None, after=0, limit=100):
    if (plan_id is not None and (not isinstance(plan_id, str) or not plan_id.strip())
            or type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 100):
        raise DomainError("invalid", "Invalid measurement page")

    def canonical(db):
        authority_store = getattr(service, "_store", None)
        db_path = getattr(authority_store, "path", None)
        write_gen_before = getattr(authority_store, "write_generation", None)
        # Sample write_generation and lstat BEFORE the first SQL statement acquires the WAL snapshot
        # so any concurrent commit after this point is guaranteed to mismatch the post-read check.
        lstat_before = _lstat_db_files(db_path) if write_gen_before is not None else None
        pid_now = os.getpid()

        epoch = db.execute("SELECT epoch FROM installation WHERE id=1").fetchone()[0]
        sql = "SELECT plan_id,title,status,created_at FROM plans"
        rows = db.execute(
            sql + (" WHERE plan_id=?" if plan_id else "") + " ORDER BY plan_id LIMIT 101",
            (plan_id,) if plan_id else (),
        ).fetchall()
        if plan_id and not rows:
            raise DomainError("not_found", "Plan not found")
        if len(rows) > 100:
            raise DomainError("limit_exceeded", "Select one plan for the report")

        # Fail fast on MAX_ROWS BEFORE running heavy canonical step/lifecycle projection.
        try:
            store = ledger(service)
            store.check_limit(epoch, plan_id)
        except sqlite3.OperationalError:
            raise DomainError("busy", "Measurement ledger unavailable") from None

        if not rows:
            return epoch, [], db.execute("SELECT COALESCE(max(sequence),0) FROM events").fetchone()[0]

        cache_key = None
        store_seq = None
        if write_gen_before is not None and lstat_before is not None:
            sql_fp, store_seq = _canonical_sql_fingerprint(db, epoch, rows)
            write_gen_now = getattr(authority_store, "write_generation", None)
            lstat_now = _lstat_db_files(db_path)
            if write_gen_now == write_gen_before and lstat_now == lstat_before:
                cache_key = (pid_now, plan_id, write_gen_before, lstat_before, sql_fp)
                with _CANONICAL_CACHE_LOCK:
                    entry = getattr(service, "_canonical_measurement_cache", None)
                    if entry is not None and entry[0] == cache_key:
                        cached_cases, is_std = entry[1], entry[2]
                    else:
                        cached_cases, is_std = None, False
                if cached_cases is not None:
                    return epoch, (_fast_clone_cases(cached_cases) if is_std else _clone_value(cached_cases)), store_seq

        plan_ids = [r[0] for r in rows]
        in_plans = ",".join("?" * len(plan_ids))

        steps_by_plan: dict[str, list[tuple[str, str]]] = defaultdict(list)
        complete_step_raw: dict[tuple[str, str], str] = {}
        for pid, sid, state, raw in db.execute(
            "SELECT plan_id,step_id,state,CASE WHEN state='complete' THEN payload ELSE NULL END "
            f"FROM steps WHERE plan_id IN ({in_plans}) ORDER BY plan_id, step_id",
            plan_ids,
        ):
            steps_by_plan[pid].append((sid, state))
            if raw is not None:
                complete_step_raw[(pid, sid)] = raw

        rv_created: dict[tuple[str, str], str] = {}
        rv_meta: dict[tuple[str, str, str], tuple[str, str, str, str | None]] = {}
        for pid, rv, sid, kind, ident, summ, dig, created in db.execute(
            f"SELECT plan_id,result_version,step_id,artifact_kind,identity,summary,digest,created_at "
            f"FROM result_versions WHERE plan_id IN ({in_plans})",
            plan_ids,
        ):
            rv_created[(pid, rv)] = created
            rv_meta[(pid, sid, rv)] = (kind, ident, summ, dig)

        from adaptive_planning.measurement_lifecycle import _LIVE_STATES, _span, derive_batch

        latest_attempt: dict[tuple[str, str], tuple[str, str | None]] = {}
        attempt_count: dict[str, int] = defaultdict(int)
        closed_by_plan: dict[str, list[float]] = defaultdict(list)
        live_steps: set[tuple[str, str]] = set()
        accepted_attempt_raw: dict[tuple[str, str], list[tuple[str, str, str, str]]] = defaultdict(list)

        for pid, aid, sid, assignee, state, def_ver, start, stop, raw in db.execute(
            f"SELECT plan_id,attempt_id,step_id,assignee,state,definition_version,started_at,stopped_at,payload "
            f"FROM attempts WHERE plan_id IN ({in_plans}) ORDER BY plan_id, rowid",
            plan_ids,
        ):
            data = json.loads(raw)
            rv = data.get("result_version") if isinstance(data, dict) else None
            latest_attempt[(pid, sid)] = (aid, rv)
            attempt_count[pid] += 1
            rv_key = (pid, rv) if isinstance(rv, str) and rv else None
            end_ts = rv_created[rv_key] if (rv_key is not None and rv_key in rv_created) else stop
            seconds = _span(start, end_ts)
            if seconds is not None:
                closed_by_plan[pid].append(seconds)
            if state in _LIVE_STATES:
                live_steps.add((pid, sid))
            elif state == "accepted":
                accepted_attempt_raw[(pid, sid)].append((aid, assignee, def_ver, raw))

        cases = []
        for pid, title, status, created_at in rows:
            steps = []
            for sid, state in steps_by_plan.get(pid, ()):
                current = latest_attempt.get((pid, sid))
                version = current[1] if current else None
                accepted_at = rv_created.get((pid, version)) if isinstance(version, str) and version else None
                steps.append({
                    "step_id": sid, "state": state, "attempt_id": current[0] if current else None,
                    "result_version": version, "accepted_at": accepted_at,
                })
            cases.append({"plan_id": pid, "title": title, "status": status, "created_at": created_at, "steps": steps})

        lifecycles = derive_batch(
            db, cases,
            preloaded={
                "complete_step_raw": complete_step_raw,
                "attempt_count": attempt_count,
                "closed_by_plan": closed_by_plan,
                "live_steps": live_steps,
                "accepted_attempt_raw": accepted_attempt_raw,
                "rv_meta": rv_meta,
            },
        )
        for case in cases:
            case["lifecycle"] = lifecycles[case["plan_id"]]

        if store_seq is None:
            store_seq = db.execute("SELECT COALESCE(max(sequence),0) FROM events").fetchone()[0]

        if cache_key is not None:
            write_gen_after = getattr(authority_store, "write_generation", None)
            lstat_after = _lstat_db_files(db_path)
            if write_gen_after == write_gen_before and lstat_after == lstat_before:
                is_std = _is_standard_cases(cases)
                detached = _fast_clone_cases(cases) if is_std else _clone_value(cases)
                with _CANONICAL_CACHE_LOCK:
                    service._canonical_measurement_cache = (cache_key, detached, is_std)

        return epoch, cases, store_seq

    epoch, cases, sequence = service._run_read(canonical)
    try:
        with _measurement_op(service):
            store = ledger(service)
            result, page_rows, next_after, mcp_calls = store.aggregate_report(
                epoch, cases, service._measurement_version, plan_id=plan_id, after=after, limit=limit
            )
        for case, item in zip(cases, result["plans"]):
            item["lifecycle"] = case["lifecycle"]
        from adaptive_planning.measurement_contract import contract
        result["receipt_contract"] = contract()
        result.update(
            epoch=epoch,
            canonical_store_sequence=sequence,
            observations=page_rows,
            next_after=next_after,
            mcp_calls=mcp_calls,
            collection_health={
                "dropped_call_traces_since_process_start": getattr(service, "_measurement_drops", 0),
                "lifecycle_source": "canonical_committed_records",
                "client_receipts": "instruction_driven; native usage availability varies",
            },
        )
        return result
    except sqlite3.OperationalError:
        raise DomainError("busy", "Measurement ledger unavailable") from None


def record_drop(service) -> None:
    with _DROPS_LOCK:
        service._measurement_drops = getattr(service, "_measurement_drops", 0) + 1
    logging.getLogger(__name__).warning("MCP measurement trace could not be retained")


def trace(service, tool, duration_ms, outcome):
    try:
        with _measurement_op(service):
            store = ledger(service)
            store.call(tool, duration_ms, outcome, service._measurement_version["code"])
    except Exception:
        record_drop(service)
