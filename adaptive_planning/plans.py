"""Durable plan creation, semantic revisions, projection and bounded coordination reads.

Handlers run on the caller's transaction connection (`Store.write`/`Store.read`). They never open
transactions, call models, touch the network, or run host commands.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import copy
import dataclasses
import functools
import hashlib
import json
import re
import sqlite3
import sys
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextvars import ContextVar
from datetime import datetime
from typing import Any, Literal
from urllib.parse import quote

from adaptive_planning import core, schema
from adaptive_planning.core import (
    MAX_FILE_BYTES,
    MAX_STEPS,
    MAX_TEXT_LEN,
    PlanValidationError,
    renew_authorization,
    validate_execution_scope,
    validate_published_snapshot,
    validate_service_graph,
)
from adaptive_planning.ownership import current_ownership, current_private, fence_orchestrators, issue_orchestrator
from adaptive_planning.types import (
    AttemptView,
    Authorization,
    CoordinationItem,
    CoordinationPage,
    CoordinationView,
    DomainError,
    Event,
    Evidence,
    FrozenDict,
    HoldView,
    InvalidationView,
    Metadata,
    MutationReceipt,
    PlanDraft,
    PlanId,
    PlanView,
    PrivateGrant,
    ReadyStep,
    ReservationView,
    RetirementRequest,
    Review,
    ReviewView,
    StepId,
    _to_artifact_ref,
    _to_evidence,
    _to_execution_context,
    _to_plan_draft,
    _to_roadmap_stage,
    _MAX_ROADMAP_STAGES,
)

Command = Any

COORDINATION_SUMMARY_LIMIT = 50
COORDINATION_PAGE_DEFAULT = 100
COORDINATION_PAGE_MAX = 500
MAX_PAGE_BYTES = MAX_FILE_BYTES
EVENTS_LIMIT_DEFAULT = 100
EVENTS_LIMIT_MAX = 1000
EVENTS_TAIL_LIMIT_DEFAULT = 250
PLAN_INDEX_DEFAULT = 25
PLAN_INDEX_MAX = 100
PLAN_INDEX_CURSOR_MAX = 1024
_PLAN_INDEX_CURSOR_KIND = "plan-index"
_PLAN_INDEX_CURSOR_VERSION = 1
_CURSOR_TEXT = re.compile(r"[A-Za-z0-9_-]+")

LIVE_ATTEMPT_STATES = ("assigned", "active", "submitted", "stale")
_START_KEY = (-1, -1, -1)


# --------------------------------------------------------------------------------------
# Service context (clock and public dashboard base URL), injected by PlanningService
# --------------------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class ServiceContext:
    base_url: str
    clock: Callable[[], datetime]


_CONTEXT: ContextVar[ServiceContext] = ContextVar("adaptive_planning_service_context")


@contextlib.contextmanager
def service_context(base_url: str, clock: Callable[[], datetime]) -> Iterator[None]:
    token = _CONTEXT.set(ServiceContext(base_url.rstrip("/"), clock))
    try:
        yield
    finally:
        _CONTEXT.reset(token)


def _context() -> ServiceContext:
    try:
        return _CONTEXT.get()
    except LookupError:
        raise RuntimeError("service context is not set; run inside plans.service_context") from None


def _now() -> datetime:
    return _context().clock()


# --------------------------------------------------------------------------------------
# Canonical JSON
# --------------------------------------------------------------------------------------
_JSON_PRIMITIVES = frozenset((str, int, bool, type(None), float))


@functools.cache
def _dataclass_field_names(cls: type) -> tuple[str, ...]:
    return tuple(f.name for f in dataclasses.fields(cls))


def _utf8_len(text: str) -> int:
    return len(text) if text.isascii() else len(text.encode("utf-8"))


def to_jsonable(value: Any) -> Any:
    t = type(value)
    if t in _JSON_PRIMITIVES:
        return value
    if t is dict or t is FrozenDict:
        return {
            k if type(k) is str else str(k): v if type(v) in _JSON_PRIMITIVES else to_jsonable(v)
            for k, v in value.items()
        }
    if t is list or t is tuple:
        return [v if type(v) in _JSON_PRIMITIVES else to_jsonable(v) for v in value]
    if dataclasses.is_dataclass(t) and not isinstance(value, type):
        result = {}
        for name in _dataclass_field_names(t):
            v = getattr(value, name)
            result[name] = v if type(v) in _JSON_PRIMITIVES else to_jsonable(v)
        # Preserve the exact canonical bytes of old drafts, including drafts
        # nested in checkpoints, for creation IDs and idempotent command replay.
        if (t is PlanDraft or isinstance(value, PlanDraft)) and value.roadmap is None:
            del result["roadmap"]
        return result
    if isinstance(value, Mapping):
        return {
            k if type(k) is str else str(k): v if type(v) in _JSON_PRIMITIVES else to_jsonable(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [v if type(v) in _JSON_PRIMITIVES else to_jsonable(v) for v in value]
    return value


_CANONICAL_ENCODER = json.JSONEncoder(
    sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
)


def canonical_bytes(value: Any) -> bytes:
    return _CANONICAL_ENCODER.encode(to_jsonable(value)).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def command_digest(command: Command) -> str:
    return sha256_hex(canonical_bytes(command))


# --------------------------------------------------------------------------------------
# Stored response codec (idempotency records)
# --------------------------------------------------------------------------------------
def encode_response(receipt: MutationReceipt) -> str:
    private = receipt.private
    return json.dumps({
        "committed": to_jsonable(receipt.committed),
        "committed_metadata": to_jsonable(receipt.committed_metadata),
        "private": None if private is None else {
            "orchestrator_token": private.orchestrator_token, "attempt_token": private.attempt_token},
    }, sort_keys=True, ensure_ascii=False, allow_nan=False)


def decode_response(text: str) -> tuple[dict[str, Any], Metadata, PrivateGrant | None]:
    data = json.loads(text)
    private = data["private"]
    grant = None if private is None else PrivateGrant(
        orchestrator_token=private["orchestrator_token"], attempt_token=private["attempt_token"])
    return data["committed"], Metadata(**data["committed_metadata"]), grant


# --------------------------------------------------------------------------------------
# Stored plan model
# --------------------------------------------------------------------------------------
@dataclasses.dataclass(slots=True)
class _Step:
    step_id: str
    state: str
    definition: dict[str, Any]
    evidence: list[str]
    retired_reason: str | None
    ordinal: int


@dataclasses.dataclass
class _Plan:
    plan_id: str
    generation: str
    revision: int
    ownership_version: int
    created_at: str
    updated_at: str
    draft_json: dict[str, Any]
    steps: list[_Step]
    raw_bytes: int = 0
    _cached_authorization: Authorization | None = dataclasses.field(default=None, init=False, repr=False, compare=False)

    @property
    def authorization(self) -> Authorization:
        auth = self._cached_authorization
        if auth is None:
            auth = _authorization(self.draft_json["authorization"])
            self._cached_authorization = auth
        return auth

    def draft(self) -> PlanDraft:
        return _to_plan_draft({**self.draft_json, "steps": [s.definition for s in self.steps]})


def _authorization(data: Mapping[str, Any]) -> Authorization:
    return Authorization(
        mode=data["mode"], interval=data["interval"], since_revision=data["since_revision"],
        note=data["note"], baseline=tuple(data["baseline"]), claimed=data["claimed"])


def _installation_epoch(connection: sqlite3.Connection) -> str:
    return connection.execute("SELECT epoch FROM installation WHERE id = 1").fetchone()[0]


def _store_sequence(connection: sqlite3.Connection) -> int:
    return connection.execute("SELECT COALESCE(MAX(sequence), 0) FROM events").fetchone()[0]


def _scoped_resource_redirects(
    connection: sqlite3.Connection, plan_uses: list[tuple[Any, ...]], orphan_uses: list[tuple[Any, ...]],
) -> tuple[Any, ...]:
    """Read only resource redirects and statuses transitively reachable from this plan's or orphan uses.

    Walks forward along PK-indexed `resources(resource_id)` parent links and
    `resource_redirects(retired_id)` chains in bounded batches to avoid full-table scans.
    """
    frontier = sorted({row[1] for row in plan_uses} | {row[1] for row in orphan_uses})
    if not frontier:
        return ()
    visited: set[str] = set()
    rows: list[tuple[Any, ...]] = []
    while frontier:
        batch = list(dict.fromkeys(rid for rid in frontier if rid not in visited))
        if not batch:
            break
        visited.update(batch)
        next_frontier: list[str] = []
        for offset in range(0, len(batch), 200):
            chunk = batch[offset:offset + 200]
            placeholders = ",".join("?" * len(chunk))
            for rid, status, repo_id, phys, path in connection.execute(
                f"SELECT resource_id, status, repository_id, physical_identity, canonical_path "
                f"FROM resources WHERE resource_id IN ({placeholders})",
                chunk,
            ):
                rows.append(("resource", rid, status, repo_id, phys, path))
                if repo_id and repo_id not in visited:
                    next_frontier.append(repo_id)
            for retired_id, survivor_id in connection.execute(
                f"SELECT retired_id, survivor_id "
                f"FROM resource_redirects WHERE retired_id IN ({placeholders})",
                chunk,
            ):
                rows.append(("redirect", retired_id, survivor_id))
                if survivor_id not in visited:
                    next_frontier.append(survivor_id)
        frontier = next_frontier
    rows.sort(key=lambda item: (item[0], item[1]))
    return tuple(rows)


def plan_fence(connection: sqlite3.Connection, plan_id: PlanId) -> str:
    """Compute a fast, plan-scoped state watermark immune to unrelated plan writes.

    Covers installation epoch/hold state, this plan's row/steps/attempts/holds/reviews/
    result_versions/capabilities/events, global (plan_id IS NULL) events, orphan
    resource_uses/absent_host_work, and only resource_redirects reachable from this
    plan's or orphan resource uses. Raises not_found if missing.
    """
    plan_row = connection.execute(
        "SELECT generation, revision, ownership_version, status, updated_at, payload "
        "FROM plans WHERE plan_id = ?", (plan_id,)).fetchone()
    if plan_row is None:
        raise DomainError("not_found", f"Plan {plan_id!r} does not exist")
    install = connection.execute(
        "SELECT epoch, store_hold, restore_cutoff, "
        "EXISTS(SELECT 1 FROM store_hold_reasons WHERE resolved = 0) "
        "FROM installation WHERE id = 1").fetchone()
    plan_uses = connection.execute(
        "SELECT rowid, resource_id, attempt_id, scope, status FROM resource_uses "
        "WHERE plan_id = ? ORDER BY rowid", (plan_id,)).fetchall()
    orphan_uses = connection.execute(
        "SELECT rowid, resource_id, absent_work_id, scope, status FROM resource_uses "
        "WHERE plan_id IS NULL ORDER BY rowid").fetchall()
    hasher = hashlib.sha256()
    hasher.update(plan_row[5].encode("utf-8", "surrogatepass"))
    hasher.update(b"\x00")
    state = (
        install,
        plan_row[:5],
        connection.execute(
            "SELECT COALESCE(MAX(sequence), 0) FROM events WHERE plan_id = ?", (plan_id,)).fetchone(),
        connection.execute(
            "SELECT COALESCE(MAX(sequence), 0) FROM events WHERE plan_id IS NULL").fetchone(),
        connection.execute(
            "SELECT COUNT(*), COALESCE(SUM(plen), 0), COALESCE(GROUP_CONCAT(entry, '\x1f'), '') FROM ("
            "SELECT length(payload) AS plen, step_id || ':' || state || ':' || definition_version AS entry "
            "FROM steps WHERE plan_id = ? ORDER BY step_id)", (plan_id,)).fetchone(),
        connection.execute(
            f"SELECT COUNT(*), COALESCE(MAX(rowid), 0), COALESCE(SUM(version), 0), "
            f"COALESCE(SUM(length(payload)), 0), COALESCE(SUM(state IN ({_LIVE_SQL})), 0), "
            "COALESCE(SUM(started_at IS NOT NULL), 0) FROM attempts WHERE plan_id = ?",
            (plan_id,)).fetchone(),
        connection.execute(
            f"SELECT rowid, attempt_id, step_id, assignee, state, version, definition_version, "
            f"started_at, payload FROM attempts WHERE plan_id = ? AND state IN ({_LIVE_SQL}) ORDER BY rowid",
            (plan_id,)).fetchall(),
        connection.execute(
            "SELECT rowid, hold_id, active, reason FROM holds WHERE plan_id = ? ORDER BY rowid",
            (plan_id,)).fetchall(),
        connection.execute(
            "SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM reviews WHERE plan_id = ?", (plan_id,)).fetchone(),
        connection.execute(
            "SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM result_versions WHERE plan_id = ?", (plan_id,)).fetchone(),
        plan_uses,
        orphan_uses,
        connection.execute(
            "SELECT rowid, status, anchor_use_id FROM absent_host_work ORDER BY rowid").fetchall(),
        connection.execute(
            "SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM host_work_declarations").fetchone(),
        _scoped_resource_redirects(connection, plan_uses, orphan_uses),
        connection.execute(
            "SELECT capability_id, revoked, payload FROM capabilities "
            "WHERE plan_id = ? AND role = 'orchestrator' ORDER BY rowid", (plan_id,)).fetchall(),
    )
    hasher.update(repr(state).encode("utf-8", "surrogatepass"))
    return hasher.hexdigest()[:32]


def plan_index_watermark(connection: sqlite3.Connection) -> str:
    """Read the published event version and installation state in this snapshot.

    Service mutations append an event in the same transaction. Restores rotate
    the epoch. A conditional poll needs neither plan rows nor history counts.
    """
    installation = connection.execute(
        "SELECT epoch, store_hold, restore_cutoff, "
        "EXISTS(SELECT 1 FROM store_hold_reasons WHERE resolved = 0) "
        "FROM installation WHERE id = 1").fetchone()
    state = (installation, _store_sequence(connection))
    return hashlib.sha256(repr(state).encode("utf-8", "surrogatepass")).hexdigest()[:32]


def _load_plan(connection: sqlite3.Connection, plan_id: PlanId) -> _Plan:
    row = connection.execute(
        "SELECT generation, revision, ownership_version, created_at, updated_at, payload "
        "FROM plans WHERE plan_id = ?", (plan_id,)).fetchone()
    if row is None:
        raise DomainError("not_found", f"Plan {plan_id!r} does not exist")
    raw_bytes = len(row[5]) if row[5].isascii() else len(row[5].encode("utf-8"))
    steps = []
    loads = json.loads
    for step_id, state, payload in connection.execute(
            "SELECT step_id, state, payload FROM steps WHERE plan_id = ?", (plan_id,)):
        raw_bytes += len(payload) if payload.isascii() else len(payload.encode("utf-8"))
        data = loads(payload)
        ev = data.get("evidence")
        steps.append(_Step(step_id, state, data["definition"], ev if type(ev) is list else list(ev or ()),
                           data.get("retired_reason"), data.get("ordinal", 0)))
    steps.sort(key=lambda s: s.ordinal)
    return _Plan(plan_id, row[0], row[1], row[2], row[3], row[4], loads(row[5])["draft"], steps, raw_bytes)


def _metadata_for_plan(connection: sqlite3.Connection, plan: _Plan) -> Metadata:
    return Metadata(epoch=_installation_epoch(connection), plan_id=plan.plan_id, generation=plan.generation,
                    revision=plan.revision, ownership_version=plan.ownership_version,
                    dashboard_url=f"{_context().base_url}/plans/{plan.plan_id}")


def _step_payload(step: _Step, actor: str | None = None) -> str:
    data: dict[str, Any] = {"ordinal": step.ordinal, "definition": step.definition, "evidence": step.evidence}
    if step.retired_reason is not None:
        data["retired_reason"] = step.retired_reason
    if actor is not None:
        data["retired_by"] = actor
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


def _metadata(connection: sqlite3.Connection, plan_id: PlanId) -> Metadata:
    row = connection.execute(
        "SELECT generation, revision, ownership_version FROM plans WHERE plan_id = ?", (plan_id,)).fetchone()
    if row is None:
        raise DomainError("not_found", f"Plan {plan_id!r} does not exist")
    return Metadata(epoch=_installation_epoch(connection), plan_id=plan_id, generation=row[0], revision=row[1],
                    ownership_version=row[2], dashboard_url=f"{_context().base_url}/plans/{plan_id}")


# --------------------------------------------------------------------------------------
# Authority aggregates and derived status
# --------------------------------------------------------------------------------------
_LIVE_SQL = ",".join(f"'{s}'" for s in LIVE_ATTEMPT_STATES)
_STATUS_FACTS = (
    "recorded_nonstale_live_attempts", "global_holds", "owned_nonreleased_uses",
    "recorded_started_attempts", "logical_executable_pending_steps", "explicit_block_controls",
)


def _eligibility_facts(connection: sqlite3.Connection, plan: _Plan):
    """Complete current inputs, independent of summaries, status, and public readiness."""
    steps = {s.step_id for s in plan.steps}
    holds = tuple(_hold_view(h, r, steps) for h, r in connection.execute(
        "SELECT hold_id,reason FROM holds WHERE plan_id=? AND active=1 ORDER BY rowid", (plan.plan_id,)))
    claims = tuple(connection.execute(
        f"SELECT step_id,state FROM attempts WHERE plan_id=? AND state IN ({_LIVE_SQL})", (plan.plan_id,)))
    return holds, claims


def _eligibility_index(holds, claims):
    has_global_hold = False
    holds_by_step: dict[str, list[HoldView]] = {}
    for h in holds:
        if h.step_id is None:
            has_global_hold = True
        else:
            holds_by_step.setdefault(h.step_id, []).append(h)
    has_stale_claim = False
    live_steps: set[str] = set()
    for sid, state in claims:
        live_steps.add(sid)
        if state == "stale":
            has_stale_claim = True
    return has_global_hold, has_stale_claim, live_steps, holds_by_step


def _eligibility_reasons(
    plan: _Plan, step: _Step, store_hold: bool, holds, claims, nodes, *,
    has_global_hold: bool | None = None,
    has_stale_claim: bool | None = None,
    live_steps: set[str] | None = None,
    holds_by_step: dict[str, list[HoldView]] | None = None,
    auth: Authorization | None = None,
    baseline_set: frozenset[str] | None = None,
) -> list[str]:
    """Pure logical assignment predicates; no context, host proof, or latch mutation."""
    reasons = []
    if plan.draft_json.get("stop_reason"):
        reasons.append(f"plan is stopped: {plan.draft_json['stop_reason']}")
    if plan.draft_json.get("block_reason"):
        reasons.append(f"plan is blocked: {plan.draft_json['block_reason']}")
    if store_hold:
        reasons.append("store hold is active")
    if has_global_hold is None:
        has_global_hold = any(h.step_id is None for h in holds)
    if has_global_hold:
        reasons.append("a plan-level hold is active")
    if has_stale_claim is None:
        has_stale_claim = any(state == "stale" for _, state in claims)
    if has_stale_claim:
        reasons.append("a stale attempt requires recovery")
    if step.state != "pending":
        reasons.append(f"step is {step.state}")
    if live_steps is None:
        live_steps = {sid for sid, _ in claims}
    if step.step_id in live_steps:
        reasons.append("step already has a live attempt")
    deps = step.definition["dependencies"]
    for prerequisite in deps:
        producer = nodes.get(prerequisite)
        if producer is None or producer.state != "complete":
            reasons.append(f"prerequisite {prerequisite!r} is not complete")
        elif not producer.evidence or any(not isinstance(e, str) or not e.strip() for e in producer.evidence):
            reasons.append(f"prerequisite {prerequisite!r} has no meaningful completed evidence")
        if prerequisite in live_steps:
            reasons.append(f"prerequisite {prerequisite!r} has a live attempt")
    if holds_by_step is not None:
        if holds_by_step:
            if not deps:
                step_holds = holds_by_step.get(step.step_id)
                if step_holds:
                    reasons.extend(f"hold {h.hold_id} ({h.kind}): {h.reason}" for h in step_holds)
            else:
                relevant = {step.step_id, *deps}
                if any(sid in holds_by_step for sid in relevant):
                    reasons.extend(f"hold {h.hold_id} ({h.kind}): {h.reason}" for h in holds if h.step_id in relevant)
    elif holds:
        relevant = {step.step_id, *deps}
        reasons.extend(f"hold {h.hold_id} ({h.kind}): {h.reason}" for h in holds if h.step_id in relevant)
    if auth is None:
        auth = plan.authorization
    if baseline_set is not None and auth.mode == "complete-task":
        if step.step_id in baseline_set:
            reasons.append(f"Step '{step.step_id}' is already completed in baseline")
    else:
        try:
            validate_execution_scope(auth, step.step_id)
        except PlanValidationError as error:
            reasons.append(str(error))
    return reasons


@dataclasses.dataclass(frozen=True)
class _StatusFacts:
    holds: tuple[HoldView, ...]
    ready_step_ids: tuple[str, ...]
    has_live_attempts: bool
    has_stale_attempt: bool
    has_unresolved_uses: bool
    has_plan_holds: bool
    has_global_hold: bool
    store_hold: bool
    restore_cutoff: str | None
    counts: dict[str, int]


@dataclasses.dataclass(frozen=True)
class _Aggregates(_StatusFacts):
    reservations: dict[int, ReservationView]
    hidden_reservations: int


def _status_facts(
    connection: sqlite3.Connection, plan: _Plan, *,
    store_hold: bool | None = None, restore_cutoff: Any = ...,
) -> _StatusFacts:
    """Collect authoritative status inputs without decoding coordination history."""
    plan_id = plan.plan_id
    if store_hold is None or restore_cutoff is ...:
        install = connection.execute(
            "SELECT store_hold OR EXISTS(SELECT 1 FROM store_hold_reasons WHERE resolved=0), restore_cutoff "
            "FROM installation WHERE id = 1").fetchone()
        if store_hold is None:
            store_hold = bool(install[0])
        if restore_cutoff is ...:
            restore_cutoff = install[1]
    holds, claims = _eligibility_facts(connection, plan)
    has_global_hold, has_stale_claim, live_steps, holds_by_step = _eligibility_index(holds, claims)
    auth = plan.authorization
    baseline_set = frozenset(auth.baseline)
    nodes = {s.step_id: s for s in plan.steps}
    ready = tuple(
        s.step_id for s in plan.steps
        if s.state == "pending" and not _eligibility_reasons(
            plan, s, store_hold, holds, claims, nodes,
            has_global_hold=has_global_hold, has_stale_claim=has_stale_claim,
            live_steps=live_steps, holds_by_step=holds_by_step, auth=auth, baseline_set=baseline_set))
    attempt_total, started_total = connection.execute(
        "SELECT COUNT(*), COALESCE(SUM(started_at IS NOT NULL), 0) FROM attempts WHERE plan_id = ?",
        (plan_id,)).fetchone()
    nonreleased_uses, unresolved_uses = connection.execute(
        "SELECT COUNT(*), COALESCE(SUM(status = 'unresolved'), 0) FROM resource_uses "
        "WHERE plan_id = ? AND status != 'released'", (plan_id,)).fetchone()
    global_holds = sum(h.step_id is None for h in holds)
    counts = {
        "attempts": attempt_total,
        "holds": len(holds),
        "recorded_nonstale_live_attempts": sum(state != "stale" for _, state in claims),
        "global_holds": global_holds,
        "owned_nonreleased_uses": nonreleased_uses,
        "recorded_started_attempts": started_total,
        "logical_executable_pending_steps": len(ready),
        "explicit_block_controls": int(bool(plan.draft_json.get("block_reason"))),
    }
    return _StatusFacts(
        holds=holds, ready_step_ids=ready,
        has_live_attempts=bool(claims),
        has_stale_attempt=has_stale_claim,
        has_unresolved_uses=bool(unresolved_uses),
        has_plan_holds=bool(counts["holds"]),
        has_global_hold=bool(global_holds),
        store_hold=store_hold,
        restore_cutoff=restore_cutoff,
        counts=counts,
    )


def _aggregates_from_facts(
    connection: sqlite3.Connection, plan: _Plan, facts: _StatusFacts, *,
    orphan_uses: int | None = None, get_registry=None, precomputed_orphans=None,
) -> _Aggregates:
    """Attach coordination aggregates to already-computed status facts."""
    from adaptive_planning.resources import reservation_projections
    plan_id = plan.plan_id
    reservations, hidden = reservation_projections(
        connection, plan_id, get_registry=get_registry, precomputed_orphans=precomputed_orphans,
    )
    if orphan_uses is None:
        orphan_uses = connection.execute(
            "SELECT COUNT(*) FROM resource_uses WHERE plan_id IS NULL AND status!='released'").fetchone()[0]
    facts.counts.update(
        reservations=sum(view.plan_id == plan_id for view in reservations.values()),
        reviews=connection.execute("SELECT COUNT(*) FROM reviews WHERE plan_id=?", (plan_id,)).fetchone()[0],
        invalidations=connection.execute(
            "SELECT COUNT(*) FROM events WHERE plan_id=? AND kind='invalidate_result'", (plan_id,)).fetchone()[0],
        orphan_uses=orphan_uses,
    )
    return _Aggregates(**vars(facts), reservations=reservations, hidden_reservations=hidden)


def _aggregates(connection: sqlite3.Connection, plan: _Plan) -> _Aggregates:
    """Add coordination details only for callers that need the full projection."""
    return _aggregates_from_facts(connection, plan, _status_facts(connection, plan))


_VALID_STEP_STATES = frozenset({"pending", "in-progress", "blocked", "complete", "retired"})


def _has_roadmap(draft_json: Mapping[str, Any]) -> bool:
    """Return whether draft_json carries provisional roadmap stages, failing closed on malformed types."""
    if "roadmap" not in draft_json:
        return False
    roadmap = draft_json["roadmap"]
    if not isinstance(roadmap, (list, tuple)):
        raise DomainError("invalid", "PlanDraft roadmap must be an array when present")
    return bool(roadmap)


def _status_kernel(states, stop, block, counts, *, store_hold, has_live_attempts, has_unresolved_uses,
                   has_plan_holds, has_roadmap):
    """One pure reduction over full graph/control facts and authoritative scalar inputs."""
    for key in (*_STATUS_FACTS, "attempts", "holds"):
        if type(counts.get(key)) is not int or counts[key] < 0:
            raise DomainError("invalid", f"Derived status requires a nonnegative integer fact: {key}")
    if any(type(flag) is not bool for flag in (store_hold, has_live_attempts, has_unresolved_uses, has_plan_holds, has_roadmap)):
        raise DomainError("invalid", "Derived status flags must be authoritative booleans")
    if any(reason is not None and (not isinstance(reason, str) or not reason.strip()) for reason in (stop, block)):
        raise DomainError("invalid", "Derived status controls must be meaningful strings or null")
    if isinstance(states, Mapping):
        if any(state not in _VALID_STEP_STATES or type(count) is not int or count < 0
               for state, count in states.items()):
            raise DomainError("invalid", "Derived status requires valid full graph states")
        total_steps = sum(states.values())
        pending_steps = states.get("pending", 0)
        all_terminal = total_steps > 0 and (states.get("complete", 0) + states.get("retired", 0) == total_steps)
        has_started_step = states.get("in-progress", 0) > 0 or states.get("complete", 0) > 0
    else:
        if any(state not in _VALID_STEP_STATES for state in states):
            raise DomainError("invalid", "Derived status requires valid full graph states")
        total_steps = len(states)
        pending_steps = states.count("pending")
        all_terminal = total_steps > 0 and all(state in ("complete", "retired") for state in states)
        has_started_step = any(state in ("in-progress", "complete") for state in states)
    if (counts["explicit_block_controls"] != int(block is not None)
            or counts["recorded_nonstale_live_attempts"] > counts["attempts"]
            or counts["recorded_started_attempts"] > counts["attempts"]
            or counts["global_holds"] > counts["holds"]
            or has_plan_holds != bool(counts["holds"])
            or (counts["recorded_nonstale_live_attempts"] and not has_live_attempts)
            or (has_live_attempts and not counts["attempts"])
            or (has_unresolved_uses and not counts["owned_nonreleased_uses"])
            or counts["logical_executable_pending_steps"] > pending_steps
            or (counts["logical_executable_pending_steps"] and has_live_attempts
                and not counts["recorded_nonstale_live_attempts"])
            or (counts["logical_executable_pending_steps"] and (stop or block or store_hold or counts["global_holds"]))):
        raise DomainError("invalid", "Derived status facts contradict their graph, control, or authority domain")
    if stop:
        return "stopped"
    if block or store_hold or counts["global_holds"]:
        return "blocked"
    if all_terminal:
        if has_roadmap or has_live_attempts or has_unresolved_uses or has_plan_holds or counts["owned_nonreleased_uses"]:
            return "blocked"
        return "complete"
    started = counts["recorded_started_attempts"] > 0 or has_started_step
    if counts["recorded_nonstale_live_attempts"] or (started and counts["logical_executable_pending_steps"]):
        return "running"
    if started or has_live_attempts or has_unresolved_uses or has_plan_holds or counts["owned_nonreleased_uses"]:
        return "blocked"
    return "planning"


def _derive_status(plan: _Plan, agg: _StatusFacts) -> str:
    return _status_kernel([s.state for s in plan.steps], plan.draft_json.get("stop_reason"),
                          plan.draft_json.get("block_reason"), agg.counts, store_hold=agg.store_hold,
                          has_live_attempts=agg.has_live_attempts, has_unresolved_uses=agg.has_unresolved_uses,
                          has_plan_holds=agg.has_plan_holds, has_roadmap=_has_roadmap(plan.draft_json))


def derive_plan_status(view: PlanView) -> Literal["planning", "running", "stopped", "blocked", "complete"]:
    """Derive independently of bounded arrays and all precomputed overall status outputs."""
    try:
        states = [s["status"] for s in view.legacy_snapshot["steps"]]
        coordination = view.coordination
        return _status_kernel(states, view.draft.stop_reason, view.draft.block_reason, coordination.total_counts,
                              store_hold=coordination.store_hold, has_live_attempts=coordination.has_live_attempts,
                              has_unresolved_uses=coordination.has_unresolved_uses, has_plan_holds=coordination.has_plan_holds,
                              has_roadmap=bool(view.draft.roadmap))
    except (KeyError, TypeError, AttributeError) as error:
        raise DomainError("invalid", "Derived status requires full graph and authoritative coordination facts") from error


def _next_step_id(plan: _Plan) -> str | None:
    states = {s.step_id: s.state for s in plan.steps}
    for step in plan.steps:
        if step.state in ("pending", "in-progress") and all(
                states.get(dep) == "complete" for dep in step.definition["dependencies"]):
            return step.step_id
    return None


# --------------------------------------------------------------------------------------
# Legacy snapshot projection
# --------------------------------------------------------------------------------------
_HISTORY_COVERING_SQL = f"""
    SELECT sequence, plan_revision, published_at, kind, {schema.PLAN_HISTORY_ENTRY_EXPR}
    FROM events
    WHERE plan_id = ?1 AND plan_revision IS NOT NULL AND plan_revision BETWEEN 1 AND ?2
    ORDER BY sequence DESC
    LIMIT 100
