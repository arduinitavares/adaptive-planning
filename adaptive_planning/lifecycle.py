"""Owner-authorized lifecycle actions for the local dashboard."""
from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass, field, replace
from typing import Any

from adaptive_planning import plans
from adaptive_planning.core import PlanValidationError, validate_service_graph
from adaptive_planning.ownership import current_ownership, require_orchestrator
from adaptive_planning.types import DomainError, Metadata, MutationReceipt

_SUMMARIES = {
    "finish": "Plan marked finished",
    "pause": "Plan paused",
    "resume": "Plan resumed",
    "archive": "Plan archived",
    "restore": "Plan restored",
}

ITEM_MESSAGES = {
    "invalid": "The plan action is invalid.",
    "not_found": "The plan could not be found.",
    "conflict": "The action conflicts with the current plan state. Refresh the plan and try again.",
    "forbidden": "A current owner grant is required for this plan.",
    "fenced": "The owner grant has been superseded.",
    "stale": "The plan metadata has changed. Refresh the plan and try again.",
    "stale_epoch": "The installation epoch has changed. Refresh the plan and use a current owner grant.",
    "held": "Resolve the active hold before trying again.",
    "resource_conflict": "Resolve the plan's outstanding resource use before trying again.",
    "busy": "The planning store is busy. Try again.",
    "unsupported": "The plan action is unavailable.",
    "internal_error": "The plan action could not be completed.",
}

REQUIREMENT_MESSAGES = {
    "required plan step": "Add at least one step to the plan.",
    "unfinished step": "Complete or retire the remaining steps.",
    "provisional stage": "Expand or remove the remaining provisional stages before finishing.",
    "explicit plan block": "Clear the plan's block control.",
    "live attempt": "Resolve active worker attempts.",
    "active reservation": "Release active reservations.",
    "unresolved resource use": "Resolve outstanding resource use.",
    "active plan hold": "Resolve active plan holds.",
    "active store hold": "Resolve active store holds.",
}


@dataclass(frozen=True)
class _Target:
    plan_id: str
    epoch: str
    generation: str
    revision: int
    ownership_version: int
    key: str
    orchestrator_token: str = field(repr=False)


@dataclass(frozen=True)
class _AttemptState:
    step_id: str
    state: str


@dataclass(frozen=True)
class _ValidationCoordination:
    attempts: tuple[_AttemptState, ...]
    holds: tuple[Any, ...]
    store_hold: bool
    total_counts: dict[str, int]


def is_archived(db: sqlite3.Connection, plan_id: str) -> bool:
    row = db.execute(
        "SELECT kind FROM events WHERE plan_id = ? AND kind IN ('archive_plan', 'restore_plan') "
        "ORDER BY sequence DESC LIMIT 1", (plan_id,)).fetchone()
    return row is not None and row[0] == "archive_plan"


def _target(value: dict) -> _Target:
    text_fields = ("plan_id", "epoch", "generation", "key", "orchestrator_token")
    version_fields = ("revision", "ownership_version")
    if not isinstance(value, dict) or value.keys() != set(text_fields + version_fields):
        raise DomainError("invalid", "Invalid plan management target")
    if any(not isinstance(value[name], str) or not value[name].strip() for name in text_fields):
        raise DomainError("invalid", "Plan management identifiers and capability must be nonempty text")
    if any(type(value[name]) is not int or not 0 <= value[name] < 2**63 for name in version_fields):
        raise DomainError("invalid", "Plan management versions must be nonnegative 64-bit integers")
    try:
        for name in text_fields:
            value[name].encode("utf-8")
    except UnicodeError:
        raise DomainError("invalid", "Invalid text in plan management target") from None
    return _Target(**value)


def _installation_state(db: sqlite3.Connection) -> tuple[str, bool, str | None]:
    row = db.execute(
        "SELECT epoch, store_hold OR EXISTS(SELECT 1 FROM store_hold_reasons WHERE resolved=0), "
        "restore_cutoff FROM installation WHERE id = 1"
    ).fetchone()
    return row[0], bool(row[1]), row[2]


