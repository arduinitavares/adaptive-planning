from dataclasses import FrozenInstanceError, replace
import json
import unittest

from adaptive_planning.admin import _PUBLIC_DRAFT, _public_event_payload, _public_fields
from adaptive_planning.transport import _public_json
from adaptive_planning.types import DomainError, RoadmapStage, parse_command


_INSPECT = {
    "step_id": "inspect",
    "title": "Inspect the input",
    "dependencies": [],
    "completion_check": "Record the input inventory.",
    "document": None,
    "definition_version": "inspect-v1",
    "review_required": False,
    "final_gate": False,
}

_LEGACY_DRAFT = {
    "objective": "Validate a prototype",
    "acceptance_criteria": ["Record validation and independent review."],
    "constraints": [],
    "facts": [],
    "assumptions": [],
    "next_check": "Inspect the input.",
    "authorization": {
        "mode": "first-step",
        "interval": "initial",
        "since_revision": 1,
        "note": "Inspect the input.",
        "baseline": ["inspect"],
        "claimed": None,
    },
    "steps": [_INSPECT],
    "documents": [],
    "workspace_refs": [],
    "workflow": None,
    "horizon": 1,
    "stop_reason": None,
    "block_reason": None,
}


def _stage(stage_id, *dependencies):
    return {
        "stage_id": stage_id,
        "title": f"Prepare {stage_id}",
        "dependencies": list(dependencies),
        "condition": "The required input is available.",
    }


def _parse(kind, **payload):
    command = {"kind": kind, "epoch": "synthetic", "key": "request", "actor": "planner", "payload": payload}
    return parse_command(command).payload


def _create(draft):
    return _parse("create_plan", creation_id="plan", draft=draft, new_plan_intent=None)["draft"]


def _checkpoint(draft):
    return {
        "outcome": "blocked",
        "check": "Inspect the input.",
        "evidence": [],
        "reassessment": {
            "summary": "An input is missing.",
            "facts": [],
            "assumptions": [],
            "disposition": "material",
            "reason": "Recover the missing input before building.",
            "affected_steps": ["inspect"],
            "unbounded": False,
            "proposed_draft": draft,
        },
        "origin_worker": "inspector",
        "relay": None,
        "artifact": None,
    }


