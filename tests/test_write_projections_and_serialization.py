"""Targeted regression tests for lean write projections, canonical serialization, and command parsing."""
from __future__ import annotations

import dataclasses
import json
import math
import types as py_types
import unittest
from unittest import mock

from adaptive_planning import attempts, checkpoints, plans, resources, transport, types
from adaptive_planning.types import (
    ArtifactRef,
    Authorization,
    Checkpoint,
    CommandEnvelope,
    DocumentRef,
    DomainError,
    Evidence,
    FrozenDict,
    PlanDraft,
    Reassessment,
    RetirementRequest,
    RoadmapStage,
    StepDefinition,
)
from tests.service_fixtures import checkpoint, context, draft, make_service, step, workspace


def _reference_to_jsonable(value):
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        result = {f.name: _reference_to_jsonable(getattr(value, f.name)) for f in dataclasses.fields(value)}
        if isinstance(value, PlanDraft) and value.roadmap is None:
            del result["roadmap"]
        return result
    if isinstance(value, (dict, py_types.MappingProxyType)):
        return {str(k): _reference_to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_reference_to_jsonable(v) for v in value]
    return value


def _reference_canonical_bytes(value) -> bytes:
    return json.dumps(
        _reference_to_jsonable(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


class TestCanonicalSerializationAndParsing(unittest.TestCase):
    def test_canonical_bytes_and_to_jsonable_match_reference_on_complex_objects(self):
        with make_service() as f:
            base_draft = dataclasses.replace(
                draft(),
                workflow={"env": "test", "tier": "é"},
                documents=(DocumentRef("docs/spec.md", "main", "a" * 40, "v1", "a"),),
                roadmap=None,
            )
            p = f.service.execute(
                f.command("create_plan", {"creation_id": "canon-1", "draft": base_draft, "new_plan_intent": "canon"})
            )
            view = f.service.read_plan(p.current_metadata.plan_id)

            # PlanView with roadmap=None
            self.assertEqual(plans.to_jsonable(view), _reference_to_jsonable(view))
            self.assertEqual(plans.canonical_bytes(view), _reference_canonical_bytes(view))
            self.assertNotIn(b'"roadmap"', plans.canonical_bytes(view.draft))

            # PlanDraft with roadmap=() vs non-empty roadmap
            empty_rm = dataclasses.replace(view.draft, roadmap=())
            self.assertEqual(plans.to_jsonable(empty_rm), _reference_to_jsonable(empty_rm))
            self.assertEqual(plans.canonical_bytes(empty_rm), _reference_canonical_bytes(empty_rm))
            self.assertIn(b'"roadmap":[]', plans.canonical_bytes(empty_rm))

            with_rm = dataclasses.replace(
                view.draft,
                roadmap=(RoadmapStage("stage-1", "Later stage", ("a",), "After step a"),),
            )
            self.assertEqual(plans.to_jsonable(with_rm), _reference_to_jsonable(with_rm))
            self.assertEqual(plans.canonical_bytes(with_rm), _reference_canonical_bytes(with_rm))

            # Nested PlanDraft(roadmap=None) inside Checkpoint.reassessment.proposed_draft
            nested_cp = dataclasses.replace(
                checkpoint(),
                reassessment=Reassessment(
                    summary="Nested",
                    facts=("f1",),
                    assumptions=("a1",),
                    disposition="material",
                    reason="Propose draft",
                    affected_steps=("a",),
                    unbounded=False,
                    proposed_draft=view.draft,
                ),
            )
            self.assertEqual(plans.to_jsonable(nested_cp), _reference_to_jsonable(nested_cp))
            self.assertEqual(plans.canonical_bytes(nested_cp), _reference_canonical_bytes(nested_cp))
            self.assertNotIn(b'"roadmap"', plans.canonical_bytes(nested_cp))

            # Slotted CommandEnvelope with FrozenDict payload
            cmd = f.command("create_plan", {"creation_id": "canon-2", "draft": base_draft, "new_plan_intent": None})
            self.assertEqual(plans.to_jsonable(cmd), _reference_to_jsonable(cmd))
            self.assertEqual(plans.canonical_bytes(cmd), _reference_canonical_bytes(cmd))

            # Non-string dict keys and custom MappingProxyType
            for sample in (
                {1: "one", 2: "two"},
                {1: "one", "2": "two"},
                {(1, 2): "pair", "x": FrozenDict({"k": [1, 2, 3]})},
                py_types.MappingProxyType({1: "one", "b": (3, 4)}),
            ):
                self.assertEqual(plans.to_jsonable(sample), _reference_to_jsonable(sample))
                self.assertEqual(plans.canonical_bytes(sample), _reference_canonical_bytes(sample))

            # Extra dynamic attribute attached to a non-slotted dataclass is ignored by both
            extra_meta = dataclasses.replace(view.metadata)
            object.__setattr__(extra_meta, "extra_unlisted", "should-not-appear")
            self.assertEqual(plans.to_jsonable(extra_meta), _reference_to_jsonable(extra_meta))
            self.assertEqual(plans.canonical_bytes(extra_meta), _reference_canonical_bytes(extra_meta))
            self.assertNotIn(b"extra_unlisted", plans.canonical_bytes(extra_meta))
            # _public_json must still reject contaminated DTOs
            with self.assertRaises(DomainError):
                transport._public_json(extra_meta)

            # _public_json produces detached JSON identical to to_jsonable(PlanView)
            pub = transport._public_json(view)
            self.assertEqual(pub, plans.to_jsonable(view))

    def test_parse_command_rejects_non_finite_floats_and_preserves_immutability(self):
        base = {
            "kind": "import_plan",
            "epoch": "epoch-1",
            "key": "k-1",
            "actor": "orchestrator",
            "plan_id": None,
            "generation": None,
            "expected_revision": None,
            "ownership_version": None,
            "orchestrator_token": None,
            "attempt_id": None,
            "attempt_token": None,
            "attempt_version": None,
            "definition_version": None,
            "payload": {
                "host_id": "h1",
                "source_directory_id": "ws-1",
                "source_directory_claim": None,
                "original_task_id": "t1",
                "original_snapshot": {"schemaVersion": 2, "nested": {"ok": [1, 2, 3]}},
                "provenance": {"path": "a.json", "branch": None, "commit": None, "version": "1", "task_id": None},
                "writers_stopped": "stopped",
                "known_contexts": {},
            },
        }
        parsed = types.parse_command(base)
        self.assertIsInstance(parsed.payload, FrozenDict)
        self.assertIsInstance(parsed.payload["original_snapshot"], FrozenDict)
        self.assertIsInstance(parsed.payload["original_snapshot"]["nested"], FrozenDict)
        self.assertIsInstance(parsed.payload["original_snapshot"]["nested"]["ok"], tuple)
        with self.assertRaises(TypeError):
            parsed.payload["original_snapshot"]["nested"]["x"] = 1

        # Reject NaN, +Inf, -Inf in nested lists/dicts/FrozenDicts
        for bad_float in (float("nan"), float("inf"), float("-inf")):
            bad_snap = {
                **base,
                "payload": {
                    **base["payload"],
                    "original_snapshot": {"schemaVersion": 2, "deep": [{"val": bad_float}]},
                },
            }
            with self.assertRaises(DomainError) as ctx:
                types.parse_command(bad_snap)
            self.assertEqual(ctx.exception.code, "invalid")

            # Direct _freeze_nested call also rejects NaN/Inf
            with self.assertRaises(DomainError) as ctx2:
                types._freeze_nested({"a": [{"b": bad_float}]})
            self.assertEqual(ctx2.exception.code, "invalid")

            # canonical_bytes rejects NaN/Inf
            with self.assertRaises(ValueError):
                plans.canonical_bytes({"bad": bad_float})


class TestLeanWriteProjectionsAndInvariants(unittest.TestCase):
    def test_writes_skip_project_plan_and_reservation_projections(self):
        with make_service() as f:
            p = f.create(steps=(step("a"), step("b"), step("c")))
            pid = p.current_metadata.plan_id
            ws_a = f.register(workspace("/synthetic/lean/a", 7001), p)
            ws_b = f.register(workspace("/synthetic/lean/b", 7002), p)
            cur_meta = f.service.read_plan(pid).metadata
            orch_tok = p.private.orchestrator_token

            def orch_cmd(kind: str, payload: dict, key: str, *, attempt_id=None, attempt_version=None, definition_version=None):
                return CommandEnvelope(
                    kind=kind,  # type: ignore[arg-type]
                    epoch=cur_meta.epoch,
                    key=key,
                    actor="orchestrator",
                    plan_id=pid,
                    generation=cur_meta.generation,
                    expected_revision=cur_meta.revision,
                    ownership_version=cur_meta.ownership_version,
                    orchestrator_token=orch_tok,
                    attempt_id=attempt_id,
                    attempt_token=None,
                    attempt_version=attempt_version,
                    definition_version=definition_version,
                    payload=FrozenDict(payload),
                )

            with (
                mock.patch.object(plans, "project_plan", wraps=plans.project_plan) as proj,
                mock.patch.object(resources, "reservation_projections", wraps=resources.reservation_projections) as res_proj,
            ):
                # assign_step
                a_rec = f.service.execute(
                    orch_cmd("assign_step", {"step_id": "a", "assignee": "worker-a", "context": context(ws_a)}, "lean-assign-a")
                )
                cur_meta = a_rec.current_metadata
                # start_step
                s_rec = f.service.execute(
                    CommandEnvelope(
                        kind="start_step",
                        epoch=cur_meta.epoch,
                        key="lean-start",
                        actor="worker-a",
                        plan_id=pid,
                        generation=cur_meta.generation,
                        expected_revision=None,
                        ownership_version=None,
                        orchestrator_token=None,
                        attempt_id=a_rec.committed["attempt_id"],
                        attempt_token=a_rec.private.attempt_token,
                        attempt_version=a_rec.committed["version"],
                        definition_version=a_rec.committed["definition_version"],
                        payload=FrozenDict({"origin_worker": "worker-a", "relay": None, "observed_activity": "started"}),
                    )
                )
                cur_meta = s_rec.current_metadata
                # report_activity
                hb_rec = f.service.execute(
                    CommandEnvelope(
                        kind="report_activity",
                        epoch=cur_meta.epoch,
                        key="lean-hb",
                        actor="worker-a",
                        plan_id=pid,
                        generation=cur_meta.generation,
                        expected_revision=None,
                        ownership_version=None,
                        orchestrator_token=None,
                        attempt_id=s_rec.committed["attempt_id"],
                        attempt_token=a_rec.private.attempt_token,
                        attempt_version=s_rec.committed["version"],
                        definition_version=s_rec.committed["definition_version"],
                        payload=FrozenDict({"origin_worker": "worker-a", "relay": None, "observed_activity": "alive"}),
                    )
                )
                cur_meta = hb_rec.current_metadata
                # record_checkpoint (unchanged)
                cp_rec = f.service.execute(
                    CommandEnvelope(
                        kind="record_checkpoint",
                        epoch=cur_meta.epoch,
                        key="lean-cp",
                        actor="worker-a",
                        plan_id=pid,
                        generation=cur_meta.generation,
                        expected_revision=None,
                        ownership_version=None,
                        orchestrator_token=None,
                        attempt_id=hb_rec.committed["attempt_id"],
                        attempt_token=a_rec.private.attempt_token,
                        attempt_version=hb_rec.committed["version"],
                        definition_version=hb_rec.committed["definition_version"],
                        payload=FrozenDict({"checkpoint": checkpoint("passed", artifact_version="v1")}),
                    )
                )
                cur_meta = cp_rec.current_metadata
                # accept_step
                acc_rec = f.service.execute(
                    orch_cmd(
                        "accept_step",
                        {
                            "step_id": "a",
                            "artifact": ArtifactRef("code", "synthetic-artifact", "v1", None, "Synthetic artifact output"),
                            "stopped_resource_ids": (ws_a,),
                            "stopped_reason": "done",
                        },
                        "lean-accept-a",
                        attempt_id=cp_rec.committed["attempt_id"],
                        attempt_version=cp_rec.committed["version"],
                        definition_version=cp_rec.committed["definition_version"],
                    )
                )
                cur_meta = acc_rec.current_metadata
                # revise_plan with retire_steps
                cur_draft = f.store.read(lambda db: plans._load_plan(db, pid).draft())
                rev_rec = f.service.execute(
                    orch_cmd(
                        "revise_plan",
                        {
                            "draft": cur_draft,
                            "reason": "retire c",
                            "authorization_change": None,
                            "retire_steps": (RetirementRequest("c", "unneeded"),),
                        },
                        "lean-revise-retire",
                    )
                )
                cur_meta = rev_rec.current_metadata
                # assign/start/sweep/resolve_attempt(replace+stop) on step b
                b_ass = f.service.execute(
                    orch_cmd("assign_step", {"step_id": "b", "assignee": "worker-b", "context": context(ws_a)}, "lean-assign-b")
                )
                cur_meta = b_ass.current_metadata
                b_st = f.service.execute(
                    CommandEnvelope(
                        kind="start_step",
                        epoch=cur_meta.epoch,
                        key="lean-b-start",
                        actor="worker-b",
                        plan_id=pid,
                        generation=cur_meta.generation,
                        expected_revision=None,
                        ownership_version=None,
                        orchestrator_token=None,
                        attempt_id=b_ass.committed["attempt_id"],
                        attempt_token=b_ass.private.attempt_token,
                        attempt_version=b_ass.committed["version"],
                        definition_version=b_ass.committed["definition_version"],
                        payload=FrozenDict({"origin_worker": "worker-b", "relay": None, "observed_activity": "started b"}),
                    )
                )
                cur_meta = b_st.current_metadata
                f.clock.advance(1000)
                sw_rec = f.service.execute(orch_cmd("sweep_stale", {}, "lean-sweep"))
                cur_meta = sw_rec.current_metadata
                stale_b = f.store.read(lambda db: plans._attempt_view(
                    db.execute(
                        "SELECT attempt_id,step_id,assignee,state,version,definition_version,started_at,payload "
                        "FROM attempts WHERE attempt_id=?",
                        (b_st.committed["attempt_id"],),
                    ).fetchone()
                ))
                f.service.execute(
                    orch_cmd(
                        "resolve_attempt",
                        {
                            "resolution": "replace",
                            "reason": "stale worker stopped",
                            "next_step_state": "pending",
                            "stopped_resource_ids": (ws_a,),
                            "replacement_assignee": "worker-b2",
                            "replacement_context": context(ws_b),
                            "attached_context": None,
                        },
                        "lean-resolve-replace",
                        attempt_id=stale_b.attempt_id,
                        attempt_version=stale_b.version,
                        definition_version=stale_b.definition_version,
                    )
                )

                self.assertEqual(proj.call_count, 0)
                self.assertEqual(res_proj.call_count, 0)

            # manage_plan("archive") also skips project_plan and reservation_projections
            p2 = f.create(steps=(step("only"),), creation_id="lean-archive")
            m2 = p2.current_metadata
            with (
                mock.patch.object(plans, "project_plan", wraps=plans.project_plan) as proj2,
                mock.patch.object(resources, "reservation_projections", wraps=resources.reservation_projections) as res_proj2,
            ):
                res = f.service.manage_plan(
                    "archive",
                    {
                        "plan_id": m2.plan_id,
                        "epoch": m2.epoch,
                        "generation": m2.generation,
                        "revision": m2.revision,
                        "ownership_version": m2.ownership_version,
                        "key": "arch-lean",
                        "orchestrator_token": p2.private.orchestrator_token,
                    },
                )
                self.assertTrue(res["archived"])
                self.assertEqual(proj2.call_count, 0)
                self.assertEqual(res_proj2.call_count, 0)

    def test_direct_worker_handler_calls_still_enforce_authentication(self):
        with make_service() as f:
            p = f.create(steps=(step("a"),))
            pid = p.current_metadata.plan_id
            ws = f.register(workspace("/synthetic/direct-auth/a", 7010), p)
            a_rec = f.service.execute(
                f.command("assign_step", {"step_id": "a", "assignee": "worker-a", "context": context(ws)}, receipt=p)
            )
            meta = p.current_metadata
            bad_cmd = CommandEnvelope(
                kind="report_activity",
                epoch=meta.epoch,
                key="direct-bad-tok",
                actor="worker-a",
                plan_id=pid,
                generation=meta.generation,
                expected_revision=None,
                ownership_version=None,
                orchestrator_token=None,
                attempt_id=a_rec.committed["attempt_id"],
                attempt_token="wrong-token",
                attempt_version=a_rec.committed["version"],
                definition_version=a_rec.committed["definition_version"],
                payload=FrozenDict({"origin_worker": "worker-a", "relay": None, "observed_activity": "hb"}),
            )
            with self.assertRaises(DomainError) as ctx:
                f.service._run_write(lambda db: attempts.report_activity(db, bad_cmd))
            self.assertEqual(ctx.exception.code, "forbidden")

    def test_install_holds_unchanged_skips_load_and_material_uses_graph(self):
        with make_service() as f:
            p = f.create(steps=(step("a"), step("b", dependencies=("a",))))
            pid = p.current_metadata.plan_id
            ws = f.register(workspace("/synthetic/holds-lean/a", 7011), p)
            a_rec = f.service.execute(
                f.command("assign_step", {"step_id": "a", "assignee": "worker-a", "context": context(ws)}, receipt=p)
            )
            meta = p.current_metadata
            s_rec = f.service.execute(
                CommandEnvelope(
                    kind="start_step",
                    epoch=meta.epoch,
                    key="h-start",
                    actor="worker-a",
                    plan_id=pid,
                    generation=meta.generation,
                    expected_revision=None,
                    ownership_version=None,
                    orchestrator_token=None,
                    attempt_id=a_rec.committed["attempt_id"],
                    attempt_token=a_rec.private.attempt_token,
                    attempt_version=a_rec.committed["version"],
                    definition_version=a_rec.committed["definition_version"],
                    payload=FrozenDict({"origin_worker": "worker-a", "relay": None, "observed_activity": "start"}),
                )
            )
            cp = checkpoint("passed", artifact_version="v1")
            cp_rec = f.service.execute(
                CommandEnvelope(
                    kind="record_checkpoint",
                    epoch=meta.epoch,
                    key="h-cp",
                    actor="worker-a",
                    plan_id=pid,
                    generation=meta.generation,
                    expected_revision=None,
                    ownership_version=None,
                    orchestrator_token=None,
                    attempt_id=s_rec.committed["attempt_id"],
                    attempt_token=a_rec.private.attempt_token,
                    attempt_version=s_rec.committed["version"],
                    definition_version=s_rec.committed["definition_version"],
                    payload=FrozenDict({"checkpoint": cp}),
                )
            )
            with (
                mock.patch.object(plans, "project_plan", side_effect=AssertionError("must not call project_plan")),
                mock.patch.object(plans, "_load_plan", side_effect=AssertionError("unchanged must not load plan")),
            ):
                f.service._run_write(
                    lambda db: checkpoints.install_holds(db, pid, cp_rec.committed["checkpoint_id"], cp.reassessment)
                )

    def test_write_enforces_max_file_bytes_and_max_page_bytes_envelope_limits(self):
        with make_service() as f:
            p = f.create(steps=(step("a"), step("b")))
            pid = p.current_metadata.plan_id
            view = f.service.read_plan(pid)
            snap_size = len(plans.canonical_bytes(view.legacy_snapshot))
            view_size = len(plans.canonical_bytes(view))
            self.assertGreater(view_size, snap_size)

            # MAX_FILE_BYTES below snapshot size rejects write cleanly
            with mock.patch.object(plans, "MAX_FILE_BYTES", snap_size - 1):
                with self.assertRaises(DomainError) as ctx:
                    f.service.execute(
                        f.command(
                            "revise_plan",
                            {
                                "draft": dataclasses.replace(view.draft, facts=("new fact",)),
                                "reason": "exceeds file limit",
                                "authorization_change": None,
                                "retire_steps": (),
                            },
                            receipt=p,
                        )
                    )
                self.assertEqual(ctx.exception.code, "limit_exceeded")
            self.assertEqual(f.service.read_plan(pid).metadata.revision, 1)

            # MAX_PAGE_BYTES between snapshot size and PlanView size STILL rejects write cleanly
            with mock.patch.object(plans, "MAX_PAGE_BYTES", snap_size + 100):
                with self.assertRaises(DomainError) as ctx:
                    f.service.execute(
                        f.command(
                            "revise_plan",
                            {
                                "draft": dataclasses.replace(view.draft, facts=("new fact",)),
                                "reason": "exceeds page envelope limit",
                                "authorization_change": None,
                                "retire_steps": (),
                            },
                            receipt=p,
                        )
                    )
                self.assertEqual(ctx.exception.code, "limit_exceeded")
            self.assertEqual(f.service.read_plan(pid).metadata.revision, 1)

    def test_commit_projection_and_resolve_logical_preserve_transition_validation(self):
        with make_service() as f:
            p = f.create(steps=(step("a"), step("b")))
            pid = p.current_metadata.plan_id
            ws = f.register(workspace("/synthetic/trans/a", 7012), p)
            a_rec = f.service.execute(
                f.command("assign_step", {"step_id": "a", "assignee": "worker-a", "context": context(ws)}, receipt=p)
            )
            meta = p.current_metadata
            f.service.execute(
                CommandEnvelope(
                    kind="start_step",
                    epoch=meta.epoch,
                    key="tr-start",
                    actor="worker-a",
                    plan_id=pid,
                    generation=meta.generation,
                    expected_revision=None,
                    ownership_version=None,
                    orchestrator_token=None,
                    attempt_id=a_rec.committed["attempt_id"],
                    attempt_token=a_rec.private.attempt_token,
                    attempt_version=a_rec.committed["version"],
                    definition_version=a_rec.committed["definition_version"],
                    payload=FrozenDict({"origin_worker": "worker-a", "relay": None, "observed_activity": "started"}),
                )
            )

            # Direct illegal in-progress -> retired without cancelling fails _commit_projection
            def illegal_retire(db):
                plan = plans._load_plan(db, pid)
                prev = plans._snapshot_proposal(plan)
                step_a = next(s for s in plan.steps if s.step_id == "a")
                step_a.state = "retired"
                step_a.retired_reason = "direct illegal retire"
                db.execute(
                    "UPDATE steps SET state='retired', payload=? WHERE plan_id=? AND step_id='a'",
                    (plans._step_payload(step_a), pid),
                )
                plans._commit_projection(db, pid, prev)

            with self.assertRaises(DomainError) as ctx:
                f.service._run_write(illegal_retire)
            self.assertEqual(ctx.exception.code, "invalid")
            self.assertEqual(f.service.read_plan(pid).legacy_snapshot["steps"][0]["status"], "in-progress")

            # Sweeping stale and retiring via resolve_attempt(release, next_step_state="retired") succeeds via both transitions
            f.clock.advance(1000)
            f.service.execute(f.command("sweep_stale", {}, receipt=p))
            stale_a = f.store.read(lambda db: plans._attempt_view(
                db.execute(
                    "SELECT attempt_id,step_id,assignee,state,version,definition_version,started_at,payload "
                    "FROM attempts WHERE attempt_id=?",
                    (a_rec.committed["attempt_id"],),
                ).fetchone()
            ))
            f.service.execute(
                dataclasses.replace(
                    f.command(
                        "resolve_attempt",
                        {
                            "resolution": "release",
                            "reason": "retire stale work",
                            "next_step_state": "retired",
                            "stopped_resource_ids": (ws,),
                            "replacement_assignee": None,
                            "replacement_context": None,
                            "attached_context": None,
                        },
                        receipt=p,
                    ),
                    attempt_id=stale_a.attempt_id,
                    attempt_version=stale_a.version,
                    definition_version=stale_a.definition_version,
                )
            )
            after = f.service.read_plan(pid)
            self.assertEqual(after.legacy_snapshot["steps"][0]["status"], "retired")


if __name__ == "__main__":
    unittest.main()