def _ready_step_ids(
    plan: plans._Plan,
    store_hold: bool,
    holds: tuple[Any, ...],
    claims: tuple[tuple[str, str], ...],
) -> tuple[str, ...]:
    if plan.draft_json.get("stop_reason") or plan.draft_json.get("block_reason") or store_hold:
        return ()
    if any(h.step_id is None for h in holds) or any(state == "stale" for _, state in claims):
        return ()
    if not any(s.state == "pending" for s in plan.steps):
        return ()
    auth = plan.authorization
    if auth.mode not in ("first-step", "complete-task"):
        return ()
    baseline = set(auth.baseline)
    claimed = auth.claimed if auth.mode == "first-step" else None
    live_steps = {sid for sid, _ in claims}
    held_steps = {h.step_id for h in holds if h.step_id is not None}
    completed_ok = {
        s.step_id for s in plan.steps
        if s.state == "complete"
        and s.evidence
        and all(isinstance(e, str) and e.strip() for e in s.evidence)
    }
    ready = []
    for s in plan.steps:
        if s.state != "pending":
            continue
        sid = s.step_id
        if sid in live_steps or sid in held_steps or sid in baseline:
            continue
        if claimed is not None and sid != claimed:
            continue
        deps = s.definition["dependencies"]
        if any(dep not in completed_ok or dep in live_steps or dep in held_steps for dep in deps):
            continue
        ready.append(sid)
    return tuple(ready)


def _lifecycle_facts(
    db: sqlite3.Connection,
    plan: plans._Plan,
    store_hold: bool,
    restore_cutoff: str | None,
) -> tuple[plans._StatusFacts, tuple[tuple[str, str], ...], int, int]:
    plan_id = plan.plan_id
    holds, claims = plans._eligibility_facts(db, plan)
    attempts_count, started_count = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(CASE WHEN started_at IS NOT NULL THEN 1 ELSE 0 END), 0) "
        "FROM attempts WHERE plan_id = ?",
        (plan_id,),
    ).fetchone()
    uses = dict(db.execute(
        "SELECT status, COUNT(*) FROM resource_uses WHERE plan_id = ? AND status != 'released' GROUP BY status",
        (plan_id,),
    ))
    active_uses = uses.get("active", 0)
    unresolved_uses = uses.get("unresolved", 0)
    owned_nonreleased_uses = sum(uses.values())
    ready = _ready_step_ids(plan, store_hold, holds, claims)
    counts = {
        "attempts": attempts_count,
        "holds": len(holds),
        "recorded_nonstale_live_attempts": sum(state != "stale" for _, state in claims),
        "global_holds": sum(h.step_id is None for h in holds),
        "owned_nonreleased_uses": owned_nonreleased_uses,
        "recorded_started_attempts": started_count,
        "logical_executable_pending_steps": len(ready),
        "explicit_block_controls": int(bool(plan.draft_json.get("block_reason"))),
    }
    facts = plans._StatusFacts(
        holds=holds,
        ready_step_ids=ready,
        has_live_attempts=bool(claims),
        has_stale_attempt=any(state == "stale" for _, state in claims),
        has_unresolved_uses=bool(unresolved_uses),
        has_plan_holds=bool(counts["holds"]),
        has_global_hold=bool(counts["global_holds"]),
        store_hold=store_hold,
        restore_cutoff=restore_cutoff,
        counts=counts,
    )
    return facts, claims, active_uses, unresolved_uses


def _obligations(live_count: int, active_uses: int, unresolved_uses: int, agg: plans._StatusFacts):
    return [
        (live_count, "live attempt"),
        (active_uses, "active reservation"),
        (unresolved_uses, "unresolved resource use"),
        (agg.counts["holds"], "active plan hold"),
        (int(agg.store_hold), "active store hold"),
    ]


