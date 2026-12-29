"""Immutable artifact observations and transaction-local writable verification dispatch."""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
import json
import sqlite3
import uuid

from adaptive_planning import attempts, checkpoints, plans, resources, schema
from adaptive_planning.core import MAX_EVIDENCE_ITEMS
from adaptive_planning.types import (
    ArtifactRef, AttemptId, Command, DefinitionVersion, DomainError, MutationReceipt, PlanDraft, PlanId, StepId, _to_review,
)


def _validate_final_gate_flags(final_gate: bool, review_required: bool) -> None:
    if final_gate and not review_required:
        raise DomainError("invalid", "A final gate must explicitly require artifact-bound review")


def validate_final_gate(draft: PlanDraft) -> None:
    """Validate configured final steps without imposing a plan-wide review prerequisite."""
    for definition in draft.steps:
        _validate_final_gate_flags(definition.final_gate, definition.review_required)


@dataclass
class _Target:
    plan: object
    row: tuple
    data: dict
    step: object
    artifact: ArtifactRef
    cycle: dict
    result_version: str | None = None


def _checkpoint_sequences(connection, plan_id, attempt_id):
    sequences = {row[0] for row in connection.execute(
        "SELECT sequence FROM checkpoints WHERE plan_id=? AND attempt_id=?", (plan_id, attempt_id))}
    if type(attempt_id) is not str or checkpoints._int_str_digits_below_limit():
        sql = (
            "SELECT sequence,payload FROM events "
            "WHERE plan_id=? AND kind='record_checkpoint' ORDER BY sequence"
        )
        params = (plan_id,)
    elif attempt_id.isascii() and "\x00" not in attempt_id:
        sql = (
            "SELECT sequence,payload FROM events "
            f"WHERE plan_id=? AND kind='record_checkpoint' AND ({schema.EVENTS_CHECKPOINT_ATTEMPT_EXPR})=? "
            "UNION ALL "
            "SELECT sequence,payload FROM events "
            f"WHERE plan_id=? AND kind='record_checkpoint' AND ({schema.EVENTS_CHECKPOINT_ATTEMPT_EXPR}) IS NULL "
            "ORDER BY sequence"
        )
        params = (plan_id, attempt_id, plan_id)
    else:
        sql = (
            "SELECT sequence,payload FROM events "
            f"WHERE plan_id=? AND kind='record_checkpoint' AND ({schema.EVENTS_CHECKPOINT_ATTEMPT_EXPR}) IS NULL "
            "ORDER BY sequence"
        )
        params = (plan_id,)
    with contextlib.closing(connection.execute(sql, params)) as cursor:
        for sequence, raw in cursor:
            data = attempts._object(raw, "checkpoint publication")
            if data.get("attempt_id") == attempt_id:
                sequences.add(sequence)
    return sorted(sequences)


def _submission(connection, plan, row, data, step, *, require_artifact=True):
    sequences = _checkpoint_sequences(connection, plan.plan_id, row[0])
    if not sequences:
        raise DomainError("invalid", "Submitted work has no attributed checkpoint publication")
    sequence = sequences[-1]
    value, _ = checkpoints._linked_checkpoint(connection, plan.plan_id, str(sequence))
    if value.artifact is None and require_artifact:
        raise DomainError("invalid", "Artifact review requires the current checkpoint's explicit artifact")
    artifact = None if value.artifact is None else attempts._artifact(value.artifact)
    event = attempts._object(connection.execute("SELECT payload FROM events WHERE plan_id=? AND sequence=?",
                                               (plan.plan_id, sequence)).fetchone()[0], "checkpoint publication")
    if (event.get("attempt_id") != row[0] or event.get("step_id") != step.step_id
            or event.get("definition") != step.definition or type(event.get("version")) is not int
            or not 1 <= event["version"] <= row[4]
            or ("checkpoint_sequence" in data and data["checkpoint_sequence"] != sequence)):
        raise DomainError("invalid", "Current checkpoint links contradict its frozen submission")
    for (raw,) in connection.execute(
            "SELECT payload FROM events WHERE plan_id=? AND kind='reopen_attempt' AND sequence>?", (plan.plan_id, sequence)):
        event = attempts._object(raw, "reopen publication")
        if event.get("attempt_id") == row[0]:
            raise DomainError("invalid", "The checkpoint's submission ended at an explicit reopen boundary")
    cycle = {"kind": "submission", "plan_id": plan.plan_id, "step_id": step.step_id, "attempt_id": row[0],
             "definition_version": row[5], "checkpoint_sequence": sequence}
    return artifact, cycle


