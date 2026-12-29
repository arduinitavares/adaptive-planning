"""Read-only links from optional measurements to the canonical service."""
from __future__ import annotations

from collections import defaultdict
from contextlib import nullcontext
import json
import logging
import sqlite3
import sys
import threading
import weakref

from adaptive_planning import measurements
from adaptive_planning.ownership import hash_token, _require_attempt_capability
from adaptive_planning.types import DomainError

_LEDGER_INIT_LOCK = threading.Lock()
_DROPS_LOCK = threading.Lock()


def _drain_pending_traces(service) -> None:
    transport_mod = sys.modules.get("adaptive_planning.transport")
    if transport_mod is not None:
        drain = getattr(transport_mod, "drain_traces", None)
        if drain is not None:
            drain(service)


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
            if not service._store.path.exists():
                raise DomainError("closed", "Store database is no longer available")
            version = measurements.fingerprint()
            led = measurements.Ledger(service._store.path.parent / "measurements.sqlite")
            try:
                _register_on_store(service._store, led)
            except BaseException:
                led.close(permanent=True)
                raise
            # Set version BEFORE publishing ledger so concurrent threads never observe
            # _measurement_ledger without _measurement_version.
            service_ref = weakref.ref(service)
            raw_calls = led.calls

            def _drained_calls(limit=20):
                svc = service_ref()
                if svc is not None:
                    _drain_pending_traces(svc)
                return raw_calls(limit)

            led.calls = _drained_calls  # type: ignore[method-assign]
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

        from adaptive_planning.measurement_lifecycle import _LIVE_STATES, _attempt_rows, _span, derive_batch

        latest_attempt: dict[tuple[str, str], tuple[str, str | None]] = {}
        attempt_count: dict[str, int] = defaultdict(int)
        closed_by_plan: dict[str, list[float]] = defaultdict(list)
        live_steps: set[tuple[str, str]] = set()
        accepted_attempt_raw: dict[tuple[str, str], list[tuple[str, str, str, str]]] = defaultdict(list)

        for pid, aid, sid, assignee, state, def_ver, start, stop, raw in _attempt_rows(db, plan_ids):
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

        return epoch, cases, db.execute("SELECT COALESCE(max(sequence),0) FROM events").fetchone()[0]

    epoch, cases, sequence = service._run_read(canonical)
    _drain_pending_traces(service)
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
