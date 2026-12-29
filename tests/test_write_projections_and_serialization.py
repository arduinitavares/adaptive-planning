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

    def test_canonical_bytes_non_string_dict_key_order_and_nested_parity(self):
        # Integer keys sort lexicographically after str() conversion ("10" < "2"), matching string-keyed JSON.
        nested_int = {"revisions": {2: "rev-two", 10: "rev-ten"}, "items": [{2: "b", 10: "a"}]}
        nested_str = {"revisions": {"2": "rev-two", "10": "rev-ten"}, "items": [{"2": "b", "10": "a"}]}
        actual_bytes = plans.canonical_bytes(nested_int)
        expected_bytes = plans.canonical_bytes(nested_str)
        self.assertEqual(actual_bytes, expected_bytes)
        self.assertEqual(actual_bytes, _reference_canonical_bytes(nested_int))
        self.assertLess(actual_bytes.index(b'"10"'), actual_bytes.index(b'"2"'))

        # Verify bool, None, float, tuple, mixed, and FrozenDict/MappingProxyType non-string keys.
        samples = (
            {2: "two", 10: "ten"},
            {True: "t", False: "f", None: "n"},
            {"nested": {True: "t", False: "f", None: "n", 2: "two", 10: "ten"}},
            {"mixed": {2: "int-two", "10": "str-ten", 1: "int-one", "a": "alpha"}},
            {"tuple_and_int": {(1, 2): "pair", 10: "ten", 2: "two"}},
            {"floats": {1.5: "one-half", 10.0: "ten"}},
            {"frozen": FrozenDict({2: "two", 10: "ten"})},
            {"proxy": py_types.MappingProxyType({2: "two", 10: "ten", None: "nil"})},
        )
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertEqual(plans.to_jsonable(sample), _reference_to_jsonable(sample))
                self.assertEqual(plans.canonical_bytes(sample), _reference_canonical_bytes(sample))

    def test_differential_parity_across_all_23_command_kinds_and_unicode(self):
        # Verify parse_command, vars(), to_jsonable, and canonical_bytes across every CommandKind.
        u = "🧪日本語é\"\\\n\t\x01"
        doc_raw = {"path": f"docs/{u}.md", "branch": "main", "commit": "a" * 40, "version": "v1", "task_id": "s1"}
        art_raw = {"kind": "code", "identity": f"art-{u}", "version": "v1", "digest": "sha256:abc", "summary": f"sum {u}"}
        ev_raw = {
            "summary": f"ev {u}",
            "artifact": art_raw,
            "workspace_id": "ws-1",
            "check": f"check {u}",
            "result": "passed",
            "limitations": [f"lim {u}"],
            "blockers": [],
        }
        claim_raw = {
            "host_id": "host-1",
            "kind": "workspace",
            "device": 7,
            "inode": 42,
            "canonical_path": f"/tmp/{u}",
            "case_insensitive": False,
            "repository_id": None,
            "external_identity": None,
        }
        ctx_raw = {
            "kind": "non-repository",
            "repository_id": None,
            "workspace_id": "ws-1",
            "repository_exclusive": False,
            "external_ids": ["ext-1"],
            "writes": True,
            "checked_base": "abc123",
        }
        ctx_claims_raw = {
            "kind": "non-repository",
            "repository_claim": None,
            "workspace_claim": claim_raw,
            "repository_exclusive": False,
            "external_claims": [],
            "writes": True,
            "checked_base": "abc123",
        }
        draft_raw = {
            "objective": f"Obj {u}",
            "acceptance_criteria": [f"ac {u}"],
            "constraints": [f"con {u}"],
            "facts": [f"fact {u}"],
            "assumptions": [f"assump {u}"],
            "next_check": f"chk {u}",
            "authorization": {
                "mode": "complete-task",
                "interval": "",
                "since_revision": 0,
                "note": f"note {u}",
                "baseline": [],
                "claimed": None,
            },
            "steps": [{
                "step_id": "s1",
                "title": f"Step {u}",
                "dependencies": [],
                "completion_check": f"Check {u}",
                "document": doc_raw,
                "definition_version": "dv1",
                "review_required": False,
                "final_gate": False,
            }],
            "documents": [doc_raw],
            "workspace_refs": ["ws-1"],
            "workflow": {"k": u},
            "horizon": 10,
            "stop_reason": None,
            "block_reason": None,
        }
        reassess_raw = {
            "summary": f"reassess {u}",
            "facts": [f"f {u}"],
            "assumptions": [f"a {u}"],
            "disposition": "unchanged",
            "reason": f"reason {u}",
            "affected_steps": [],
            "unbounded": False,
            "proposed_draft": None,
        }
        cp_raw = {
            "outcome": "passed",
            "check": f"check {u}",
            "evidence": [ev_raw],
            "reassessment": reassess_raw,
            "origin_worker": "worker-1",
            "relay": None,
            "artifact": art_raw,
        }
        base_bootstrap = {
            "epoch": "ep-1", "key": "k-1", "actor": "orch", "plan_id": None, "generation": None,
            "expected_revision": None, "ownership_version": None, "orchestrator_token": None,
            "attempt_id": None, "attempt_token": None, "attempt_version": None, "definition_version": None,
        }
        base_orch = {
            "epoch": "ep-1", "key": "k-1", "actor": "orch", "plan_id": "p-1", "generation": "g-1",
            "expected_revision": 1, "ownership_version": 1, "orchestrator_token": "tok-orch",
            "attempt_id": None, "attempt_token": None, "attempt_version": None, "definition_version": None,
        }
        base_worker = {
            "epoch": "ep-1", "key": "k-1", "actor": "worker-1", "plan_id": "p-1", "generation": "g-1",
            "expected_revision": None, "ownership_version": None, "orchestrator_token": None,
            "attempt_id": "a-1", "attempt_token": "tok-att", "attempt_version": 1, "definition_version": "dv1",
        }
        commands_raw = {
            "create_plan": {**base_bootstrap, "kind": "create_plan", "payload": {
                "creation_id": "cid-1", "draft": draft_raw, "new_plan_intent": f"intent {u}",
            }},
            "import_plan": {**base_bootstrap, "kind": "import_plan", "payload": {
                "host_id": "host-1", "source_directory_id": "ws-1", "source_directory_claim": None,
                "original_task_id": "t-1", "original_snapshot": {"schemaVersion": 2, "note": u, "n": [1, 2.5, True, None]},
                "provenance": doc_raw, "writers_stopped": "stopped", "known_contexts": {"s1": ctx_claims_raw},
            }},
            "takeover": {**base_bootstrap, "kind": "takeover", "plan_id": "p-1", "generation": "g-1", "payload": {
                "expected_ownership_version": 1, "reason": f"takeover {u}",
            }},
            "revise_plan": {**base_orch, "kind": "revise_plan", "payload": {
                "draft": {**draft_raw, "roadmap": [{"stage_id": "st1", "title": f"St {u}", "dependencies": ["s1"], "condition": f"cond {u}"}]},
                "reason": f"rev {u}",
                "authorization_change": {"mode": "complete-task", "note": f"renew {u}"},
                "retire_steps": [{"step_id": "s1", "reason": f"ret {u}"}],
            }},
            "register_resource": {**base_orch, "kind": "register_resource", "payload": {"claim": claim_raw}},
            "reconcile_resources": {**base_orch, "kind": "reconcile_resources", "payload": {
                "resource_ids": ["ws-1"], "canonical_claim": claim_raw, "reason": f"rec {u}",
                "device_correction": {"expected_identity_digest": "a" * 64, "evidence": ev_raw},
            }},
            "invalidate_result": {**base_orch, "kind": "invalidate_result", "payload": {
                "step_id": "s1", "result_version": "rv-1", "reason": f"inv {u}", "evidence": [ev_raw],
            }},
            "resolve_invalidation": {**base_orch, "kind": "resolve_invalidation", "payload": {
                "invalidation_id": "inv-1", "affected_step_id": "s1", "disposition": "revalidated",
                "corrective_step_id": None, "corrected_result_version": "rv-1",
                "evidence": [ev_raw], "reason": f"res {u}",
            }},
            "assign_step": {**base_orch, "kind": "assign_step", "payload": {
                "step_id": "s1", "assignee": "worker-1", "context": ctx_raw,
            }},
            "bind_availability": {**base_orch, "kind": "bind_availability", "attempt_id": "a-1", "attempt_version": 1, "definition_version": "dv1", "payload": {
                "bindings": [{
                    "prerequisite": "s0", "result_version": "rv-0", "method": "ancestor",
                    "checked_base": "abc123", "artifact_digest": None, "evidence": ev_raw,
                }],
                "checked_base": "abc123",
            }},
            "start_step": {**base_worker, "kind": "start_step", "payload": {
                "origin_worker": "worker-1", "relay": None, "observed_activity": f"start {u}",
            }},
            "report_activity": {**base_worker, "kind": "report_activity", "payload": {
                "origin_worker": "worker-1", "relay": None, "observed_activity": f"hb {u}",
            }},
            "record_checkpoint": {**base_worker, "kind": "record_checkpoint", "payload": {"checkpoint": cp_raw}},
            "resolve_reassessment": {**base_orch, "kind": "resolve_reassessment", "payload": {
                "checkpoint_id": "1", "decision": "apply", "reason": f"apply {u}",
                "draft": draft_raw, "affected_steps": ["s1"], "unbounded": False,
            }},
            "reopen_attempt": {**base_orch, "kind": "reopen_attempt", "attempt_id": "a-1", "attempt_version": 1, "definition_version": "dv1", "payload": {
                "reason": f"reopen {u}",
            }},
            "sweep_stale": {**base_orch, "kind": "sweep_stale", "payload": {}},
            "record_review": {**base_orch, "kind": "record_review", "payload": {
                "step_id": "s1", "review": {
                    "reviewer": "rev-1", "artifact": art_raw, "verdict": "passed",
                    "findings": [f"find {u}"], "evidence": [ev_raw], "verification_use_id": None,
                },
            }},
            "accept_step": {**base_orch, "kind": "accept_step", "attempt_id": "a-1", "attempt_version": 1, "definition_version": "dv1", "payload": {
                "step_id": "s1", "artifact": art_raw, "stopped_resource_ids": ["ws-1"], "stopped_reason": f"stop {u}",
            }},
            "resolve_attempt": {**base_orch, "kind": "resolve_attempt", "attempt_id": "a-1", "attempt_version": 1, "definition_version": "dv1", "payload": {
                "resolution": "replace", "reason": f"repl {u}", "next_step_state": "pending",
                "stopped_resource_ids": ["ws-1"], "replacement_assignee": "worker-2",
                "replacement_context": ctx_raw, "attached_context": None,
            }},
            "reserve_verification": {**base_orch, "kind": "reserve_verification", "payload": {
                "step_id": "s1", "verifier": "ver-1", "context": ctx_raw,
                "handoff_from": None, "stopped_reason": None,
            }},
            "release_resource_use": {**base_orch, "kind": "release_resource_use", "payload": {
                "use_id": "u-1", "resource_ids": ["ws-1"], "reason": f"rel {u}", "stopped": True,
            }},
            "append_late_evidence": {**base_orch, "kind": "append_late_evidence", "attempt_id": "a-1", "attempt_version": 1, "definition_version": "dv1", "payload": {
                "origin_attempt_id": "a-1", "evidence": [ev_raw], "stopped_resource_ids": ["ws-1"], "reason": f"late {u}",
            }},
            "resolve_store_hold": {**base_orch, "kind": "resolve_store_hold", "payload": {
                "backup_cutoff": "2026-10-06T12:00:00+00:00",
                "inventory_complete": True,
                "absent_work_inventory": [{
                    "work_id": "w-1", "actor": "a", "state": "stopped",
                    "resource_ids": ["ws-1"], "resource_claims": [claim_raw], "evidence": [ev_raw],
                }],
                "resource_resolutions": [{
                    "use_id": None, "absent_work_id": "w-1", "resource_ids": ["ws-1"],
                    "resolution": "stopped", "reason": f"res {u}",
                }],
                "reason": f"hold {u}",
            }},
        }
        self.assertEqual(set(commands_raw.keys()), types._ALL_KINDS)
        self.assertEqual(len(commands_raw), 23)
        for kind, raw in commands_raw.items():
            with self.subTest(kind=kind):
                parsed = types.parse_command(raw)
                self.assertEqual(parsed.kind, kind)
                self.assertIsInstance(parsed.payload, FrozenDict)
                self.assertIn("kind", vars(parsed))
                self.assertEqual(plans.to_jsonable(parsed), _reference_to_jsonable(parsed))
                self.assertEqual(plans.canonical_bytes(parsed), _reference_canonical_bytes(parsed))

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

    def test_write_exact_max_page_bytes_boundary_and_multibyte_unicode_envelope(self):
        # Verify exact MAX_PAGE_BYTES boundary (size vs size-1) and multi-byte/escaped Unicode
        # where legacy_snapshot <= MAX_FILE_BYTES while PlanView exceeds MAX_PAGE_BYTES.
        with make_service() as f:
            weird = "🧪日本語é\"\\\n\t\x01" * 20
            steps_unicode = tuple(
                dataclasses.replace(
                    step(f"s{i}"), title=f"Step {i} {weird}", completion_check=f"Check {i} {weird}",
                )
                for i in range(6)
            )
            p = f.create(steps=steps_unicode)
            pid = p.current_metadata.plan_id

            # Probe the exact canonical PlanView size produced by a revise_plan with multi-byte + escaped chars.
            base_view = f.service.read_plan(pid)
            next_draft = dataclasses.replace(
                base_view.draft,
                next_check=f"Updated {weird}",
                facts=(f"fact {weird}",),
            )
            # First run in a separate service to measure the exact committed PlanView size deterministically.
            with make_service() as probe:
                pp = probe.create(steps=steps_unicode)
                ppid = pp.current_metadata.plan_id
                pv0 = probe.service.read_plan(ppid)
                probe.service.execute(
                    probe.command(
                        "revise_plan",
                        {
                            "draft": dataclasses.replace(
                                pv0.draft, next_check=f"Updated {weird}", facts=(f"fact {weird}",),
                            ),
                            "reason": f"probe {weird}",
                            "authorization_change": None,
                            "retire_steps": (),
                        },
                        receipt=pp,
                    )
                )
                probe_view = probe.service.read_plan(ppid)
                exact_view_size = len(plans.canonical_bytes(probe_view))
                exact_snap_size = len(plans.canonical_bytes(probe_view.legacy_snapshot))
                self.assertGreater(exact_view_size, exact_snap_size * 2)

            # At MAX_PAGE_BYTES == exact_view_size - 1, write MUST reject atomically with limit_exceeded.
            with mock.patch.object(plans, "MAX_PAGE_BYTES", exact_view_size - 1):
                with self.assertRaises(DomainError) as ctx:
                    f.service.execute(
                        f.command(
                            "revise_plan",
                            {
                                "draft": next_draft,
                                "reason": f"probe {weird}",
                                "authorization_change": None,
                                "retire_steps": (),
                            },
                            receipt=p,
                        )
                    )
                self.assertEqual(ctx.exception.code, "limit_exceeded")
            self.assertEqual(f.service.read_plan(pid).metadata.revision, 1)

            # At MAX_PAGE_BYTES == exact_view_size, write MUST succeed and remain readable.
            with mock.patch.object(plans, "MAX_PAGE_BYTES", exact_view_size):
                rec = f.service.execute(
                    f.command(
                        "revise_plan",
                        {
                            "draft": next_draft,
                            "reason": f"probe {weird}",
                            "authorization_change": None,
                            "retire_steps": (),
                        },
                        receipt=p,
                    )
                )
            self.assertEqual(rec.current_metadata.revision, 2)
            final_view = f.service.read_plan(pid)
            self.assertEqual(len(plans.canonical_bytes(final_view)), exact_view_size)

        # Realistic 10 MB boundary with multi-byte Unicode: ~4 MB snapshot stays well under MAX_FILE_BYTES (10 MB),
        # while PlanView (draft + legacy_snapshot + legacy_publication ≈ 12 MB) exceeds real MAX_PAGE_BYTES (10 MB).
        with make_service() as f:
            emoji_chunk = "🧪" * 8000  # 32,000 UTF-8 bytes per step
            big_steps = tuple(
                dataclasses.replace(step(f"u{i}"), title=f"t{i}", completion_check=emoji_chunk)
                for i in range(125)
            )  # ~4.0 MB draft/snapshot -> ~12 MB PlanView
            with self.assertRaises(DomainError) as ctx:
                f.create(steps=big_steps, creation_id="unicode-10mb-boundary")
            self.assertEqual(ctx.exception.code, "limit_exceeded")
            self.assertEqual(f.service.list_plans(include_terminal=True), ())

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

    def test_direct_invalid_draft_mutations_roll_back_atomically_and_stay_readable(self):
        with make_service() as f:
            def table_counts():
                return f.store.read(lambda db: {
                    table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    for table in ("plans", "steps", "events", "requests", "creation_ids", "holds")
                })

            # (a) Direct create_plan with horizon=-1 fails atomically and leaves no unreadable plan
            before_create = table_counts()
            bad_create_draft = dataclasses.replace(draft(), objective="Bad horizon plan", horizon=-1)
            bad_create_cmd = CommandEnvelope(
                kind="create_plan",
                epoch=f.epoch,
                key="direct-bad-create",
                actor="orchestrator",
                plan_id=None,
                generation=None,
                expected_revision=None,
                ownership_version=None,
                orchestrator_token=None,
                attempt_id=None,
                attempt_token=None,
                attempt_version=None,
                definition_version=None,
                payload=FrozenDict({
                    "creation_id": "bad-create-horizon",
                    "draft": bad_create_draft,
                    "new_plan_intent": "test",
                }),
            )
            with self.assertRaises(DomainError) as ctx:
                f.service.execute(bad_create_cmd)
            self.assertEqual(ctx.exception.code, "invalid")
            self.assertEqual(table_counts(), before_create)
            self.assertEqual(f.service.list_plans(include_terminal=True), ())

            # Create a valid plan to exercise revise_plan and reassessment paths
            p = f.create(steps=(step("a"), step("b", dependencies=("a",))))
            pid = p.current_metadata.plan_id
            prior_view = f.service.read_plan(pid)
            before_revise = table_counts()

            # (b) Direct revise_plan with nonexistent roadmap dependency fails atomically
            bad_roadmap = (RoadmapStage("stage-x", "Invalid stage", ("nonexistent-step",), "Never"),)
            bad_revise_draft = dataclasses.replace(prior_view.draft, roadmap=bad_roadmap)
            bad_revise_cmd = CommandEnvelope(
                kind="revise_plan",
                epoch=prior_view.metadata.epoch,
                key="direct-bad-revise-roadmap",
                actor="orchestrator",
                plan_id=pid,
                generation=prior_view.metadata.generation,
                expected_revision=prior_view.metadata.revision,
                ownership_version=prior_view.metadata.ownership_version,
                orchestrator_token=p.private.orchestrator_token,
                attempt_id=None,
                attempt_token=None,
                attempt_version=None,
                definition_version=None,
                payload=FrozenDict({
                    "draft": bad_revise_draft,
                    "reason": "Direct invalid roadmap",
                    "authorization_change": None,
                    "retire_steps": (),
                }),
            )
            with self.assertRaises(DomainError) as ctx:
                f.service.execute(bad_revise_cmd)
            self.assertEqual(ctx.exception.code, "invalid")
            self.assertEqual(table_counts(), before_revise)
            self.assertEqual(f.service.read_plan(pid), prior_view)
            self.assertEqual(len(f.service.list_plans()), 1)

            # (c) Reassessment with invalid proposed_draft (on checkpoint publication AND on resolve_reassessment apply)
            ws = f.register(workspace("/synthetic/bad-draft-reassess/a", 7020), p)
            a_rec = f.service.execute(
                f.command("assign_step", {"step_id": "a", "assignee": "worker-a", "context": context(ws)}, receipt=p)
            )
            meta = a_rec.current_metadata
            s_rec = f.service.execute(
                CommandEnvelope(
                    kind="start_step",
                    epoch=meta.epoch,
                    key="bad-draft-start",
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
            before_cp = table_counts()
            prior_before_cp = f.service.read_plan(pid)
            bad_proposed_cp = dataclasses.replace(
                checkpoint("passed", affected=("b",), artifact_version="v-bad-cp"),
                reassessment=Reassessment(
                    summary="Invalid proposed draft",
                    facts=("f1",),
                    assumptions=("a1",),
                    disposition="material",
                    reason="Bad draft proposal",
                    affected_steps=("b",),
                    unbounded=False,
                    proposed_draft=dataclasses.replace(prior_before_cp.draft, horizon=-1),
                ),
            )
            bad_cp_cmd = CommandEnvelope(
                kind="record_checkpoint",
                epoch=meta.epoch,
                key="direct-bad-cp-proposed-draft",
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
                payload=FrozenDict({"checkpoint": bad_proposed_cp}),
            )
            with self.assertRaises(DomainError) as ctx:
                f.service.execute(bad_cp_cmd)
            self.assertEqual(ctx.exception.code, "invalid")
            self.assertEqual(table_counts(), before_cp)
            self.assertEqual(f.service.read_plan(pid), prior_before_cp)

            # Submit a valid material checkpoint, then try resolve_reassessment(decision="apply") with invalid drafts
            good_cp = checkpoint("passed", affected=("b",), artifact_version="v-good-cp")
            cp_rec = f.service.execute(
                CommandEnvelope(
                    kind="record_checkpoint",
                    epoch=meta.epoch,
                    key="good-material-cp",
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
                    payload=FrozenDict({"checkpoint": good_cp}),
                )
            )
            prior_before_resolve = f.service.read_plan(pid)
            before_resolve = table_counts()
            for label, bad_draft in (
                ("negative-horizon", dataclasses.replace(prior_before_resolve.draft, horizon=-1)),
                ("bad-roadmap-dep", dataclasses.replace(prior_before_resolve.draft, roadmap=bad_roadmap)),
            ):
                with self.subTest(label=label):
                    bad_resolve_cmd = CommandEnvelope(
                        kind="resolve_reassessment",
                        epoch=prior_before_resolve.metadata.epoch,
                        key=f"direct-bad-resolve-{label}",
                        actor="orchestrator",
                        plan_id=pid,
                        generation=prior_before_resolve.metadata.generation,
                        expected_revision=prior_before_resolve.metadata.revision,
                        ownership_version=prior_before_resolve.metadata.ownership_version,
                        orchestrator_token=p.private.orchestrator_token,
                        attempt_id=None,
                        attempt_token=None,
                        attempt_version=None,
                        definition_version=None,
                        payload=FrozenDict({
                            "checkpoint_id": cp_rec.committed["checkpoint_id"],
                            "decision": "apply",
                            "reason": "Apply invalid reassessment draft",
                            "draft": bad_draft,
                            "affected_steps": (),
                            "unbounded": False,
                        }),
                    )
                    with self.assertRaises(DomainError) as ctx:
                        f.service.execute(bad_resolve_cmd)
                    self.assertEqual(ctx.exception.code, "invalid")
                    self.assertEqual(table_counts(), before_resolve)
                    self.assertEqual(f.service.read_plan(pid), prior_before_resolve)
                    self.assertEqual(len(f.service.list_plans()), 1)

    def test_legacy_publication_is_deeply_detached_from_legacy_snapshot(self):
        with make_service() as f:
            p = f.create(steps=(step("a"), step("b", dependencies=("a",))))
            pid = p.current_metadata.plan_id
            ws = f.register(workspace("/synthetic/detach/a", 7021), p)
            a_rec = f.service.execute(
                f.command("assign_step", {"step_id": "a", "assignee": "worker-a", "context": context(ws)}, receipt=p)
            )
            meta = a_rec.current_metadata
            s_rec = f.service.execute(
                CommandEnvelope(
                    kind="start_step",
                    epoch=meta.epoch,
                    key="detach-start",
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
            cp_rec = f.service.execute(
                CommandEnvelope(
                    kind="record_checkpoint",
                    epoch=meta.epoch,
                    key="detach-cp",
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
                    payload=FrozenDict({"checkpoint": checkpoint("passed", artifact_version="v-det")}),
                )
            )
            f.service.execute(
                dataclasses.replace(
                    f.command(
                        "accept_step",
                        {
                            "step_id": "a",
                            "artifact": ArtifactRef("code", "synthetic-artifact", "v-det", None, "Synthetic artifact output"),
                            "stopped_resource_ids": (ws,),
                            "stopped_reason": "done",
                        },
                        receipt=p,
                    ),
                    attempt_id=cp_rec.committed["attempt_id"],
                    attempt_version=cp_rec.committed["version"],
                    definition_version=cp_rec.committed["definition_version"],
                )
            )

            view = f.service.read_plan(pid)
            self.assertIsNotNone(view.legacy_publication)
            self.assertEqual(view.legacy_publication, view.legacy_snapshot)
            self.assertIsNot(view.legacy_publication, view.legacy_snapshot)
            self.assertEqual(plans.canonical_bytes(view.legacy_publication), plans.canonical_bytes(view.legacy_snapshot))

            expected_evidence = list(view.legacy_publication["steps"][0]["evidence"])
            expected_deps = list(view.legacy_publication["steps"][1]["dependsOn"])
            expected_baseline = list(view.legacy_publication["scope"]["baseline"])
            expected_summary = view.legacy_publication["history"][0]["summary"]
            self.assertTrue(expected_evidence)

            # Mutate nested structures on legacy_snapshot and confirm legacy_publication is untouched
            view.legacy_snapshot["steps"][0]["evidence"].append("tampered-evidence")
            view.legacy_snapshot["steps"][1]["dependsOn"].append("tampered-dep")
            view.legacy_snapshot["scope"]["baseline"].append("tampered-base")
            view.legacy_snapshot["history"][0]["summary"] = "tampered-summary"

            self.assertEqual(view.legacy_publication["steps"][0]["evidence"], expected_evidence)
            self.assertEqual(view.legacy_publication["steps"][1]["dependsOn"], expected_deps)
            self.assertEqual(view.legacy_publication["scope"]["baseline"], expected_baseline)
            self.assertEqual(view.legacy_publication["history"][0]["summary"], expected_summary)

    def test_non_draft_mutations_still_skip_plan_draft_deserialization(self):
        with make_service() as f:
            p = f.create(steps=(step("a"), step("b")))
            pid = p.current_metadata.plan_id
            ws = f.register(workspace("/synthetic/nodraft/a", 7022), p)
            cur_meta = f.service.read_plan(pid).metadata

            with mock.patch.object(plans._Plan, "draft", side_effect=AssertionError("non-draft write called Plan.draft")):
                a_rec = f.service.execute(
                    CommandEnvelope(
                        kind="assign_step",
                        epoch=cur_meta.epoch,
                        key="nd-assign",
                        actor="orchestrator",
                        plan_id=pid,
                        generation=cur_meta.generation,
                        expected_revision=cur_meta.revision,
                        ownership_version=cur_meta.ownership_version,
                        orchestrator_token=p.private.orchestrator_token,
                        attempt_id=None,
                        attempt_token=None,
                        attempt_version=None,
                        definition_version=None,
                        payload=FrozenDict({"step_id": "a", "assignee": "worker-a", "context": context(ws)}),
                    )
                )
                s_rec = f.service.execute(
                    CommandEnvelope(
                        kind="start_step",
                        epoch=cur_meta.epoch,
                        key="nd-start",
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
                hb_rec = f.service.execute(
                    CommandEnvelope(
                        kind="report_activity",
                        epoch=cur_meta.epoch,
                        key="nd-hb",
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
                cp_rec = f.service.execute(
                    CommandEnvelope(
                        kind="record_checkpoint",
                        epoch=cur_meta.epoch,
                        key="nd-cp",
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
                        payload=FrozenDict({"checkpoint": checkpoint("passed", artifact_version="v-nd")}),
                    )
                )
                acc_rec = f.service.execute(
                    CommandEnvelope(
                        kind="accept_step",
                        epoch=cur_meta.epoch,
                        key="nd-accept",
                        actor="orchestrator",
                        plan_id=pid,
                        generation=cur_meta.generation,
                        expected_revision=cp_rec.current_metadata.revision,
                        ownership_version=cp_rec.current_metadata.ownership_version,
                        orchestrator_token=p.private.orchestrator_token,
                        attempt_id=cp_rec.committed["attempt_id"],
                        attempt_token=None,
                        attempt_version=cp_rec.committed["version"],
                        definition_version=cp_rec.committed["definition_version"],
                        payload=FrozenDict({
                            "step_id": "a",
                            "artifact": ArtifactRef("code", "synthetic-artifact", "v-nd", None, "Synthetic artifact output"),
                            "stopped_resource_ids": (ws,),
                            "stopped_reason": "done",
                        }),
                    )
                )
                arch = f.service.manage_plan(
                    "archive",
                    {
                        "plan_id": pid,
                        "epoch": acc_rec.current_metadata.epoch,
                        "generation": acc_rec.current_metadata.generation,
                        "revision": acc_rec.current_metadata.revision,
                        "ownership_version": acc_rec.current_metadata.ownership_version,
                        "key": "nd-archive",
                        "orchestrator_token": p.private.orchestrator_token,
                    },
                )
                self.assertTrue(arch["archived"])


if __name__ == "__main__":
    unittest.main()