def _submitted_row(connection, plan, step_id):
    current = attempts.current_attempt(connection, plan.plan_id, step_id)
    row = attempts._attempt_row(connection, plan.plan_id, current.attempt_id)
    data = attempts._object(row[7], "review attempt")
    step = next((s for s in plan.steps if s.step_id == step_id), None)
    if step is None or data.get("definition") != step.definition or row[5] != step.definition["definition_version"]:
        raise DomainError("stale", "The review target's full frozen definition has changed")
    if data.get("epoch") != plans._installation_epoch(connection) or data.get("generation") != plan.generation:
        raise DomainError("fenced", "Submitted review target is not current in this epoch and generation")
    if "cancelled_from" in data:
        raise DomainError("fenced", "The review target has been cancelled")
    if row[3] == "stale":
        raise DomainError("stale", "The review target requires recovery")
    if row[3] != "submitted" or step.state not in ("in-progress", "blocked"):
        raise DomainError("invalid", "A current submitted attempt is required for artifact review")
    if data.get("recovery_required"):
        raise DomainError("held", "The review target requires recovery")
    count = connection.execute(
        "SELECT COUNT(*) FROM capabilities WHERE epoch=? AND plan_id=? AND role='attempt' AND revoked=0 "
        "AND valid_until IS NULL AND json_valid(payload) AND json_extract(payload,'$.attempt_id')=? "
        "AND json_extract(payload,'$.generation')=?", (plans._installation_epoch(connection), plan.plan_id, row[0], plan.generation)).fetchone()[0]
    if count != 1:
        raise DomainError("fenced", "Submitted target has no unique current bound capability")
    _validate_final_gate_flags(step.definition["final_gate"], step.definition["review_required"])
    return row, data, step


def _accepted_cycle(connection, plan, step_id, attempt_id, definition, result_version, *, boundary=None,
                    accepted_cache=None):
    history_cache = {} if accepted_cache is None else dict(accepted_cache)
    id_counts: dict[str, int] = {}
    applicable: list[dict] = []
    applicable_ids: set[str] = set()
    open_inv_holds: dict[str, set[str | None]] | None = None
    open_ids: list[str] = []

    # Stream invalidation events one row at a time so unrelated or post-boundary payloads are never retained,
    # while still enforcing same-plan uniqueness and valid-object JSON across the full invalidation history.
    with contextlib.closing(connection.execute(
        "SELECT sequence,payload FROM events WHERE plan_id=? AND kind='invalidate_result' ORDER BY sequence",
        (plan.plan_id,),
    )) as cursor:
        for sequence, raw in cursor:
            if boundary is not None and sequence > boundary:
                if not applicable:
                    break
                data = attempts._object(raw, "invalidation history")
                iid = data.get("invalidation_id")
                if isinstance(iid, str) and iid in applicable_ids:
                    id_counts[iid] = id_counts.get(iid, 0) + 1
                del raw, data
                continue
            data = attempts._object(raw, "invalidation history")
            del raw
            iid = data.get("invalidation_id")
            if isinstance(iid, str):
                id_counts[iid] = id_counts.get(iid, 0) + 1
            producer = data.get("producer_step_id", data.get("step_id"))
            affected = data.get("affected_steps")
            if producer == step_id:
                relevant = data.get("result_version") == result_version
            else:
                relevant = isinstance(affected, list) and step_id in affected
            if not relevant:
                del data
                continue
            if not isinstance(iid, str) or id_counts.get(iid, 0) != 1:
                raise DomainError("invalid", "The invalidation has no unique same-plan audit record")
            linked_producer = producer
            linked_version, linked_affected = data.get("result_version"), affected
            if (not attempts._nonblank(linked_producer) or not attempts._nonblank(linked_version)
                    or not isinstance(linked_affected, list) or linked_producer not in linked_affected
                    or any(not attempts._nonblank(sid) for sid in linked_affected)
                    or len(set(linked_affected)) != len(linked_affected)):
                raise DomainError("invalid", "The invalidation has malformed producer or affected scope")
            cache_key = (linked_producer, linked_version)
            hist = history_cache.get(cache_key)
            if hist is None:
                hist = attempts._accepted_history(connection, plan, linked_producer, linked_version)
                history_cache[cache_key] = hist
            hist_artifact, hist_attempt_id, hist_definition, _ = hist
            if not attempts._audit_links(data, step_id=linked_producer, attempt_id=hist_attempt_id,
                                         result_version=linked_version, artifact=hist_artifact, definition=hist_definition):
                raise DomainError("invalid", "The invalidation contradicts its exact accepted historical output")
            if producer != step_id:
                definitions = data.get("affected_definitions")
                if (not isinstance(definitions, dict) or definitions.get(step_id) != definition
                        or not checkpoints._invalid_path(definitions, step_id, producer)):
                    raise DomainError("invalid", "Consumer invalidation contradicts its frozen accepted scope")
            if open_inv_holds is None:
                open_inv_holds = {}
                for hold_id, raw_reason in connection.execute(
                        "SELECT hold_id,reason FROM holds WHERE plan_id=? AND active=1 ORDER BY rowid", (plan.plan_id,)):
                    hold = plans._hold_view(hold_id, raw_reason)
                    if hold.kind == "invalidation":
                        open_inv_holds.setdefault(hold.source_id, set()).add(hold.step_id)
            applicable_ids.add(iid)
            applicable.append({"sequence": sequence, "invalidation_id": iid, "producer_step_id": producer,
                               "result_version": data["result_version"], "affected_step_id": step_id,
                               "affected_definition": definition})
            held_steps = open_inv_holds.get(iid)
            if held_steps and (producer == step_id or step_id in held_steps):
                open_ids.append(iid)
            del data

    if not applicable:
        raise DomainError("invalid", "Accepted artifact has no exact applicable invalidation boundary")
    for item in applicable:
        if id_counts.get(item["invalidation_id"], 0) != 1:
            raise DomainError("invalid", "The invalidation has no unique same-plan audit record")
    if boundary is not None and applicable[-1]["sequence"] != boundary:
        raise DomainError("invalid", "Accepted artifact has no exact applicable invalidation boundary")
    cycle = {"kind": "accepted-invalidation", "plan_id": plan.plan_id, "step_id": step_id,
             "attempt_id": attempt_id, "definition_version": definition["definition_version"],
             "result_version": result_version, "boundary": applicable[-1]["sequence"], "invalidations": applicable}
    return cycle, open_ids