class OutstandingRequirements(DomainError):
    """Keep the fixed requirement labels separate from human-readable counts."""

    def __init__(self, code, message, requirements):
        self.labels = tuple(label for count, label in requirements if count)
        detail = ", ".join(f"{count} {label}{'s' if count != 1 else ''}"
                           for count, label in requirements if count)
        super().__init__(code, f"{message}: {detail}.")


def item_error(plan_id: str, code: str, *, message: str | None = None) -> dict[str, Any]:
    if code not in ITEM_MESSAGES:
        code = "internal_error"
    return {"plan_id": plan_id, "ok": False, "code": code, "message": message or ITEM_MESSAGES[code]}


def domain_failure(plan_id: str, error: DomainError) -> dict[str, Any]:
    code = error.code if isinstance(error.code, str) else "internal_error"
    if isinstance(error, OutstandingRequirements) and all(k in REQUIREMENT_MESSAGES for k in error.labels):
        message = " ".join(REQUIREMENT_MESSAGES[k] for k in error.labels)
        return item_error(plan_id, code, message=message)
    return item_error(plan_id, code)


def _lifecycle_proposal(plan: plans._Plan, status: str, summary: str) -> dict[str, Any]:
    steps = []
    for s in plan.steps:
        node: dict[str, Any] = {
            "id": s.step_id,
            "title": s.definition["title"],
            "status": s.state,
            "dependsOn": s.definition["dependencies"],
            "check": s.definition["completion_check"],
            "evidence": s.evidence,
        }
        if s.state == "retired":
            node["retiredReason"] = s.retired_reason
        steps.append(node)
    return {
        "schemaVersion": 2,
        "taskId": plan.plan_id,
        "objective": plan.draft_json["objective"],
        "status": status,
        "executionMode": plan.draft_json["authorization"]["mode"],
        "nextStepId": plans._next_step_id(plan),
        "changeSummary": summary,
        "steps": steps,
    }


def _validate_lifecycle_state(
    plan: plans._Plan,
    status: str,
    summary: str,
    facts: plans._StatusFacts,
    claims: tuple[tuple[str, str], ...],
) -> None:
    coordination = _ValidationCoordination(
        attempts=tuple(_AttemptState(step_id, state) for step_id, state in claims),
        holds=facts.holds,
        store_hold=facts.store_hold,
        total_counts=facts.counts,
    )
    try:
        validate_service_graph(_lifecycle_proposal(plan, status, summary), None, coordination)
    except PlanValidationError:
        raise DomainError("invalid", "The action would leave the plan in an invalid state") from None


def _projection_size_upper_bound(
    db: sqlite3.Connection,
    plan: plans._Plan,
    revision: int,
    plan_payload_bytes: int,
    steps_payload_bytes: int,
    epoch: str,
    restore_cutoff: str | None,
    actor: str,
    dashboard_url: str,
) -> int:
    """Return a provably conservative upper bound on projected PlanView bytes (with cursor headroom)."""
    history_bytes, rv_bytes = db.execute(
        "SELECT "
        "(SELECT COALESCE(SUM("
        "  6 * (LENGTH(CAST(published_at AS BLOB)) + LENGTH(CAST(kind AS BLOB))) "
        "  + LENGTH(CAST(payload AS BLOB)) + 128"
        "), 0) FROM ("
        "  SELECT published_at, kind, payload FROM events "
        "  WHERE plan_id = ?1 AND plan_revision BETWEEN 1 AND ?2 "
        "  ORDER BY sequence DESC LIMIT 100"
        ")), "
        "(SELECT COALESCE(SUM("
        "  6 * (LENGTH(CAST(step_id AS BLOB)) + LENGTH(CAST(result_version AS BLOB))) + 16"
        "), 0) FROM result_versions WHERE plan_id = ?1)",
        (plan.plan_id, revision),
    ).fetchone()

    step_count = len(plan.steps)
    draft_upper = plan_payload_bytes + steps_payload_bytes + 256 * step_count + 2048
    snapshot_upper = (
        plan_payload_bytes
        + steps_payload_bytes
        + 256 * step_count
        + history_bytes
        + 512
    )
    plan_id_bytes = len(plan.plan_id.encode("utf-8"))
    epoch_bytes = len(epoch.encode("utf-8"))
    scalar_raw = (
        3 * plan_id_bytes
        + epoch_bytes
        + 3 * len(plan.generation.encode("utf-8"))
        + len(dashboard_url.encode("utf-8"))
        + len(actor.encode("utf-8"))
        + (len(restore_cutoff.encode("utf-8")) if restore_cutoff else 0)
    )
    cursor_upper = 8 * (epoch_bytes + plan_id_bytes) + 256
    # Always count legacy_publication as a full copy of legacy_snapshot (2x) so transitions
    # that restore legacy_publication (e.g. resuming a paused plan-only draft) never bypass MAX_PAGE_BYTES.
    return draft_upper + 2 * snapshot_upper + rv_bytes + 6 * scalar_raw + cursor_upper + 8192


