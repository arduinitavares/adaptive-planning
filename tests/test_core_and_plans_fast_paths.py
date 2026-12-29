"""Focused parity and regression tests for Wave-2 Build 17 core & plans fast paths."""
from __future__ import annotations

import copy
import dataclasses
from datetime import datetime, timezone
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock
import uuid

from adaptive_planning import core, plans
from adaptive_planning.core import (
    MAX_FILE_BYTES,
    MAX_HISTORY,
    PlanValidationError,
    prepare_publication,
    validate_published_snapshot,
)
from adaptive_planning.schema import initialize_schema
from adaptive_planning.types import (
    Authorization,
    CommandEnvelope,
    DomainError,
    PlanDraft,
    StepDefinition,
)
import scripts.live_plan as live_plan


def _v2_proposal(
    *,
    num_steps: int = 3,
    status: str = "planning",
    mode: str = "complete-task",
    evidence_count: int = 0,
    evidence_len: int = 16,
) -> dict:
    ev = ["e" * evidence_len for _ in range(evidence_count)]
    steps = [
        {
            "id": f"s{i}",
            "title": f"Step {i}",
            "status": "pending",
            "dependsOn": [],
            "check": f"Check {i}",
            "evidence": list(ev),
        }
        for i in range(num_steps)
    ]
    return {
        "schemaVersion": 2,
        "taskId": "task-fast-path",
        "objective": "Verify fast path parity",
        "status": status,
        "executionMode": mode,
        "nextStepId": "s0" if num_steps and status != "complete" else None,
        "changeSummary": "Initial summary",
        "steps": steps,
    }


def _v1_snapshot(
    *,
    num_steps: int = 3,
    status: str = "planning",
    mode: str = "complete-task",
    evidence_count: int = 0,
    evidence_len: int = 16,
) -> dict:
    prop = _v2_proposal(
        num_steps=num_steps,
        status=status,
        mode=mode,
        evidence_count=evidence_count,
        evidence_len=evidence_len,
    )
    prop["schemaVersion"] = 1
    ts = "2026-10-06T12:00:00+00:00"
    return {
        **prop,
        "revision": 1,
        "updatedAt": ts,
        "history": [
            {
                "revision": 1,
                "timestamp": ts,
                "summary": prop["changeSummary"],
            }
        ],
    }


def _v2_snapshot(
    *,
    num_steps: int = 3,
    status: str = "planning",
    mode: str = "complete-task",
    baseline: list[str] | None = None,
    claimed: str | None = None,
    evidence_count: int = 0,
    evidence_len: int = 16,
) -> dict:
    prop = _v2_proposal(
        num_steps=num_steps,
        status=status,
        mode=mode,
        evidence_count=evidence_count,
        evidence_len=evidence_len,
    )
    ts = "2026-10-06T12:00:00+00:00"
    return {
        **prop,
        "generation": "11111111-1111-1111-1111-111111111111",
        "revision": 1,
        "updatedAt": ts,
        "scope": {
            "mode": mode,
            "sinceRevision": 1,
            "baseline": list(baseline) if baseline is not None else [],
            "claimed": claimed,
        },
        "history": [
            {
                "revision": 1,
                "timestamp": ts,
                "summary": prop["changeSummary"],
                "authorizationNote": "Authorized for test",
            }
        ],
    }


def _setup_db() -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.execute("PRAGMA foreign_keys = ON")
    initialize_schema(con)
    ts = "2026-10-06T12:00:00+00:00"
    con.execute(
        "INSERT INTO installation "
        "(id, epoch, schema_version, host_id, authority_kind, dashboard_url, store_hold, restore_cutoff, created_at) "
        "VALUES (1, 'epoch-1', 2, 'host-1', 'authority', 'http://127.0.0.1:8790', 0, NULL, ?)",
        (ts,),
    )
    con.commit()
    return con


def _make_draft(n_steps: int = 3, *, objective: str = "Fast path objective") -> PlanDraft:
    steps = tuple(
        StepDefinition(
            step_id=f"s{i}",
            title=f"Step {i}",
            dependencies=(),
            completion_check=f"Check {i}",
            document=None,
            definition_version="v1",
            review_required=False,
            final_gate=False,
        )
        for i in range(n_steps)
    )
    auth = Authorization(
        mode="complete-task",
        interval="",
        since_revision=0,
        note="Authorized",
        baseline=(),
        claimed=None,
    )
    return PlanDraft(
        objective=objective,
        acceptance_criteria=("AC1",),
        constraints=("C1",),
        facts=("F1",),
        assumptions=("A1",),
        next_check="Next check",
        authorization=auth,
        steps=steps,
        documents=(),
        workspace_refs=(),
        workflow=None,
        stop_reason=None,
        block_reason=None,
        roadmap=None,
    )


def _create_cmd(
    draft: PlanDraft,
    *,
    creation_id: str,
    new_plan_intent: str | None,
    key: str = "req-1",
) -> CommandEnvelope:
    return CommandEnvelope(
        kind="create_plan",
        epoch="epoch-1",
        key=key,
        actor="orch",
        plan_id=None,
        generation=None,
        expected_revision=None,
        ownership_version=None,
        orchestrator_token=None,
        attempt_id=None,
        attempt_token=None,
        attempt_version=None,
        definition_version=None,
        payload={
            "draft": draft,
            "creation_id": creation_id,
            "new_plan_intent": new_plan_intent,
        },
    )