def _resolve_review_target(connection, plan, step_id, *, require_open=True):
    step = next((s for s in plan.steps if s.step_id == step_id), None)
    if step is None:
        raise DomainError("not_found", "The review step does not exist in this plan")
    if step.state != "complete":
        row, data, step = _submitted_row(connection, plan, step_id)
        artifact, cycle = _submission(connection, plan, row, data, step)
        return _Target(plan, row, data, step, artifact, cycle)
    candidates = []
    for (version,) in connection.execute("SELECT result_version FROM result_versions WHERE plan_id=? AND step_id=?",
                                         (plan.plan_id, step_id)):
        hist = attempts._accepted_history(connection, plan, step_id, version)
        artifact, aid, definition, _ = hist
        cycle, open_ids = _accepted_cycle(connection, plan, step_id, aid, definition, version,
                                          accepted_cache={(step_id, version): hist})
        if not require_open or open_ids:
            row = attempts._attempt_row(connection, plan.plan_id, aid)
            candidates.append(_Target(plan, row, attempts._object(row[7], "accepted review target"), step, artifact, cycle, version))
    if len(candidates) != 1:
        raise DomainError("invalid", "Accepted review requires one exact accepted target with an open applicable invalidation")
    return candidates[0]


def _validate_review_cycle(connection, source, cycle, supplied_artifact, before_sequence, submissions):
    """Validate immutable historical group binding without granting current execution authority."""
    if not isinstance(cycle, dict):
        raise DomainError("invalid", "Verifier review cycle is malformed")
    scoped = {"plan_id": source["plan_id"], "step_id": source["step_id"], "attempt_id": source["attempt_id"],
              "definition_version": source["definition_version"]}
    if any(cycle.get(key) != value for key, value in scoped.items()):
        raise DomainError("invalid", "Verifier review cycle belongs to another frozen target")
    artifact = attempts._artifact(supplied_artifact)
    if cycle.get("kind") == "submission":
        if set(cycle) != {"kind", *scoped, "checkpoint_sequence"} or type(cycle["checkpoint_sequence"]) is not int:
            raise DomainError("invalid", "Verifier submission cycle is malformed")
        sequence = cycle["checkpoint_sequence"]
        if sequence not in submissions:
            value, _ = checkpoints._linked_checkpoint(connection, source["plan_id"], str(sequence))
            event = attempts._object(connection.execute("SELECT payload FROM events WHERE sequence=? AND plan_id=?",
                                                        (sequence, source["plan_id"])).fetchone()[0], "verifier checkpoint")
            if (any(event.get(key) != val for key, val in scoped.items() if key != "plan_id")
                    or event.get("definition") != source["definition"]):
                raise DomainError("invalid", "Verifier artifact contradicts its original checkpoint cycle")
            submissions[sequence] = value.artifact
        if submissions[sequence] != artifact:
            raise DomainError("invalid", "Verifier artifact contradicts its original checkpoint cycle")
    elif cycle.get("kind") == "accepted-invalidation":
        if set(cycle) != {"kind", *scoped, "result_version", "boundary", "invalidations"} or type(cycle["boundary"]) is not int:
            raise DomainError("invalid", "Verifier invalidation cycle is malformed")
        plan_id, step_id = source["plan_id"], source["step_id"]
        result_version, boundary = cycle["result_version"], cycle["boundary"]
        cacheable = type(plan_id) is str and type(step_id) is str and type(result_version) is str
        cycle_key = ("_accepted_cycle", plan_id, step_id, result_version, boundary) if cacheable else None
        cached = submissions.get(cycle_key) if cycle_key is not None else None
        if cached is None:
            plan_key = ("_plan", plan_id) if type(plan_id) is str else None
            plan = submissions.get(plan_key) if plan_key is not None else None
            if plan is None:
                plan = plans._load_plan(connection, plan_id)
                if plan_key is not None:
                    submissions[plan_key] = plan
            hist_key = ("_accepted_history", plan_id, step_id, result_version) if cacheable else None
            hist = submissions.get(hist_key) if hist_key is not None else None
            if hist is None:
                hist = attempts._accepted_history(connection, plan, step_id, result_version)
                if hist_key is not None:
                    submissions[hist_key] = hist
            accepted, aid, definition, _ = hist
            expected, _ = _accepted_cycle(connection, plan, step_id, aid, definition,
                                          result_version, boundary=boundary,
                                          accepted_cache={(step_id, result_version): hist})
            cached = (accepted, aid, definition, expected)
            if cycle_key is not None:
                submissions[cycle_key] = cached
        else:
            accepted, aid, definition, expected = cached
        if accepted != artifact or aid != source["attempt_id"] or definition != source["definition"] or cycle != expected:
            raise DomainError("invalid", "Verifier artifact contradicts accepted invalidation history")
        sequence = boundary
    else:
        raise DomainError("invalid", "Verifier review cycle is unknown")
    if sequence >= before_sequence:
        raise DomainError("invalid", "Verifier creation precedes its claimed artifact cycle")


