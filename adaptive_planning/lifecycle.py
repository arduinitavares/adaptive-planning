"""Owner-authorized lifecycle actions for the local dashboard."""
from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass, field, replace

from adaptive_planning import plans
from adaptive_planning.ownership import current_ownership, require_orchestrator
from adaptive_planning.types import DomainError, MutationReceipt

_SUMMARIES = {
    "finish": "Plan marked finished",
    "pause": "Plan paused",
    "resume": "Plan resumed",
    "archive": "Plan archived",
    "restore": "Plan restored",
}


@dataclass(frozen=True, slots=True)
class _Target:
    plan_id: str
    epoch: str
    generation: str
    revision: int
    ownership_version: int
    key: str
    orchestrator_token: str = field(repr=False)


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


def _obligations(db, plan_id, agg):
    live = db.execute(
        f"SELECT COUNT(*) FROM attempts WHERE plan_id = ? AND state IN ({plans._LIVE_SQL})",
        (plan_id,)).fetchone()[0]
    uses = dict(db.execute(
        "SELECT status, COUNT(*) FROM resource_uses WHERE plan_id = ? AND status != 'released' GROUP BY status",
        (plan_id,)))
    return [
        (live, "live attempt"),
        (uses.get("active", 0), "active reservation"),
        (uses.get("unresolved", 0), "unresolved resource use"),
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


def _finish(db, plan, agg, status) -> None:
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
        *_obligations(db, plan.plan_id, agg),
    ]
    raise OutstandingRequirements("conflict", "Cannot finish. Outstanding requirements", requirements)


def _transition(db, action, plan, agg, status, archived):
    stop = plan.draft_json.get("stop_reason")
    if archived and action not in ("archive", "restore"):
        raise DomainError("held", "Restore the archived plan first")
    if action == "finish":
        _finish(db, plan, agg, status)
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
        outstanding = _obligations(db, plan.plan_id, agg)
        if any(count for count, _ in outstanding):
            raise OutstandingRequirements("held", "Cannot archive. Resolve", outstanding)
        if status != "complete":
            stop = stop or "Stopped when archived"
        return stop, True
    return stop, False  # Restore changes visibility while retaining the saved controls.


def manage_plan(db: sqlite3.Connection, action: str, target: dict) -> dict:
    if not isinstance(action, str) or action not in _SUMMARIES:
        raise DomainError("invalid", "Unknown plan management action")
    request = _target(target)
    if request.epoch != plans._installation_epoch(db):
        raise DomainError("stale_epoch", "The installation epoch has changed")
    require_orchestrator(db, request)
    metadata = plans._metadata(db, request.plan_id)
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
    plan = plans._load_plan(db, request.plan_id)
    agg = plans._status_facts(db, plan)
    status = plans._derive_status(plan, agg)
    archived = is_archived(db, plan.plan_id)
    stop, next_archived = _transition(db, action, plan, agg, status, archived)
    ts = plans._timestamp(plan.updated_at)
    stop_changed = stop != plan.draft_json.get("stop_reason")
    if stop_changed or archived != next_archived:
        if stop_changed:
            db.execute("UPDATE plans SET payload = json_set(payload, '$.draft.stop_reason', ?) WHERE plan_id = ?",
                       (stop, plan.plan_id))
        revision = metadata.revision + 1
        db.execute("UPDATE plans SET revision = ?, updated_at = ? WHERE plan_id = ?", (revision, ts, plan.plan_id))
        actor, _ = current_ownership(db, plan.plan_id)
        plans._insert_event(db, plan.plan_id, revision, kind, actor, ts, {"summary": _SUMMARIES[action]})
        # Lifecycle actions leave the graph intact. Validate and persist the new projection.
        try:
            view = plans._commit_projection(db, plan.plan_id, None)
        except DomainError as error:
            if error.code != "invalid":
                raise
            raise DomainError("invalid", "The action would leave the plan in an invalid state") from None
        status, metadata = view.status, view.metadata

    result = {"plan_id": plan.plan_id, "ok": True, "action": action, "status": status,
              "archived": next_archived, "revision": metadata.revision, "replayed": False}
    receipt = MutationReceipt(result, metadata, metadata, False, None)
    db.execute(
        "INSERT INTO requests (request_id, epoch, key, command_digest, plan_id, response_payload, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (str(uuid.uuid4()), request.epoch, request.key, digest, plan.plan_id, plans.encode_response(receipt), ts))
    return result