class RoadmapContractTests(unittest.TestCase):
    def test_legacy_wire_shape_and_explicit_revision_clear(self):
        legacy = _create(_LEGACY_DRAFT)
        self.assertIsNone(legacy.roadmap)
        self.assertEqual(_public_json(legacy), _LEGACY_DRAFT)
        self.assertEqual(_public_fields(_LEGACY_DRAFT, _PUBLIC_DRAFT), _LEGACY_DRAFT)

        wire = {**_LEGACY_DRAFT, "roadmap": []}
        revision = _parse("revise_plan", draft=wire, reason="Clear the outline.", authorization_change=None)
        self.assertEqual(revision["draft"].roadmap, ())
        self.assertEqual(_public_json(revision["draft"]), wire)
        self.assertEqual(_public_fields(wire, _PUBLIC_DRAFT), wire)

    def test_ordered_roadmap_round_trips_as_frozen_dtos(self):
        outline = [_stage("prototype", "inspect"), _stage("validate", "prototype"),
                   _stage("review", "validate", "inspect")]
        wire = {**_LEGACY_DRAFT, "roadmap": outline}
        draft = _create(wire)
        self.assertEqual(draft.roadmap, tuple(
            RoadmapStage(stage["stage_id"], stage["title"], tuple(stage["dependencies"]), stage["condition"])
            for stage in outline
        ))
        self.assertEqual(_create(draft), draft)
        self.assertEqual(_public_json(draft), wire)
        with self.assertRaises(FrozenInstanceError):
            draft.roadmap[0].title = "Changed"
        outline[0]["dependencies"].clear()
        self.assertEqual(draft.roadmap[0].dependencies, ("inspect",))

    def test_promotion_keeps_the_id_and_concrete_dependency(self):
        prototype = {**_INSPECT, "step_id": "prototype", "title": "Build", "dependencies": ["inspect"]}
        wire = {**_LEGACY_DRAFT, "steps": [_INSPECT, prototype], "roadmap": [_stage("validate", "prototype")]}
        revision = _parse("revise_plan", draft=wire, reason="The input is available.", authorization_change=None)
        self.assertEqual(_public_json(revision["draft"]), wire)

    def test_rejects_malformed_shapes_and_field_values(self):
        valid = _stage("prototype", "inspect")
        for roadmap in (None, False, "prototype", valid, [None], [{**valid, "command": "extra"}]):
            with self.subTest(roadmap=roadmap), self.assertRaises(DomainError):
                _create({**_LEGACY_DRAFT, "roadmap": roadmap})
        for field in valid:
            with self.subTest(missing=field), self.assertRaises(DomainError):
                _create({**_LEGACY_DRAFT, "roadmap": [{key: value for key, value in valid.items() if key != field}]})
        for field, values in {
            "stage_id": (12, " ", "x" * 129),
            "title": (False, "\n", "x" * 10001),
            "condition": (None, "", "x" * 10001),
            "dependencies": ("inspect", {"inspect": True}, [True], [" "], ["x" * 129]),
        }.items():
            for value in values:
                with self.subTest(field=field, size=len(value) if isinstance(value, str) else None):
                    with self.assertRaises(DomainError):
                        _create({**_LEGACY_DRAFT, "roadmap": [{**valid, field: value}]})

    def test_enforces_stage_count_and_accepts_inclusive_length_bounds(self):
        stage_id = "x" * 128
        outline = [{**_stage(stage_id), "title": "x" * 10000, "condition": "x" * 10000}]
        outline.extend(_stage(f"stage-{number}", stage_id) for number in range(199))
        self.assertEqual(len(_create({**_LEGACY_DRAFT, "roadmap": outline}).roadmap), 200)
        with self.assertRaises(DomainError) as error:
            _create({**_LEGACY_DRAFT, "roadmap": [*outline, _stage("overflow")]})
        self.assertEqual(error.exception.code, "limit_exceeded")

    def test_rejects_invalid_dependency_graphs(self):
        invalid = {
            "step collision": [_stage("inspect")],
            "duplicate stage": [_stage("a"), _stage("a")],
            "unknown dependency": [_stage("a", "missing")],
            "repeated dependency": [_stage("a", "inspect", "inspect")],
            "forward reference": [_stage("a", "b"), _stage("b")],
            "cycle": [_stage("a", "b"), _stage("b", "a")],
            "self reference": [_stage("a", "a")],
        }
        for case, outline in invalid.items():
            with self.subTest(case=case), self.assertRaises(DomainError):
                _create({**_LEGACY_DRAFT, "roadmap": outline})
        step = {**_INSPECT, "dependencies": ["prototype"]}
        with self.assertRaises(DomainError):
            _create({**_LEGACY_DRAFT, "steps": [step], "roadmap": [_stage("prototype")]})

    def test_python_draft_uses_the_same_validation(self):
        legacy = _create(_LEGACY_DRAFT)
        for stage in (
            RoadmapStage("prototype", "Build", ("missing",), "Input is available."),
            RoadmapStage("prototype", "Build", ("inspect",), " "),
        ):
            with self.subTest(stage=stage), self.assertRaises(DomainError):
                _create(replace(legacy, roadmap=(stage,)))

    def test_reassessment_proposals_and_revisions_share_the_draft_contract(self):
        wire = {**_LEGACY_DRAFT, "roadmap": [_stage("recover", "inspect"), _stage("prototype", "recover")]}
        checkpoint = _parse("record_checkpoint", checkpoint=_checkpoint(wire))["checkpoint"]
        self.assertEqual(_public_json(checkpoint), _checkpoint(wire))
        self.assertEqual(_parse("record_checkpoint", checkpoint=checkpoint)["checkpoint"], checkpoint)
        resolution = dict(checkpoint_id="report", decision="apply", reason="Recover the input.",
                          affected_steps=["inspect"], unbounded=False)
        result = _parse("resolve_reassessment", draft=wire, **resolution)
        self.assertEqual(result["draft"], checkpoint.reassessment.proposed_draft)

        invalid = {**wire, "roadmap": [_stage("recover", "missing")]}
        with self.assertRaises(DomainError):
            _parse("record_checkpoint", checkpoint=_checkpoint(invalid))
        with self.assertRaises(DomainError):
            _parse("resolve_reassessment", draft=invalid, **resolution)

    def test_admin_projects_nested_drafts_with_exact_public_fields(self):
        stage = _stage("prototype", "inspect")
        for outline in ([], [stage]):
            wire = {**_LEGACY_DRAFT, "roadmap": outline}
            raw = {**wire, "roadmap": [{**entry, "internal_note": "Synthetic private data."} for entry in outline]}
            for kind in ("record_checkpoint", "recovery_checkpoint"):
                with self.subTest(kind=kind, outline=outline):
                    event = _public_event_payload(None, {"kind": kind}, json.dumps({"checkpoint": _checkpoint(raw)}))
                    self.assertEqual(event, {"checkpoint": _checkpoint(wire)})
        checkpoint = _checkpoint({**_LEGACY_DRAFT, "roadmap": None})
        event = _public_event_payload(None, {"kind": "record_checkpoint"}, json.dumps({"checkpoint": checkpoint}))
        self.assertEqual(event, {"checkpoint": _checkpoint(_LEGACY_DRAFT)})