def _assert_target(command, target):
    assertions = ((command.attempt_id, target.row[0]), (command.attempt_version, target.row[4]),
                  (command.definition_version, target.row[5]))
    if any(supplied is not None and supplied != actual for supplied, actual in assertions):
        raise DomainError("stale", "The supplied attempt assertions contradict the exact review target")


def _group_reference(connection, target, anchor, reviewer, *, namespace=None):
    if namespace is None:
        namespace, _ = resources.execution_uses(connection, target.plan.plan_id, target.row[0])
    group = namespace["groups"].get(anchor)
    if (group is None or group["verifier"] != reviewer or group["cycle"] != target.cycle
            or group["artifact"] != plans.to_jsonable(target.artifact) or group["definition"] != target.step.definition):
        raise DomainError("invalid", "Review does not cite its exact original verifier anchor, actor and artifact cycle")


def _review_content(review, target):
    checkpoints._text(review.reviewer, "Reviewer label")
    if review.reviewer == target.row[2] or attempts._artifact(review.artifact) != target.artifact:
        raise DomainError("invalid", "Review requires a distinct recorded reviewer and the exact current full artifact")
    if len(review.findings) > MAX_EVIDENCE_ITEMS:
        raise DomainError("limit_exceeded", "Review findings exceed the 50-item limit")
    for finding in review.findings:
        checkpoints._text(finding, "Review finding")
    evidence = checkpoints._evidence(review.evidence) if review.evidence else ()
    if any(item.artifact is not None and item.artifact != target.artifact for item in evidence):
        raise DomainError("invalid", "Review evidence contradicts its exact artifact")
    if review.verdict == "passed" and not attempts._passing_evidence(evidence, target.artifact):
        raise DomainError("invalid", "Passing review requires nonempty exact artifact-bound blocker-free passed evidence")
    if review.verdict == "failed" and not (review.findings or evidence):
        raise DomainError("invalid", "Failed review requires meaningful retained findings or evidence")
    checkpoints._event_limits(review)


def _links(target):
    return {"attempt_id": target.row[0], "step_id": target.step.step_id, "definition_version": target.row[5],
            "definition": target.step.definition, "artifact": plans.to_jsonable(target.artifact),
            "cycle": target.cycle, **({"result_version": target.result_version} if target.result_version is not None else {})}