"""

_HISTORY_STREAMING_SQL = """
    WITH recent AS (
        SELECT sequence, plan_revision FROM events
        WHERE plan_id = ?1 AND plan_revision BETWEEN 1 AND ?2
        ORDER BY sequence DESC LIMIT 100
    )
    SELECT plan_revision, published_at, kind, payload FROM events
    WHERE sequence IN (SELECT sequence FROM recent)
      AND EXISTS (SELECT 1 FROM recent WHERE plan_revision = ?2)
    ORDER BY sequence
"""

_LATEST_SUMMARY_COVERING_SQL = f"""
    SELECT sequence, kind, {schema.PLAN_HISTORY_ENTRY_EXPR}
    FROM events
    WHERE plan_id = ?1 AND plan_revision IS NOT NULL AND plan_revision = ?2
    ORDER BY sequence DESC
    LIMIT 1
"""


def _history_streaming_fallback(
    connection: sqlite3.Connection, plan_id: PlanId, revision: int,
) -> list[dict[str, Any]]:
    # Bound and check the window using only event IDs and revisions. Stream payloads
    # in chronological order so a missing revision wins over any JSON decode error.
    history = []
    with contextlib.closing(connection.execute(_HISTORY_STREAMING_SQL, (plan_id, revision))) as rows:
        for rev, published_at, kind, payload in rows:
            data = json.loads(payload)
            entry = {"revision": rev, "timestamp": published_at, "summary": data.get("summary") or kind}
            if data.get("authorization_note"):
                entry["authorizationNote"] = data["authorization_note"]
            history.append(entry)
            del payload, data
    if not history:
        raise DomainError("history_incomplete", f"No event is recorded for revision {revision} of this plan")
    return history


def _history_for(connection: sqlite3.Connection, plan_id: PlanId, revision: int) -> list[dict[str, Any]]:
    # The covering index guards integer digit limits against Python's default 4300 threshold.
    # If the runtime digit limit was lowered below 4300, fall back to full Python JSON decode.
    int_limit = sys.get_int_max_str_digits()
    if 0 < int_limit < 4300:
        return _history_streaming_fallback(connection, plan_id, revision)
    try:
        cursor = connection.execute(_HISTORY_COVERING_SQL, (plan_id, revision))
    except sqlite3.DatabaseError as exc:
        msg = str(exc).lower()
        if "not authorized" in msg or "no such function" in msg:
            return _history_streaming_fallback(connection, plan_id, revision)
        raise

    found_current = False
    entries_desc: list[dict[str, Any] | None] = []
    fallback_rows: list[tuple[int, int, int, Any, Any]] = []
    was_in_tx = connection.in_transaction
    try:
        with contextlib.closing(cursor) as rows:
            for seq, rev, published_at, kind, entry_json in rows:
                if rev == revision:
                    found_current = True
                if entry_json is not None:
                    summary, auth_note = json.loads(entry_json)
                    entry: dict[str, Any] = {"revision": rev, "timestamp": published_at, "summary": summary or kind}
                    if auth_note:
                        entry["authorizationNote"] = auth_note
                    entries_desc.append(entry)
                else:
                    fallback_rows.append((len(entries_desc), seq, rev, published_at, kind))
                    entries_desc.append(None)
    except sqlite3.OperationalError as exc:
        if (
            not (was_in_tx and not connection.in_transaction)
            and getattr(exc, "sqlite_errorcode", None) is None
            and "Could not decode to UTF-8 column" in str(exc)
        ):
            return _history_streaming_fallback(connection, plan_id, revision)
        raise

    if not found_current:
        raise DomainError("history_incomplete", f"No event is recorded for revision {revision} of this plan")

    if fallback_rows:
        # Decode flagged rows one at a time in chronological (ascending sequence) order so
        # decode errors and peak memory match the streaming reference path.
        for idx, seq, rev, published_at, kind in reversed(fallback_rows):
            with contextlib.closing(connection.execute(
                "SELECT payload FROM events WHERE sequence = ?", (seq,)
            )) as pcur:
                payload = pcur.fetchone()[0]
            data = json.loads(payload)
            entry = {"revision": rev, "timestamp": published_at, "summary": data.get("summary") or kind}
            if data.get("authorization_note"):
                entry["authorizationNote"] = data["authorization_note"]
            entries_desc[idx] = entry
            del payload, data

    entries_desc.reverse()
    return entries_desc  # type: ignore[return-value]


def _history(connection: sqlite3.Connection, plan: _Plan) -> list[dict[str, Any]]:
    return _history_for(connection, plan.plan_id, plan.revision)


def _step_nodes(plan: _Plan) -> list[dict[str, Any]]:
    steps = []
    for s in plan.steps:
        node: dict[str, Any] = {
            "id": s.step_id, "title": s.definition["title"], "status": s.state,
            "dependsOn": list(s.definition["dependencies"]), "check": s.definition["completion_check"],
            "evidence": list(s.evidence)}
        if s.state == "retired":
            node["retiredReason"] = s.retired_reason
        steps.append(node)
    return steps


def _snapshot_proposal(plan: _Plan) -> dict[str, Any]:
    """Lightweight pre-mutation snapshot subset for cross-revision and closure validation."""
    return {"taskId": plan.plan_id, "objective": plan.draft_json["objective"], "steps": _step_nodes(plan)}


def _latest_change_summary(connection: sqlite3.Connection, plan: _Plan) -> str:
    int_limit = sys.get_int_max_str_digits()
    if not (0 < int_limit < 4300):
        try:
            row = connection.execute(_LATEST_SUMMARY_COVERING_SQL, (plan.plan_id, plan.revision)).fetchone()
        except sqlite3.DatabaseError as exc:
            msg = str(exc).lower()
            if "not authorized" not in msg and "no such function" not in msg:
                raise
        else:
            if row is None:
                raise DomainError("history_incomplete", f"No event is recorded for revision {plan.revision} of this plan")
            seq, kind, entry_json = row
            if entry_json is not None:
                summary, _ = json.loads(entry_json)
                return summary or kind
            payload = connection.execute("SELECT payload FROM events WHERE sequence = ?", (seq,)).fetchone()[0]
            data = json.loads(payload)
            return data.get("summary") or kind
    row = connection.execute(
        "SELECT kind, payload FROM events WHERE plan_id = ? AND plan_revision = ? ORDER BY sequence DESC LIMIT 1",
        (plan.plan_id, plan.revision)).fetchone()
    if row is None:
        raise DomainError("history_incomplete", f"No event is recorded for revision {plan.revision} of this plan")
    data = json.loads(row[1])
    return data.get("summary") or row[0]


def _proposal_for_plan(connection: sqlite3.Connection, plan: _Plan, status: str) -> dict[str, Any]:
    """Build a complete service-graph proposal directly from the loaded plan without PlanView."""
    return {
        "schemaVersion": 2,
        "taskId": plan.plan_id,
        "objective": plan.draft_json["objective"],
        "status": status,
        "executionMode": plan.authorization.mode,
        "nextStepId": _next_step_id(plan),
        "changeSummary": _latest_change_summary(connection, plan),
        "steps": _step_nodes(plan),
    }


def _build_snapshot(
    plan: _Plan,
    status: str,
    history: list[dict[str, Any]],
    next_step_id: str | None,
    steps: list[dict[str, Any]],
) -> dict[str, Any]:
    auth = plan.authorization
    return {
        "schemaVersion": 2, "generation": plan.generation, "revision": plan.revision,
        "updatedAt": plan.updated_at, "taskId": plan.plan_id, "objective": plan.draft_json["objective"],
        "status": status, "executionMode": auth.mode,
        "scope": {"mode": auth.mode, "sinceRevision": auth.since_revision,
                  "baseline": list(auth.baseline), "claimed": auth.claimed},
        "nextStepId": next_step_id, "changeSummary": history[-1]["summary"],
        "steps": steps, "history": history,
    }


def _snapshot(connection: sqlite3.Connection, plan: _Plan, status: str) -> dict[str, Any]:
    return _build_snapshot(plan, status, _history(connection, plan), _next_step_id(plan), _step_nodes(plan))


_BASE_V2_STEP_KEYS = frozenset(("id", "title", "status", "dependsOn", "check", "evidence"))
_BASE_V2_HISTORY_KEYS = frozenset(("revision", "timestamp", "summary"))
_AUTH_V2_HISTORY_KEYS = frozenset(("revision", "timestamp", "summary", "authorizationNote"))


def _fast_clone_validated_v2(snapshot: dict[str, Any], max_file_bytes: int) -> dict[str, Any] | None:
    """Clone an already-validated v2 snapshot while proving UTF-8 validity and size <= max_file_bytes."""
    if type(snapshot) is not dict or snapshot.get("schemaVersion") != 2:
        return None
    try:
        gen = snapshot["generation"]
        rev = snapshot["revision"]
        upd = snapshot["updatedAt"]
        tid = snapshot["taskId"]
        obj = snapshot["objective"]
        st = snapshot["status"]
        mode = snapshot["executionMode"]
        nxt = snapshot["nextStepId"]
        chg = snapshot["changeSummary"]
        if (type(gen) is not str or type(rev) is not int or not 0 <= rev < (1 << 63)
                or type(upd) is not str or type(tid) is not str or type(obj) is not str
                or type(st) is not str or type(mode) is not str or type(chg) is not str
                or (nxt is not None and type(nxt) is not str)):
            return None
        scope = snapshot["scope"]
        if type(scope) is not dict:
            return None
        sc_mode = scope["mode"]
        sc_since = scope["sinceRevision"]
        sc_base = scope["baseline"]
        sc_claimed = scope["claimed"]
        if (type(sc_mode) is not str or type(sc_since) is not int or not 0 <= sc_since < (1 << 63)
                or type(sc_base) is not list or (sc_claimed is not None and type(sc_claimed) is not str)):
            return None

        chunks: list[str] = [gen, upd, tid, obj, st, mode, chg, sc_mode]
        if nxt is not None:
            chunks.append(nxt)
        if sc_claimed is not None:
            chunks.append(sc_claimed)
        overhead = 640
        if sc_base:
            for b in sc_base:
                if type(b) is not str:
                    return None
            chunks.extend(sc_base)
            overhead += 3 * len(sc_base)
        scope_copy = {
            "mode": sc_mode, "sinceRevision": sc_since,
            "baseline": list(sc_base), "claimed": sc_claimed,
        }

        steps = snapshot["steps"]
        if type(steps) is not list:
            return None
        steps_copy: list[dict[str, Any]] = []
        append_step = steps_copy.append
        append_chunk = chunks.append
        extend_chunks = chunks.extend
        known_step_keys = core._KNOWN_V2_STEP_KEYS
        for s in steps:
            if type(s) is not dict:
                return None
            if s.keys() == _BASE_V2_STEP_KEYS:
                sid, title, sst, deps, chk, ev = (
                    s["id"], s["title"], s["status"], s["dependsOn"], s["check"], s["evidence"],
                )
                if (type(sid) is not str or type(title) is not str or type(sst) is not str
                        or type(chk) is not str or type(deps) is not list or type(ev) is not list):
                    return None
                extend_chunks((sid, title, sst, chk))
                if deps:
                    for d in deps:
                        if type(d) is not str:
                            return None
                    extend_chunks(deps)
                    overhead += 3 * len(deps)
                if ev:
                    for e in ev:
                        if type(e) is not str:
                            return None
                    extend_chunks(ev)
                    overhead += 3 * len(ev)
                overhead += 160
                append_step({
                    "id": sid, "title": title, "status": sst,
                    "dependsOn": list(deps), "check": chk, "evidence": list(ev),
                })
            else:
                if not known_step_keys.issuperset(s):
                    return None
                s_copy: dict[str, Any] = {}
                for k, v in s.items():
                    if k in ("dependsOn", "evidence"):
                        if type(v) is not list:
                            return None
                        for item in v:
                            if type(item) is not str:
                                return None
                        extend_chunks(v)
                        s_copy[k] = list(v)
                        overhead += 20 + 3 * len(v)
                    elif v is None:
                        s_copy[k] = None
                        overhead += 24
                    elif type(v) is str:
                        append_chunk(v)
                        s_copy[k] = v
                        overhead += 24
                    else:
                        return None
                append_step(s_copy)

        history = snapshot["history"]
        if type(history) is not list:
            return None
        history_copy: list[dict[str, Any]] = []
        append_hist = history_copy.append
        known_hist_keys = core._KNOWN_V2_HISTORY_KEYS
        for h in history:
            if type(h) is not dict:
                return None
            hkeys = h.keys()
            if hkeys == _BASE_V2_HISTORY_KEYS:
                hrev, hts, hsum = h["revision"], h["timestamp"], h["summary"]
                if (type(hrev) is not int or not 0 <= hrev < (1 << 63)
                        or type(hts) is not str or type(hsum) is not str):
                    return None
                extend_chunks((hts, hsum))
                overhead += 96
                append_hist({"revision": hrev, "timestamp": hts, "summary": hsum})
            elif hkeys == _AUTH_V2_HISTORY_KEYS:
                hrev, hts, hsum, hnote = h["revision"], h["timestamp"], h["summary"], h["authorizationNote"]
                if (type(hrev) is not int or not 0 <= hrev < (1 << 63)
                        or type(hts) is not str or type(hsum) is not str or type(hnote) is not str):
                    return None
                extend_chunks((hts, hsum, hnote))
                overhead += 128
                append_hist({"revision": hrev, "timestamp": hts, "summary": hsum, "authorizationNote": hnote})
            else:
                if not known_hist_keys.issuperset(h):
                    return None
                h_rev = h["revision"]
                if type(h_rev) is not int or not 0 <= h_rev < (1 << 63):
                    return None
                h_copy: dict[str, Any] = {}
                for k, v in h.items():
                    if k == "revision":
                        h_copy[k] = v
                        overhead += 40
                    elif type(v) is str:
                        append_chunk(v)
                        h_copy[k] = v
                        overhead += 28
                    else:
                        return None
                append_hist(h_copy)

        joined = "".join(chunks)
        utf8_bytes = len(joined) if joined.isascii() else len(joined.encode("utf-8"))
        if 6 * utf8_bytes + overhead > max_file_bytes:
            return None
        return {
            "schemaVersion": 2, "generation": gen, "revision": rev, "updatedAt": upd,
            "taskId": tid, "objective": obj, "status": st, "executionMode": mode,
            "scope": scope_copy, "nextStepId": nxt, "changeSummary": chg,
            "steps": steps_copy, "history": history_copy,
        }
    except UnicodeEncodeError:
        return None


def _publication(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    limit = core.MAX_FILE_BYTES
    try:
        core._validate_published_snapshot_no_wire(snapshot, max_file_bytes=limit)
        cloned = _fast_clone_validated_v2(snapshot, limit)
        if cloned is not None:
            return cloned
        wire = core._serialize_published_snapshot(snapshot, max_file_bytes=limit)
    except PlanValidationError:
        return None
    return json.loads(wire)


# --------------------------------------------------------------------------------------
# Coordination read model
# --------------------------------------------------------------------------------------
_PAGE_SQL = f"""
WITH resolutions AS (
    SELECT json_extract(payload, '$.invalidation_id') AS target,
           COUNT(DISTINCT json_extract(payload, '$.affected_step_id')) AS resolved
      FROM events WHERE plan_id = :p AND kind = 'resolve_invalidation'
     GROUP BY json_extract(payload, '$.invalidation_id')
)
SELECT prio, kind_rank, rid, kind FROM (
    SELECT CASE WHEN state IN ({_LIVE_SQL}) THEN 0 ELSE 1 END AS prio, 0 AS kind_rank, rowid AS rid,
           'attempt' AS kind FROM attempts WHERE plan_id = :p
    UNION ALL
    SELECT CASE WHEN status != 'released' THEN 0 ELSE 1 END, 1, rowid, 'reservation'
      FROM resource_uses WHERE plan_id = :p
    UNION ALL
    SELECT 0,1,u.rowid,'reservation' FROM resource_uses u JOIN absent_host_work w ON w.anchor_use_id=u.use_id
      WHERE u.plan_id IS NULL AND EXISTS(SELECT 1 FROM resource_uses remaining
      WHERE remaining.absent_work_id=w.absent_work_id AND remaining.status!='released')
    UNION ALL
    SELECT 0, 2, rowid, 'hold' FROM holds WHERE plan_id = :p AND active = 1
    UNION ALL
    SELECT 1, 3, rowid, 'review' FROM reviews WHERE plan_id = :p
    UNION ALL
    SELECT CASE WHEN COALESCE(r.resolved, 0) < json_array_length(json_extract(e.payload, '$.affected_steps'))
                THEN 0 ELSE 1 END, 4, e.sequence, 'invalidation'
      FROM events e LEFT JOIN resolutions r ON r.target = json_extract(e.payload, '$.invalidation_id')
     WHERE e.plan_id = :p AND e.kind = 'invalidate_result'
)
WHERE (prio, kind_rank, rid) > (:a, :b, :c)
ORDER BY prio, kind_rank, rid
LIMIT :n
"""


def _attempt_view(row: Any) -> AttemptView:
    attempt_id, step_id, assignee, state, version, definition_version, started_at, payload = row
    data = json.loads(payload)
    context = data.get("context")
    return AttemptView(
        attempt_id=attempt_id, step_id=step_id, assignee=assignee, state=state,
        prior_state=data.get("prior_state"), version=version, definition_version=definition_version,
        last_activity=data.get("last_activity") or started_at or "",
        context=None if context is None else _to_execution_context(context),
        recovery_required=bool(data.get("recovery_required", False)),
        result_version=data.get("result_version"))


def _hold_view(hold_id: str, reason: str, step_ids=None) -> HoldView:
    try:
        data = json.loads(reason)
    except (ValueError, TypeError, RecursionError):
        data = None
    if isinstance(data, dict) and isinstance(data.get("kind"), str) and data["kind"].strip():
        sid = data.get("step_id")
        if not isinstance(sid, str) or not sid.strip() or (step_ids is not None and sid not in step_ids):
            sid = None
        source = data.get("source_id")
        return HoldView(hold_id=hold_id, kind=data["kind"], step_id=sid,
                        source_id=source if isinstance(source, str) and source.strip() else hold_id,
                        reason=data["reason"] if isinstance(data.get("reason"), str) else reason)
    return HoldView(hold_id=hold_id, kind="identity", step_id=None, source_id=hold_id, reason=reason)


def _page_resolutions(connection: sqlite3.Connection, plan_id: PlanId, rows) -> dict[str, dict[str, None]]:
    """Keep first-seen step order for just the invalidations on this page."""
    sequences = [rid for _, _, rid, kind in rows if kind == "invalidation"]
    if not sequences:
        return {}
    resolved: dict[str, dict[str, None]] = {}
    for target, step in connection.execute("""
        SELECT json_extract(payload, '$.invalidation_id'), json_extract(payload, '$.affected_step_id')
          FROM events
         WHERE plan_id = ? AND kind = 'resolve_invalidation'
           AND json_extract(payload, '$.invalidation_id') IN (
               SELECT COALESCE(json_extract(payload, '$.invalidation_id'), CAST(sequence AS TEXT))
                 FROM events WHERE sequence IN (SELECT value FROM json_each(?)))
         ORDER BY sequence
    """, (plan_id, json.dumps(sequences))):
        if step is not None:
            resolved.setdefault(target, {})[step] = None
    return resolved


def _build_review_item(plan_id: PlanId, rid: int, row: tuple[Any, ...]) -> CoordinationItem:
    step_id, attempt_id, reviewer, verdict, findings, evidence, artifact, use_id, definition_version = row
    review = Review(
        reviewer=reviewer, artifact=_to_artifact_ref(json.loads(artifact)), verdict=verdict,
        findings=tuple(json.loads(findings)),
        evidence=tuple(_to_evidence(e) for e in json.loads(evidence)), verification_use_id=use_id)
    return CoordinationItem("review", ReviewView(
        plan_id=plan_id, step_id=step_id, attempt_id=attempt_id, definition_version=definition_version or "",
        recorded_sequence=rid, review=review))


def _build_invalidation_item(rid: int, raw_payload: str, resolutions: dict[str, dict[str, None]]) -> CoordinationItem:
    payload = json.loads(raw_payload)
    invalidation_id = payload.get("invalidation_id", str(rid))
    return CoordinationItem("invalidation", InvalidationView(
        invalidation_id=invalidation_id, producer_step_id=payload.get("producer_step_id", payload.get("step_id", "")),
        result_version=payload.get("result_version", ""), affected_steps=tuple(payload.get("affected_steps", ())),
        resolved_steps=tuple(resolutions.get(invalidation_id, ())), recorded_sequence=rid))


def _load_item(connection: sqlite3.Connection, plan_id: PlanId, kind: str, rid: int,
               resolutions: dict[str, dict[str, None]], *, step_ids: set[str] | None = None) -> CoordinationItem:
    if kind == "attempt":
        row = connection.execute(
            "SELECT attempt_id, step_id, assignee, state, version, definition_version, started_at, payload "
            "FROM attempts WHERE rowid = ?", (rid,)).fetchone()
        return CoordinationItem("attempt", _attempt_view(row))
    if kind == "reservation":
        from adaptive_planning.resources import reservation_projections
        value = reservation_projections(connection, plan_id)[0].get(rid)
        if value is None:
            raise DomainError("invalid", "A verifier member is not a public reservation anchor")
        return CoordinationItem("reservation", value)
    if kind == "hold":
        hold_id, reason = connection.execute("SELECT hold_id, reason FROM holds WHERE rowid = ?", (rid,)).fetchone()
        if step_ids is None:
            step_ids = {row[0] for row in connection.execute("SELECT step_id FROM steps WHERE plan_id=?", (plan_id,))}
        return CoordinationItem("hold", _hold_view(hold_id, reason, step_ids))
    if kind == "review":
        row = connection.execute(
            "SELECT r.step_id, r.attempt_id, r.reviewer, r.verdict, r.findings, r.evidence, r.artifact, "
            "r.verification_use_id, a.definition_version FROM reviews r "
            "LEFT JOIN attempts a ON a.plan_id = r.plan_id AND a.attempt_id = r.attempt_id "
            "WHERE r.rowid = ?", (rid,)).fetchone()
        return _build_review_item(plan_id, rid, row)
    raw = connection.execute("SELECT payload FROM events WHERE sequence = ?", (rid,)).fetchone()[0]
    return _build_invalidation_item(rid, raw, resolutions)


def _open_kind_cursor(connection: sqlite3.Connection, kind: str, rids: list[int]) -> sqlite3.Cursor:
    """Open one rowid/sequence-ordered cursor for a strictly ascending homogeneous coordination run."""
    placeholders = ",".join("?" for _ in rids)
    if kind == "attempt":
        return connection.execute(
            f"SELECT rowid, attempt_id, step_id, assignee, state, version, definition_version, started_at, payload "
            f"FROM attempts WHERE rowid IN ({placeholders}) ORDER BY rowid",
            rids,
        )
    if kind == "hold":
        return connection.execute(
            f"SELECT rowid, hold_id, reason FROM holds WHERE rowid IN ({placeholders}) ORDER BY rowid",
            rids,
        )
    if kind == "review":
        return connection.execute(
            f"SELECT r.rowid, r.step_id, r.attempt_id, r.reviewer, r.verdict, r.findings, r.evidence, r.artifact, "
            f"r.verification_use_id, a.definition_version FROM reviews r "
            f"LEFT JOIN attempts a ON a.plan_id = r.plan_id AND a.attempt_id = r.attempt_id "
            f"WHERE r.rowid IN ({placeholders}) ORDER BY r.rowid",
            rids,
        )
    return connection.execute(
        f"SELECT sequence, payload FROM events WHERE sequence IN ({placeholders}) ORDER BY sequence",
        rids,
    )


def encode_cursor(
    epoch: str, plan_id: str, revision: int, sequence: int, key: tuple[int, int, int], *, fence: str | None = None,
) -> str:
    payload: dict[str, Any] = {"e": epoch, "p": plan_id, "r": revision, "k": list(key)}
    if fence is not None:
        payload["f"] = fence
    else:
        payload["s"] = sequence
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str, *, allow_fence: bool = False) -> dict[str, Any]:
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeError):
        raise DomainError("invalid", "Malformed coordination cursor") from None
    key = data.get("k") if isinstance(data, dict) else None
    if not isinstance(data, dict) or not isinstance(key, list) or len(key) != 3:
        raise DomainError("invalid", "Malformed coordination cursor")
    keys = set(data)
    if keys == {"e", "p", "r", "s", "k"}:
        valid_fence = type(data["s"]) is int
    elif allow_fence and keys == {"e", "p", "r", "f", "k"}:
        valid_fence = isinstance(data["f"], str) and bool(data["f"])
    else:
        valid_fence = False
    if (not valid_fence or not all(type(v) is int for v in key + [data["r"]])
            or not isinstance(data["e"], str) or not isinstance(data["p"], str)):
        raise DomainError("invalid", "Malformed coordination cursor")
    return data


def _coordination_page_with_size(
    connection: sqlite3.Connection, plan: _Plan, key: tuple[int, int, int], limit: int, base_size: int,
    *, agg: _Aggregates, strict: bool, per_kind_arrays: bool,
    epoch: str | None = None, sequence: int | None = None, fence: str | None = None,
) -> tuple[list[CoordinationItem], str | None, int]:
    """Collect priority-ordered rows after `key` so the whole serialized response stays within MAX_PAGE_BYTES.

    `base_size` is the exact canonical size of the response with no rows and a null cursor. Each accepted row
    adds its own bytes, a separating comma when its array is already non-empty, and, when more rows follow, the
    growth of the cursor replacing `null`. Rows are never truncated.
    """
    reservations, hidden = agg.reservations, agg.hidden_reservations
    physical = connection.execute(_PAGE_SQL, {
        "p": plan.plan_id, "a": key[0], "b": key[1], "c": key[2], "n": limit + 1 + hidden}).fetchall()
    rows = [row for row in physical if row[3] != "reservation" or row[2] in reservations]
    page_rows = rows[:limit]
    if epoch is None:
        epoch = _installation_epoch(connection)
    if sequence is None:
        sequence = _store_sequence(connection)
    step_ids = {s.step_id for s in plan.steps}

    def cursor_for(position: tuple[int, int, int]) -> str:
        return encode_cursor(epoch, plan.plan_id, plan.revision, sequence, position, fence=fence)

    max_cursor_growth = len(cursor_for((1, 4, 9223372036854775807))) - 2
    resolutions = _page_resolutions(connection, plan.plan_id, page_rows)
    items: list[CoordinationItem] = []
    filled: set[str | None] = set()
    used = base_size
    last = key
    fits = True
    total_rows = len(rows)
    def _iter_run(run: list[tuple[int, int, int, str]]) -> Iterator[tuple[int, int, int, str, CoordinationItem]]:
        row_kind = run[0][3]
        if row_kind == "reservation":
            for prio, kind_rank, rid, kind in run:
                yield prio, kind_rank, rid, kind, CoordinationItem("reservation", reservations[rid])
            return
        with contextlib.closing(_open_kind_cursor(connection, row_kind, [r[2] for r in run])) as cursor:
            for prio, kind_rank, rid, kind in run:
                row = cursor.fetchone()
                if row is None or row[0] != rid:
                    raise DomainError("invalid", f"Coordination row {kind}:{rid} could not be streamed in order")
                if kind == "attempt":
                    item = CoordinationItem("attempt", _attempt_view(row[1:]))
                elif kind == "hold":
                    item = CoordinationItem("hold", _hold_view(row[1], row[2], step_ids))
                elif kind == "review":
                    item = _build_review_item(plan.plan_id, rid, row[1:])
                else:
                    item = _build_invalidation_item(rid, row[1], resolutions)
                del row
                yield prio, kind_rank, rid, kind, item

    # Stream each contiguous strictly-ascending kind run via one ordered cursor so at most one raw row
    # is buffered in Python at a time and breaking on MAX_PAGE_BYTES closes the cursor immediately.
    offset = 0
    while offset < len(page_rows) and fits:
        row_kind = page_rows[offset][3]
        end = offset + 1
        while (end < len(page_rows)
               and page_rows[end][3] == row_kind
               and page_rows[end][2] > page_rows[end - 1][2]):
            end += 1
        run = page_rows[offset:end]
        with contextlib.closing(_iter_run(run)) as streamed:
            for sub_index, (prio, kind_rank, rid, kind, item) in enumerate(streamed):
                index = offset + sub_index
                array = kind if per_kind_arrays else None
                if per_kind_arrays and kind == "invalidation":
                    delta = 0  # the plan view carries no invalidation array
                else:
                    delta = len(canonical_bytes(item.value if per_kind_arrays else item)) + (1 if array in filled else 0)
                position = (prio, kind_rank, rid)
                more_follow = index < total_rows - 1
                if more_follow:
                    if used + delta + max_cursor_growth > MAX_PAGE_BYTES:
                        if used + delta + (len(cursor_for(position)) - 2) > MAX_PAGE_BYTES:
                            fits = False
                            break
                elif used + delta > MAX_PAGE_BYTES:
                    fits = False
                    break
                items.append(item)
                filled.add(array)
                used += delta
                last = position
        offset = end
    if fits and total_rows <= limit:
        return items, None, used
    cursor = cursor_for(last)
    if not items:
        if strict or used + len(cursor) - 2 > MAX_PAGE_BYTES:
            raise DomainError("limit_exceeded", "The next coordination row does not fit the 10MB response limit")
    return items, cursor, used + len(cursor) - 2


def _coordination_page(
    connection: sqlite3.Connection, plan: _Plan, key: tuple[int, int, int], limit: int, base_size: int,
    *, agg: _Aggregates, strict: bool, per_kind_arrays: bool,
) -> tuple[list[CoordinationItem], str | None]:
    items, cursor, _ = _coordination_page_with_size(
        connection, plan, key, limit, base_size, agg=agg, strict=strict, per_kind_arrays=per_kind_arrays)
    return items, cursor


def _coordination_view(
    connection: sqlite3.Connection, plan: _Plan, agg: _Aggregates, items: list[CoordinationItem],
    next_cursor: str | None, *, store_sequence: int | None = None,
) -> CoordinationView:
    result_versions: dict[str, str] = {}
    for step_id, result_version in connection.execute(
            "SELECT step_id, result_version FROM result_versions WHERE plan_id = ? ORDER BY rowid", (plan.plan_id,)):
        result_versions[step_id] = result_version
    actor, version = current_ownership(connection, plan.plan_id)
    if store_sequence is None:
        store_sequence = _store_sequence(connection)
    return CoordinationView(
        attempts=tuple(i.value for i in items if i.kind == "attempt"),
        reservations=tuple(i.value for i in items if i.kind == "reservation"),
        holds=tuple(i.value for i in items if i.kind == "hold"),
        reviews=tuple(i.value for i in items if i.kind == "review"),
        result_versions=result_versions, store_hold=agg.store_hold, restore_cutoff=agg.restore_cutoff,
        ownership_actor=actor, ownership_version=version, store_sequence=store_sequence,
        next_cursor=next_cursor, total_counts=dict(agg.counts), has_live_attempts=agg.has_live_attempts,
        has_unresolved_uses=agg.has_unresolved_uses, has_plan_holds=agg.has_plan_holds)


def read_coordination_page(
    connection: sqlite3.Connection, plan_id: PlanId, after: str | None, limit: int,
    *, plan_scoped_fence: bool = False, fence: str | None = None,
) -> CoordinationPage:
    if type(limit) is not int or not 1 <= limit <= COORDINATION_PAGE_MAX:
        raise DomainError("invalid", f"limit must be an integer between 1 and {COORDINATION_PAGE_MAX}")
    cursor = decode_cursor(after, allow_fence=plan_scoped_fence) if after is not None else None
    plan = _load_plan(connection, plan_id)
    epoch, sequence = _installation_epoch(connection), _store_sequence(connection)
    current_fence = (fence if fence is not None else plan_fence(connection, plan_id)) if plan_scoped_fence else None
    key = _START_KEY
    if cursor is not None:
        if "f" in cursor:
            matched = (cursor["e"], cursor["p"], cursor["r"], cursor["f"]) == (
                epoch, plan_id, plan.revision, current_fence)
        else:
            matched = (cursor["e"], cursor["p"], cursor["r"], cursor["s"]) == (
                epoch, plan_id, plan.revision, sequence)
        if not matched:
            raise DomainError("conflict", "Coordination cursor no longer matches the plan; restart from read_plan",
                              _metadata(connection, plan_id))
        key = tuple(cursor["k"])  # type: ignore[assignment]
    agg = _aggregates(connection, plan)
    empty = CoordinationPage(plan_id=plan_id, revision=plan.revision, store_sequence=sequence,
                             items=(), next_cursor=None, total_counts=dict(agg.counts))
    base_size = len(canonical_bytes(empty))
    if base_size > MAX_PAGE_BYTES:
        raise DomainError("limit_exceeded", "The coordination page envelope exceeds the 10MB response limit")
    items, next_cursor, _ = _coordination_page_with_size(
        connection, plan, key, limit, base_size, agg=agg, strict=True, per_kind_arrays=False,
        epoch=epoch, sequence=sequence, fence=current_fence)
    return dataclasses.replace(empty, items=tuple(items), next_cursor=next_cursor)


# --------------------------------------------------------------------------------------
# Projection and reads
# --------------------------------------------------------------------------------------
def _project(
    connection: sqlite3.Connection, plan: _Plan, agg: _Aggregates,
    *, extra_bytes: int = 0, fence: str | None = None,
) -> PlanView:
    return _plan_view(connection, plan, agg, _derive_status(plan, agg), extra_bytes=extra_bytes, fence=fence)


def _plan_view_with_size(
    connection: sqlite3.Connection, plan: _Plan, agg: _Aggregates, status: str,
    *, extra_bytes: int = 0, epoch: str | None = None, store_sequence: int | None = None, fence: str | None = None,
) -> tuple[PlanView, int]:
    plan_id = plan.plan_id
    if epoch is None:
        epoch = _installation_epoch(connection)
    if store_sequence is None:
        store_sequence = _store_sequence(connection)
    snapshot = _snapshot(connection, plan, status)
    metadata = Metadata(
        epoch=epoch, plan_id=plan_id, generation=plan.generation, revision=plan.revision,
        ownership_version=plan.ownership_version, dashboard_url=f"{_context().base_url}/plans/{plan_id}")
    coordination = _coordination_view(connection, plan, agg, [], None, store_sequence=store_sequence)
    view = PlanView(
        plan_id=plan_id, metadata=metadata, draft=plan.draft(), legacy_snapshot=snapshot,
        legacy_publication=_publication(snapshot), coordination=coordination,
        status=status, published_at=snapshot["updatedAt"])
    base_size = len(canonical_bytes(view)) + extra_bytes
    if base_size > MAX_PAGE_BYTES:
        raise DomainError("limit_exceeded", "The plan view exceeds the 10MB response limit")
    items, next_cursor, final_size = _coordination_page_with_size(
        connection, plan, _START_KEY, COORDINATION_SUMMARY_LIMIT, base_size, agg=agg, strict=False,
        per_kind_arrays=True, epoch=epoch, sequence=store_sequence, fence=fence)
    if not items and next_cursor is None:
        return view, final_size - extra_bytes
    populated = dataclasses.replace(
        coordination,
        attempts=tuple(i.value for i in items if i.kind == "attempt"),
        reservations=tuple(i.value for i in items if i.kind == "reservation"),
        holds=tuple(i.value for i in items if i.kind == "hold"),
        reviews=tuple(i.value for i in items if i.kind == "review"),
        next_cursor=next_cursor,
    )
    return dataclasses.replace(view, coordination=populated), final_size - extra_bytes


def _plan_view(connection: sqlite3.Connection, plan: _Plan, agg: _Aggregates, status: str,
               *, extra_bytes: int = 0, fence: str | None = None) -> PlanView:
    return _plan_view_with_size(connection, plan, agg, status, extra_bytes=extra_bytes, fence=fence)[0]


def check_plan_shell(connection: sqlite3.Connection, plan_id: PlanId) -> PlanId:
    """Verify a plan row exists and its stored payload is structurally readable in O(1)."""
    row = connection.execute(
        "SELECT plan_id, payload FROM plans WHERE plan_id = ?", (plan_id,)
    ).fetchone()
    if row is None:
        raise DomainError("not_found", f"Plan {plan_id!r} does not exist")
    try:
        data = json.loads(row[1])
        if not isinstance(data, dict):
            raise ValueError("Stored plan payload is malformed")
        draft_raw = data.get("draft")
        if not isinstance(draft_raw, dict):
            raise ValueError("Stored plan draft is malformed")
        if "roadmap" in draft_raw:
            roadmap_raw = draft_raw["roadmap"]
            if not isinstance(roadmap_raw, list) or len(roadmap_raw) > _MAX_ROADMAP_STAGES:
                raise ValueError("Stored plan roadmap is malformed")
            seen_stages: set[str] = set()
            for item in roadmap_raw:
                stage = _to_roadmap_stage(item)
                if stage.stage_id in seen_stages:
                    raise ValueError("Stored plan roadmap has duplicate stage IDs")
                seen_stages.add(stage.stage_id)
        draft_check = {k: v for k, v in draft_raw.items() if k != "roadmap"}
        draft_check.setdefault("steps", [])
        parsed = _to_plan_draft(draft_check)
        if not parsed.objective.strip():
            raise ValueError("Stored plan objective is empty")
    except (DomainError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("Stored plan payload is malformed") from exc
    return row[0]


def project_plan(connection: sqlite3.Connection, plan_id: PlanId) -> PlanView:
    plan = _load_plan(connection, plan_id)
    return _project(connection, plan, _aggregates(connection, plan))


def dashboard_plan(connection: sqlite3.Connection, plan_id: PlanId, *, fence: str | None = None) -> dict:
    """Read the plan and advisory readiness from the very same store snapshot."""
    from adaptive_planning.lifecycle import is_archived
    plan = _load_plan(connection, plan_id)
    current_fence = fence if fence is not None else plan_fence(connection, plan_id)
    agg = _aggregates(connection, plan)
    extra = {"ready_step_ids": [] if is_archived(connection, plan_id) else list(agg.ready_step_ids)}
    # Reserve space for the extra field and comma before paging coordination.
    view = _project(connection, plan, agg, extra_bytes=len(canonical_bytes(extra)) - 1, fence=current_fence)
    return {**vars(view), **extra}


def dashboard_plan_fence(connection: sqlite3.Connection, plan_id: PlanId) -> dict[str, Any]:
    """Return a compact, single-snapshot publication fence for verifying overflow drains."""
    row = connection.execute(
        "SELECT generation, revision, ownership_version, updated_at FROM plans WHERE plan_id = ?",
        (plan_id,),
    ).fetchone()
    if row is None:
        raise DomainError("not_found", f"Plan {plan_id!r} does not exist")
    return {
        "epoch": _installation_epoch(connection),
        "plan_id": plan_id,
        "generation": row[0],
        "revision": row[1],
        "ownership_version": row[2],
        "updated_at": row[3],
        "store_sequence": _store_sequence(connection),
    }


def recovery_warnings_key(warnings_payload: Mapping[str, Any]) -> str:
    """Compute a stable digest of semantic recovery warning membership (excludes observed_at/store_sequence)."""
    key_data = {
        "threshold_seconds": warnings_payload["threshold_seconds"],
        "overdue": warnings_payload["overdue"],
        "unassessable_activity": warnings_payload["unassessable_activity"],
    }
    return hashlib.sha256(canonical_bytes(key_data)).hexdigest()[:32]


def _event_row_to_dict(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "sequence": row[0],
        "plan_revision": row[1],
        "plan_id": row[2],
        "kind": row[3],
        "actor": row[4],
        "origin_worker": row[5],
        "relay": row[6],
        "published_at": row[7],
        "payload": json.loads(row[8]),
    }


def _latest_roadmap_revision_event(connection: sqlite3.Connection, plan_id: PlanId) -> dict[str, Any] | None:
    """Return the latest roadmap-revising event via idx_events_plan_kind_seq without scanning history."""
    revise_row = connection.execute(
        "SELECT sequence, plan_revision, plan_id, kind, actor, origin_worker, relay, published_at, payload "
        "FROM events WHERE plan_id = ? AND kind = 'revise_plan' ORDER BY sequence DESC LIMIT 1",
        (plan_id,),
    ).fetchone()
    revise_seq = revise_row[0] if revise_row is not None else 0
    with contextlib.closing(connection.execute(
        "SELECT sequence, plan_revision, plan_id, kind, actor, origin_worker, relay, published_at, payload "
        "FROM events WHERE plan_id = ? AND kind = 'resolve_reassessment' AND sequence > ? "
        "ORDER BY sequence DESC",
        (plan_id, revise_seq),
    )) as cursor:
        for row in cursor:
            payload = json.loads(row[8])
            if isinstance(payload, dict) and payload.get("decision") == "apply":
                return {
                    "sequence": row[0],
                    "plan_revision": row[1],
                    "plan_id": row[2],
                    "kind": row[3],
                    "actor": row[4],
                    "origin_worker": row[5],
                    "relay": row[6],
                    "published_at": row[7],
                    "payload": payload,
                }
    return _event_row_to_dict(revise_row) if revise_row is not None else None


def _compact_roadmap_revision_event(event: dict[str, Any]) -> dict[str, Any]:
    payload = event.get("payload")
    compact_payload = (
        {k: payload[k] for k in ("decision", "summary", "reason") if k in payload}
        if isinstance(payload, dict)
        else {}
    )
    return {**event, "payload": compact_payload}


def dashboard_plan_bundle(
    connection: sqlite3.Connection,
    plan_id: PlanId,
    *,
    fence: str,
    after: int = 0,
    epoch: str | None = None,
    generation: str | None = None,
    known_fence: str | None = None,
    coordination_limit: int = COORDINATION_PAGE_MAX,
    events_limit: int | None = None,
    events_mode: str = "ascending",
    include_warnings: bool = False,
    stale_seconds: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Assemble plan, first coordination page, first events page and recovery warnings in one snapshot.

    Runs inside the caller's single read transaction so every section shares one consistent SQLite
    snapshot and store_sequence. If the combined payload would exceed MAX_PAGE_BYTES, coordination
    and events pages (and, if necessary, recovery_warnings) are gracefully trimmed with valid
    continuation cursors/watermarks so the client can drain overflow pages without failing with 413.
    """
    from adaptive_planning import recovery
    from adaptive_planning.config import DEFAULT_STALE_SECONDS
    from adaptive_planning.lifecycle import is_archived

    if type(coordination_limit) is not int or not 1 <= coordination_limit <= COORDINATION_PAGE_MAX:
        raise DomainError("invalid", f"coordination_limit must be an integer between 1 and {COORDINATION_PAGE_MAX}")
    if events_mode not in ("ascending", "tail"):
        raise DomainError("invalid", "events_mode must be 'ascending' or 'tail'")
    if events_limit is not None and (type(events_limit) is not int or not 1 <= events_limit <= EVENTS_LIMIT_MAX):
        raise DomainError("invalid", f"events_limit must be an integer between 1 and {EVENTS_LIMIT_MAX}")

    metadata = _metadata(connection, plan_id)
    sequence = _store_sequence(connection)
    same_history = (epoch, generation) == (metadata.epoch, metadata.generation) and after <= sequence
    if not same_history:
        after = 0
    has_any_events = bool(connection.execute(
        "SELECT EXISTS(SELECT 1 FROM events WHERE plan_id = ? AND sequence > ?)", (plan_id, after)
    ).fetchone()[0])
    if same_history and known_fence == fence and not has_any_events:
        if not include_warnings:
            # Only a fully consumed publication can skip projection. Legacy callers
            # refresh time-based warnings separately for active attempts.
            return {"unchanged": fence, "store_sequence": sequence}
        observed_now = _now() if now is None else now
        threshold = DEFAULT_STALE_SECONDS if stale_seconds is None else stale_seconds
        warnings_payload = recovery.recovery_warnings(connection, plan_id, observed_now, threshold)
        return {
            "unchanged": True,
            "fence": fence,
            "store_sequence": sequence,
            "recovery_warnings": warnings_payload,
            "warnings_key": recovery_warnings_key(warnings_payload),
        }

    use_tail = events_mode == "tail" and after == 0
    if use_tail:
        effective_events_limit = (
            EVENTS_TAIL_LIMIT_DEFAULT
            if events_limit is None
            else min(events_limit, EVENTS_TAIL_LIMIT_DEFAULT)
        )
    else:
        effective_events_limit = EVENTS_LIMIT_MAX if events_limit is None else events_limit

    plan = _load_plan(connection, plan_id)
    agg = _aggregates(connection, plan)
    status = _derive_status(plan, agg)
    snapshot = _snapshot(connection, plan, status)
    ready_step_ids = [] if is_archived(connection, plan_id) else list(agg.ready_step_ids)

    # Omit unused legacy_publication (duplicate of legacy_snapshot) and redundant 50-item summary
    # preview arrays on plan.coordination because bundle["coordination"]["items"] carries the page.
    plan_view = PlanView(
        plan_id=plan_id,
        metadata=metadata,
        draft=plan.draft(),
        legacy_snapshot=snapshot,
        legacy_publication=None,
        coordination=_coordination_view(connection, plan, agg, [], None, store_sequence=sequence),
        status=status,
        published_at=snapshot["updatedAt"],
    )
    plan_payload = to_jsonable({**vars(plan_view), "ready_step_ids": ready_step_ids})

    observed_now = _now() if now is None else now
    threshold = DEFAULT_STALE_SECONDS if stale_seconds is None else stale_seconds
    warnings_payload: dict[str, Any] | None = recovery.recovery_warnings(connection, plan_id, observed_now, threshold)
    warnings_key_value: str | None = (
        recovery_warnings_key(warnings_payload) if (include_warnings and warnings_payload is not None) else None
    )

    empty_coordination: dict[str, Any] = {
        "plan_id": plan_id,
        "revision": plan.revision,
        "store_sequence": sequence,
        "items": [],
        "next_cursor": None,
        "total_counts": dict(agg.counts),
    }

    total_count = 0
    latest_seq = 0
    latest_roadmap_rev: dict[str, Any] | None = None
    if use_tail:
        total_count = connection.execute(
            "SELECT COUNT(*) FROM events WHERE plan_id = ?", (plan_id,)
        ).fetchone()[0]
        max_row = connection.execute(
            "SELECT MAX(sequence) FROM events WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        latest_seq = int(max_row[0]) if max_row and max_row[0] is not None else 0
        latest_roadmap_rev = _latest_roadmap_revision_event(connection, plan_id)

    def _make_min_events(rev_event: dict[str, Any] | None) -> dict[str, Any]:
        if use_tail:
            return {
                "mode": "tail",
                "events": [],
                "has_more": False,
                "has_older": total_count > 0,
                "oldest_sequence": None,
                "next_before": (latest_seq + 1) if total_count > 0 else None,
                "next_after": latest_seq,
                "total_count": total_count,
                "latest_roadmap_revision_event": rev_event,
            }
        # Budget the exact minimum continuation envelope ("has_more":true is 4 bytes when events exist,
        # "has_more":false is 5 bytes only when zero events exist) so an exact MAX_PAGE_BYTES response fits.
        base_ev: dict[str, Any] = {
            "events": [],
            "has_more": has_any_events,
            "next_after": after,
        }
        if events_mode == "tail":
            return {"mode": "incremental", **base_ev}
        return base_ev

    min_events = _make_min_events(latest_roadmap_rev)

    def _envelope_bytes(
        warnings_value: dict[str, Any] | None,
        wkey_value: str | None,
        events_value: dict[str, Any],
    ) -> int:
        envelope: dict[str, Any] = {
            "plan": plan_payload,
            "coordination": empty_coordination,
            "events": events_value,
            "recovery_warnings": warnings_value,
        }
        if include_warnings and wkey_value is not None:
            envelope["warnings_key"] = wkey_value
        return len(
            json.dumps(
                envelope,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            ).encode("utf-8")
        )

    base_size = _envelope_bytes(warnings_payload, warnings_key_value, min_events)
    if base_size > MAX_PAGE_BYTES and use_tail and latest_roadmap_rev is not None:
        latest_roadmap_rev = _compact_roadmap_revision_event(latest_roadmap_rev)
        min_events = _make_min_events(latest_roadmap_rev)
        base_size = _envelope_bytes(warnings_payload, warnings_key_value, min_events)
    if base_size > MAX_PAGE_BYTES and warnings_payload is not None:
        warnings_payload = None
        warnings_key_value = None
        base_size = _envelope_bytes(None, None, min_events)
    if base_size > MAX_PAGE_BYTES:
        raise DomainError("limit_exceeded", "The plan bundle exceeds the 10MB response limit")

    def first_page(size: int) -> tuple[list[CoordinationItem], str | None, int]:
        return _coordination_page_with_size(
            connection, plan, _START_KEY, coordination_limit, size, agg=agg, strict=False,
            per_kind_arrays=False, epoch=metadata.epoch, sequence=sequence, fence=fence,
        )

    try:
        coord_items, next_cursor, used = first_page(base_size)
    except DomainError as error:
        if error.code != "limit_exceeded" or warnings_payload is None:
            raise
        # Coordination rows exist and even the _START_KEY cursor could not fit alongside
        # recovery_warnings; defer recovery_warnings to free space before failing with 413.
        warnings_payload = None
        warnings_key_value = None
        base_size = _envelope_bytes(None, None, min_events)
        coord_items, next_cursor, used = first_page(base_size)

    coordination_payload: dict[str, Any] = {
        "plan_id": plan_id,
        "revision": plan.revision,
        "store_sequence": sequence,
        "items": [to_jsonable(item) for item in coord_items],
        "next_cursor": next_cursor,
        "total_counts": dict(agg.counts),
    }

    non_events_bytes = used - len(
        json.dumps(min_events, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    )

    if use_tail:
        has_older_events = False
        included_events: list[dict[str, Any]] = []
        included_events_bytes = 0
        oldest_seq: int | None = None
        if total_count > 0:
            rev_json_bytes = len(
                json.dumps(
                    latest_roadmap_rev, separators=(",", ":"), ensure_ascii=False, allow_nan=False
                ).encode("utf-8")
            )
            event_cursor = connection.execute(
                "SELECT sequence, plan_revision, plan_id, kind, actor, origin_worker, relay, published_at, payload "
                "FROM events WHERE plan_id = ? ORDER BY sequence DESC LIMIT ?",
                (plan_id, effective_events_limit + 1),
            )
            try:
                current_row = event_cursor.fetchone()
                emitted = 0
                while current_row is not None and emitted < effective_events_limit:
                    next_row = event_cursor.fetchone()
                    more_older = next_row is not None
                    event_dict = _event_row_to_dict(current_row)
                    event_size = len(
                        json.dumps(event_dict, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
                    ) + (1 if included_events else 0)
                    cand_next_before = str(current_row[0]) if more_older else "null"
                    wrapper_size = (
                        len(
                            f'{{"mode":"tail","events":[],"has_more":false,'
                            f'"has_older":{"true" if more_older else "false"},'
                            f'"oldest_sequence":{current_row[0]},"next_before":{cand_next_before},'
                            f'"next_after":{latest_seq},"total_count":{total_count},'
                            f'"latest_roadmap_revision_event":}}'
                        )
                        + rev_json_bytes
                    )
                    if non_events_bytes + wrapper_size + included_events_bytes + event_size > MAX_PAGE_BYTES:
                        has_older_events = True
                        break
                    included_events.append(event_dict)
                    included_events_bytes += event_size
                    oldest_seq = current_row[0]
                    emitted += 1
                    current_row = next_row
                else:
                    if current_row is not None:
                        has_older_events = True
            finally:
                event_cursor.close()
            included_events.reverse()
        if included_events:
            next_before = oldest_seq if has_older_events else None
        elif total_count > 0:
            has_older_events = True
            next_before = latest_seq + 1
        else:
            next_before = None
        events_payload: dict[str, Any] = {
            "mode": "tail",
            "events": included_events,
            "has_more": False,
            "has_older": has_older_events,
            "oldest_sequence": oldest_seq,
            "next_before": next_before,
            "next_after": latest_seq,
            "total_count": total_count,
            "latest_roadmap_revision_event": latest_roadmap_rev,
        }
    else:
        has_more_events = False
        included_events = []
        included_events_bytes = 0
        next_after = after
        mode_prefix = '"mode":"incremental",' if events_mode == "tail" else ""

        if has_any_events:
            # Stream events with a single SQLite cursor and 1-row lookahead so oversized histories
            # stop immediately at the byte ceiling without materializing 1,001 payloads in RAM.
            event_cursor = connection.execute(
                "SELECT sequence, plan_revision, plan_id, kind, actor, origin_worker, relay, published_at, payload "
                "FROM events WHERE plan_id = ? AND sequence > ? ORDER BY sequence LIMIT ?",
                (plan_id, after, effective_events_limit + 1),
            )
            try:
                current_row = event_cursor.fetchone()
                emitted = 0
                while current_row is not None and emitted < effective_events_limit:
                    next_row = event_cursor.fetchone()
                    more_after = next_row is not None
                    event_dict = _event_row_to_dict(current_row)
                    event_size = len(
                        json.dumps(event_dict, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
                    ) + (1 if included_events else 0)
                    wrapper_size = len(
                        f'{{{mode_prefix}"events":[],"has_more":{"true" if more_after else "false"},"next_after":{current_row[0]}}}'
                    )
                    if non_events_bytes + wrapper_size + included_events_bytes + event_size > MAX_PAGE_BYTES:
                        has_more_events = True
                        break
                    included_events.append(event_dict)
                    included_events_bytes += event_size
                    next_after = current_row[0]
                    emitted += 1
                    current_row = next_row
                else:
                    if current_row is not None:
                        has_more_events = True
            finally:
                event_cursor.close()

        events_payload = (
            {
                "mode": "incremental",
                "events": included_events,
                "has_more": has_more_events,
                "next_after": next_after,
            }
            if events_mode == "tail"
            else {
                "events": included_events,
                "has_more": has_more_events,
                "next_after": next_after,
            }
        )

    result: dict[str, Any] = {
        "plan": plan_payload,
        "coordination": coordination_payload,
        "events": events_payload,
        "recovery_warnings": warnings_payload,
    }
    if include_warnings and warnings_key_value is not None:
        result["warnings_key"] = warnings_key_value
    return result


def list_plans(
    connection: sqlite3.Connection, include_terminal: bool = False, *, max_bytes: int | None = None,
) -> tuple[PlanView, ...]:
    return tuple(iter_plan_views(connection, include_terminal, max_bytes=max_bytes))


def iter_plan_views(
    connection: sqlite3.Connection, include_terminal: bool = False, *, max_bytes: int | None = None,
) -> Iterator[PlanView]:
    """Yield views inside one read transaction, sharing its lazy resource registry and orphan cohorts."""
    from adaptive_planning import resources
    from adaptive_planning.store import store_is_held

    epoch, restore_cutoff = connection.execute("SELECT epoch, restore_cutoff FROM installation WHERE id = 1").fetchone()
    store_hold = store_is_held(connection)
    store_sequence = _store_sequence(connection)
    orphan_uses = connection.execute(
        "SELECT COUNT(*) FROM resource_uses WHERE plan_id IS NULL AND status!='released'").fetchone()[0]

    registry_cache: list[resources._Registry] = []

    def get_registry() -> resources._Registry:
        if not registry_cache:
            registry_cache.append(resources._Registry(connection))
            get_registry._loaded = True
        return registry_cache[0]
    get_registry._loaded = False

    orphan_cache: list[tuple[dict[int, ReservationView], int]] = []

    def get_orphans() -> tuple[dict[int, ReservationView], int]:
        if not orphan_cache:
            if orphan_uses == 0:
                orphan_cache.append(({}, 0))
            else:
                orphan_cache.append(resources.orphan_reservation_projections(connection, get_registry=get_registry))
        return orphan_cache[0]

    archived_ids: set[str] = set()
    sql_terminal_ids: set[str] = set()
    if not include_terminal:
        archived_ids = {
            row[0]
            for row in connection.execute(
                "SELECT e.plan_id FROM events e "
                "JOIN (SELECT plan_id, MAX(sequence) AS seq FROM events "
                "      WHERE kind IN ('archive_plan', 'restore_plan') GROUP BY plan_id) a "
                "  ON e.sequence = a.seq "
                "WHERE e.kind = 'archive_plan'"
            )
        }
        if not store_hold:
            sql_terminal_ids = {
                row[0]
                for row in connection.execute(f"""
                    SELECT p.plan_id FROM plans p
                    WHERE EXISTS (SELECT 1 FROM steps s WHERE s.plan_id = p.plan_id)
                      AND NOT EXISTS (
                          SELECT 1 FROM steps s
                          WHERE s.plan_id = p.plan_id AND s.state NOT IN ('complete', 'retired')
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM attempts a
                          WHERE a.plan_id = p.plan_id AND a.state IN ({_LIVE_SQL})
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM holds h
                          WHERE h.plan_id = p.plan_id AND h.active = 1
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM resource_uses u
                          WHERE u.plan_id = p.plan_id AND u.status != 'released'
                      )
                """)
            }

    # Lower bound on compact UTF-8 JSON for {"plans":[...]}.
    running_bytes = len(b'{"plans":[]}')
    comma_bytes = 0
    with contextlib.closing(connection.execute(
        "SELECT plan_id, revision FROM plans ORDER BY created_at, rowid"
    )) as plan_identities:
        for plan_id, revision in plan_identities:
            if not include_terminal and plan_id in archived_ids:
                continue
            if not include_terminal and plan_id in sql_terminal_ids:
                raw_payload = connection.execute("SELECT payload FROM plans WHERE plan_id = ?", (plan_id,)).fetchone()[0]
                draft_json = json.loads(raw_payload)["draft"]
                has_roadmap = _has_roadmap(draft_json)
                is_unblocked_terminal = (
                    draft_json.get("stop_reason") is None
                    and draft_json.get("block_reason") is None
                    and not has_roadmap
                )
                del raw_payload, draft_json
                if is_unblocked_terminal:
                    # Preserve exact _history validation without loading steps or aggregates.
                    _history_for(connection, plan_id, revision)
                    continue
            plan = _load_plan(connection, plan_id)
            facts = _status_facts(connection, plan, store_hold=store_hold, restore_cutoff=restore_cutoff)
            status = _derive_status(plan, facts)
            if not include_terminal and status == "complete":
                # Preserve the current-revision integrity check even for omitted plans.
                _history(connection, plan)
                continue
            agg = _aggregates_from_facts(
                connection, plan, facts, orphan_uses=orphan_uses,
                get_registry=get_registry, precomputed_orphans=get_orphans(),
            )
            view, view_bytes = _plan_view_with_size(
                connection, plan, agg, status, epoch=epoch, store_sequence=store_sequence)
            del plan, facts, agg
            if max_bytes is not None:
                running_bytes += view_bytes + comma_bytes
                comma_bytes = 1
                if running_bytes > max_bytes:
                    raise DomainError("limit_exceeded", "The public result exceeds the response limit")
            yield view


def _encode_plan_index_cursor(direction: str, epoch: str, count: int, max_rowid: int, key: int) -> str:
    raw = json.dumps({"c": count, "d": direction, "e": epoch, "k": key, "m": max_rowid,
                      "t": _PLAN_INDEX_CURSOR_KIND, "v": _PLAN_INDEX_CURSOR_VERSION},
                     sort_keys=True, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_plan_index_cursor(cursor: str, direction: str) -> dict[str, Any]:
    """Accept only the exact canonical plan-index cursor for `direction`; every other shape is invalid."""
    if not isinstance(cursor, str) or len(cursor) > PLAN_INDEX_CURSOR_MAX or not _CURSOR_TEXT.fullmatch(cursor):
        raise DomainError("invalid", "Malformed plan index cursor")
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeError, RecursionError):
        raise DomainError("invalid", "Malformed plan index cursor") from None
    if (not isinstance(data, dict) or set(data) != {"c", "d", "e", "k", "m", "t", "v"}
            or data["t"] != _PLAN_INDEX_CURSOR_KIND or type(data["v"]) is not int
            or data["v"] != _PLAN_INDEX_CURSOR_VERSION or data["d"] != direction
            or not isinstance(data["e"], str)
            or any(type(data[name]) is not int or not 0 <= data[name] <= 9223372036854775807 for name in ("c", "k", "m"))
            or data["k"] > data["m"]
            or _encode_plan_index_cursor(direction, data["e"], data["c"], data["m"], data["k"]) != cursor):
        raise DomainError("invalid", "Malformed plan index cursor")
    return data


def _plan_summaries(connection: sqlite3.Connection, plan_ids: list[PlanId]) -> list[dict[str, Any]]:
    """Batch-hydrate compact summaries through _status_kernel with O(1) draft retention."""
    if not plan_ids:
        return []
    import sys
    from adaptive_planning.schema import STEPS_BAD_PAYLOAD_EXPR
    from adaptive_planning.store import store_is_held

    store_hold = store_is_held(connection)
    base_url = _context().base_url
    unique_ids = list(dict.fromkeys(plan_ids))
    placeholders = ",".join("?" for _ in unique_ids)

    # Stream plans rows and retain only tiny summary/status fields so large drafts are freed immediately.
    plan_meta: dict[str, tuple[int, str, Any, Any, Any, bool, Any]] = {}
    for pid, revision, updated_at, raw_payload in connection.execute(
        f"SELECT plan_id, revision, updated_at, payload FROM plans WHERE plan_id IN ({placeholders})",
        unique_ids,
    ):
        draft_json = json.loads(raw_payload)["draft"]
        plan_meta[pid] = (
            revision,
            updated_at,
            draft_json.get("objective"),
            draft_json.get("stop_reason"),
            draft_json.get("block_reason"),
            _has_roadmap(draft_json),
            draft_json.get("authorization"),
        )
        del raw_payload, draft_json

    step_counts: dict[str, dict[str, int]] = {}
    for pid, state, count in connection.execute(
        f"SELECT plan_id, state, COUNT(*) FROM steps WHERE plan_id IN ({placeholders}) GROUP BY plan_id, state",
        unique_ids,
    ):
        step_counts.setdefault(pid, {})[state] = count

    attempt_stats: dict[str, tuple[int, int, int, int]] = {}
    for pid, total_attempts, live, nonstale_live, started in connection.execute(
        f"SELECT plan_id, "
        f"       COUNT(*), "
        f"       SUM(CASE WHEN state IN ({_LIVE_SQL}) THEN 1 ELSE 0 END), "
        f"       SUM(CASE WHEN state IN ('assigned', 'active', 'submitted') THEN 1 ELSE 0 END), "
        f"       SUM(CASE WHEN started_at IS NOT NULL THEN 1 ELSE 0 END) "
        f"FROM attempts WHERE plan_id IN ({placeholders}) GROUP BY plan_id",
        unique_ids,
    ):
        attempt_stats[pid] = (total_attempts or 0, live or 0, nonstale_live or 0, started or 0)

    hold_counts = dict(connection.execute(
        f"SELECT plan_id, COUNT(*) FROM holds WHERE plan_id IN ({placeholders}) AND active = 1 GROUP BY plan_id",
        unique_ids,
    ))
    use_stats: dict[str, tuple[int, int]] = {}
    for pid, nonreleased, unresolved in connection.execute(
        f"SELECT plan_id, COUNT(*), SUM(CASE WHEN status = 'unresolved' THEN 1 ELSE 0 END) "
        f"FROM resource_uses WHERE plan_id IN ({placeholders}) AND status != 'released' "
        f"GROUP BY plan_id",
        unique_ids,
    ):
        use_stats[pid] = (nonreleased or 0, unresolved or 0)

    # Collect plans in page order and identify only those whose status depends on global holds.
    ordered_plans: list[tuple[str, int, str, Any, Any, Any, bool, Any]] = []
    needs_hold_check: list[str] = []
    for plan_id in plan_ids:
        meta = plan_meta.get(plan_id)
        if meta is None:
            raise DomainError("not_found", f"Plan {plan_id!r} does not exist")
        revision, updated_at, objective, stop, block, has_roadmap, auth_data = meta
        ordered_plans.append((plan_id, revision, updated_at, objective, stop, block, has_roadmap, auth_data))
        sc = step_counts.get(plan_id, {})
        total_steps = sum(sc.values())
        all_terminal = total_steps > 0 and (sc.get("complete", 0) + sc.get("retired", 0) == total_steps)
        _, live, nonstale_live, started_attempts = attempt_stats.get(plan_id, (0, 0, 0, 0))
        started = started_attempts > 0 or sc.get("in-progress", 0) > 0 or sc.get("complete", 0) > 0
        if (stop is None and block is None and not store_hold and not all_terminal
                and hold_counts.get(plan_id, 0) > 0
                and (nonstale_live > 0 or (live == 0 and started and sc.get("pending", 0) > 0))):
            needs_hold_check.append(plan_id)

    # Resolve global holds and step-level held sets via active holds + PK step checks.
    has_global_hold: set[str] = set()
    referenced_steps: dict[str, set[str]] = {}
    if needs_hold_check:
        hold_check_ids = list(dict.fromkeys(needs_hold_check))
        hc_placeholders = ",".join("?" for _ in hold_check_ids)
        for pid, hold_id, reason in connection.execute(
            f"SELECT plan_id, hold_id, reason FROM holds WHERE plan_id IN ({hc_placeholders}) AND active = 1",
            hold_check_ids,
        ):
            if pid in has_global_hold:
                continue
            hold = _hold_view(hold_id, reason)
            if hold.step_id is None:
                has_global_hold.add(pid)
            else:
                referenced_steps.setdefault(pid, set()).add(hold.step_id)
        pairs = [
            (pid, sid)
            for pid, sids in referenced_steps.items()
            if pid not in has_global_hold
            for sid in sids
        ]
        existing_pairs: dict[str, set[str]] = {}
        for offset in range(0, len(pairs), 500):
            chunk = pairs[offset:offset + 500]
            values_sql = ",".join("(?,?)" for _ in chunk)
            flat_params = [item for pair in chunk for item in pair]
            for pid, sid in connection.execute(
                f"WITH wanted(plan_id, step_id) AS (VALUES {values_sql}) "
                f"SELECT s.plan_id, s.step_id FROM wanted w "
                f"JOIN steps s ON s.plan_id = w.plan_id AND s.step_id = w.step_id",
                flat_params,
            ):
                existing_pairs.setdefault(pid, set()).add(sid)
        for pid, sids in referenced_steps.items():
            if pid not in has_global_hold and not sids <= existing_pairs.get(pid, set()):
                has_global_hold.add(pid)

    # Batch-check logical_executable_pending_steps > 0 in one streamed steps query for started plans.
    needs_ready_check: list[str] = []
    for plan_id, _, _, _, stop, block, _, _ in ordered_plans:
        sc = step_counts.get(plan_id, {})
        total_steps = sum(sc.values())
        all_terminal = total_steps > 0 and (sc.get("complete", 0) + sc.get("retired", 0) == total_steps)
        _, live, nonstale_live, started_attempts = attempt_stats.get(plan_id, (0, 0, 0, 0))
        started = started_attempts > 0 or sc.get("in-progress", 0) > 0 or sc.get("complete", 0) > 0
        if (stop is None and block is None and not store_hold and plan_id not in has_global_hold
                and not all_terminal and nonstale_live == 0 and live == 0
                and started and sc.get("pending", 0) > 0):
            needs_ready_check.append(plan_id)

    has_executable_pending: set[str] = set()
    if needs_ready_check:
        ready_ids = list(dict.fromkeys(needs_ready_check))
        ready_auth = {pid: _authorization(plan_meta[pid][6]) for pid in ready_ids}
        int_limit = sys.get_int_max_str_digits()
        fast_path_allowed = int_limit == 0 or int_limit >= 4300
        fast_ids: list[str] = []
        fallback_ids: list[str] = []
        for pid in ready_ids:
            auth = ready_auth[pid]
            if (fast_path_allowed and "\x00" not in pid and hold_counts.get(pid, 0) == 0
                    and auth.mode == "complete-task" and not auth.baseline):
                fast_ids.append(pid)
            else:
                fallback_ids.append(pid)

        if fast_ids:
            # Every plan that passes the O(1) idx_steps_plan_bad_payload covering pre-check is
            # guaranteed to contain only clean printable-ASCII, NUL-free, \u-free, non-duplicate,
            # RFC-8259 JSON objects with normative definition.dependencies arrays and optional
            # evidence arrays across ALL step states. A non-text dependency must reach the
            # ordered Python fallback even if another dependency would block the step.
            # Otherwise rule out missing or unfinished prerequisites before inspecting
            # evidence. Python checks the first candidate's evidence once per prerequisite
            # below and falls back to the full evaluator if that candidate is not ready.
            definitely_blocked_sql = (
                "CASE WHEN EXISTS ("
                "  SELECT 1 FROM json_each(s.payload, '$.definition.dependencies') dep "
                "  WHERE dep.type IS NOT 'text'"
                ") THEN 0 ELSE EXISTS ("
                "  SELECT 1 FROM json_each(s.payload, '$.definition.dependencies') dep "
                "  LEFT JOIN steps p ON p.plan_id = s.plan_id AND p.step_id = dep.value "
                "  WHERE p.step_id IS NULL OR p.state != 'complete'"
                ") END"
            )

            candidate_steps: list[tuple[str, str, tuple[Any, ...]]] = []
            needed_prereq_pairs: list[tuple[str, str]] = []
            for offset in range(0, len(fast_ids), 450):
                chunk = fast_ids[offset:offset + 450]
                values_sql = ",".join("(?)" for _ in chunk)
                for pid, sid, raw_step_payload, is_bad in connection.execute(
                    f"WITH targets(plan_id) AS (VALUES {values_sql}), "
                    f"checked(plan_id, is_bad) AS MATERIALIZED ("
                    f"  SELECT t.plan_id, "
                    f"    EXISTS ("
                    f"      SELECT 1 FROM steps s "
                    f"      WHERE s.plan_id = t.plan_id AND {STEPS_BAD_PAYLOAD_EXPR} = 1"
                    f"    ) "
                    f"  FROM targets t"
                    f"), "
                    f"candidates(plan_id, step_id, is_bad) AS MATERIALIZED ("
                    f"  SELECT c.plan_id, "
                    f"    CASE WHEN c.is_bad THEN NULL ELSE ("
                    f"      SELECT s.step_id FROM steps s "
                    f"      WHERE s.plan_id = c.plan_id AND s.state = 'pending' "
                    f"        AND ({definitely_blocked_sql}) = 0 "
                    f"      ORDER BY s.step_id "
                    f"      LIMIT 1"
                    f"    ) END, "
                    f"    c.is_bad "
                    f"  FROM checked c"
                    f") "
                    f"SELECT c.plan_id, c.step_id, s.payload, c.is_bad "
                    f"FROM candidates c "
                    f"LEFT JOIN steps s ON s.plan_id = c.plan_id AND s.step_id = c.step_id",
                    chunk,
                ):
                    if is_bad:
                        fallback_ids.append(pid)
                        continue
                    if sid is None:
                        continue
                    if "\x00" in sid:
                        fallback_ids.append(pid)
                        continue
                    step_data = json.loads(raw_step_payload)
                    deps = tuple(step_data["definition"]["dependencies"])
                    list(step_data.get("evidence", []))
                    del raw_step_payload, step_data
                    if any(not isinstance(dep, str) or "\x00" in dep for dep in deps):
                        fallback_ids.append(pid)
                        continue
                    candidate_steps.append((pid, sid, deps))
                    for dep in deps:
                        needed_prereq_pairs.append((pid, dep))

            prereq_info: dict[tuple[str, str], tuple[str, bool]] = {}
            if needed_prereq_pairs:
                unique_prereq_pairs = list(dict.fromkeys(needed_prereq_pairs))
                for offset in range(0, len(unique_prereq_pairs), 450):
                    chunk = unique_prereq_pairs[offset:offset + 450]
                    values_sql = ",".join("(?,?)" for _ in chunk)
                    flat_params = [item for pair in chunk for item in pair]
                    for pid, dep_sid, state, raw_dep_payload in connection.execute(
                        f"WITH wanted(plan_id, step_id) AS (VALUES {values_sql}) "
                        f"SELECT s.plan_id, s.step_id, s.state, s.payload "
                        f"FROM wanted w "
                        f"JOIN steps s ON s.plan_id = w.plan_id AND s.step_id = w.step_id",
                        flat_params,
                    ):
                        dep_data = json.loads(raw_dep_payload)
                        tuple(dep_data["definition"]["dependencies"])
                        ev = list(dep_data.get("evidence", []))
                        has_valid_ev = bool(ev) and all(isinstance(item, str) and item.strip() for item in ev)
                        prereq_info[(pid, dep_sid)] = (state, has_valid_ev)
                        del raw_dep_payload, dep_data

            for pid, _, deps in candidate_steps:
                if all(prereq_info.get((pid, dep)) == ("complete", True) for dep in deps):
                    has_executable_pending.add(pid)
                else:
                    fallback_ids.append(pid)

        if fallback_ids:
            fb_placeholders = ",".join("?" for _ in fallback_ids)

            def _evaluate_plan_ready(pid: str, step_rows: list[tuple[str, str, tuple[str, ...], bool]]) -> None:
                auth = ready_auth[pid]
                held_steps = referenced_steps.get(pid, ())
                nodes = {sid: (st, has_ev) for sid, st, _, has_ev in step_rows}
                for sid, st, deps, _ in step_rows:
                    if st != "pending" or sid in held_steps:
                        continue
                    if any(
                        dep in held_steps
                        or dep not in nodes
                        or nodes[dep][0] != "complete"
                        or not nodes[dep][1]
                        for dep in deps
                    ):
                        continue
                    try:
                        validate_execution_scope(auth, sid)
                    except PlanValidationError:
                        continue
                    has_executable_pending.add(pid)
                    return

            current_pid: str | None = None
            current_steps: list[tuple[str, str, tuple[str, ...], bool]] = []
            for pid, sid, state, raw_step_payload in connection.execute(
                f"SELECT plan_id, step_id, state, payload FROM steps "
                f"WHERE plan_id IN ({fb_placeholders}) ORDER BY plan_id, step_id",
                fallback_ids,
            ):
                if current_pid is not None and pid != current_pid:
                    _evaluate_plan_ready(current_pid, current_steps)
                    current_steps = []
                current_pid = pid
                step_data = json.loads(raw_step_payload)
                deps = tuple(step_data["definition"]["dependencies"])
                ev = list(step_data.get("evidence", []))
                has_valid_ev = bool(ev) and all(isinstance(item, str) and item.strip() for item in ev)
                current_steps.append((sid, state, deps, has_valid_ev))
                del raw_step_payload, step_data
            if current_pid is not None:
                _evaluate_plan_ready(current_pid, current_steps)

    summaries: list[dict[str, Any]] = []
    for plan_id, revision, updated_at, objective, stop, block, has_roadmap, _ in ordered_plans:
        sc = step_counts.get(plan_id, {})
        total_attempts, live, nonstale_live, started_attempts = attempt_stats.get(plan_id, (0, 0, 0, 0))
        holds_count = hold_counts.get(plan_id, 0)
        nonreleased_uses, unresolved_uses = use_stats.get(plan_id, (0, 0))
        counts = {
            "attempts": total_attempts,
            "holds": holds_count,
            "recorded_nonstale_live_attempts": nonstale_live,
            "global_holds": 1 if plan_id in has_global_hold else 0,
            "owned_nonreleased_uses": nonreleased_uses,
            "recorded_started_attempts": started_attempts,
            "logical_executable_pending_steps": 1 if plan_id in has_executable_pending else 0,
            "explicit_block_controls": int(bool(block)),
        }
        status = _status_kernel(
            sc, stop, block, counts, store_hold=store_hold,
            has_live_attempts=bool(live), has_unresolved_uses=bool(unresolved_uses),
            has_plan_holds=bool(holds_count), has_roadmap=has_roadmap,
        )
        if not isinstance(objective, str) or type(revision) is not int or not isinstance(updated_at, str):
            raise DomainError("invalid", "A plan summary requires a text objective, integer revision and publication time")
        summaries.append({
            "plan_id": plan_id, "objective": objective, "status": status, "revision": revision,
            "published_at": updated_at, "dashboard_url": f"{base_url}/plans/{quote(plan_id, safe='')}",
        })
    return summaries


def _plan_summary(connection: sqlite3.Connection, plan_id: PlanId) -> dict[str, Any]:
    """Compact public summary from the canonical authority kernel; never builds a snapshot, history or page."""
    return _plan_summaries(connection, [plan_id])[0]


def read_plan_index(
    connection: sqlite3.Connection, after: str | None, before: str | None, limit: int,
) -> dict[str, Any]:
    """One-snapshot, newest-first page of compact plan summaries.

    Cursors carry the installation epoch and the plan collection fence (count and maximum rowid). Only a plan
    insertion or an epoch change invalidates them; revisions, attempts and activity never do.
    """
    if type(limit) is not int or not 1 <= limit <= PLAN_INDEX_MAX:
        raise DomainError("invalid", f"limit must be an integer between 1 and {PLAN_INDEX_MAX}")
    if after is not None and before is not None:
        raise DomainError("invalid", "after and before are mutually exclusive")
    cursor = None
    if after is not None:
        cursor = _decode_plan_index_cursor(after, "after")
    elif before is not None:
        cursor = _decode_plan_index_cursor(before, "before")
    direction = None if cursor is None else cursor["d"]
    key = 0 if cursor is None else cursor["k"]
    epoch = _installation_epoch(connection)
    count, max_rowid = connection.execute("SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM plans").fetchone()
    sequence = _store_sequence(connection)
    if cursor is not None and (cursor["e"], cursor["c"], cursor["m"]) != (epoch, count, max_rowid):
        raise DomainError("conflict", "The plan list changed; restart from the first page")
    # Select at most limit + 1 identities first; only the selected page is ever loaded or summarized.
    if direction == "before":
        rows = connection.execute("SELECT rowid, plan_id FROM plans WHERE rowid > ? ORDER BY rowid LIMIT ?",
                                  (key, limit + 1)).fetchall()
        page = rows[:limit][::-1]
    elif direction == "after":
        rows = connection.execute("SELECT rowid, plan_id FROM plans WHERE rowid < ? ORDER BY rowid DESC LIMIT ?",
                                  (key, limit + 1)).fetchall()
        page = rows[:limit]
    else:
        rows = connection.execute("SELECT rowid, plan_id FROM plans ORDER BY rowid DESC LIMIT ?",
                                  (limit + 1,)).fetchall()
        page = rows[:limit]
    if cursor is not None and not rows:
        raise DomainError("invalid", "Malformed plan index cursor")
    more = len(rows) > limit
    if page:
        newest, oldest = page[0][0], page[-1][0]
    else:
        newest = oldest = 0

    def exists(comparison: str, bound: int) -> bool:
        return bool(connection.execute(
            f"SELECT EXISTS(SELECT 1 FROM plans WHERE rowid {comparison} ?)", (bound,)).fetchone()[0])

    has_previous = more if direction == "before" else direction == "after" and exists(">", newest)
    has_next = exists("<", oldest) if direction == "before" else more
    return {
        "plans": _plan_summaries(connection, [plan_id for _, plan_id in page]),
        "next_cursor": _encode_plan_index_cursor("after", epoch, count, max_rowid, oldest) if has_next else None,
        "previous_cursor": (_encode_plan_index_cursor("before", epoch, count, max_rowid, newest)
                            if has_previous else None),
        "epoch": epoch, "collection_fence": {"count": count, "max_rowid": max_rowid},
        "store_sequence": sequence}


def read_events(
    connection: sqlite3.Connection,
    plan_id: PlanId,
    after: int = 0,
    limit: int = EVENTS_LIMIT_DEFAULT,
    *,
    before: int | None = None,
) -> tuple[Event, ...]:
    if type(limit) is not int or not 1 <= limit <= EVENTS_LIMIT_MAX:
        raise DomainError("invalid", f"limit must be an integer between 1 and {EVENTS_LIMIT_MAX}")
    if before is not None:
        if after != 0:
            raise DomainError("invalid", "after and before are mutually exclusive")
        if type(before) is not int or not 1 <= before <= 2**63 - 1:
            raise DomainError("invalid", "before must be a positive integer")
        if connection.execute("SELECT 1 FROM plans WHERE plan_id = ?", (plan_id,)).fetchone() is None:
            raise DomainError("not_found", f"Plan {plan_id!r} does not exist")
        rows = connection.execute(
            "SELECT sequence, plan_revision, plan_id, kind, actor, origin_worker, relay, published_at, payload "
            "FROM events WHERE plan_id = ? AND sequence < ? ORDER BY sequence DESC LIMIT ?",
            (plan_id, before, limit),
        ).fetchall()
        rows.reverse()
        return tuple(Event(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], json.loads(r[8])) for r in rows)
    if type(after) is not int or not 0 <= after <= 2**63 - 1:
        raise DomainError("invalid", "after must be a non-negative integer")
    if connection.execute("SELECT 1 FROM plans WHERE plan_id = ?", (plan_id,)).fetchone() is None:
        raise DomainError("not_found", f"Plan {plan_id!r} does not exist")
    rows = connection.execute(
        "SELECT sequence, plan_revision, plan_id, kind, actor, origin_worker, relay, published_at, payload "
        "FROM events WHERE plan_id = ? AND sequence > ? ORDER BY sequence LIMIT ?", (plan_id, after, limit))
    return tuple(Event(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], json.loads(r[8])) for r in rows)


def read_events_page(
    connection: sqlite3.Connection,
    plan_id: PlanId,
    *,
    after: int | None = None,
    before: int | None = None,
    limit: int = EVENTS_LIMIT_DEFAULT,
    max_bytes: int | None = MAX_PAGE_BYTES,
    epoch: str | None = None,
    generation: str | None = None,
) -> dict[str, Any]:
    """Read an event slice directly as plain JSON-ready dicts, enforcing MAX_PAGE_BYTES without to_jsonable."""
    if after is not None and before is not None:
        raise DomainError("invalid", "after and before are mutually exclusive")
    if type(limit) is not int or not 1 <= limit <= EVENTS_LIMIT_MAX:
        raise DomainError("invalid", f"limit must be an integer between 1 and {EVENTS_LIMIT_MAX}")
    if before is not None:
        if type(before) is not int or not 1 <= before <= 2**63 - 1:
            raise DomainError("invalid", "before must be a positive integer")
    else:
        after_val = 0 if after is None else after
        if type(after_val) is not int or not 0 <= after_val <= 2**63 - 1:
            raise DomainError("invalid", "after must be a non-negative integer")
    row = connection.execute("SELECT generation FROM plans WHERE plan_id = ?", (plan_id,)).fetchone()
    if row is None:
        raise DomainError("not_found", f"Plan {plan_id!r} does not exist")
    if epoch is not None or generation is not None:
        if generation != row[0] or epoch != _installation_epoch(connection):
            raise DomainError("conflict", "The plan changed during paging. Refresh to load its history.")

    if before is not None:
        events: list[dict[str, Any]] = []
        has_more = False
        running_bytes = 0
        with contextlib.closing(connection.execute(
            "SELECT sequence, plan_revision, plan_id, kind, actor, origin_worker, relay, published_at, payload "
            "FROM events WHERE plan_id = ? AND sequence < ? ORDER BY sequence DESC LIMIT ?",
            (plan_id, before, limit + 1),
        )) as cursor:
            for row in cursor:
                if len(events) >= limit:
                    has_more = True
                    break
                ev = _event_row_to_dict(row)
                if max_bytes is not None:
                    ev_bytes = len(
                        json.dumps(ev, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
                    ) + (1 if events else 0)
                    running_bytes += ev_bytes
                    # Strict lower bound on the non-empty before-page JSON wrapper
                    # ({"events":[],"has_more":true,"oldest_sequence":1,"next_before":1} == 65 bytes)
                    # so huge pages fail fast without ever rejecting exact-MAX_PAGE_BYTES responses.
                    if running_bytes + 65 > max_bytes:
                        raise DomainError("limit_exceeded", "The public result exceeds the response limit")
                events.append(ev)
        events.reverse()
        oldest_sequence = events[0]["sequence"] if events else None
        next_before = oldest_sequence if has_more else None
        payload = {
            "events": events,
            "has_more": has_more,
            "oldest_sequence": oldest_sequence,
            "next_before": next_before,
        }
        if max_bytes is not None:
            env_overhead = len(
                json.dumps(
                    {**payload, "events": []}, separators=(",", ":"), ensure_ascii=False, allow_nan=False
                ).encode("utf-8")
            )
            if running_bytes + env_overhead > max_bytes:
                raise DomainError("limit_exceeded", "The public result exceeds the response limit")
        return payload

    events = []
    running_bytes = len(b'{"events":[]}')
    with contextlib.closing(connection.execute(
        "SELECT sequence, plan_revision, plan_id, kind, actor, origin_worker, relay, published_at, payload "
        "FROM events WHERE plan_id = ? AND sequence > ? ORDER BY sequence LIMIT ?",
        (plan_id, 0 if after is None else after, limit),
    )) as cursor:
        for row in cursor:
            ev = _event_row_to_dict(row)
            if max_bytes is not None:
                running_bytes += len(
                    json.dumps(ev, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
                ) + (1 if events else 0)
                if running_bytes > max_bytes:
                    raise DomainError("limit_exceeded", "The public result exceeds the response limit")
            events.append(ev)
    return {"events": events}


def list_ready(connection: sqlite3.Connection, plan_id: PlanId) -> tuple[ReadyStep, ...]:
    from adaptive_planning.lifecycle import is_archived
    from adaptive_planning.store import store_is_held

    plan = _load_plan(connection, plan_id)
    if is_archived(connection, plan_id):
        return ()
    store_hold = store_is_held(connection)
    holds, claims = _eligibility_facts(connection, plan)
    has_global_hold, has_stale_claim, live_steps, holds_by_step = _eligibility_index(holds, claims)
    auth = plan.authorization
    baseline_set = frozenset(auth.baseline)
    nodes = {s.step_id: s for s in plan.steps}
    ready = []
    for step in plan.steps:
        if step.state in ("complete", "retired"):
            continue
        reasons = _eligibility_reasons(
            plan, step, store_hold, holds, claims, nodes,
            has_global_hold=has_global_hold, has_stale_claim=has_stale_claim,
            live_steps=live_steps, holds_by_step=holds_by_step, auth=auth, baseline_set=baseline_set)
        ready.append(ReadyStep(step.step_id, not reasons, tuple(reasons)))
    return tuple(ready)


def format_evidence(evidence: Evidence) -> str:
    """Deterministic public evidence string; never includes workspace identity."""
    parts = [evidence.summary, f"check: {evidence.check}", f"result: {evidence.result}"]
    artifact = evidence.artifact
    if artifact is not None:
        text = f"artifact: {artifact.identity} version {artifact.version}"
        if artifact.digest:
            text += f" digest {artifact.digest}"
        parts.append(f"{text} ({artifact.kind}: {artifact.summary})")
    if evidence.limitations:
        parts.append("limitations: " + "; ".join(evidence.limitations))
    if evidence.blockers:
        parts.append("blockers: " + "; ".join(evidence.blockers))
    return " | ".join(parts)


# --------------------------------------------------------------------------------------
# Write helpers
# --------------------------------------------------------------------------------------
def _timestamp(previous: str | None = None) -> str:
    now = _now()
    if previous is not None:
        now = max(now, datetime.fromisoformat(previous))
    return now.isoformat()


def _insert_event(
    connection: sqlite3.Connection, plan_id: PlanId, revision: int | None, kind: str, actor: str, ts: str,
    payload: dict[str, Any],
) -> None:
    connection.execute(
        "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) VALUES (?, ?, ?, ?, ?, ?)",
        (plan_id, revision, kind, actor, ts, json.dumps(payload, sort_keys=True, ensure_ascii=False)))


_PROPOSAL_KEYS = (
    "schemaVersion", "taskId", "objective", "status", "executionMode", "nextStepId", "changeSummary", "steps",
)


@dataclasses.dataclass(frozen=True, slots=True)
class _CommittedProjection:
    """Lean write-commit result carrying metadata, derived status, proposal, and lazy draft/snapshot."""
    metadata: Metadata
    status: str
    proposal: dict[str, Any]
    _plan: _Plan = dataclasses.field(repr=False, compare=False)
    _history: list[dict[str, Any]] = dataclasses.field(repr=False, compare=False)
    _snapshot_cache: dict[str, Any] | None = dataclasses.field(default=None, repr=False, compare=False)

    @property
    def draft(self) -> PlanDraft:
        return self._plan.draft()

    @property
    def legacy_snapshot(self) -> dict[str, Any]:
        snap = self._snapshot_cache
        if snap is None:
            snap = _build_snapshot(
                self._plan,
                self.status,
                self._history,
                self.proposal["nextStepId"],
                self.proposal["steps"],
            )
            object.__setattr__(self, "_snapshot_cache", snap)
        return snap


def _validation_coordination(
    connection: sqlite3.Connection,
    plan_id: PlanId,
    *,
    plan: _Plan | None = None,
    facts: _StatusFacts | None = None,
    ownership: tuple[str, int] | None = None,
) -> CoordinationView:
    attempts = tuple(_attempt_view(row) for row in connection.execute(
        "SELECT attempt_id, step_id, assignee, state, version, definition_version, started_at, payload "
        f"FROM attempts WHERE plan_id = ? AND state IN ({_LIVE_SQL})", (plan_id,)))
    if facts is None:
        if plan is None:
            plan = _load_plan(connection, plan_id)
        facts = _status_facts(connection, plan)
    actor, version = current_ownership(connection, plan_id) if ownership is None else ownership
    return CoordinationView(
        attempts=attempts, reservations=(), holds=facts.holds, reviews=(), result_versions={},
        store_hold=facts.store_hold, restore_cutoff=facts.restore_cutoff, ownership_actor=actor,
        ownership_version=version, store_sequence=_store_sequence(connection), next_cursor=None,
        total_counts=dict(facts.counts), has_live_attempts=facts.has_live_attempts,
        has_unresolved_uses=facts.has_unresolved_uses, has_plan_holds=facts.has_plan_holds)


def _proposal(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    return {key: copy.deepcopy(snapshot[key]) for key in _PROPOSAL_KEYS}


def _proposal_shallow(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    return {key: snapshot[key] for key in _PROPOSAL_KEYS}


def _previous_proposal(previous: PlanView | _CommittedProjection | Mapping[str, Any] | None) -> dict[str, Any] | None:
    if previous is None:
        return None
    if isinstance(previous, _CommittedProjection):
        return previous.proposal
    if isinstance(previous, PlanView):
        return _proposal_shallow(previous.legacy_snapshot)
    if isinstance(previous, Mapping):
        return dict(previous)
    raise TypeError(f"Unsupported previous projection: {type(previous).__name__}")


_DRAFT_LIST_KEYS = (
    "acceptance_criteria", "constraints", "facts", "assumptions", "documents", "workspace_refs",
)
_HISTORY_STANDARD_KEYS = frozenset(("revision", "timestamp", "summary", "authorizationNote"))


def _draft_shape_is_standard(plan: _Plan) -> bool:
    """Confirm stored draft_json/step containers have standard JSON list/dict shapes (no string expansion)."""
    raw_draft = plan.draft_json
    if type(raw_draft) is not dict:
        return False
    raw_auth = raw_draft.get("authorization")
    if type(raw_auth) is not dict:
        return False
    if (type(raw_auth.get("mode")) is not str
            or type(raw_auth.get("interval")) is not str
            or type(raw_auth.get("note")) is not str
            or type(raw_auth.get("since_revision")) is not int
            or not 0 <= raw_auth["since_revision"] < (1 << 63)
            or type(raw_auth.get("baseline")) is not list
            or (raw_auth.get("claimed") is not None and type(raw_auth.get("claimed")) is not str)):
        return False
    for key in _DRAFT_LIST_KEYS:
        if key in raw_draft and type(raw_draft[key]) is not list:
            return False
    roadmap = raw_draft.get("roadmap")
    if roadmap is not None:
        if type(roadmap) is not list:
            return False
        for stage in roadmap:
            if type(stage) is not dict or type(stage.get("dependencies", [])) is not list:
                return False
    workflow = raw_draft.get("workflow")
    if workflow is not None and type(workflow) is not dict:
        return False
    for step in plan.steps:
        defn = step.definition
        if (type(defn) is not dict
                or type(defn.get("dependencies")) is not list
                or type(step.evidence) is not list):
            return False
        doc = defn.get("document")
        if doc is not None and type(doc) is not dict:
            return False
    return True


def _snapshot_upper_bound(
    plan: _Plan,
    status: str,
    history: list[dict[str, Any]],
    next_step_id: str | None,
    steps: list[dict[str, Any]],
) -> int | None:
    """Return a sound UTF-8 JSON byte upper bound for legacy_snapshot, or None to require exact serialization.

    Validates exact standard primitive/container types and valid UTF-8 (rejecting lone surrogates
    and sequence-from-string expansions like a string authorization baseline) across every snapshot field.
    """
    if not _draft_shape_is_standard(plan):
        return None
    raw_draft = plan.draft_json
    raw_auth = raw_draft["authorization"]
    obj = raw_draft.get("objective")
    if (type(plan.generation) is not str or type(plan.revision) is not int or not 0 <= plan.revision < (1 << 63)
            or type(plan.updated_at) is not str or type(plan.plan_id) is not str
            or type(obj) is not str or type(status) is not str
            or (next_step_id is not None and type(next_step_id) is not str)):
        return None

    mode = raw_auth["mode"]
    chunks: list[str] = [plan.generation, plan.updated_at, plan.plan_id, obj, status, mode, mode]
    append_chunk = chunks.append
    extend_chunks = chunks.extend
    if raw_auth.get("claimed") is not None:
        append_chunk(raw_auth["claimed"])
    if next_step_id is not None:
        append_chunk(next_step_id)
    baseline = raw_auth["baseline"]
    for item in baseline:
        if type(item) is not str:
            return None
    if baseline:
        extend_chunks(baseline)
    overhead = 640 + 3 * len(baseline)

    for node in steps:
        sid = node["id"]
        title = node["title"]
        sst = node["status"]
        deps = node["dependsOn"]
        chk = node["check"]
        ev = node["evidence"]
        if (type(sid) is not str or type(title) is not str or type(sst) is not str
                or type(chk) is not str or type(deps) is not list or type(ev) is not list):
            return None
        extend_chunks((sid, title, sst, chk))
        if deps:
            for d in deps:
                if type(d) is not str:
                    return None
            extend_chunks(deps)
        if ev:
            for e in ev:
                if type(e) is not str:
                    return None
            extend_chunks(ev)
        overhead += 160 + 3 * (len(deps) + len(ev))
        if "retiredReason" in node:
            ret = node["retiredReason"]
            if ret is not None:
                if type(ret) is not str:
                    return None
                append_chunk(ret)
            overhead += 24

    for entry in history:
        if not _HISTORY_STANDARD_KEYS.issuperset(entry):
            return None
        ts_val = entry["timestamp"]
        sum_val = entry["summary"]
        rev_val = entry["revision"]
        note_val = entry.get("authorizationNote")
        if (type(ts_val) is not str or type(sum_val) is not str or type(rev_val) is not int
                or not 0 <= rev_val < (1 << 63) or (note_val is not None and type(note_val) is not str)):
            return None
        extend_chunks((ts_val, sum_val))
        if note_val is not None:
            append_chunk(note_val)
        overhead += 128

    append_chunk(history[-1]["summary"])
    overhead += 64
    try:
        joined = "".join(chunks)
        utf8_bytes = len(joined) if joined.isascii() else len(joined.encode("utf-8"))
    except UnicodeEncodeError:
        return None
    return 6 * utf8_bytes + overhead


def _commit_projection(
    connection: sqlite3.Connection,
    plan_id: PlanId,
    previous: PlanView | _CommittedProjection | Mapping[str, Any] | None,
) -> _CommittedProjection:
    """Validate the written state, enforce shared graph rules and size limits, then persist derived status."""
    plan = _load_plan(connection, plan_id)
    facts = _status_facts(connection, plan)
    status = _derive_status(plan, facts)
    history = _history(connection, plan)
    next_step_id = _next_step_id(plan)
    steps = _step_nodes(plan)
    proposal = {
        "schemaVersion": 2,
        "taskId": plan.plan_id,
        "objective": plan.draft_json["objective"],
        "status": status,
        "executionMode": plan.authorization.mode,
        "nextStepId": next_step_id,
        "changeSummary": history[-1]["summary"],
        "steps": steps,
    }
    actor, own_version = current_ownership(connection, plan_id)
    epoch = _installation_epoch(connection)
    rv_bytes = connection.execute(
        "SELECT COALESCE(SUM(LENGTH(CAST(step_id AS BLOB)) + LENGTH(CAST(result_version AS BLOB)) + 6), 0) "
        "FROM result_versions WHERE plan_id = ?", (plan_id,)).fetchone()[0]
    meta_bytes = (
        _utf8_len(plan.generation) + _utf8_len(plan.updated_at)
        + (_utf8_len(facts.restore_cutoff) if facts.restore_cutoff else 0)
    )
    plan_id_bytes = _utf8_len(plan_id)
    actor_bytes = _utf8_len(actor)
    epoch_bytes = _utf8_len(epoch)
    base_url_bytes = _utf8_len(_context().base_url)

    # Provably sound upper bounds on snapshot and PlanView envelope bytes.
    # Avoids building full legacy_snapshot + canonical_bytes(snapshot) unless non-standard or near limits.
    snapshot_upper = _snapshot_upper_bound(plan, status, history, next_step_id, steps)
    snapshot: dict[str, Any] | None = None
    if snapshot_upper is not None:
        draft_upper = plan.raw_bytes + 256 * len(plan.steps) + 2048
        view_upper = (
            2 * snapshot_upper
            + draft_upper
            + 6 * rv_bytes
            + 6 * actor_bytes
            + 14 * epoch_bytes
            + 26 * plan_id_bytes
            + 6 * base_url_bytes
            + 6 * meta_bytes
            + 16384
        )
    else:
        view_upper = MAX_PAGE_BYTES

    if snapshot_upper is None or snapshot_upper > MAX_FILE_BYTES or view_upper >= MAX_PAGE_BYTES:
        snapshot = _build_snapshot(plan, status, history, next_step_id, steps)
        snap_bytes = canonical_bytes(snapshot)
        if len(snap_bytes) > MAX_FILE_BYTES:
            raise DomainError("limit_exceeded", "Plan projection exceeds the 10MB limit")
        exact_view_upper = (
            len(snap_bytes) * 2
            + plan.raw_bytes
            + 6 * rv_bytes
            + 6 * actor_bytes
            + 14 * epoch_bytes
            + 26 * plan_id_bytes
            + 6 * base_url_bytes
            + 6 * meta_bytes
            + 16384
        )
        if exact_view_upper >= MAX_PAGE_BYTES:
            _plan_view(connection, plan, _aggregates(connection, plan), status)

    try:
        validate_service_graph(
            proposal, _previous_proposal(previous),
            _validation_coordination(connection, plan_id, plan=plan, facts=facts, ownership=(actor, own_version)))
    except PlanValidationError as error:
        raise DomainError("invalid", str(error)) from error
    connection.execute("UPDATE plans SET status = ? WHERE plan_id = ?", (status, plan_id))
    metadata = Metadata(
        epoch=epoch, plan_id=plan.plan_id, generation=plan.generation, revision=plan.revision,
        ownership_version=plan.ownership_version, dashboard_url=f"{_context().base_url}/plans/{plan.plan_id}",
    )
    return _CommittedProjection(
        metadata=metadata,
        status=status,
        proposal=proposal,
        _plan=plan,
        _history=history,
        _snapshot_cache=snapshot,
    )


def _updated_draft_json(plan: _Plan, authorization: Authorization) -> dict[str, Any]:
    """Update only authorization in stored draft JSON without rebuilding every StepDefinition."""
    data = dict(plan.draft_json)
    data["authorization"] = to_jsonable(authorization)
    data.setdefault("horizon", 10)
    if data.get("roadmap") is None:
        data.pop("roadmap", None)
    return data


def _check_draft_limits(draft: PlanDraft) -> None:
    if not isinstance(draft, PlanDraft):
        raise DomainError("invalid", f"Expected PlanDraft, got {type(draft).__name__}")
    if not isinstance(draft.steps, (tuple, list)):
        raise DomainError("invalid", "PlanDraft steps must be a sequence")
    if len(draft.steps) > MAX_STEPS:
        raise DomainError("limit_exceeded", f"A plan may have at most {MAX_STEPS} steps")
    if len(canonical_bytes(draft)) > MAX_FILE_BYTES:
        raise DomainError("limit_exceeded", "Plan content exceeds the 10MB limit")
    _to_plan_draft(draft)
    for name in ("stop_reason", "block_reason"):
        value = getattr(draft, name)
        if value is not None and (not value.strip() or len(value) > MAX_TEXT_LEN):
            raise DomainError("invalid", f"{name} must be a bounded non-empty string or null")
    if len({s.step_id for s in draft.steps}) != len(draft.steps):
        raise DomainError("invalid", "Duplicate step IDs found in steps")


def _draft_json(draft: PlanDraft, authorization: Authorization) -> dict[str, Any]:
    data = to_jsonable(dataclasses.replace(draft, authorization=authorization, steps=()))
    del data["steps"]
    return data


# --------------------------------------------------------------------------------------
# create_plan
# --------------------------------------------------------------------------------------
def _creation_replay(
    connection: sqlite3.Connection, plan_id: PlanId, creation_id: str,
) -> MutationReceipt:
    row = connection.execute(
        "SELECT response_payload FROM requests WHERE plan_id = ? ORDER BY rowid LIMIT 1", (plan_id,)).fetchone()
    current = _metadata(connection, plan_id)
    if row is None:
        return MutationReceipt({"plan_id": plan_id, "creation_id": creation_id}, current, current, True, None)
    committed, committed_metadata, private = decode_response(row[0])
    return MutationReceipt(committed, committed_metadata, current, True, current_private(connection, plan_id, private))


_DUP_CANDIDATES_SQL = f"""
    SELECT created_at, rowid FROM plans WHERE {schema.PLAN_DUP_OBJECTIVE_EXPR} = ?1
    UNION
    SELECT created_at, rowid FROM plans WHERE {schema.PLAN_DUP_FALLBACK_EXPR}
    ORDER BY 1, 2
"""

_DUP_CANDIDATE_ROW_SQL = (
    f"SELECT plan_id, {schema.PLAN_DUP_OBJ_SQL}, {schema.PLAN_DUP_REFS_SQL}, "
    f"(NOT json_valid(payload) OR instr(CAST(payload AS BLOB), X'00') > 0 OR {schema.PLAN_DUP_ESCAPED_NUL_SQL}) "
    f"FROM plans WHERE rowid = ?"
)


def _duplicate_candidates(connection: sqlite3.Connection, draft: PlanDraft) -> list[str]:
    objective = draft.objective.strip()
    refs = set(draft.workspace_refs)
    found: list[str] = []
    # Indexed 2-branch UNION ordered by (created_at, rowid) via idx_plans_dup_obj and
    # idx_plans_dup_fallback; preserves base's exact SQLite first-key extraction and
    # workspace_refs filtering before any Python full-payload decode.
    candidate_rows = connection.execute(_DUP_CANDIDATES_SQL, (objective,)).fetchall()
    for _, rowid in candidate_rows:
        rows = connection.execute(_DUP_CANDIDATE_ROW_SQL, (rowid,)).fetchall()
        if not rows:
            continue
        plan_id, raw_objective, raw_refs, needs_full_decode = rows[0]
        if (needs_full_decode or not isinstance(raw_objective, str) or not isinstance(raw_refs, str)
                or "\x00" in raw_objective):
            plan = _load_plan(connection, plan_id)
            raw_objective = plan.draft_json["objective"]
            existing = set(plan.draft_json["workspace_refs"])
        else:
            if raw_objective.strip() != objective:
                continue
            existing = set(json.loads(raw_refs))
            plan = None
        if raw_objective.strip() != objective:
            continue
        if not (existing & refs or (not existing and not refs)):
            continue
        if plan is None:
            plan = _load_plan(connection, plan_id)
        if _derive_status(plan, _status_facts(connection, plan)) != "complete":
            found.append(plan_id)
    return found


def create_plan(connection: sqlite3.Connection, command: Command) -> MutationReceipt:
    payload = command.payload
    draft: PlanDraft = payload["draft"]
    creation_id: str = payload["creation_id"]
    intent: str | None = payload["new_plan_intent"]
    epoch = _installation_epoch(connection)
    content_digest = sha256_hex(canonical_bytes(draft))

    existing = connection.execute(
        "SELECT plan_id, content_digest FROM creation_ids WHERE epoch = ? AND creation_id = ?",
        (epoch, creation_id)).fetchone()
    if existing is not None:
        if existing[1] != content_digest:
            raise DomainError("conflict", f"creation_id {creation_id!r} was already used with different content")
        return _creation_replay(connection, existing[0], creation_id)

    auth = draft.authorization
    if auth.baseline or auth.claimed is not None or auth.interval != "" or auth.since_revision != 0:
        raise DomainError("invalid", "A new plan must carry an empty baseline, null claimed, blank interval "
                                     "and since_revision 0; the server supplies them")
    if not auth.note.strip() or len(auth.note) > MAX_TEXT_LEN:
        raise DomainError("invalid", "authorization note must be a bounded non-empty string")
    if not draft.objective.strip() or len(draft.objective) > MAX_TEXT_LEN:
        raise DomainError("invalid", "objective must be a bounded non-empty string")
    _check_draft_limits(draft)
    from adaptive_planning.reviews import validate_final_gate
    validate_final_gate(draft)

    if not (intent and intent.strip()):
        candidates = _duplicate_candidates(connection, draft)
        if candidates:
            raise DomainError("duplicate_candidate", "Possible duplicate of existing plan(s): " + ", ".join(candidates)
                              + "; supply new_plan_intent to create a separate plan")

    plan_id, generation, ts = str(uuid.uuid4()), str(uuid.uuid4()), _timestamp()
    authorization = Authorization(
        mode=auth.mode, interval=str(uuid.uuid4()), since_revision=1, note=auth.note.strip(), baseline=(),
        claimed=None)
    connection.execute(
        "INSERT INTO plans (plan_id, generation, revision, status, title, ownership_version, created_at, "
        "updated_at, payload) VALUES (?, ?, 1, 'planning', ?, 1, ?, ?, ?)",
        (plan_id, generation, draft.objective, ts, ts,
         json.dumps({"draft": _draft_json(draft, authorization)}, sort_keys=True, ensure_ascii=False)))
    for ordinal, definition in enumerate(draft.steps):
        step = _Step(definition.step_id, "pending", to_jsonable(definition), [], None, ordinal)
        connection.execute(
            "INSERT INTO steps (plan_id, step_id, title, state, definition_version, payload) VALUES (?, ?, ?, ?, ?, ?)",
            (plan_id, step.step_id, definition.title, step.state, definition.definition_version,
             _step_payload(step)))
    grant = issue_orchestrator(connection, plan_id, command.actor)
    _insert_event(connection, plan_id, 1, "create_plan", command.actor, ts, {
        "summary": "Plan created", "authorization_renewed": True, "retired_steps": [],
        "authorization_note": authorization.note, "new_plan_intent": intent})
    connection.execute(
        "INSERT INTO creation_ids (epoch, creation_id, plan_id, content_digest, created_at) VALUES (?, ?, ?, ?, ?)",
        (epoch, creation_id, plan_id, content_digest, ts))
    view = _commit_projection(connection, plan_id, None)
    view.draft
    committed = {"plan_id": plan_id, "generation": generation, "revision": 1, "creation_id": creation_id}
    return MutationReceipt(committed, view.metadata, view.metadata, False, grant)


# --------------------------------------------------------------------------------------
# revise_plan
# --------------------------------------------------------------------------------------
def _cancel_retirement_claims(
    connection: sqlite3.Connection, plan_id: PlanId, request: RetirementRequest,
) -> tuple[str, str, str, bool]:
    """Validate one retirement target and cancel its claims before the batch's graph transition."""
    reason = request.reason.strip()
    if not reason or len(reason) > MAX_TEXT_LEN:
        raise DomainError("invalid", f"Retirement of {request.step_id!r} requires a bounded non-empty reason")
    row = connection.execute(
        "SELECT state, payload FROM steps WHERE plan_id = ? AND step_id = ?", (plan_id, request.step_id)).fetchone()
    if row is None:
        raise DomainError("invalid", f"Cannot retire unknown step {request.step_id!r}")
    if row[0] not in ("pending", "blocked", "in-progress"):
        raise DomainError("invalid", f"Step {request.step_id!r} is {row[0]}; only pending or blocked steps retire")
    if connection.execute(
            "SELECT EXISTS(SELECT 1 FROM attempts WHERE plan_id=?1 AND step_id=?2 AND state='accepted') "
            "OR EXISTS(SELECT 1 FROM result_versions WHERE plan_id=?1 AND step_id=?2)",
            (plan_id, request.step_id)).fetchone()[0]:
        raise DomainError("invalid", "Completed attempt or result history cannot be retired")
    claimed = connection.execute(
        f"SELECT attempt_id FROM attempts WHERE plan_id=? AND step_id=? AND state IN ({_LIVE_SQL})",
        (plan_id, request.step_id)).fetchall()
    if row[0] == "in-progress" and not claimed:
        raise DomainError("invalid", "In-progress retirement requires an exact live attempt to cancel")
    if claimed:
        # Local import keeps the handler module ownership separate without a plans/attempts import cycle.
        from adaptive_planning.attempts import cancel_attempt
        for attempt_id, in claimed:
            cancel_attempt(connection, plan_id, attempt_id, reason)
    return row[0], row[1], reason, bool(claimed)


def retire_step(
    connection: sqlite3.Connection, plan_id: PlanId, request: RetirementRequest, actor: str,
) -> None:
    """Retire bounded work; the caller validates pending/blocked retirements as one graph batch."""
    row = connection.execute(
        "SELECT state FROM steps WHERE plan_id = ? AND step_id = ?", (plan_id, request.step_id)).fetchone()
    previous: Any = _snapshot_proposal(_load_plan(connection, plan_id)) if row is not None and row[0] == "in-progress" else None
    state, payload, reason, _ = _cancel_retirement_claims(connection, plan_id, request)
    if state == "in-progress":
        # Keep strict legacy in-progress -> retired refusal. Both real transitions
        # are validated inside the same write transaction, before the one revision.
        previous = _commit_projection(connection, plan_id, previous)
    data = json.loads(payload)
    step = _Step(request.step_id, "retired", data["definition"], list(data.get("evidence", [])), reason,
                 data.get("ordinal", 0))
    connection.execute("UPDATE steps SET state = 'retired', payload = ? WHERE plan_id = ? AND step_id = ?",
                       (_step_payload(step, actor), plan_id, request.step_id))
    if state == "in-progress":
        _commit_projection(connection, plan_id, previous)


def _check_preconditions(plan: _Plan, command: Command) -> None:
    if command.generation is None:
        raise DomainError("invalid", "generation is required")
    if command.generation != plan.generation:
        raise DomainError("stale", "The plan generation has changed; re-read the plan")
    if command.expected_revision is None:
        raise DomainError("invalid", "expected_revision is required")
    if command.expected_revision != plan.revision:
        raise DomainError("conflict", f"Plan is at revision {plan.revision}, not {command.expected_revision}")
    if command.ownership_version is not None and command.ownership_version != plan.ownership_version:
        raise DomainError("conflict", "Plan ownership has changed; re-read the plan")


def _apply_steps(connection: sqlite3.Connection, plan: _Plan, draft: PlanDraft) -> None:
    existing = {s.step_id: s for s in plan.steps}
    wanted = {d.step_id for d in draft.steps}
    for ordinal, definition in enumerate(draft.steps):
        data = to_jsonable(definition)
        current = existing.get(definition.step_id)
        if current is None:
            step = _Step(definition.step_id, "pending", data, [], None, ordinal)
            connection.execute(
                "INSERT INTO steps (plan_id, step_id, title, state, definition_version, payload) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (plan.plan_id, step.step_id, definition.title, step.state, definition.definition_version,
                 _step_payload(step)))
            continue
        if current.definition == data and current.ordinal == ordinal:
            continue
        if current.state in ("complete", "retired") and current.definition != data:
            raise DomainError("invalid", f"{current.state.capitalize()} step {current.step_id!r} cannot be altered")
        if current.definition != data and connection.execute(
                f"SELECT 1 FROM attempts WHERE plan_id=? AND step_id=? AND state IN ({_LIVE_SQL})",
                (plan.plan_id, current.step_id)).fetchone() is not None:
            raise DomainError("invalid", f"Claimed step {current.step_id!r} has a frozen definition")
        current.definition, current.ordinal = data, ordinal
        connection.execute(
            "UPDATE steps SET title = ?, definition_version = ?, payload = ? WHERE plan_id = ? AND step_id = ?",
            (definition.title, definition.definition_version, _step_payload(current), plan.plan_id,
             current.step_id))
    for step in plan.steps:
        if step.step_id in wanted:
            continue
        has_history = connection.execute(
            "SELECT EXISTS(SELECT 1 FROM attempts WHERE plan_id = ?1 AND step_id = ?2) "
            "OR EXISTS(SELECT 1 FROM result_versions WHERE plan_id = ?1 AND step_id = ?2)",
            (plan.plan_id, step.step_id)).fetchone()[0]
        if step.state not in ("pending", "blocked") or step.evidence or has_history:
            raise DomainError("invalid", f"Step {step.step_id!r} cannot be removed; retire it instead")
        connection.execute("DELETE FROM steps WHERE plan_id = ? AND step_id = ?", (plan.plan_id, step.step_id))


def _apply_revision_draft(
    connection: sqlite3.Connection, plan: _Plan, draft: PlanDraft, *, retiring_step_ids: tuple[StepId, ...] = (),
) -> None:
    """Apply the shared graph rules without publishing an extra owner command or revision."""
    _check_draft_limits(draft)
    if draft.authorization != plan.authorization:
        raise DomainError("invalid", "The draft must echo the stored authorization unchanged; "
                                     "use authorization_change to renew it")
    if draft.objective != plan.draft_json["objective"]:
        raise DomainError("invalid", "The plan objective cannot change")
    if plan.draft_json.get("roadmap") and draft.roadmap is None:
        raise DomainError("invalid", "Include the existing roadmap or explicitly clear it with an empty array")
    if draft.roadmap:
        retired = {s.step_id for s in plan.steps if s.state == "retired"} | set(retiring_step_ids)
        if any(retired.intersection(stage.dependencies) for stage in draft.roadmap):
            raise DomainError("invalid", "A provisional stage cannot depend on a retired step")
    existing = {s.step_id: s for s in plan.steps}
    prospective = []
    for definition in draft.steps:
        current = existing.get(definition.step_id)
        if (current is not None and current.definition == to_jsonable(definition)
                and (current.state in ("complete", "retired") or definition.step_id in retiring_step_ids)):
            continue
        prospective.append(definition)
    from adaptive_planning.reviews import validate_final_gate
    # Filter only the flag check. Persist and graph-validate the full original draft.
    validate_final_gate(dataclasses.replace(draft, steps=tuple(prospective), roadmap=None))
    _apply_steps(connection, plan, draft)


def _definition_changes(connection: sqlite3.Connection, plan_id: PlanId, before: dict[str, dict]) -> dict[str, Any]:
    """Bind each actual definition change to its preceding edges, without copying unchanged work."""
    current = _load_plan(connection, plan_id)
    changed = {s.step_id: s.definition for s in current.steps if before.get(s.step_id) != s.definition}
    value = {"changed_definitions": changed,
             "prior_dependencies": {sid: None if sid not in before else before[sid]["dependencies"] for sid in changed}}
    if len(canonical_bytes(value)) > MAX_FILE_BYTES:
        raise DomainError("limit_exceeded", "Graph revision proof exceeds the 10MB limit")
    return value


def revise_plan(connection: sqlite3.Connection, command: Command) -> MutationReceipt:
    payload = command.payload
    draft: PlanDraft = payload["draft"]
    reason: str = payload["reason"].strip()
    change = payload["authorization_change"]
    retirements: tuple[RetirementRequest, ...] = payload["retire_steps"]

    plan = _load_plan(connection, command.plan_id)
    _check_preconditions(plan, command)
    if len(reason) > MAX_TEXT_LEN:
        raise DomainError("invalid", "reason exceeds maximum length")
    retired_ids = [r.step_id for r in retirements]
    if len(retired_ids) != len(set(retired_ids)):
        raise DomainError("invalid", "Duplicate retirement requests")

    previous: Any = _snapshot_proposal(plan)
    revision = plan.revision + 1
    ts = _timestamp(plan.updated_at)

    before_definitions = {s.step_id: s.definition for s in plan.steps}
    _apply_revision_draft(connection, plan, draft, retiring_step_ids=tuple(retired_ids))
    if retirements:
        # A prerequisite and all its dependents may retire together. Cancel all
        # claims first and validate the real intermediate blocked graph, then
        # validate the complete retirement batch at final publication.
        previous = _commit_projection(connection, plan.plan_id, previous)
        any_cancelled = False
        for request in retirements:
            _, _, _, cancelled = _cancel_retirement_claims(connection, plan.plan_id, request)
            any_cancelled |= cancelled
        if any_cancelled:
            previous = _commit_projection(connection, plan.plan_id, previous)
    for request in retirements:
        retire_step(connection, plan.plan_id, request, command.actor)

    authorization = plan.authorization
    if change is not None:
        steps = {s.step_id: s.state for s in _load_plan(connection, plan.plan_id).steps}
        completed = tuple(s for s, state in steps.items() if state == "complete")
        live = {row[0] for row in connection.execute(
            f"SELECT step_id FROM attempts WHERE plan_id = ? AND state IN ({_LIVE_SQL})", (plan.plan_id,))}
        claimed = tuple(s for s, state in steps.items() if (s in live or state == "in-progress")
                        and state != "complete")
        try:
            authorization = renew_authorization(
                plan.authorization, change, completed, claimed, revision=revision, interval=str(uuid.uuid4()))
        except PlanValidationError as error:
            raise DomainError("invalid", str(error)) from error

    connection.execute(
        "UPDATE plans SET revision = ?, updated_at = ?, payload = ? WHERE plan_id = ?",
        (revision, ts, json.dumps({"draft": _draft_json(draft, authorization)}, sort_keys=True, ensure_ascii=False),
         plan.plan_id))
    event: dict[str, Any] = {
        "summary": reason, "authorization_renewed": change is not None,
        "retired_steps": [{"step_id": r.step_id, "reason": r.reason.strip()} for r in retirements],
        **_definition_changes(connection, plan.plan_id, before_definitions)}
    if change is not None:
        event["authorization_note"] = authorization.note
    if len(canonical_bytes(event)) > MAX_FILE_BYTES:
        raise DomainError("limit_exceeded", "Graph revision audit exceeds the 10MB limit")
    _insert_event(connection, plan.plan_id, revision, "revise_plan", command.actor, ts, event)

    view = _commit_projection(connection, plan.plan_id, previous)
    view.draft
    committed = {"plan_id": plan.plan_id, "revision": revision,
                 "authorization_renewed": change is not None, "retired_steps": retired_ids}
    return MutationReceipt(committed, view.metadata, view.metadata, False, None)


# --------------------------------------------------------------------------------------
# Exact request replay and takeover
# --------------------------------------------------------------------------------------
def replay_request(connection: sqlite3.Connection, command: Command) -> MutationReceipt | None:
    """Return the original receipt for an exact retry of a committed command, or None for a new command.

    Callers authenticate first. Recorded versions are pre-commit values, so no new-command check applies;
    only the same key, kind and canonical command match. Private grant material is returned only while its
    capability is still current; otherwise the original public receipt is returned with `private=None`.
    """
    stored = connection.execute(
        "SELECT command_digest, response_payload, plan_id FROM requests WHERE epoch = ? AND key = ?",
        (_installation_epoch(connection), command.key)).fetchone()
    if stored is None:
        return None
    if stored[0] != command_digest(command):
        raise DomainError("conflict", f"Request key {command.key!r} was already used for a different command")
    try:
        committed, committed_metadata, private = decode_response(stored[1])
    except (ValueError, TypeError, KeyError):
        raise DomainError("invalid", "The stored request receipt is malformed") from None
    if command.kind == "assign_step":
        # Caller authority was checked before replay. An output grant is a separate
        # disclosure decision tied to the original receipt, never a replacement lookup.
        bound = (isinstance(committed, dict) and isinstance(committed.get("attempt_id"), str)
                 and private is not None and private.orchestrator_token is None
                 and isinstance(private.attempt_token, str)
                 and committed_metadata.plan_id == stored[2] == command.plan_id
                 and committed_metadata.epoch == command.epoch == _installation_epoch(connection)
                 and committed_metadata.generation == command.generation)
        grant = (current_private(connection, command.plan_id, private,
                                 generation=committed_metadata.generation, attempt_id=committed["attempt_id"])
                 if bound else None)
        return MutationReceipt(committed, committed_metadata, _metadata(connection, command.plan_id), True, grant)
    return MutationReceipt(committed, committed_metadata, _metadata(connection, stored[2]), True,
                           current_private(connection, stored[2], private))


def takeover(connection: sqlite3.Connection, command: Command) -> MutationReceipt:
    """Explicitly transfer plan ownership, fencing the previous orchestrator and issuing a fresh grant.

    Only the orchestrator capability changes; attempts, resources, reservations, holds, authorization and
    worker capabilities are preserved. The event carries no plan revision because ownership is not a plan
    revision and must not alter the renderer-compatible history or publication.
    """
    expected: int = command.payload["expected_ownership_version"]
    reason: str = command.payload["reason"].strip()
    if command.plan_id is None:
        raise DomainError("invalid", "plan_id is required")
    if command.generation is None:
        raise DomainError("invalid", "generation is required")
    if len(reason) > MAX_TEXT_LEN:
        raise DomainError("invalid", "reason exceeds maximum length")
    plan = _load_plan(connection, command.plan_id)
    if command.generation != plan.generation:
        raise DomainError("stale", "The plan generation has changed; re-read the plan")
    claimed = connection.execute(
        "UPDATE plans SET ownership_version = ownership_version + 1 WHERE plan_id = ? AND ownership_version = ?",
        (plan.plan_id, expected))
    if claimed.rowcount != 1:
        raise DomainError("conflict", f"Plan ownership is at version {plan.ownership_version}, not {expected}")
    fence_orchestrators(connection, plan.plan_id)
    grant = issue_orchestrator(connection, plan.plan_id, command.actor)
    _insert_event(connection, plan.plan_id, None, "takeover", command.actor, _timestamp(), {
        "summary": f"Ownership taken over by {command.actor}", "reason": reason,
        "previous_ownership_version": expected, "ownership_version": expected + 1})
    metadata = _metadata(connection, plan.plan_id)
    committed = {"plan_id": plan.plan_id, "ownership_version": metadata.ownership_version}
    return MutationReceipt(committed, metadata, metadata, False, grant)