def _finish(plan, agg, status, live_count, active_uses, unresolved_uses) -> None:
    if status == "complete":
        return
    unfinished = sum(step.state not in ("complete", "retired") for step in plan.steps)
    # With no unfinished steps, removing the stop cannot change logical readiness facts.
    if plan.steps and not unfinished and plan.draft_json.get("stop_reason"):
        unpaused = replace(plan, draft_json={**plan.draft_json, "stop_reason": None})
        if plans._derive_status(unpaused, agg) == "complete":
            return
    requirements = [
        (int(not plan.steps), "required plan step"),
        (unfinished, "unfinished step"),
        (len(plan.draft_json.get("roadmap") or ()), "provisional stage"),
        (agg.counts["explicit_block_controls"], "explicit plan block"),
        *_obligations(live_count, active_uses, unresolved_uses, agg),
    ]
    raise OutstandingRequirements("conflict", "Cannot finish. Outstanding requirements", requirements)


def _transition(action, plan, agg, status, archived, live_count, active_uses, unresolved_uses):
    stop = plan.draft_json.get("stop_reason")
    if archived and action not in ("archive", "restore"):
        raise DomainError("held", "Restore the archived plan first")
    if action == "finish":
        _finish(plan, agg, status, live_count, active_uses, unresolved_uses)
        return None, archived
    if action == "pause":
        if status == "complete":
            raise DomainError("conflict", "The plan is already complete")
        return stop or "Paused by the plan owner", archived
    if action == "resume":
        return None, archived
    if action == "archive":
        if archived:
            return stop, True
        outstanding = _obligations(live_count, active_uses, unresolved_uses, agg)
        if any(count for count, _ in outstanding):
            raise OutstandingRequirements("held", "Cannot archive. Resolve", outstanding)
        if status != "complete":
            stop = stop or "Stopped when archived"
        return stop, True
    return stop, False  # Restore changes visibility while retaining the saved controls.