def record_review(connection: sqlite3.Connection, command: Command) -> MutationReceipt:
    plan = checkpoints._owner_target(connection, command, "record_review")
    target = _resolve_review_target(connection, plan, command.payload["step_id"])
    _assert_target(command, target)
    review = _to_review(command.payload["review"])
    _review_content(review, target)
    if review.verification_use_id is not None:
        _group_reference(connection, target, review.verification_use_id, review.reviewer)
    previous = plans._snapshot_proposal(plan)
    identity, revision, ts = str(uuid.uuid4()), plan.revision + 1, plans._timestamp(plan.updated_at)
    connection.execute("INSERT INTO reviews(review_id,plan_id,attempt_id,step_id,reviewer,verdict,findings,evidence,artifact,verification_use_id,created_at) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (identity, plan.plan_id, target.row[0], target.step.step_id, review.reviewer, review.verdict,
                        json.dumps(plans.to_jsonable(review.findings), ensure_ascii=False),
                        json.dumps(plans.to_jsonable(review.evidence), sort_keys=True, ensure_ascii=False),
                        json.dumps(plans.to_jsonable(review.artifact), sort_keys=True, ensure_ascii=False), review.verification_use_id, ts))
    if review.verdict == "failed" and target.result_version is None:
        connection.execute("UPDATE steps SET state='blocked' WHERE plan_id=? AND step_id=?", (plan.plan_id, target.step.step_id))
    event = {**_links(target), "review_id": identity, "reviewer": review.reviewer,
             "verification_use_id": review.verification_use_id, "verdict": review.verdict}
    checkpoints._event_limits(event)
    plans._insert_event(connection, plan.plan_id, revision, command.kind, command.actor, ts, event)
    connection.execute("UPDATE plans SET revision=?,updated_at=? WHERE plan_id=?", (revision, ts, plan.plan_id))
    view = plans._commit_projection(connection, plan.plan_id, previous)
    return MutationReceipt({"review_id": identity, "attempt_id": target.row[0], "verdict": review.verdict},
                           view.metadata, view.metadata, False, None)


def _selected_review(connection: sqlite3.Connection, target: _Target) -> tuple[str, int] | None:
    """Return the original successful review pointer under the current verdict policy."""
    try:
        plan_id, step_id, attempt_id = target.plan.plan_id, target.step.step_id, target.row[0]
        rows = {}
        artifact_ok: dict[str, bool] = {}
        for row in connection.execute(
            "SELECT review_id,reviewer,verdict,artifact,evidence,findings,verification_use_id FROM reviews "
            "WHERE plan_id=? AND step_id=? AND attempt_id=?", (plan_id, step_id, attempt_id)):
            if not attempts._nonblank(row[1]) or row[2] not in ("passed", "failed"):
                continue
            raw_artifact = row[3]
            ok = artifact_ok.get(raw_artifact)
            if ok is None:
                try:
                    ok = attempts._artifact(json.loads(raw_artifact)) == target.artifact
                except (DomainError, ValueError, TypeError, KeyError, RecursionError):
                    ok = False
                artifact_ok[raw_artifact] = ok
            if ok:
                rows[row[0]] = row
        if not rows:
            return None
        links = _links(target)
        namespace = None
        latest, seen = None, set()
        for sequence, raw in connection.execute(
            "SELECT sequence,payload FROM events WHERE plan_id=? ORDER BY sequence", (plan_id,)):
            event = attempts._object(raw, "review provenance")
            identity = event.get("review_id")
            if not isinstance(identity, str) or identity not in rows or identity in seen:
                continue
            seen.add(identity)
            row = rows[identity]
            try:
                if (event.get("cycle") != target.cycle or any(event.get(key) != val for key, val in links.items())
                        or not attempts._audit_links(event, step_id=step_id, attempt_id=attempt_id,
                                                     result_version=target.result_version, artifact=target.artifact,
                                                     definition=target.step.definition)
                        or ("plan_id" in event and event["plan_id"] != plan_id)
                        or ("checkpoint_sequence" in event and event["checkpoint_sequence"] != target.cycle.get("checkpoint_sequence"))
                        or ("reviewer" in event and event["reviewer"] != row[1])
                        or ("verdict" in event and event["verdict"] != row[2])
                        or ("verification_use_id" in event and event["verification_use_id"] != row[6])):
                    continue
                if row[6] is not None:
                    if namespace is None:
                        namespace, _ = resources.execution_uses(connection, plan_id, attempt_id)
                    _group_reference(connection, target, row[6], row[1], namespace=namespace)
                    if namespace["groups"][row[6]]["creation"]["sequence"] >= sequence:
                        continue
                latest = row, sequence
            except (DomainError, ValueError, TypeError, KeyError):
                continue
        if latest is None or latest[0][2] != "passed":
            return None
        row, sequence = latest
        selected = _to_review({"reviewer": row[1], "verdict": row[2], "artifact": json.loads(row[3]),
                               "evidence": json.loads(row[4]), "findings": json.loads(row[5]), "verification_use_id": row[6]})
        _review_content(selected, target)
        return row[0], sequence
    except (DomainError, ValueError, TypeError, KeyError, RecursionError):
        return None