class TestValidatePublishedSnapshotFastPath(unittest.TestCase):
    def test_stopped_in_progress_fails_fast_without_json_dumps(self) -> None:
        snap = _v2_snapshot(num_steps=20, status="stopped", evidence_count=10, evidence_len=200)
        snap["steps"][0]["status"] = "in-progress"
        with mock.patch("adaptive_planning.core.json.dumps", wraps=json.dumps) as spy:
            with self.assertRaisesRegex(PlanValidationError, "in-progress"):
                validate_published_snapshot(snap)
            self.assertEqual(spy.call_count, 0)

    def test_blocked_and_planning_in_progress_fail_fast_without_json_dumps(self) -> None:
        for task_status in ("blocked", "planning"):
            with self.subTest(status=task_status):
                snap = _v2_snapshot(num_steps=5, status=task_status)
                snap["steps"][0]["status"] = "in-progress"
                with mock.patch("adaptive_planning.core.json.dumps", wraps=json.dumps) as spy:
                    with self.assertRaisesRegex(PlanValidationError, "in-progress"):
                        validate_published_snapshot(snap)
                    self.assertEqual(spy.call_count, 0)

    def test_oversized_malformed_snapshot_preserves_size_error_precedence(self) -> None:
        snap = _v2_snapshot(num_steps=5, status="stopped", evidence_count=10, evidence_len=500)
        snap["steps"][0]["status"] = "in-progress"
        snap["history"][0]["summary"] = "Mismatched summary"
        del snap["history"][0]["authorizationNote"]
        # Snapshot is ~25 KB; limit of 2048 must still report size error first.
        with self.assertRaisesRegex(PlanValidationError, "exceeds maximum allowed size"):
            validate_published_snapshot(snap, max_file_bytes=2048)

    def test_nonpositive_max_file_bytes_preserves_size_error(self) -> None:
        snap = _v2_snapshot(num_steps=2, status="stopped")
        snap["steps"][0]["status"] = "in-progress"
        for limit in (0, -1, 10):
            with self.subTest(limit=limit):
                with self.assertRaisesRegex(PlanValidationError, "exceeds maximum allowed size"):
                    validate_published_snapshot(snap, max_file_bytes=limit)

    def test_non_finite_float_surrogate_cycle_depth_and_type_error_precedence(self) -> None:
        # NaN in step title (structurally invalid too) -> serialization error takes precedence
        snap_nan = _v2_snapshot(status="stopped")
        snap_nan["steps"][0]["status"] = "in-progress"
        snap_nan["steps"][1]["title"] = float("nan")
        with self.assertRaisesRegex(PlanValidationError, "cannot be serialized as valid UTF-8 JSON"):
            validate_published_snapshot(snap_nan)

        # Infinity in extra step field
        snap_inf = _v2_snapshot(status="stopped")
        snap_inf["steps"][0]["status"] = "in-progress"
        snap_inf["steps"][1]["extra"] = float("inf")
        with self.assertRaisesRegex(PlanValidationError, "cannot be serialized as valid UTF-8 JSON"):
            validate_published_snapshot(snap_inf)

        # Lone UTF-16 surrogate in evidence list
        snap_surr = _v2_snapshot(status="stopped")
        snap_surr["steps"][0]["status"] = "in-progress"
        snap_surr["steps"][1]["evidence"] = ["ok", "\ud800"]
        with self.assertRaisesRegex(PlanValidationError, "cannot be serialized as valid UTF-8 JSON"):
            validate_published_snapshot(snap_surr)

        # Lone UTF-16 surrogate in string field
        snap_surr_obj = _v2_snapshot(status="stopped")
        snap_surr_obj["steps"][0]["status"] = "in-progress"
        snap_surr_obj["objective"] = "bad\udfffobj"
        with self.assertRaisesRegex(PlanValidationError, "cannot be serialized as valid UTF-8 JSON"):
            validate_published_snapshot(snap_surr_obj)

        # Circular reference inside step extra field
        snap_cyc = _v2_snapshot(status="stopped")
        snap_cyc["steps"][0]["status"] = "in-progress"
        loop: list = []
        loop.append(loop)
        snap_cyc["steps"][1]["extra"] = loop
        with self.assertRaisesRegex(PlanValidationError, "cannot be serialized as valid UTF-8 JSON"):
            validate_published_snapshot(snap_cyc)

        # Deep nesting (> 64) falls back to json.dumps and converts RecursionError
        snap_deep = _v2_snapshot(status="stopped")
        snap_deep["steps"][0]["status"] = "in-progress"
        nested: dict = {}
        cur = nested
        for _ in range(100):
            nxt: dict = {}
            cur["a"] = nxt
            cur = nxt
        snap_deep["steps"][1]["extra"] = nested
        with mock.patch("adaptive_planning.core.json.dumps", side_effect=RecursionError("max depth")) as spy:
            with self.assertRaisesRegex(PlanValidationError, "cannot be serialized as valid UTF-8 JSON"):
                validate_published_snapshot(snap_deep)
            self.assertEqual(spy.call_count, 1)

        # Multi-byte UTF-8 snapshot exceeding max_file_bytes preserves size error precedence
        snap_utf8 = _v2_snapshot(num_steps=3, status="stopped")
        snap_utf8["steps"][0]["status"] = "in-progress"
        snap_utf8["steps"][1]["evidence"] = ["🚀" * 300]  # 300 chars = 1200 UTF-8 bytes
        with self.assertRaisesRegex(PlanValidationError, "exceeds maximum allowed size"):
            validate_published_snapshot(snap_utf8, max_file_bytes=1000)

        # Unserializable dict key propagates TypeError identically to json.dumps
        snap_bad_key = _v2_snapshot(status="stopped")
        snap_bad_key["steps"][0]["status"] = "in-progress"
        snap_bad_key["steps"][1]["extra"] = {(1, 2): "tuple-key"}
        with self.assertRaises(TypeError):
            validate_published_snapshot(snap_bad_key)

        # Coercible int dict key falls back to json.dumps and keeps structural error
        snap_int_key = _v2_snapshot(status="stopped")
        snap_int_key["steps"][0]["status"] = "in-progress"
        snap_int_key["steps"][1]["extra"] = {1: "int-key"}
        with self.assertRaisesRegex(PlanValidationError, "in-progress"):
            validate_published_snapshot(snap_int_key)

        # Huge integer (> 4300 digits)
        snap_huge_int = _v2_snapshot(status="stopped")
        snap_huge_int["steps"][0]["status"] = "in-progress"
        snap_huge_int["steps"][1]["extra"] = 10**5000
        with self.assertRaisesRegex(PlanValidationError, "cannot be serialized as valid UTF-8 JSON"):
            validate_published_snapshot(snap_huge_int)

        # Non-JSON object propagates TypeError identically to json.dumps
        snap_obj = _v2_snapshot(status="stopped")
        snap_obj["steps"][0]["status"] = "in-progress"
        snap_obj["steps"][1]["extra"] = {1, 2, 3}
        with self.assertRaises(TypeError):
            validate_published_snapshot(snap_obj)

    def test_large_baseline_set_membership_and_validation(self) -> None:
        snap = _v2_snapshot(num_steps=200, status="running", mode="first-step")
        for i in range(199):
            snap["steps"][i]["status"] = "complete"
            snap["steps"][i]["evidence"] = [f"done-{i}"]
        snap["steps"][199]["status"] = "in-progress"
        snap["nextStepId"] = "s199"
        snap["scope"]["baseline"] = [f"s{i}" for i in range(199)]
        snap["scope"]["claimed"] = "s199"

        validated, wire = validate_published_snapshot(snap)
        self.assertIs(validated, snap)
        self.assertEqual(json.loads(wire.decode("utf-8")), snap)

        # Claimed in baseline rejected
        bad_claimed = copy.deepcopy(snap)
        bad_claimed["scope"]["claimed"] = "s50"
        with self.assertRaisesRegex(PlanValidationError, "cannot be in baseline"):
            validate_published_snapshot(bad_claimed)

        # plan-only completed step outside baseline rejected
        bad_plan_only = copy.deepcopy(snap)
        bad_plan_only["status"] = "planning"
        bad_plan_only["executionMode"] = "plan-only"
        bad_plan_only["steps"][199]["status"] = "complete"
        bad_plan_only["steps"][199]["evidence"] = ["done-199"]
        bad_plan_only["nextStepId"] = None
        bad_plan_only["scope"] = {
            "mode": "plan-only",
            "sinceRevision": 1,
            "baseline": [f"s{i}" for i in range(199)],
            "claimed": None,
        }
        with self.assertRaisesRegex(PlanValidationError, "outside baseline"):
            validate_published_snapshot(bad_plan_only)

    def test_escaped_chars_and_floats_overflow_preserves_size_error_precedence_v1_and_v2(self) -> None:
        # 1. Exact Astra reproduction: 21 steps x 50 evidence of ("x"*99 + "\n")*99
        # Unescaped char count is ~10,400,000 (< 10 MiB), but JSON-escaped \n pushes compact bytes > 10 MiB.
        ev_nl = ("x" * 99 + "\n") * 99
        for version, maker in ((1, _v1_snapshot), (2, _v2_snapshot)):
            with self.subTest(version=version, case="astra_21x50_newlines"):
                snap = maker(num_steps=21, status="stopped")
                snap["steps"][0]["status"] = "in-progress"
                for step in snap["steps"]:
                    step["evidence"] = [ev_nl for _ in range(50)]
                actual = len(
                    json.dumps(snap, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
                )
                self.assertGreater(actual, MAX_FILE_BYTES)
                with self.assertRaisesRegex(PlanValidationError, "Serialized snapshot exceeds maximum allowed size"):
                    validate_published_snapshot(snap, max_file_bytes=MAX_FILE_BYTES)

        # 2. Quotes, backslashes, control chars (\x00, \x01, \t), and finite floats at exact byte boundary
        escape_cases = [
            ("quotes", '"' * 400),
            ("backslashes", "\\" * 400),
            ("nul_control", "\x00" * 100),
            ("ctrl_x01", "\x01" * 100),
            ("tabs_and_newlines", "\t\n\r\b\f" * 100),
        ]
        for version, maker in ((1, _v1_snapshot), (2, _v2_snapshot)):
            for label, payload_str in escape_cases:
                with self.subTest(version=version, case=label):
                    snap = maker(num_steps=2, status="stopped")
                    snap["steps"][0]["status"] = "in-progress"
                    snap["steps"][1]["evidence"] = [payload_str]
                    exact_bytes = len(
                        json.dumps(snap, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
                    )
                    # Exact limit -> structural error without json.dumps
                    with mock.patch("adaptive_planning.core.json.dumps", wraps=json.dumps) as spy:
                        with self.assertRaisesRegex(PlanValidationError, "in-progress"):
                            validate_published_snapshot(snap, max_file_bytes=exact_bytes)
                        self.assertEqual(spy.call_count, 0)
                    # 1 byte below exact limit -> size error takes precedence
                    with self.assertRaisesRegex(PlanValidationError, "Serialized snapshot exceeds maximum allowed size"):
                        validate_published_snapshot(snap, max_file_bytes=exact_bytes - 1)

            with self.subTest(version=version, case="finite_float_boundary"):
                snap_f = maker(num_steps=2, status="stopped")
                snap_f["steps"][0]["status"] = "in-progress"
                snap_f["steps"][1]["extra"] = [1.7976931348623157e308] * 20
                exact_bytes = len(
                    json.dumps(snap_f, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
                )
                with mock.patch("adaptive_planning.core.json.dumps", wraps=json.dumps) as spy:
                    with self.assertRaisesRegex(PlanValidationError, "in-progress"):
                        validate_published_snapshot(snap_f, max_file_bytes=exact_bytes)
                    self.assertEqual(spy.call_count, 0)
                with self.assertRaisesRegex(PlanValidationError, "Serialized snapshot exceeds maximum allowed size"):
                    validate_published_snapshot(snap_f, max_file_bytes=exact_bytes - 1)

    def test_huge_int_and_deep_nesting_in_evidence_and_deps_preserve_serialization_precedence(self) -> None:
        huge = 10**5000
        for version, maker in ((1, _v1_snapshot), (2, _v2_snapshot)):
            # 10**5000 in evidence -> formatting error would raise ValueError unless caught & serialized first
            with self.subTest(version=version, field="evidence_huge_int"):
                snap = maker(num_steps=2, status="planning")
                snap["steps"][0]["evidence"] = [huge]
                with self.assertRaisesRegex(PlanValidationError, "cannot be serialized as valid UTF-8 JSON"):
                    validate_published_snapshot(snap)

            # 10**5000 in dependsOn -> formatting error would raise ValueError unless caught & serialized first
            with self.subTest(version=version, field="dependsOn_huge_int"):
                snap = maker(num_steps=2, status="planning")
                snap["steps"][0]["dependsOn"] = [huge]
                with self.assertRaisesRegex(PlanValidationError, "cannot be serialized as valid UTF-8 JSON"):
                    validate_published_snapshot(snap)

            # Deeply nested evidence triggering real RecursionError in repr() and json.dumps()
            with self.subTest(version=version, field="evidence_deep_nesting"):
                snap = maker(num_steps=2, status="planning")
                deep: list = []
                cur = deep
                for _ in range(10000):
                    nxt: list = []
                    cur.append(nxt)
                    cur = nxt
                snap["steps"][0]["evidence"] = [deep]
                with self.assertRaisesRegex(PlanValidationError, "cannot be serialized as valid UTF-8 JSON"):
                    validate_published_snapshot(snap)

            # Moderately nested evidence exceeding max_file_bytes -> size error takes precedence
            with self.subTest(version=version, field="evidence_nested_oversize"):
                snap = maker(num_steps=2, status="planning")
                nested: list = []
                cur = nested
                for _ in range(300):
                    nxt: list = []
                    cur.append(nxt)
                    cur = nxt
                snap["steps"][0]["evidence"] = [nested]
                with self.assertRaisesRegex(PlanValidationError, "Serialized snapshot exceeds maximum allowed size"):
                    validate_published_snapshot(snap, max_file_bytes=500)


class TestPreparePublicationAndPublishFastPath(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.mkdtemp(prefix="test-b17-pub-")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_prepare_publication_does_not_alias_or_mutate_proposal_and_serializes_once(self) -> None:
        prop = _v2_proposal(num_steps=10)
        original = copy.deepcopy(prop)
        with mock.patch("adaptive_planning.core.json.dumps", wraps=json.dumps) as spy:
            pub = prepare_publication(
                prop,
                None,
                timestamp="2026-10-06T12:00:00+00:00",
                generation="11111111-1111-1111-1111-111111111111",
                expected_revision=0,
                expected_generation=None,
                authorization_note="Init",
                max_file_bytes=MAX_FILE_BYTES,
                max_history=MAX_HISTORY,
            )
            self.assertEqual(spy.call_count, 1)
        self.assertEqual(prop, original)
        pub["steps"][0]["title"] = "Mutated in returned dict"
        self.assertEqual(prop["steps"][0]["title"], "Step 0")

    def test_live_plan_publish_serializes_exactly_once_on_create_and_update(self) -> None:
        state_dir = os.path.join(self.tmp_dir, "state")
        input_path = os.path.join(self.tmp_dir, "proposal.json")
        prop = _v2_proposal(num_steps=20, evidence_count=5, evidence_len=100)
        with open(input_path, "w", encoding="utf-8") as f:
            json.dump(prop, f)

        with mock.patch("json.dumps", wraps=json.dumps) as dumps_spy:
            pub1 = live_plan.publish(
                state_dir, input_path, expected_revision=0, authorization_note="Init"
            )
            self.assertEqual(dumps_spy.call_count, 1)

        prop["changeSummary"] = "Second revision"
        with open(input_path, "w", encoding="utf-8") as f:
            json.dump(prop, f)

        with mock.patch("json.dumps", wraps=json.dumps) as dumps_spy:
            pub2 = live_plan.publish(
                state_dir,
                input_path,
                expected_revision=1,
                expected_generation=pub1["generation"],
            )
            self.assertEqual(dumps_spy.call_count, 1)

        canonical_path = os.path.join(state_dir, "live_plan.json")
        expected_bytes = json.dumps(pub2, indent=2, ensure_ascii=False, allow_nan=False).encode("utf-8")
        with open(canonical_path, "rb") as f:
            self.assertEqual(f.read(), expected_bytes)
        loaded, _ = live_plan.read_published_snapshot(canonical_path)
        self.assertEqual(loaded, pub2)

    def test_live_plan_publish_handles_unicode_escapes_and_rejects_surrogates_in_existing(self) -> None:
        state_dir = os.path.join(self.tmp_dir, "esc")
        os.makedirs(state_dir, exist_ok=True)
        canonical_path = os.path.join(state_dir, "live_plan.json")
        input_path = os.path.join(self.tmp_dir, "in.json")

        # 1. Valid existing snapshot written with \uXXXX escapes falls back cleanly
        snap = _v2_snapshot(num_steps=2)
        snap["objective"] = "Café — plan"
        with open(canonical_path, "wb") as f:
            f.write(json.dumps(snap, ensure_ascii=True).encode("utf-8"))

        prop = _v2_proposal(num_steps=2)
        prop["objective"] = "Café — plan"
        prop["changeSummary"] = "Update after unicode escape"
        with open(input_path, "w", encoding="utf-8") as f:
            json.dump(prop, f)

        pub = live_plan.publish(
            state_dir, input_path, expected_revision=1, expected_generation=snap["generation"]
        )
        self.assertEqual(pub["revision"], 2)

        # 2. Existing snapshot containing lone surrogate via \ud800 is rejected
        bad_raw = json.dumps(snap, ensure_ascii=False).replace("Café — plan", "\\ud800")
        with open(canonical_path, "wb") as f:
            f.write(bad_raw.encode("utf-8"))
        with self.assertRaisesRegex(RuntimeError, "Failed to read existing state"):
            live_plan.publish(
                state_dir, input_path, expected_revision=1, expected_generation=snap["generation"]
            )

    def test_prepare_publication_compact_vs_indented_size_error_precedence(self) -> None:
        prop = _v2_proposal(num_steps=5, evidence_count=2, evidence_len=40)
        pub = prepare_publication(
            prop,
            None,
            timestamp="2026-10-06T12:00:00+00:00",
            generation="11111111-1111-1111-1111-111111111111",
            expected_revision=0,
            expected_generation=None,
            authorization_note="Init",
            max_file_bytes=MAX_FILE_BYTES,
            max_history=MAX_HISTORY,
        )
        compact_len = len(json.dumps(pub, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))
        indented_len = len(json.dumps(pub, indent=2, ensure_ascii=False, allow_nan=False).encode("utf-8"))
        self.assertLess(compact_len, indented_len)

        # Compact ALSO exceeds limit -> must report compact "Serialized snapshot exceeds maximum allowed size"
        with self.assertRaisesRegex(PlanValidationError, "Serialized snapshot exceeds maximum allowed size"):
            prepare_publication(
                prop,
                None,
                timestamp="2026-10-06T12:00:00+00:00",
                generation="11111111-1111-1111-1111-111111111111",
                expected_revision=0,
                expected_generation=None,
                authorization_note="Init",
                max_file_bytes=compact_len - 1,
                max_history=MAX_HISTORY,
            )

        # Compact fits (== compact_len) while indented exceeds -> reports "Published snapshot exceeds maximum allowed size"
        with self.assertRaisesRegex(PlanValidationError, "Published snapshot exceeds maximum allowed size"):
            prepare_publication(
                prop,
                None,
                timestamp="2026-10-06T12:00:00+00:00",
                generation="11111111-1111-1111-1111-111111111111",
                expected_revision=0,
                expected_generation=None,
                authorization_note="Init",
                max_file_bytes=compact_len,
                max_history=MAX_HISTORY,
            )

    def test_live_plan_publish_existing_file_1e999_title_preserves_serialization_diagnostic(self) -> None:
        state_dir = os.path.join(self.tmp_dir, "inf-existing")
        os.makedirs(state_dir, exist_ok=True)
        canonical_path = os.path.join(state_dir, "live_plan.json")
        input_path = os.path.join(self.tmp_dir, "in.json")

        snap = _v2_snapshot(num_steps=2)
        # Replace step 0 title string with raw JSON 1e999, which json.loads parses as float('inf').
        raw_with_inf = json.dumps(snap, ensure_ascii=False).replace('"Step 0"', "1e999", 1)
        with open(canonical_path, "wb") as f:
            f.write(raw_with_inf.encode("utf-8"))

        prop = _v2_proposal(num_steps=2)
        prop["changeSummary"] = "Update"
        with open(input_path, "w", encoding="utf-8") as f:
            json.dump(prop, f)

        with self.assertRaisesRegex(RuntimeError, "Snapshot cannot be serialized as valid UTF-8 JSON"):
            live_plan.publish(
                state_dir, input_path, expected_revision=1, expected_generation=snap["generation"]
            )


class TestCreatePlanIntentShortCircuit(unittest.TestCase):
    def setUp(self) -> None:
        self.con = _setup_db()
        self.clock = lambda: datetime(2026, 10, 6, 12, 0, 0, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        self.con.close()

    def test_nonempty_new_plan_intent_skips_duplicate_candidates(self) -> None:
        d = _make_draft()
        with plans.service_context("http://127.0.0.1:8790", self.clock):
            with self.con:
                plans.create_plan(self.con, _create_cmd(d, creation_id="c1", new_plan_intent=None, key="k1"))
            with mock.patch(
                "adaptive_planning.plans._duplicate_candidates",
                side_effect=AssertionError("_duplicate_candidates must not be called when new_plan_intent is set"),
            ):
                with self.con:
                    receipt = plans.create_plan(
                        self.con,
                        _create_cmd(d, creation_id="c2", new_plan_intent="Deliberately separate", key="k2"),
                    )
        self.assertEqual(receipt.committed["revision"], 1)

    def test_none_empty_and_whitespace_intent_still_checks_duplicates(self) -> None:
        d = _make_draft()
        with plans.service_context("http://127.0.0.1:8790", self.clock):
            with self.con:
                plans.create_plan(self.con, _create_cmd(d, creation_id="c1", new_plan_intent=None, key="k1"))
            for idx, bad_intent in enumerate((None, "", "   \t\n  ")):
                with self.subTest(intent=bad_intent):
                    with self.assertRaises(DomainError) as ctx:
                        with self.con:
                            plans.create_plan(
                                self.con,
                                _create_cmd(d, creation_id=f"dup-{idx}", new_plan_intent=bad_intent, key=f"kdup-{idx}"),
                            )
                    self.assertEqual(ctx.exception.code, "duplicate_candidate")


class TestApplyStepsSkipUnchanged(unittest.TestCase):
    def setUp(self) -> None:
        self.con = _setup_db()
        self.ts = "2026-10-06T12:00:00+00:00"
        self.pid = "plan-apply-test"
        self.base_draft = _make_draft(5)
        self.auth = Authorization(
            mode="complete-task",
            interval=str(uuid.uuid4()),
            since_revision=1,
            note="Authorized",
            baseline=("s0", "s1"),
            claimed=None,
        )
        dj = plans._draft_json(self.base_draft, self.auth)
        with self.con:
            self.con.execute(
                "INSERT INTO plans "
                "(plan_id, generation, revision, status, title, ownership_version, created_at, updated_at, payload) "
                "VALUES (?, ?, 1, 'running', 'Apply test', 1, ?, ?, ?)",
                (self.pid, str(uuid.uuid4()), self.ts, self.ts, json.dumps({"draft": dj}, sort_keys=True)),
            )
            for idx, step_def in enumerate(self.base_draft.steps):
                if idx < 2:
                    state, ev, ret, actor = "complete", [f"ev-{idx}"], None, None
                elif idx == 2:
                    state, ev, ret, actor = "retired", [], "obsolete", "orch-actor"
                else:
                    state, ev, ret, actor = "pending", [], None, None
                st = plans._Step(step_def.step_id, state, plans.to_jsonable(step_def), ev, ret, idx)
                self.con.execute(
                    "INSERT INTO steps (plan_id, step_id, title, state, definition_version, payload) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (self.pid, st.step_id, step_def.title, st.state, step_def.definition_version,
                     plans._step_payload(st, actor)),
                )

    def tearDown(self) -> None:
        self.con.close()

    def test_unchanged_steps_skip_sql_update_and_preserve_payloads(self) -> None:
        plan = plans._load_plan(self.con, self.pid)
        new_steps = list(self.base_draft.steps)
        new_steps[4] = dataclasses.replace(new_steps[4], title="Edited step 4", definition_version="v2")
        new_draft = dataclasses.replace(self.base_draft, authorization=self.auth, steps=tuple(new_steps))

        updates: list[str] = []
        self.con.set_trace_callback(lambda sql: updates.append(sql) if sql.startswith("UPDATE steps") else None)
        try:
            with self.con:
                plans._apply_steps(self.con, plan, new_draft)
        finally:
            self.con.set_trace_callback(None)

        self.assertEqual(len(updates), 1)
        reloaded = plans._load_plan(self.con, self.pid)
        self.assertEqual(reloaded.steps[4].definition["title"], "Edited step 4")
        self.assertEqual(reloaded.steps[0].evidence, ["ev-0"])
        self.assertEqual(reloaded.steps[2].retired_reason, "obsolete")
        retired_payload = json.loads(
            self.con.execute("SELECT payload FROM steps WHERE plan_id=? AND step_id='s2'", (self.pid,)).fetchone()[0]
        )
        self.assertEqual(retired_payload.get("retired_by"), "orch-actor")

    def test_reordered_unchanged_definitions_still_update_ordinals(self) -> None:
        plan = plans._load_plan(self.con, self.pid)
        reordered = (
            self.base_draft.steps[1],
            self.base_draft.steps[0],
            self.base_draft.steps[2],
            self.base_draft.steps[3],
            self.base_draft.steps[4],
        )
        new_draft = dataclasses.replace(self.base_draft, authorization=self.auth, steps=reordered)
        updates: list[str] = []
        self.con.set_trace_callback(lambda sql: updates.append(sql) if sql.startswith("UPDATE steps") else None)
        try:
            with self.con:
                plans._apply_steps(self.con, plan, new_draft)
        finally:
            self.con.set_trace_callback(None)

        # Only s1 (0) and s0 (1) changed ordinal; s2, s3, s4 stayed at ordinals 2, 3, 4.
        self.assertEqual(len(updates), 2)
        reloaded = plans._load_plan(self.con, self.pid)
        self.assertEqual([s.step_id for s in reloaded.steps], ["s1", "s0", "s2", "s3", "s4"])

    def test_modifying_complete_or_retired_step_still_rejected(self) -> None:
        for idx in (0, 2):
            with self.subTest(idx=idx):
                plan = plans._load_plan(self.con, self.pid)
                bad_steps = list(self.base_draft.steps)
                bad_steps[idx] = dataclasses.replace(bad_steps[idx], title="Illegal edit")
                bad_draft = dataclasses.replace(self.base_draft, authorization=self.auth, steps=tuple(bad_steps))
                with self.assertRaises(DomainError) as ctx:
                    plans._apply_steps(self.con, plan, bad_draft)
                self.assertEqual(ctx.exception.code, "invalid")


class TestStreamingHistory(unittest.TestCase):
    def setUp(self) -> None:
        self.con = _setup_db()
        self.ts = "2026-10-06T12:00:00+00:00"

    def tearDown(self) -> None:
        self.con.close()

    @staticmethod
    def _reference_history(con: sqlite3.Connection, plan: plans._Plan) -> list[dict]:
        rows = con.execute(
            "SELECT plan_revision, published_at, kind, payload FROM events "
            "WHERE plan_id = ? AND plan_revision BETWEEN 1 AND ? ORDER BY sequence DESC LIMIT 100",
            (plan.plan_id, plan.revision),
        ).fetchall()
        if not any(revision == plan.revision for revision, *_ in rows):
            raise DomainError("history_incomplete", f"No event is recorded for revision {plan.revision} of this plan")
        history = []
        for revision, published_at, kind, payload in reversed(rows):
            data = json.loads(payload)
            entry = {"revision": revision, "timestamp": published_at, "summary": data.get("summary") or kind}
            if data.get("authorization_note"):
                entry["authorizationNote"] = data["authorization_note"]
            history.append(entry)
        return history

    def _insert_single_event_plan(self, pid: str, payload: object, *, kind: str = "revise_plan") -> plans._Plan:
        gen = str(uuid.uuid4())
        self.con.execute(
            "INSERT INTO plans "
            "(plan_id, generation, revision, status, title, ownership_version, created_at, updated_at, payload) "
            "VALUES (?, ?, 1, 'planning', 'Hist', 1, ?, ?, '{}')",
            (pid, gen, self.ts, self.ts),
        )
        self.con.execute(
            "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
            "VALUES (?, 1, ?, 'orch', ?, ?)",
            (pid, kind, self.ts, payload),
        )
        return plans._Plan(pid, gen, 1, 1, self.ts, self.ts, {}, [])

    def test_exhaustive_fail_closed_json_parity(self) -> None:
        cases: list[tuple[str, object]] = [
            ("normal_with_auth", '{"summary":"rev 1","authorization_note":"auth 1"}'),
            ("normal_no_auth", '{"summary":"rev 2"}'),
            ("null_auth", '{"summary":"rev 3","authorization_note":null}'),
            ("empty_auth", '{"summary":"rev 4","authorization_note":""}'),
            ("missing_both", '{"other":123}'),
            ("null_summary", '{"summary":null}'),
            ("empty_summary", '{"summary":""}'),
            ("bool_true_summary", '{"summary":true,"authorization_note":false}'),
            ("bool_false_summary", '{"summary":false,"authorization_note":true}'),
            ("int_values", '{"summary":42,"authorization_note":0}'),
            ("list_values", '{"summary":[1,false,null],"authorization_note":[]}'),
            ("dict_values_nested_dup", '{"summary":{"a":1,"a":2},"authorization_note":{"b":3}}'),
            ("unicode_utf8", '{"summary":"café 🚀 日本語","authorization_note":"über — ok"}'),
            ("nested_summary_key", '{"summary":"top","changed_definitions":{"s1":{"summary":"inner","authorization_note":"inner_auth"}}}'),
            ("dup_summary", '{"summary":"first","summary":"second"}'),
            ("dup_summary_3x", '{"summary":"a","summary":"b","summary":"c"}'),
            ("dup_summary_null_last", '{"summary":"first","summary":null}'),
            ("dup_summary_null_first", '{"summary":null,"summary":"second"}'),
            ("dup_summary_escaped", '{"summary":"first","\\u0073ummary":"second"}'),
            ("dup_auth", '{"summary":"ok","authorization_note":"first","authorization_note":"second"}'),
            ("dup_auth_null_last", '{"summary":"ok","authorization_note":"first","authorization_note":null}'),
            ("dup_auth_escaped", '{"summary":"ok","authorization_note":"first","\\u0061uthorization_note":"second"}'),
            ("escaped_keys_only", '{"\\u0073ummary":"esc","\\u0061uthorization_note":"esc_auth"}'),
            ("nul_suffixed_summary_key", '{"summary\\u0000x":"fake"}'),
            ("nul_only_summary_key", '{"summary\\u0000":"fake"}'),
            ("nul_suffixed_auth_key", '{"summary":"ok","authorization_note\\u0000x":"fake"}'),
            ("nul_key_plus_real_key", '{"summary\\u0000x":"fake","summary":"real"}'),
            ("escaped_nul_in_values", '{"summary":"a\\u0000b","authorization_note":"c\\u0000d"}'),
            ("lone_surrogates_in_values", '{"summary":"\\ud800","authorization_note":"\\udfff"}'),
            ("surrogate_pair_in_value", '{"summary":"\\ud83d\\ude00"}'),
            ("nan_in_extra_key", '{"summary":"ok","x":NaN}'),
            ("inf_in_extra_key", '{"summary":"ok","x":Infinity}'),
            ("raw_nul_trailing_empty", '{}\x00junk'),
            ("raw_nul_trailing_after_summary", '{"summary":"ok"}\x00junk'),
            ("raw_nul_trailing_after_utf8", '{"summary":"café"}\x00junk'),
            ("non_object_array", '[]'),
            ("non_object_int", '123'),
            ("non_object_string", '"hello"'),
            ("non_object_null", 'null'),
            ("malformed_json", '{bad'),
            ("trailing_comma", '{"summary":"ok",}'),
            ("single_quotes", "{'summary':'ok'}"),
            ("utf8_bom", '\ufeff{"summary":"ok"}'),
            ("blob_payload", b'{"summary":"from_bytes"}'),
        ]

        for idx, (name, raw) in enumerate(cases):
            with self.subTest(case=name):
                plan = self._insert_single_event_plan(f"hist-{idx}", raw)
                try:
                    ref_res = ("OK", self._reference_history(self.con, plan))
                except Exception as exc:
                    ref_res = ("EXC", type(exc).__name__)
                try:
                    got_res = ("OK", plans._history(self.con, plan))
                except Exception as exc:
                    got_res = ("EXC", type(exc).__name__)
                self.assertEqual(got_res, ref_res)

    def test_history_does_not_require_sqlite_json_functions(self) -> None:
        plan = self._insert_single_event_plan(
            "hist-no-json", '{"summary":"legacy","authorization_note":"approved"}',
        )
        expected = self._reference_history(self.con, plan)

        def deny_json(action, arg1, arg2, database, trigger):
            if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower().startswith("json"):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        # The service schema itself uses JSON. Isolate the history query after setup.
        self.con.set_authorizer(deny_json)
        try:
            self.assertEqual(plans._history(self.con, plan), expected)
        finally:
            self.con.set_authorizer(None)

    def test_streams_latest_hundred_in_order_in_one_query(self) -> None:
        plan = self._insert_single_event_plan("hist-window", "{unreadable and outside the window")
        other = self._insert_single_event_plan("hist-other", '{"summary":"other"}')
        plan.revision = 101
        for rev in range(2, 102):
            for pid in (plan.plan_id, other.plan_id):
                payload = json.dumps({"summary": f"{pid}-{rev}", "evidence": ["x" * 5000]})
                self.con.execute(
                    "INSERT INTO events (plan_id, plan_revision, kind, published_at, payload) "
                    "VALUES (?, ?, 'revise_plan', ?, ?)", (pid, rev, self.ts, payload),
                )
        for rev in (None, 0, 102):
            self.con.execute(
                "INSERT INTO events (plan_id, plan_revision, kind, published_at) "
                "VALUES (?, ?, 'out_of_range', ?)", (plan.plan_id, rev, self.ts),
            )
        expected = self._reference_history(self.con, plan)
        statements = []
        decoded = 0
        fetched = 0
        loads = json.loads

        def count_rows(cursor, row):
            nonlocal fetched
            fetched += 1
            return row

        def decode(raw):
            nonlocal decoded
            decoded += 1
            self.assertEqual(fetched, decoded, "history buffered undecoded payloads")
            return loads(raw)

        self.con.row_factory = count_rows
        self.con.set_trace_callback(statements.append)
        try:
            with mock.patch.object(plans.json, "loads", decode):
                got = plans._history(self.con, plan)
        finally:
            self.con.set_trace_callback(None)
            self.con.row_factory = None
        self.assertEqual(got, expected)
        self.assertEqual(decoded, 100)
        self.assertEqual(len(statements), 1)

    def test_history_incomplete_raised_before_decoding_malformed_rows(self) -> None:
        pid = "hist-incomplete"
        gen = str(uuid.uuid4())
        self.con.execute(
            "INSERT INTO plans "
            "(plan_id, generation, revision, status, title, ownership_version, created_at, updated_at, payload) "
            "VALUES (?, ?, 2, 'planning', 'Incomplete', 1, ?, ?, '{}')",
            (pid, gen, self.ts, self.ts),
        )
        # Revision 1 has malformed JSON, and revision 2 is missing.
        self.con.execute(
            "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
            "VALUES (?, 1, 'create_plan', 'orch', ?, '{bad')",
            (pid, self.ts),
        )
        plan = plans._Plan(pid, gen, 2, 1, self.ts, self.ts, {}, [])
        with self.assertRaises(DomainError) as ctx:
            plans._history(self.con, plan)
        self.assertEqual(ctx.exception.code, "history_incomplete")

    def test_int_max_str_digits_enforced_and_tracks_dynamic_limit(self) -> None:
        original_limit = sys.get_int_max_str_digits()
        try:
            # 1. Exact Astra reproduction: 4,301-digit integer under default limit (4300)
            sys.set_int_max_str_digits(4300)
            plan_4301 = self._insert_single_event_plan(
                "hist-int-4301", '{"summary":"ok","big":' + ("9" * 4301) + "}"
            )
            with self.assertRaises(ValueError):
                self._reference_history(self.con, plan_4301)
            with self.assertRaises(ValueError):
                plans._history(self.con, plan_4301)

            # 2. Dynamic lower limit (640): 641 digits fails, 640 digits succeeds
            sys.set_int_max_str_digits(640)
            plan_641 = self._insert_single_event_plan(
                "hist-int-641", '{"summary":"ok","big":' + ("7" * 641) + "}"
            )
            plan_640 = self._insert_single_event_plan(
                "hist-int-640", '{"summary":"ok","big":' + ("7" * 640) + "}"
            )
            with self.assertRaises(ValueError):
                self._reference_history(self.con, plan_641)
            with self.assertRaises(ValueError):
                plans._history(self.con, plan_641)
            self.assertEqual(plans._history(self.con, plan_640), self._reference_history(self.con, plan_640))

            # Disabling the limit must take effect on the same connection.
            sys.set_int_max_str_digits(0)
            self.assertEqual(plans._history(self.con, plan_4301), self._reference_history(self.con, plan_4301))
        finally:
            sys.set_int_max_str_digits(original_limit)


if __name__ == "__main__":
    unittest.main()