def _manage_plan(
    db: sqlite3.Connection,
    action: str,
    target: dict,
    *,
    installation: tuple[str, bool, str | None] | None = None,
) -> dict:
    if not isinstance(action, str) or action not in _SUMMARIES:
        raise DomainError("invalid", "Unknown plan management action")
    request = _target(target)
    epoch, store_hold, restore_cutoff = _installation_state(db) if installation is None else installation
    if request.epoch != epoch:
        raise DomainError("stale_epoch", "The installation epoch has changed")
    require_orchestrator(db, request)
    plan_row = db.execute(
        "SELECT generation, revision, ownership_version, created_at, updated_at, payload "
        "FROM plans WHERE plan_id = ?",
        (request.plan_id,),
    ).fetchone()
    if plan_row is None:
        raise DomainError("not_found", f"Plan {request.plan_id!r} does not exist")
    metadata = Metadata(
        epoch=epoch,
        plan_id=request.plan_id,
        generation=plan_row[0],
        revision=plan_row[1],
        ownership_version=plan_row[2],
        dashboard_url=f"{plans._context().base_url}/plans/{request.plan_id}",
    )
    if request.ownership_version != metadata.ownership_version:
        raise DomainError("conflict", "Plan ownership has changed")

    kind = f"{action}_plan"
    digest = plans.sha256_hex(plans.canonical_bytes(
        [kind, request.epoch, request.plan_id, request.generation, request.revision, request.ownership_version]))
    stored = db.execute(
        "SELECT command_digest, response_payload FROM requests WHERE epoch = ? AND key = ?",
        (request.epoch, request.key)).fetchone()
    if stored is not None:
        if stored[0] != digest:
            raise DomainError("conflict", "The request key was used for a different command")
        try:
            committed, _, _ = plans.decode_response(stored[1])
        except (ValueError, TypeError, KeyError):
            raise DomainError("invalid", "The stored request receipt is malformed") from None
        return {**committed, "replayed": True}

    if request.revision != metadata.revision:
        raise DomainError("conflict", "The plan revision has changed")

    steps = []
    steps_payload_bytes = 0
    for step_id, state, payload in db.execute(
        "SELECT step_id, state, payload FROM steps WHERE plan_id = ?", (request.plan_id,)
    ):
        steps_payload_bytes += len(payload.encode("utf-8"))
        data = json.loads(payload)
        steps.append(plans._Step(
            step_id, state, data["definition"], list(data.get("evidence", [])),
            data.get("retired_reason"), data.get("ordinal", 0),
        ))
    steps.sort(key=lambda s: s.ordinal)
    plan_payload_bytes = len(plan_row[5].encode("utf-8"))
    plan = plans._Plan(
        request.plan_id, plan_row[0], plan_row[1], plan_row[2], plan_row[3], plan_row[4],
        json.loads(plan_row[5])["draft"], steps,
    )
    facts, claims, active_uses, unresolved_uses = _lifecycle_facts(db, plan, store_hold, restore_cutoff)
    status = plans._derive_status(plan, facts)
    archived = is_archived(db, plan.plan_id)
    stop, next_archived = _transition(
        action, plan, facts, status, archived, len(claims), active_uses, unresolved_uses,
    )
    ts = plans._timestamp(plan.updated_at)
    stop_changed = stop != plan.draft_json.get("stop_reason")
    if stop_changed or archived != next_archived:
        revision = metadata.revision + 1
        actor, _ = current_ownership(db, plan.plan_id)
        upper_bound = _projection_size_upper_bound(
            db, plan, revision, plan_payload_bytes, steps_payload_bytes,
            epoch, restore_cutoff, actor, metadata.dashboard_url,
        )
        if upper_bound > plans.MAX_PAGE_BYTES:
            if stop_changed:
                db.execute(
                    "UPDATE plans SET payload = json_set(payload, '$.draft.stop_reason', ?), "
                    "revision = ?, updated_at = ? WHERE plan_id = ?",
                    (stop, revision, ts, plan.plan_id),
                )
            else:
                db.execute(
                    "UPDATE plans SET revision = ?, updated_at = ? WHERE plan_id = ?",
                    (revision, ts, plan.plan_id),
                )
            plans._insert_event(db, plan.plan_id, revision, kind, actor, ts, {"summary": _SUMMARIES[action]})
            try:
                view = plans._commit_projection(db, plan.plan_id, None)
            except DomainError as error:
                if error.code != "invalid":
                    raise
                raise DomainError("invalid", "The action would leave the plan in an invalid state") from None
            status, metadata = view.status, view.metadata
        else:
            if stop_changed:
                next_plan = replace(
                    plan,
                    revision=revision,
                    updated_at=ts,
                    draft_json={**plan.draft_json, "stop_reason": stop},
                )
                next_ready = _ready_step_ids(next_plan, store_hold, facts.holds, claims)
                next_counts = {**facts.counts, "logical_executable_pending_steps": len(next_ready)}
                next_facts = replace(facts, ready_step_ids=next_ready, counts=next_counts)
                try:
                    next_status = plans._derive_status(next_plan, next_facts)
                except DomainError as error:
                    if error.code != "invalid":
                        raise
                    raise DomainError("invalid", "The action would leave the plan in an invalid state") from None
            else:
                next_plan = replace(plan, revision=revision, updated_at=ts)
                next_facts = facts
                next_status = status

            # Lifecycle actions leave the graph intact. Validate graph/status invariants and persist.
            _validate_lifecycle_state(next_plan, next_status, _SUMMARIES[action], next_facts, claims)
            if stop_changed:
                db.execute(
                    "UPDATE plans SET payload = json_set(payload, '$.draft.stop_reason', ?), "
                    "revision = ?, updated_at = ?, status = ? WHERE plan_id = ?",
                    (stop, revision, ts, next_status, plan.plan_id),
                )
            else:
                db.execute(
                    "UPDATE plans SET revision = ?, updated_at = ?, status = ? WHERE plan_id = ?",
                    (revision, ts, next_status, plan.plan_id),
                )
            plans._insert_event(db, plan.plan_id, revision, kind, actor, ts, {"summary": _SUMMARIES[action]})
            status = next_status
            metadata = replace(metadata, revision=revision)

    result = {"plan_id": plan.plan_id, "ok": True, "action": action, "status": status,
              "archived": next_archived, "revision": metadata.revision, "replayed": False}
    receipt = MutationReceipt(result, metadata, metadata, False, None)
    db.execute(
        "INSERT INTO requests (request_id, epoch, key, command_digest, plan_id, response_payload, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (str(uuid.uuid4()), request.epoch, request.key, digest, plan.plan_id, plans.encode_response(receipt), ts))
    return result


def manage_plan(db: sqlite3.Connection, action: str, target: dict) -> dict:
    return _manage_plan(db, action, target)


def manage_plans(db: sqlite3.Connection, action: str, targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(action, str) or action not in _SUMMARIES:
        raise DomainError("invalid", "Unknown plan management action")
    if not isinstance(targets, (list, tuple)):
        raise DomainError("invalid", "Plan management targets must be a list")
    if not targets:
        return []

    installation = _installation_state(db)
    results: list[dict[str, Any]] = []
    for index, target in enumerate(targets):
        plan_id = target.get("plan_id") if isinstance(target, dict) and isinstance(target.get("plan_id"), str) else ""
        sp = f"sp_{index}"
        db.execute(f"SAVEPOINT {sp}")
        try:
            result = _manage_plan(db, action, target, installation=installation)
        except DomainError as error:
            if not db.in_transaction:
                raise
            db.execute(f"ROLLBACK TO SAVEPOINT {sp}")
            db.execute(f"RELEASE SAVEPOINT {sp}")
            results.append(domain_failure(plan_id, error))
        except sqlite3.OperationalError as error:
            if not db.in_transaction:
                raise
            db.execute(f"ROLLBACK TO SAVEPOINT {sp}")
            db.execute(f"RELEASE SAVEPOINT {sp}")
            lower = str(error).lower()
            code = "busy" if ("locked" in lower or "busy" in lower) else "internal_error"
            results.append(item_error(plan_id, code))
        except Exception:
            if not db.in_transaction:
                raise
            db.execute(f"ROLLBACK TO SAVEPOINT {sp}")
            db.execute(f"RELEASE SAVEPOINT {sp}")
            results.append(item_error(plan_id, "internal_error"))
        else:
            db.execute(f"RELEASE SAVEPOINT {sp}")
            results.append(result)
    return results