def review_satisfied(connection: sqlite3.Connection, plan_id: PlanId, step_id: StepId, attempt_id: AttemptId,
                     definition_version: DefinitionVersion, artifact: ArtifactRef) -> bool:
    """Select the latest original exact-cycle verdict before testing successful review evidence."""
    try:
        target = _resolve_review_target(connection, plans._load_plan(connection, plan_id), step_id, require_open=False)
        if target.row[0] != attempt_id or target.row[5] != definition_version or target.artifact != attempts._artifact(artifact):
            return False
        return _selected_review(connection, target) is not None
    except (DomainError, ValueError, TypeError, KeyError, RecursionError):
        return False


def _store_hold(connection):
    from adaptive_planning.store import store_is_held
    if store_is_held(connection):
        raise DomainError("held", "Writable verification is held pending inventory resolution")


def reserve_verification(connection: sqlite3.Connection, command: Command) -> MutationReceipt:
    plan = checkpoints._owner_target(connection, command, "reserve_verification")
    execution = command.payload["context"]
    if not execution.writes:
        raise DomainError("invalid", "Read-only observations use record_review without a verification use")
    _store_hold(connection)
    target = _resolve_review_target(connection, plan, command.payload["step_id"])
    _assert_target(command, target)
    if target.result_version is None:
        attempts.require_fresh_activity(target.data)
    verifier = command.payload["verifier"]
    checkpoints._text(verifier, "Verifier label")
    if verifier == target.row[2]:
        raise DomainError("invalid", "Verifier and implementer must have distinct recorded labels")
    registry = resources._Registry(connection)
    execution = resources.canonical_context(connection, execution, registry=registry)
    selected = resources.resolve_context(connection, execution, registry=registry)
    if not selected:
        raise DomainError("invalid", "Writable verification needs a registered resource set")
    namespace, owned = resources.execution_uses(connection, plan.plan_id, target.row[0], registry=registry)
    originals = [item["use_id"] for item in namespace["implementation"]["members"]]
    source, reason = command.payload["handoff_from"], command.payload["stopped_reason"]
    conflicts = set(resources.conflicting_uses(connection, selected, execution.repository_exclusive, registry=registry))
    source_ids = []
    if source is None:
        if reason is not None:
            raise DomainError("invalid", "Stopped handoff reason requires an original source use")
    else:
        checkpoints._text(reason, "Full implementation-cohort stopped confirmation")
        if (target.result_version is not None or source not in originals or not originals
                or any(owned[item][6] != "active" for item in originals) or source not in conflicts):
            raise DomainError("invalid", "Handoff requires its current retained implementation cohort and actual named overlap")
        source_ids = originals
        conflicts -= set(originals)
    if conflicts:
        raise DomainError("resource_conflict", "Writable verification overlaps a retained resource obligation")
    coordination = plans._validation_coordination(connection, plan.plan_id, plan=plan)
    allowed_invalidations = {item["invalidation_id"] for item in target.cycle.get("invalidations", ())}
    if (plan.draft_json.get("stop_reason") or plan.draft_json.get("block_reason")
            or any(h.step_id in (None, target.step.step_id) and not (h.kind == "invalidation" and h.source_id in allowed_invalidations)
                   for h in coordination.holds)):
        raise DomainError("held", "Verification has an unrelated unresolved plan hold")
    previous = plans._snapshot_proposal(plan)
    revision, ts = plan.revision + 1, plans._timestamp(plan.updated_at)
    members = []
    for rid in selected:
        scope = registry.rows[rid].kind
        use_id = str(uuid.uuid4())
        connection.execute("INSERT INTO resource_uses(use_id,resource_id,plan_id,attempt_id,scope,status,created_at) VALUES(?,?,?,?,?,'active',?)",
                           (use_id, rid, plan.plan_id, target.row[0], scope, ts))
        members.append({"use_id": use_id, "resource_id": rid, "scope": scope, "created_at": ts})
    anchor = members[0]["use_id"]
    plans._insert_event(connection, plan.plan_id, revision, command.kind, command.actor, ts, {"use_id": anchor})
    sequence = plans._store_sequence(connection)
    group = {"anchor": anchor, "members": members, "verifier": verifier, "context": plans.to_jsonable(execution),
             "artifact": plans.to_jsonable(target.artifact), "cycle": target.cycle, "definition": target.step.definition,
             "source_use_ids": source_ids,
             "creation": {"sequence": sequence, "epoch": command.epoch, "generation": plan.generation,
                          "ownership_version": command.ownership_version, "actor": command.actor, "published_at": ts}, "writer": None}
    namespace["groups"][anchor] = group
    transitions = []
    if source_ids:
        transitions.append(resources.writer_transition(namespace, "implementation", None, "stopped", command, plan, sequence, reason))
    transitions.append(resources.writer_transition(namespace, "verification", anchor, "active", command, plan, sequence, "Declared writable verification"))
    event = {**_links(target), "use_id": anchor, "verifier": verifier, "handoff_from": source,
             "stopped_reason": reason, "verification_group": {key: val for key, val in group.items() if key != "writer"},
             "execution_transitions": transitions}
    checkpoints._event_limits(event)
    connection.execute("UPDATE events SET payload=? WHERE plan_id=? AND sequence=?",
                       (json.dumps(event, sort_keys=True, ensure_ascii=False), plan.plan_id, sequence))
    resources.save_execution_uses(connection, plan.plan_id, target.row[0], namespace)
    connection.execute("UPDATE plans SET revision=?,updated_at=? WHERE plan_id=?", (revision, ts, plan.plan_id))
    view = plans._commit_projection(connection, plan.plan_id, previous)
    return MutationReceipt({"use_id": anchor, "attempt_id": target.row[0], "resource_ids": list(selected)}, view.metadata, view.metadata, False, None)


def _implementation_release_ids(connection, namespace, owned, canonical_ids, *, registry=None):
    """Validate stopped original rows without publishing or stopping another actor."""
    if registry is None:
        registry = resources._Registry(connection)
    selected = []
    selected_identities = []
    covered = set()
    for item in namespace["implementation"]["members"]:
        uid = item["use_id"]
        identity = registry.resolve(owned[uid][1])
        if identity in canonical_ids:
            selected.append(uid)
            selected_identities.append((uid, identity))
            covered.add(identity)
    if covered != canonical_ids:
        raise DomainError("invalid", "Stopped resources must belong to the exact original implementation cohort")
    if not selected:
        return selected
    for (rid,) in connection.execute(
            "SELECT DISTINCT resource_id FROM resource_uses WHERE status IN ('active', 'unresolved')"):
        registry.resolve(rid)
    groups = namespace["groups"]
    if not groups:
        return selected
    selected_set = set(selected)
    linked_groups = [
        (set(group["source_use_ids"]), [item["use_id"] for item in group["members"]])
        for group in groups.values()
        if any(uid in selected_set for uid in group["source_use_ids"])
    ]
    if not linked_groups:
        return selected
    member_uids = list(dict.fromkeys(muid for _, members in linked_groups for muid in members))
    if not member_uids:
        return selected
    live_members = {
        muid: (registry.resolve(mrid), mscope)
        for muid, mrid, mscope in connection.execute(
            "SELECT use_id, resource_id, scope FROM resource_uses "
            "WHERE status IN ('active', 'unresolved') "
            "AND use_id IN (SELECT value FROM json_each(?))",
            (json.dumps(member_uids),),
        )
    }
    if not live_members:
        return selected
    groups_by_source: dict[str, list[tuple[str, str]]] = {}
    for source_ids, members in linked_groups:
        live_targets = [live_members[muid] for muid in members if muid in live_members]
        if not live_targets:
            continue
        for uid in source_ids:
            if uid in selected_set:
                groups_by_source.setdefault(uid, []).extend(live_targets)
    if not groups_by_source:
        return selected
    overlap_cache: dict[tuple[str, bool, str, str], bool] = {}
    for uid, identity in selected_identities:
        targets = groups_by_source.get(uid)
        if not targets:
            continue
        is_repo = owned[uid][5] == "repository"
        for m_identity, m_scope in targets:
            key = (identity, is_repo, m_identity, m_scope)
            hit = overlap_cache.get(key)
            if hit is None:
                hit = resources._resource_overlap(registry, identity, m_identity, is_repo, m_scope)
                overlap_cache[key] = hit
            if hit:
                raise DomainError("resource_conflict", "Linked verifier obligations must be stopped and released before the parent guard")
    return selected


def _release_rows(connection, use_ids):
    for use_id in use_ids:
        connection.execute("UPDATE resource_uses SET status='released' WHERE use_id=?", (use_id,))


def release_resource_use(connection: sqlite3.Connection, command: Command) -> MutationReceipt:
    plan = checkpoints._owner_target(connection, command, "release_resource_use")
    payload = command.payload
    checkpoints._text(payload["reason"], "Stopped-use observation reason")
    row = connection.execute("SELECT use_id,resource_id,plan_id,attempt_id,absent_work_id,scope,status FROM resource_uses WHERE use_id=?",
                             (payload["use_id"],)).fetchone()
    if row is None:
        raise DomainError("not_found", "Resource use does not exist")
    if row[2] is not None and row[2] != plan.plan_id:
        raise DomainError("forbidden", "Owned resource release requires its own plan owner")
    # Resolve repeated IDs once. Orphan selection below still checks the original
    # sequence for duplicate references and distinct IDs that alias one resource.
    supplied = {resources.resolve_resource_id(connection, rid) for rid in dict.fromkeys(payload["resource_ids"])}
    if not supplied:
        raise DomainError("invalid", "Release requires the exact nonempty current canonical resource set")
    namespace, group, ids = None, None, [row[0]]
    if row[2] is None:
        if any(value is not None for value in (command.attempt_id, command.attempt_version, command.definition_version)):
            raise DomainError("invalid", "Orphan release has no owned attempt target for supplied assertions")
        cohort,ids=resources.select_orphan_stop(connection,row[0],payload['resource_ids'])
        expected=set(cohort['resource_ids'])
    else:
        namespace, owned = resources.execution_uses(connection, plan.plan_id, row[3])
        attempt = attempts._attempt_row(connection, plan.plan_id, row[3])
        assertions = ((command.attempt_id, attempt[0]), (command.attempt_version, attempt[4]),
                      (command.definition_version, attempt[5]))
        if any(supplied is not None and supplied != actual for supplied, actual in assertions):
            raise DomainError("stale", "The supplied attempt assertions contradict the exact resource-use owner")
        originals = {item["use_id"] for item in namespace["implementation"]["members"]}
        if row[0] in originals:
            expected = {resources.resolve_resource_id(connection, row[1])}
            if payload["stopped"]:
                _implementation_release_ids(connection, namespace, owned, expected)
        elif row[0] in namespace["groups"]:
            group = namespace["groups"][row[0]]
            ids = [item["use_id"] for item in group["members"]]
            expected = {resources.resolve_resource_id(connection, owned[item][1]) for item in ids}
        else:
            raise DomainError("invalid", "Verifier release must name its real immutable group anchor")
    if supplied != expected:
        raise DomainError("invalid", "Release must name the entire exact current canonical resource set")
    previous = plans._snapshot_proposal(plan)
    revision, ts = plan.revision + 1, plans._timestamp(plan.updated_at)
    event = {"use_id": row[0], "resource_ids": sorted(supplied), "stopped": payload["stopped"],
             "reason": payload["reason"], "use_ids": ids}
    if namespace is not None:
        event.update({"attempt_id": row[3], "step_id": namespace["source"]["step_id"],
                      "definition_version": namespace["source"]["definition_version"], "definition": namespace["source"]["definition"]})
    plans._insert_event(connection, plan.plan_id, revision, command.kind, command.actor, ts, event)
    sequence = plans._store_sequence(connection)
    if payload["stopped"]:
        if group is not None:
            event["execution_transitions"] = [resources.writer_transition(namespace, "verification", row[0], "stopped",
                                                                           command, plan, sequence, payload["reason"])]
            connection.execute("UPDATE events SET payload=? WHERE plan_id=? AND sequence=?",
                               (json.dumps(event, sort_keys=True, ensure_ascii=False), plan.plan_id, sequence))
            resources.save_execution_uses(connection, plan.plan_id, row[3], namespace, releasing_verification=True)
        _release_rows(connection, ids)
    connection.execute("UPDATE plans SET revision=?,updated_at=? WHERE plan_id=?", (revision, ts, plan.plan_id))
    view = plans._commit_projection(connection, plan.plan_id, previous)
    return MutationReceipt({"use_id": row[0], "stopped": payload["stopped"], "released": payload["stopped"]},
                           view.metadata, view.metadata, False, None)
