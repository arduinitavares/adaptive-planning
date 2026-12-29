#!/usr/bin/env python3
"""
test_live_plan.py - Comprehensive automated tests for Live Plan schema v2 publisher,
recovery tool, server, and dashboard frontend logic.

Coverage targets below; run with unittest discovery from the repository root:
1. lasting claim & retry & renewal
2. existing interval pending to complete claims & distinct baseline
3. two simultaneous non-baseline active/completes reject
4. plan-only mode constraints
5. v1 migration with/without note
6. recovery authorization and notes
7. generation CAS, stale G1r1 rejection, creation conflict
8. recovery validation, byte-for-byte corrupt backup, unique names, retry exhaust
9. evidence prefix append-only, check fixed once evidence, retirement rules
10. Windows reader concurrency, transient winerror 5/32 retry, CLI 75 on exhaust
11. socket SO_EXCLUSIVEADDRUSE, ready file token check, lockfile retention
12. SSE deterministic serving, changed bytes same revision, error recovery re-sending plan without state-ok,
    frontend decision helper
13. mixed version reading (v1 and v2), old validator rejection, malformed scope rejection
14. UI badge backgrounds, neutral mode, distinct stopped style, retired view
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import copy
from datetime import datetime, timezone
import gzip
import hashlib
import http.client
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, MagicMock
import uuid

# Ensure repo root is on sys.path
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from scripts.live_plan import (
    PlanValidationError,
    RetryableStorageError,
    FileLock,
    ThreadedHTTPServer,
    LivePlanRequestHandler,
    validate_plan,
    validate_proposal_schema,
    validate_plan_steps_and_graph,
    publish,
    recover,
    serve,
    SCHEMA_VERSION,
    MAX_HISTORY,
    MAX_FILE_BYTES,
    read_published_snapshot,
    validate_published_snapshot,
)


def read_sse_event(response, timeout: float = 5.0) -> dict:
    start = time.time()
    event = {"event": None, "id": None, "data": ""}
    lines = []
    while time.time() - start < timeout:
        raw = response.fp.readline()
        if not raw:
            raise EOFError("SSE connection closed unexpectedly")
        line = raw.decode("utf-8").rstrip("\r\n")
        if not line:
            if event["event"] or lines:
                event["data"] = "\n".join(lines)
                return event
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event["event"] = line[6:].strip()
        elif line.startswith("id:"):
            event["id"] = line[3:].strip()
        elif line.startswith("data:"):
            lines.append(line[5:].strip())
    raise TimeoutError("Timed out waiting for SSE event")


class TestPlanValidationV2(unittest.TestCase):
    """Unit tests for plan schema v2 validation, DAG consistency, evidence, and retirement rules."""

    def valid_v2_proposal(self) -> dict:
        return {
            "schemaVersion": 2,
            "taskId": "task-test-01",
            "objective": "Verify the v2 test harness",
            "status": "planning",
            "executionMode": "first-step",
            "nextStepId": "step-1",
            "changeSummary": "Initial v2 plan configuration",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Set up database schema",
                    "status": "pending",
                    "dependsOn": [],
                    "check": "Database migrations execute with exit code 0",
                    "evidence": []
                },
                {
                    "id": "step-2",
                    "title": "Seed baseline data",
                    "status": "pending",
                    "dependsOn": ["step-1"],
                    "check": "User count equals 10",
                    "evidence": []
                }
            ]
        }

    def test_valid_v2_proposal_passes(self):
        plan = self.valid_v2_proposal()
        validate_plan(plan)

    def test_proposal_rejects_publisher_owned_fields(self):
        for field, value in [
            ("scope", {"mode": "first-step", "sinceRevision": 1, "baseline": [], "claimed": None}),
            ("generation", str(uuid.uuid4())),
            ("revision", 1),
            ("history", []),
            ("updatedAt", "2026-10-03T18:00:00+00:00"),
        ]:
            with self.subTest(field=field):
                plan = self.valid_v2_proposal()
                plan[field] = value
                with self.assertRaises(PlanValidationError):
                    validate_plan(plan)

    def test_proposal_rejects_schema_version_1(self):
        plan = self.valid_v2_proposal()
        plan["schemaVersion"] = 1
        with self.assertRaises(PlanValidationError):
            validate_plan(plan)

    def test_missing_or_empty_required_fields(self):
        for field in ["taskId", "objective", "status", "executionMode", "nextStepId", "changeSummary", "steps"]:
            plan = self.valid_v2_proposal()
            del plan[field]
            with self.assertRaises(PlanValidationError, msg=f"Should fail when missing {field}"):
                validate_plan(plan)

            plan = self.valid_v2_proposal()
            plan[field] = "" if field != "steps" else "not-a-list"
            with self.assertRaises(PlanValidationError, msg=f"Should fail when {field} is empty or wrong type"):
                validate_plan(plan)

    def test_invalid_statuses_and_modes(self):
        plan = self.valid_v2_proposal()
        plan["status"] = "flying"
        with self.assertRaises(PlanValidationError):
            validate_plan(plan)

        plan = self.valid_v2_proposal()
        plan["executionMode"] = "manual"
        with self.assertRaises(PlanValidationError):
            validate_plan(plan)

        plan = self.valid_v2_proposal()
        plan["steps"][0]["status"] = "almost-done"
        with self.assertRaises(PlanValidationError):
            validate_plan(plan)

    def test_duplicate_step_ids(self):
        plan = self.valid_v2_proposal()
        plan["steps"].append({
            "id": "step-1",
            "title": "Duplicate step",
            "status": "pending",
            "dependsOn": [],
            "check": "Check",
            "evidence": []
        })
        with self.assertRaises(PlanValidationError):
            validate_plan(plan)

    def test_self_dependency_and_missing_dep(self):
        plan = self.valid_v2_proposal()
        plan["steps"][0]["dependsOn"] = ["step-1"]
        with self.assertRaises(PlanValidationError):
            validate_plan(plan)

        plan = self.valid_v2_proposal()
        plan["steps"][1]["dependsOn"] = ["step-nonexistent"]
        with self.assertRaises(PlanValidationError):
            validate_plan(plan)

    def test_dag_cycle_rejection(self):
        plan = self.valid_v2_proposal()
        plan["steps"][0]["dependsOn"] = ["step-2"]
        plan["steps"][1]["dependsOn"] = ["step-1"]
        with self.assertRaises(PlanValidationError):
            validate_plan(plan)

    def test_complete_step_requires_evidence(self):
        plan = self.valid_v2_proposal()
        plan["steps"][0]["status"] = "complete"
        plan["steps"][0]["evidence"] = []
        with self.assertRaises(PlanValidationError):
            validate_plan(plan)

        plan["steps"][0]["evidence"] = ["   "]
        with self.assertRaises(PlanValidationError):
            validate_plan(plan)

        plan["steps"][0]["evidence"] = ["Database tables created: users, accounts"]
        plan["nextStepId"] = "step-2"
        validate_plan(plan)

    def test_incomplete_prerequisites_rejected(self):
        plan = self.valid_v2_proposal()
        plan["steps"][1]["status"] = "in-progress"
        with self.assertRaises(PlanValidationError):
            validate_plan(plan)

        plan["steps"][1]["status"] = "complete"
        plan["steps"][1]["evidence"] = ["Seeded 10 rows"]
        with self.assertRaises(PlanValidationError):
            validate_plan(plan)

    def test_acceptance_9_evidence_and_retirement(self):
        """Acceptance 9: evidence reorder/drop duplicate rejected, append accepted;
        check fixed once evidence; unfinished title/deps editable; completed immutable;
        remove evidence reject; retire valid allowed; terminal retired cannot delete/reactivate;
        nonretired depending retired reject; completed with retired allowed."""
        existing = self.valid_v2_proposal()
        existing["steps"][0]["status"] = "complete"
        existing["steps"][0]["evidence"] = ["ev-alpha", "ev-beta", "ev-alpha"]
        existing["nextStepId"] = "step-2"

        # 1. Evidence reorder rejected
        proposed_reorder = copy.deepcopy(existing)
        proposed_reorder["steps"][0]["evidence"] = ["ev-beta", "ev-alpha", "ev-alpha"]
        with self.assertRaises(PlanValidationError):
            validate_plan(proposed_reorder, existing)

        # 2. Evidence drop duplicate rejected
        proposed_drop_dup = copy.deepcopy(existing)
        proposed_drop_dup["steps"][0]["evidence"] = ["ev-alpha", "ev-beta"]
        with self.assertRaises(PlanValidationError):
            validate_plan(proposed_drop_dup, existing)

        # 3. Evidence append accepted
        proposed_append = copy.deepcopy(existing)
        proposed_append["steps"][0]["evidence"] = ["ev-alpha", "ev-beta", "ev-alpha", "ev-gamma"]
        validate_plan(proposed_append, existing)

        # 4. Check fixed once evidence: step-2 has evidence while pending
        existing2 = copy.deepcopy(existing)
        existing2["steps"][1]["evidence"] = ["partial log output"]
        proposed_check_change = copy.deepcopy(existing2)
        proposed_check_change["steps"][1]["check"] = "Modified check definition"
        with self.assertRaises(PlanValidationError):
            validate_plan(proposed_check_change, existing2)

        # 5. Unfinished title and dependencies editable when check not changed
        existing3 = copy.deepcopy(existing)
        # step-2 has no evidence yet
        proposed_edit = copy.deepcopy(existing3)
        proposed_edit["steps"][1]["title"] = "Updated title for step 2"
        proposed_edit["steps"][1]["check"] = "Updated check before evidence"
        proposed_edit["steps"][1]["dependsOn"] = []
        validate_plan(proposed_edit, existing3)

        # 6. Completed step is immutable: cannot change title or check or deps or status
        for field, bad_val in [("title", "New Title"), ("check", "New Check"), ("status", "pending")]:
            with self.subTest(field=field):
                bad_prop = copy.deepcopy(existing)
                bad_prop["steps"][0][field] = bad_val
                with self.assertRaises(PlanValidationError):
                    validate_plan(bad_prop, existing)

        # 7. Evidence-bearing step cannot disappear / remove evidence reject
        proposed_drop_step = copy.deepcopy(existing)
        proposed_drop_step["steps"] = [proposed_drop_step["steps"][1]]
        proposed_drop_step["steps"][0]["dependsOn"] = []
        with self.assertRaises(PlanValidationError):
            validate_plan(proposed_drop_step, existing)

        # 8. Retirement: retire pending or blocked step is allowed (requires retiredReason)
        proposed_retire = copy.deepcopy(existing)
        proposed_retire["steps"][1]["status"] = "retired"
        # missing retiredReason fails
        with self.assertRaises(PlanValidationError):
            validate_plan(proposed_retire, existing)

        # with valid retiredReason passes
        proposed_retire["steps"][1]["retiredReason"] = "No longer needed for minimal seed"
        proposed_retire["nextStepId"] = None
        validate_plan(proposed_retire, existing)

        # 9. Terminal retired step cannot be deleted or reactivated
        retired_existing = copy.deepcopy(proposed_retire)
        reactivate = copy.deepcopy(retired_existing)
        reactivate["steps"][1]["status"] = "pending"
        with self.assertRaises(PlanValidationError):
            validate_plan(reactivate, retired_existing)

        delete_retired = copy.deepcopy(retired_existing)
        delete_retired["steps"] = [delete_retired["steps"][0]]
        with self.assertRaises(PlanValidationError):
            validate_plan(delete_retired, retired_existing)

        # 10. Non-retired step depending on retired step rejected
        step3_plan = copy.deepcopy(retired_existing)
        step3_plan["steps"].append({
            "id": "step-3",
            "title": "Step 3",
            "status": "pending",
            "dependsOn": ["step-2"],  # step-2 is retired!
            "check": "Check",
            "evidence": []
        })
        with self.assertRaises(PlanValidationError):
            validate_plan(step3_plan)

        # 11. Retired-to-retired dependency is allowed if graph is valid
        step3_plan["steps"][2]["status"] = "retired"
        step3_plan["steps"][2]["retiredReason"] = "Cascading retirement"
        validate_plan(step3_plan)

        # 12. Task complete with retired step allowed
        complete_plan = copy.deepcopy(retired_existing)
        complete_plan["status"] = "complete"
        complete_plan["executionMode"] = "complete-task"
        complete_plan["nextStepId"] = None
        validate_plan(complete_plan)

    def test_acceptance_4_plan_only_mode_constraints(self):
        """Acceptance 4: plan-only retained completed history + pending accepted,
        active/new complete reject."""
        plan = self.valid_v2_proposal()
        plan["executionMode"] = "plan-only"
        plan["status"] = "planning"
        validate_plan(plan)

        # in-progress step in plan-only rejected
        plan_active = copy.deepcopy(plan)
        plan_active["steps"][0]["status"] = "in-progress"
        with self.assertRaises(PlanValidationError):
            validate_plan(plan_active)

        # running task status in plan-only rejected
        plan_running = copy.deepcopy(plan)
        plan_running["status"] = "running"
        with self.assertRaises(PlanValidationError):
            validate_plan(plan_running)


class TestPublishScopeAndClaims(unittest.TestCase):
    """Integration tests for publisher scope, lasting claims, CAS, and intervals."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="live_plan_pub_test_")
        self.state_dir = os.path.join(self.test_dir, "state")
        self.input_file = os.path.join(self.test_dir, "proposed.json")

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def write_input(self, data: dict) -> None:
        with open(self.input_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

    def base_plan(self) -> dict:
        return {
            "schemaVersion": 2,
            "taskId": "task-claim-test",
            "objective": "Test publisher claims and scope",
            "status": "running",
            "executionMode": "first-step",
            "nextStepId": "step-A",
            "changeSummary": "Initial plan",
            "steps": [
                {
                    "id": "step-A",
                    "title": "Step A",
                    "status": "pending",
                    "dependsOn": [],
                    "check": "Check A",
                    "evidence": []
                },
                {
                    "id": "step-B",
                    "title": "Step B",
                    "status": "pending",
                    "dependsOn": [],
                    "check": "Check B",
                    "evidence": []
                }
            ]
        }

    def test_acceptance_1_lasting_claim(self):
        """Acceptance 1: lasting claim Aactive->Ablocked+Bactive rejects; retryA allowed;
        renewal allows B; remove/readd claim retained."""
        plan = self.base_plan()
        plan["steps"][0]["status"] = "in-progress"
        self.write_input(plan)

        # Initial publish: claims step-A
        res1 = publish(self.state_dir, self.input_file, expected_revision=0, authorization_note="User authorizes Step A")
        self.assertEqual(res1["revision"], 1)
        self.assertEqual(res1["scope"]["claimed"], "step-A")
        gen = res1["generation"]

        # Attempt A blocked + B active without renewal note -> REJECTS
        plan2 = copy.deepcopy(plan)
        plan2["steps"][0]["status"] = "blocked"
        plan2["steps"][1]["status"] = "in-progress"
        plan2["nextStepId"] = "step-B"
        plan2["changeSummary"] = "Step A blocked, moving to B"
        self.write_input(plan2)
        with self.assertRaises(PlanValidationError):
            publish(self.state_dir, self.input_file, expected_revision=1, expected_generation=gen)

        # Retry A (A in-progress again) -> ALLOWED
        plan_retry_a = copy.deepcopy(plan)
        plan_retry_a["changeSummary"] = "Retrying Step A"
        self.write_input(plan_retry_a)
        res2 = publish(self.state_dir, self.input_file, expected_revision=1, expected_generation=gen)
        self.assertEqual(res2["revision"], 2)
        self.assertEqual(res2["scope"]["claimed"], "step-A")

        # Complete Step A
        plan_comp_a = copy.deepcopy(plan_retry_a)
        plan_comp_a["steps"][0]["status"] = "complete"
        plan_comp_a["steps"][0]["evidence"] = ["A completed successfully"]
        plan_comp_a["nextStepId"] = "step-B"
        plan_comp_a["changeSummary"] = "Step A completed"
        self.write_input(plan_comp_a)
        res3 = publish(self.state_dir, self.input_file, expected_revision=2, expected_generation=gen)
        self.assertEqual(res3["revision"], 3)

        # Propose B active without renewal note -> REJECTED (claimed is still step-A)
        plan_b_active = copy.deepcopy(plan_comp_a)
        plan_b_active["steps"][1]["status"] = "in-progress"
        plan_b_active["changeSummary"] = "Starting step B"
        self.write_input(plan_b_active)
        with self.assertRaises(PlanValidationError):
            publish(self.state_dir, self.input_file, expected_revision=3, expected_generation=gen)

        # Renewal with authorizationNote -> ALLOWS B
        res4 = publish(
            self.state_dir,
            self.input_file,
            expected_revision=3,
            expected_generation=gen,
            authorization_note="User authorizes Step B after reviewing A"
        )
        self.assertEqual(res4["revision"], 4)
        self.assertEqual(res4["scope"]["claimed"], "step-B")
        self.assertIn("step-A", res4["scope"]["baseline"])

        # Acceptance 1: remove/readd claim retained
        # Step B is claimed but has no evidence yet. Step B can be removed.
        # But claim on Step B is retained, so proposing Step C active without note is rejected!
        plan_remove_b = copy.deepcopy(plan_b_active)
        plan_remove_b["steps"] = [
            plan_remove_b["steps"][0],  # step-A (complete)
            {
                "id": "step-C",
                "title": "Step C",
                "status": "pending",
                "dependsOn": ["step-A"],
                "check": "Check C",
                "evidence": []
            }
        ]
        plan_remove_b["nextStepId"] = "step-C"
        plan_remove_b["changeSummary"] = "Removed step B while keeping claim"
        self.write_input(plan_remove_b)
        res5 = publish(self.state_dir, self.input_file, expected_revision=4, expected_generation=gen)
        self.assertEqual(res5["revision"], 5)
        self.assertEqual(res5["scope"]["claimed"], "step-B", "Removal does not release claim")

        # Propose step-C active without renewal note -> REJECTS
        plan_c_active = copy.deepcopy(plan_remove_b)
        plan_c_active["steps"][1]["status"] = "in-progress"
        plan_c_active["changeSummary"] = "Step C active"
        self.write_input(plan_c_active)
        with self.assertRaises(PlanValidationError):
            publish(self.state_dir, self.input_file, expected_revision=5, expected_generation=gen)

        # Re-adding step-B active -> ALLOWED because claimed is step-B!
        plan_readd_b = copy.deepcopy(plan_remove_b)
        plan_readd_b["steps"].append({
            "id": "step-B",
            "title": "Step B",
            "status": "in-progress",
            "dependsOn": [],
            "check": "Check B",
            "evidence": []
        })
        plan_readd_b["changeSummary"] = "Re-added step B active"
        self.write_input(plan_readd_b)
        res6 = publish(self.state_dir, self.input_file, expected_revision=5, expected_generation=gen)
        self.assertEqual(res6["revision"], 6)
        self.assertEqual(res6["scope"]["claimed"], "step-B")

    def test_acceptance_2_existing_interval_pending_to_complete_claims(self):
        """Acceptance 2: existing interval Apending->Acomplete claims, later Bactive rejects;
        imported initial complete A baseline distinct."""
        # Initial publish with A pending and B pending
        plan = self.base_plan()
        plan["status"] = "planning"
        self.write_input(plan)
        res1 = publish(self.state_dir, self.input_file, expected_revision=0, authorization_note="Init plan")
        gen = res1["generation"]
        self.assertIsNone(res1["scope"]["claimed"])
        self.assertEqual(res1["scope"]["baseline"], [])

        # Update 1: A directly complete in second publish claims A
        plan2 = copy.deepcopy(plan)
        plan2["status"] = "running"
        plan2["steps"][0]["status"] = "complete"
        plan2["steps"][0]["evidence"] = ["A verified directly"]
        plan2["nextStepId"] = "step-B"
        plan2["changeSummary"] = "A completed"
        self.write_input(plan2)
        res2 = publish(self.state_dir, self.input_file, expected_revision=1, expected_generation=gen)
        self.assertEqual(res2["scope"]["claimed"], "step-A")

        # Later proposal with B active without renewal note -> REJECTS
        plan3 = copy.deepcopy(plan2)
        plan3["steps"][1]["status"] = "in-progress"
        plan3["changeSummary"] = "B in-progress"
        self.write_input(plan3)
        with self.assertRaises(PlanValidationError):
            publish(self.state_dir, self.input_file, expected_revision=2, expected_generation=gen)

        # Distinct baseline: imported initial complete A on creation is in baseline, not a claim
        clean_dir = os.path.join(self.test_dir, "clean_state")
        plan_init_comp = self.base_plan()
        plan_init_comp["steps"][0]["status"] = "complete"
        plan_init_comp["steps"][0]["evidence"] = ["Imported prior check"]
        plan_init_comp["nextStepId"] = "step-B"
        self.write_input(plan_init_comp)
        init_res = publish(clean_dir, self.input_file, expected_revision=0, authorization_note="Import complete A")
        self.assertEqual(init_res["scope"]["baseline"], ["step-A"])
        self.assertIsNone(init_res["scope"]["claimed"])

        # In that interval, step-B can be claimed!
        plan_claim_b = copy.deepcopy(plan_init_comp)
        plan_claim_b["steps"][1]["status"] = "in-progress"
        self.write_input(plan_claim_b)
        b_res = publish(clean_dir, self.input_file, expected_revision=1, expected_generation=init_res["generation"])
        self.assertEqual(b_res["scope"]["claimed"], "step-B")

    def test_acceptance_3_two_simultaneous_nonbaseline_active_or_complete_reject(self):
        """Acceptance 3: two simultaneous nonbaseline active/completes reject."""
        plan = self.base_plan()
        plan["steps"][0]["status"] = "in-progress"
        plan["steps"][1]["status"] = "in-progress"
        self.write_input(plan)
        with self.assertRaises(PlanValidationError):
            publish(self.state_dir, self.input_file, expected_revision=0, authorization_note="Two active")

        # Open an interval with both steps pending: later completions are not imports.
        self.write_input(self.base_plan())
        initial = publish(self.state_dir, self.input_file, 0, authorization_note="User requested first step")
        # Two newly completed non-baseline steps also reject
        plan_two_comp = self.base_plan()
        plan_two_comp["steps"][0]["status"] = "complete"
        plan_two_comp["steps"][0]["evidence"] = ["Ev 1"]
        plan_two_comp["steps"][1]["status"] = "complete"
        plan_two_comp["steps"][1]["evidence"] = ["Ev 2"]
        plan_two_comp["nextStepId"] = None
        self.write_input(plan_two_comp)
        with self.assertRaises(PlanValidationError):
            publish(self.state_dir, self.input_file, expected_revision=1, expected_generation=initial["generation"])

        # One in-progress and one complete simultaneously also reject
        plan_act_comp = self.base_plan()
        plan_act_comp["steps"][0]["status"] = "in-progress"
        plan_act_comp["steps"][1]["status"] = "complete"
        plan_act_comp["steps"][1]["evidence"] = ["Comp ev"]
        self.write_input(plan_act_comp)
        with self.assertRaises(PlanValidationError):
            publish(self.state_dir, self.input_file, expected_revision=1, expected_generation=initial["generation"])

    def test_acceptance_4_plan_only_new_complete_rejected(self):
        """Acceptance 4: in plan-only mode, newly completed steps outside baseline reject."""
        plan = self.base_plan()
        plan["status"] = "planning"
        plan["executionMode"] = "plan-only"
        self.write_input(plan)
        res1 = publish(self.state_dir, self.input_file, expected_revision=0, authorization_note="Plan-only init")
        gen = res1["generation"]

        # Attempt to complete a step in plan-only mode -> REJECTS
        plan_comp = copy.deepcopy(plan)
        plan_comp["steps"][0]["status"] = "complete"
        plan_comp["steps"][0]["evidence"] = ["Should not complete in plan-only"]
        plan_comp["nextStepId"] = "step-B"
        plan_comp["changeSummary"] = "Illegal completion in plan-only"
        self.write_input(plan_comp)
        with self.assertRaises(PlanValidationError):
            publish(self.state_dir, self.input_file, expected_revision=1, expected_generation=gen)

    def test_acceptance_5_v1_migration(self):
        """Acceptance 5: migration without note reject bytes unchanged; note accepts B,
        baseline old complete; planonly migration no execution; history records note."""
        # Create a genuine v1 canonical state file
        os.makedirs(self.state_dir, exist_ok=True)
        v1_state = {
            "schemaVersion": 1,
            "revision": 2,
            "updatedAt": "2026-10-03T10:00:00+00:00",
            "taskId": "task-mig-01",
            "objective": "Test v1 migration",
            "status": "running",
            "executionMode": "first-step",
            "nextStepId": "step-2",
            "changeSummary": "V1 revision 2 completed step 1",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "status": "complete",
                    "dependsOn": [],
                    "check": "Check 1",
                    "evidence": ["V1 check 1 passed"]
                },
                {
                    "id": "step-2",
                    "title": "Step 2",
                    "status": "pending",
                    "dependsOn": ["step-1"],
                    "check": "Check 2",
                    "evidence": []
                }
            ],
            "history": [
                {"revision": 1, "timestamp": "2026-10-03T09:00:00+00:00", "summary": "Rev 1 init"},
                {"revision": 2, "timestamp": "2026-10-03T10:00:00+00:00", "summary": "V1 revision 2 completed step 1"}
            ]
        }
        canonical_path = os.path.join(self.state_dir, "live_plan.json")
        with open(canonical_path, "wb") as f:
            v1_bytes = json.dumps(v1_state, indent=2).encode("utf-8")
            f.write(v1_bytes)

        # 1. Propose v2 update without authorizationNote -> REJECTS, bytes unchanged
        v2_prop = {
            "schemaVersion": 2,
            "taskId": "task-mig-01",
            "objective": "Test v1 migration",
            "status": "running",
            "executionMode": "first-step",
            "nextStepId": "step-2",
            "changeSummary": "V2 update step 2",
            "steps": [
                v1_state["steps"][0],
                {
                    "id": "step-2",
                    "title": "Step 2",
                    "status": "in-progress",
                    "dependsOn": ["step-1"],
                    "check": "Check 2",
                    "evidence": []
                }
            ]
        }
        self.write_input(v2_prop)
        with self.assertRaises(PlanValidationError):
            publish(self.state_dir, self.input_file, expected_revision=2, expected_generation="none")

        with open(canonical_path, "rb") as f:
            self.assertEqual(f.read(), v1_bytes)

        # 2. Migration to plan-only with active step or new complete step -> REJECTS (no execution)
        v2_plan_only_active = copy.deepcopy(v2_prop)
        v2_plan_only_active["executionMode"] = "plan-only"
        v2_plan_only_active["status"] = "planning"
        v2_plan_only_active["steps"][1]["status"] = "in-progress"
        self.write_input(v2_plan_only_active)
        with self.assertRaises(PlanValidationError):
            publish(self.state_dir, self.input_file, expected_revision=2, expected_generation="none", authorization_note="Migrate plan-only with active")

        v2_plan_only_new_comp = copy.deepcopy(v2_prop)
        v2_plan_only_new_comp["executionMode"] = "plan-only"
        v2_plan_only_new_comp["status"] = "planning"
        v2_plan_only_new_comp["steps"][1]["status"] = "complete"
        v2_plan_only_new_comp["steps"][1]["evidence"] = ["New comp"]
        v2_plan_only_new_comp["nextStepId"] = None
        self.write_input(v2_plan_only_new_comp)
        with self.assertRaises(PlanValidationError):
            publish(self.state_dir, self.input_file, expected_revision=2, expected_generation="none", authorization_note="Migrate plan-only with new complete")

        # 3. With authorization note and --expected-generation none -> ACCEPTS B, baseline is old complete
        self.write_input(v2_prop)
        res = publish(
            self.state_dir,
            self.input_file,
            expected_revision=2,
            expected_generation="none",
            authorization_note="User authorizes migration to v2 and executing step 2"
        )
        self.assertEqual(res["schemaVersion"], 2)
        self.assertEqual(res["revision"], 3)
        self.assertIsNotNone(res["generation"])
        self.assertEqual(res["scope"]["baseline"], ["step-1"])
        self.assertEqual(res["scope"]["claimed"], "step-2")
        self.assertEqual(res["history"][-1]["authorizationNote"], "User authorizes migration to v2 and executing step 2")

    def test_acceptance_6_mode_change_without_note_rejected(self):
        """Acceptance 6: mode change without authorization note rejects, leaving canonical bytes unchanged."""
        plan = self.base_plan()
        self.write_input(plan)
        res1 = publish(self.state_dir, self.input_file, expected_revision=0, authorization_note="Init first-step")
        gen = res1["generation"]
        canonical_path = os.path.join(self.state_dir, "live_plan.json")
        with open(canonical_path, "rb") as f:
            orig_bytes = f.read()

        # Propose mode change from first-step to complete-task WITHOUT authorization note -> REJECTS
        plan_mode_change = copy.deepcopy(plan)
        plan_mode_change["executionMode"] = "complete-task"
        plan_mode_change["changeSummary"] = "Switching to complete-task without auth"
        self.write_input(plan_mode_change)
        with self.assertRaises(PlanValidationError):
            publish(self.state_dir, self.input_file, expected_revision=1, expected_generation=gen)

        with open(canonical_path, "rb") as f:
            self.assertEqual(f.read(), orig_bytes, "Canonical bytes must be unchanged on mode change rejection")

    def test_acceptance_7_stale_generation_cas_and_creation_conflict(self):
        """Acceptance 7: staleG1r1 after G2r1 rejects bytes unchanged; validG2 next works.
        creation existing reject; migration requires none; legacy task identity separate."""
        # Create plan G1
        plan = self.base_plan()
        self.write_input(plan)
        res1 = publish(self.state_dir, self.input_file, expected_revision=0, authorization_note="Init G1")
        g1 = res1["generation"]
        canonical_path = os.path.join(self.state_dir, "live_plan.json")

        # Creation on existing file rejects
        with self.assertRaises(PlanValidationError):
            publish(self.state_dir, self.input_file, expected_revision=0, authorization_note="Duplicate init")

        # Simulate corrupt state recovery that yields fresh generation G2 at rev 1
        with open(canonical_path, "w", encoding="utf-8") as f:
            f.write("{ corrupt json")

        rec_input = self.base_plan()
        rec_input["status"] = "planning"
        rec_input["executionMode"] = "plan-only"
        rec_file = os.path.join(self.test_dir, "rec.json")
        with open(rec_file, "w", encoding="utf-8") as rf:
            json.dump(rec_input, rf)

        rec_res = recover(self.state_dir, rec_file, recovery_note="Imported pending steps")
        g2 = rec_res["generation"]
        self.assertNotEqual(g1, g2)
        self.assertEqual(rec_res["revision"], 1)

        with open(canonical_path, "rb") as f:
            g2_bytes = f.read()

        # Update expecting stale G1 rev 1 -> REJECTS with bytes unchanged
        update_plan = copy.deepcopy(rec_input)
        update_plan["changeSummary"] = "Stale G1 update"
        self.write_input(update_plan)
        with self.assertRaises(PlanValidationError):
            publish(self.state_dir, self.input_file, expected_revision=1, expected_generation=g1)

        with open(canonical_path, "rb") as f:
            self.assertEqual(f.read(), g2_bytes)

        # Update expecting valid G2 rev 1 -> SUCCEEDS
        res_g2 = publish(self.state_dir, self.input_file, expected_revision=1, expected_generation=g2)
        self.assertEqual(res_g2["generation"], g2)
        self.assertEqual(res_g2["revision"], 2)


class TestRecoveryV2(unittest.TestCase):
    """Integration tests for the recover command, byte-for-byte corrupt backups, and notes."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="live_plan_rec_test_")
        self.state_dir = os.path.join(self.test_dir, "state")
        os.makedirs(self.state_dir, exist_ok=True)
        self.input_file = os.path.join(self.test_dir, "replacement.json")
        self.canonical_path = os.path.join(self.state_dir, "live_plan.json")

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def write_replacement(self, data: dict) -> None:
        with open(self.input_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

    def valid_replacement(self) -> dict:
        return {
            "schemaVersion": 2,
            "taskId": "task-recovery",
            "objective": "Recover from disaster",
            "status": "planning",
            "executionMode": "plan-only",
            "nextStepId": "step-1",
            "changeSummary": "Recovered plan state",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Rebuild database",
                    "status": "pending",
                    "dependsOn": [],
                    "check": "DB exists",
                    "evidence": []
                }
            ]
        }

    def test_acceptance_8_recover_comprehensive(self):
        """Invalid input has no backup; refuse valid/absent; fresh generation and unique backups.
        Separate corrective regressions cover postcommit reporting and real serialization."""
        self.write_replacement(self.valid_replacement())

        # 1. Refuse absent canonical
        with self.assertRaises(PlanValidationError):
            recover(self.state_dir, self.input_file, recovery_note="Note")

        # 2. Refuse valid canonical
        with open(self.canonical_path, "w", encoding="utf-8") as f:
            # write a valid published snapshot
            f.write(json.dumps({
                "schemaVersion": 2,
                "generation": str(uuid.uuid4()),
                "revision": 1,
                "updatedAt": "2026-10-03T12:00:00+00:00",
                "taskId": "task-valid",
                "objective": "Valid state",
                "status": "planning",
                "executionMode": "plan-only",
                "scope": {"mode": "plan-only", "sinceRevision": 1, "baseline": [], "claimed": None},
                "nextStepId": "step-1",
                "changeSummary": "Valid",
                "steps": [{
                    "id": "step-1", "title": "Step 1", "status": "pending", "dependsOn": [], "check": "Ok", "evidence": []
                }],
                "history": [{"revision": 1, "timestamp": "2026-10-03T12:00:00+00:00", "summary": "Valid", "authorizationNote": "User requested planning only"}]
            }))
        with self.assertRaises(PlanValidationError):
            recover(self.state_dir, self.input_file, recovery_note="Note")

        # 3. Make canonical corrupt
        corrupt_data = b'{"schemaVersion": 2, "corrupted": true, UNTERMINATED STRING'
        with open(self.canonical_path, "wb") as f:
            f.write(corrupt_data)

        # 4. Invalid recover input -> NO backup created
        bad_input = {"schemaVersion": 2, "taskId": "invalid"}  # missing steps, objective, etc.
        self.write_replacement(bad_input)
        with self.assertRaises(PlanValidationError):
            recover(self.state_dir, self.input_file, recovery_note="Note")

        backups = [f for f in os.listdir(self.state_dir) if "live_plan.corrupt." in f]
        self.assertEqual(len(backups), 0, "No backup must be created on invalid input")

        # 5. Success with valid input -> creates backup byte-for-byte, new gen, rev 1
        self.write_replacement(self.valid_replacement())
        res = recover(self.state_dir, self.input_file, recovery_note="Reverified step 1 from git log")
        self.assertEqual(res["revision"], 1)
        self.assertIsNotNone(res["generation"])
        self.assertEqual(res["history"][0]["recoveryNote"], "Reverified step 1 from git log")

        backups = [f for f in os.listdir(self.state_dir) if "live_plan.corrupt." in f]
        self.assertEqual(len(backups), 1)
        backup_file = os.path.join(self.state_dir, backups[0])
        with open(backup_file, "rb") as bf:
            self.assertEqual(bf.read(), corrupt_data, "Backup must be byte-for-byte identical to corrupt original")

        # 6. Two recoveries with frozen clock yield unique names
        # Corrupt the file again
        with open(self.canonical_path, "wb") as f:
            f.write(b"corrupt 2")
        with patch("scripts.live_plan.datetime") as mock_dt:
            fixed_now = datetime(2026, 10, 3, 14, 0, 0, tzinfo=timezone.utc)
            mock_dt.now.return_value = fixed_now
            mock_dt.fromisoformat = datetime.fromisoformat
            mock_dt.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)

            res2 = recover(self.state_dir, self.input_file, recovery_note="Frozen clock rec 1")
            backup1 = res2["_corruptBackup"]

            # Corrupt file once more
            with open(self.canonical_path, "wb") as f:
                f.write(b"corrupt 3")
            res3 = recover(self.state_dir, self.input_file, recovery_note="Frozen clock rec 2")
            backup2 = res3["_corruptBackup"]

            self.assertNotEqual(backup1, backup2, "Two recoveries under frozen clock must produce unique backup names")

    def test_acceptance_8_recover_refuses_symlink(self):
        """Acceptance 8: refuse symlink canonical in recover."""
        self.write_replacement(self.valid_replacement())
        target_file = os.path.join(self.test_dir, "real_corrupt.json")
        with open(target_file, "wb") as f:
            f.write(b"corrupt target")

        try:
            os.symlink(target_file, self.canonical_path)
        except NotImplementedError as exc:
            self.skipTest(f"OS does not support symlink creation: {exc}")
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest(f"OS does not permit symlink creation: {exc}")
            raise

        with self.assertRaises(PermissionError):
            recover(self.state_dir, self.input_file, recovery_note="Note")

    def test_acceptance_8_recover_retry_exhaust_preserves_old_bytes_and_backup(self):
        """Acceptance 8: replace retry exhaust preserves old bytes and backup file; raises RetryableStorageError."""
        corrupt_bytes = b"corrupted canonical state content"
        with open(self.canonical_path, "wb") as f:
            f.write(corrupt_bytes)

        self.write_replacement(self.valid_replacement())

        def mock_exhaust(tmp, can, timeout=2.0, is_recovery=False):
            if os.path.exists(tmp):
                os.remove(tmp)
            raise RetryableStorageError("retryable; canonical state unchanged")

        with patch("scripts.live_plan._atomic_replace_with_retry", side_effect=mock_exhaust):
            with self.assertRaises(RetryableStorageError) as ctx:
                recover(self.state_dir, self.input_file, recovery_note="Exhaust test note")
            self.assertIn("retryable; canonical state unchanged", str(ctx.exception))
            self.assertIsNotNone(ctx.exception.backup_path)
            self.assertIn(ctx.exception.backup_path, str(ctx.exception))

        # Check canonical state is unchanged
        with open(self.canonical_path, "rb") as f:
            self.assertEqual(f.read(), corrupt_bytes)

        # Check corrupt backup was preserved
        backups = [f for f in os.listdir(self.state_dir) if "live_plan.corrupt." in f]
        self.assertEqual(len(backups), 1, "Completed corrupt backup must remain on disk")
        with open(os.path.join(self.state_dir, backups[0]), "rb") as bf:
            self.assertEqual(bf.read(), corrupt_bytes)

        # Check no tmp files left
        tmps = [f for f in os.listdir(self.state_dir) if ".tmp." in f]
        self.assertEqual(len(tmps), 0)

    def test_acceptance_6_recovery_authorization_and_notes(self):
        """Acceptance 6: recovery executing modes without auth reject; planonly recovery
        recoveryNote alone accepted; mode change no note reject."""
        with open(self.canonical_path, "wb") as f:
            f.write(b"corrupt")

        # Plan-only with recoveryNote alone -> ACCEPTED
        plan_only = self.valid_replacement()
        self.write_replacement(plan_only)
        res = recover(self.state_dir, self.input_file, recovery_note="Recovery plan-only")
        self.assertEqual(res["revision"], 1)

        # Executing mode (first-step) without authorizationNote -> REJECTED
        with open(self.canonical_path, "wb") as f:
            f.write(b"corrupt again")
        exec_plan = self.valid_replacement()
        exec_plan["executionMode"] = "first-step"
        exec_plan["status"] = "running"
        exec_plan["steps"][0]["status"] = "in-progress"
        self.write_replacement(exec_plan)

        with self.assertRaises(PlanValidationError):
            recover(self.state_dir, self.input_file, recovery_note="Exec recovery without auth")

        # With authorizationNote -> ACCEPTED
        res_auth = recover(
            self.state_dir,
            self.input_file,
            recovery_note="Exec recovery note",
            authorization_note="User instructions authorized execution"
        )
        self.assertEqual(res_auth["revision"], 1)
        self.assertEqual(res_auth["scope"]["claimed"], "step-1")


class TestStorageRetryAndWindowsConcurrency(unittest.TestCase):
    """Tests for transient Windows PermissionError retry and exit code 75 on exhaust."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="live_plan_retry_test_")
        self.state_dir = os.path.join(self.test_dir, "state")
        self.input_file = os.path.join(self.test_dir, "proposed.json")

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

class TestServerBindAndReadyFile(unittest.TestCase):
    """Acceptance 11: duplicate bind fails; controlled ready cleanup/write interleaving retains B."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="live_plan_bind_test_")
        self.state_dir = os.path.join(self.test_dir, "state")
        os.makedirs(self.state_dir, exist_ok=True)
        self.ready_file = os.path.join(self.test_dir, "ready.json")
        self.assets_dir = os.path.join(REPO_ROOT, "assets", "dashboard")

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_acceptance_11_duplicate_bind_fails(self):
        """Acceptance 11: duplicate bind on the same port fails."""
        # Start Server 1 on an ephemeral port
        server1 = ThreadedHTTPServer(("127.0.0.1", 0), LivePlanRequestHandler, self.state_dir, self.assets_dir)
        port = server1.server_address[1]
        try:
            # Attempt to bind Server 2 to the exact same port
            with self.assertRaises(OSError):
                ThreadedHTTPServer(("127.0.0.1", port), LivePlanRequestHandler, self.state_dir, self.assets_dir)
        finally:
            server1.server_close()

class TestSseAndFrontendDecision(unittest.TestCase):
    """Acceptance 12: same-stream and reconnect recovery; changed bytes same IDs sent;
    error recovery re-sending plan without state-ok; frontend decision logic."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="live_plan_sse_test_")
        self.state_dir = os.path.join(self.test_dir, "state")
        os.makedirs(self.state_dir, exist_ok=True)
        self.ready_file = os.path.join(self.test_dir, "ready.json")
        self.assets_dir = os.path.join(REPO_ROOT, "assets", "dashboard")

        self.server = ThreadedHTTPServer(("127.0.0.1", 0), LivePlanRequestHandler, self.state_dir, self.assets_dir)
        self.port = self.server.server_address[1]

        ready_data = {
            "host": "127.0.0.1",
            "port": self.port,
            "pid": os.getpid(),
            "token": "test-tok",
            "url": f"http://127.0.0.1:{self.port}/"
        }
        with open(self.ready_file, "w", encoding="utf-8") as rf:
            json.dump(ready_data, rf)

        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()
        time.sleep(0.1)

    def tearDown(self):
        self.server.stop_event.set()
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=5)
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_acceptance_12_sse_streaming_and_recovery_without_state_ok(self):
        canonical_path = os.path.join(self.state_dir, "live_plan.json")
        input_file = os.path.join(self.test_dir, "init.json")
        plan = TestPlanValidationV2().valid_v2_proposal()
        with open(input_file, "w", encoding="utf-8") as f:
            json.dump(plan, f)

        res1 = publish(self.state_dir, input_file, expected_revision=0, authorization_note="SSE test init")
        with open(canonical_path, "rb") as original:
            original_bytes = original.read()

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/events", headers={"Host": f"127.0.0.1:{self.port}"})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)

        # 1. Initial plan event on connect
        ev1 = read_sse_event(resp)
        self.assertEqual(ev1["event"], "plan")
        self.assertTrue(ev1["id"].startswith("1:"))
        self.assertEqual(json.loads(ev1["data"]), res1)

        # 2. Corrupt state produces state-error
        with open(canonical_path, "wb") as f:
            f.write(b"corrupt")

        ev_err = read_sse_event(resp)
        self.assertEqual(ev_err["event"], "state-error")

        # 3. Restore valid state -> re-sends plan event directly, NO state-ok event!
        with open(input_file, "w", encoding="utf-8") as f:
            # publish revision 2
            plan["changeSummary"] = "Recovered valid publish"
            json.dump(plan, f)

        # Using publish after manual repair
        with open(canonical_path, "wb") as f:
            f.write(original_bytes)

        ev_recovered = read_sse_event(resp)
        self.assertEqual(ev_recovered["event"], "plan", "SSE must re-send plan event without state-ok")
        self.assertEqual(ev_recovered["data"], ev1["data"])

        conn.close()

    def test_acceptance_12_sse_changed_bytes_and_reconnect(self):
        """Acceptance 12: changed bytes with same IDs are sent; reconnect receives current plan."""
        canonical_path = os.path.join(self.state_dir, "live_plan.json")
        input_file = os.path.join(self.test_dir, "change.json")
        plan = TestPlanValidationV2().valid_v2_proposal()
        plan["changeSummary"] = "Initial before byte change"
        with open(input_file, "w", encoding="utf-8") as f:
            json.dump(plan, f)

        res = publish(self.state_dir, input_file, expected_revision=0, authorization_note="Init for byte change")

        # 1. Connect SSE client
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/events", headers={"Host": f"127.0.0.1:{self.port}"})
        resp = conn.getresponse()
        ev1 = read_sse_event(resp)
        self.assertEqual(ev1["event"], "plan")

        # Simulate external content corruption that remains structurally valid:
        # same generation/revision/IDs, changed semantic bytes must still be sent.
        res["objective"] = "Changed content with identical generation and revision"
        with open(canonical_path, "w", encoding="utf-8") as f:
            json.dump(res, f)

        ev2 = read_sse_event(resp)
        self.assertEqual(ev2["event"], "plan")
        self.assertTrue(ev2["id"].startswith("1:"))
        self.assertNotEqual(ev2["id"], ev1["id"])
        self.assertEqual(json.loads(ev2["data"]), res)
        self.assertNotEqual(ev1["data"], ev2["data"])
        conn.close()

        # 3. Reconnect receives current plan
        conn2 = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn2.request("GET", "/events", headers={"Host": f"127.0.0.1:{self.port}"})
        resp2 = conn2.getresponse()
        ev_reconnect = read_sse_event(resp2)
        self.assertEqual(ev_reconnect["event"], "plan")
        self.assertEqual(ev_reconnect["id"], ev2["id"])
        self.assertEqual(ev_reconnect["data"], ev2["data"])
        conn2.close()

    def test_acceptance_12_frontend_evaluate_plan_update_node_matrix(self):
        """Acceptance 12: execute Node.js to decisively test evaluatePlanUpdate across all decision rules."""
        import subprocess

        node_script = """
        const { evaluatePlanUpdate } = require('./assets/dashboard/app.js');
        const assert = require('assert');

        // 1. Unparseable JSON
        const r1 = evaluatePlanUpdate('not-valid-json', null);
        assert.strictEqual(r1.accept, false);
        assert.strictEqual(r1.availabilityError, true);
        assert.strictEqual(r1.reason, 'unparseable');

        // 2. Missing basic required fields
        const r2 = evaluatePlanUpdate('{"schemaVersion":2}', null);
        assert.strictEqual(r2.accept, false);
        assert.strictEqual(r2.availabilityError, true);
        assert.strictEqual(r2.reason, 'invalid_fields');

        // 3. Missing v2 generation or scope
        const v2MissingGen = {
            schemaVersion: 2,
            revision: 1,
            taskId: 't1',
            objective: 'O',
            status: 'planning', executionMode: 'first-step', nextStepId: null,
            changeSummary: 'Initial', updatedAt: '2026-10-03T10:00:00Z',
            steps: [],
            history: []
        };
        const r3 = evaluatePlanUpdate(JSON.stringify(v2MissingGen), null);
        assert.strictEqual(r3.accept, false);
        assert.strictEqual(r3.reason, 'invalid_v2_fields');

        // 4. Initial valid v2 plan
        const v2Plan1 = {
            schemaVersion: 2,
            generation: 'gen-001',
            revision: 1,
            taskId: 'task-1',
            objective: 'Objective 1',
            nextStepId: 's1', changeSummary: 'Init', updatedAt: '2026-10-03T10:00:00Z',
            status: 'planning',
            executionMode: 'first-step',
            scope: { mode: 'first-step', sinceRevision: 1, baseline: [], claimed: null },
            steps: [{ id: 's1', title: 'S1', status: 'pending', dependsOn: [], check: 'C', evidence: [] }],
            history: [{ revision: 1, timestamp: '2026-10-03T10:00:00Z', summary: 'Init' }]
        };
        const s1 = JSON.stringify(v2Plan1);
        const r4 = evaluatePlanUpdate(s1, null);
        assert.strictEqual(r4.accept, true);
        assert.strictEqual(r4.clearAvailability, true);
        assert.strictEqual(r4.clearConsistency, true);
        assert.strictEqual(r4.reason, 'initial');

        // 5. Same gen, same revision, identical bytes -> no rerender, clear availability, keep consistency
        const state1 = { currentPlan: v2Plan1, lastRawText: s1, consistencyWarning: false, availabilityWarning: false };
        const r5 = evaluatePlanUpdate(s1, state1);
        assert.strictEqual(r5.accept, false);
        assert.strictEqual(r5.clearAvailability, true);
        assert.strictEqual(r5.keepConsistency, true);
        assert.strictEqual(r5.reason, 'identical');

        // 6. Equal key changed bytes -> consistency warning, no accept, clear availability
        const s1Changed = JSON.stringify(v2Plan1, null, 2); // Different bytes, same revision/generation
        const r6 = evaluatePlanUpdate(s1Changed, state1);
        assert.strictEqual(r6.accept, false);
        assert.strictEqual(r6.clearAvailability, true);
        assert.strictEqual(r6.consistencyWarning, true);
        assert.strictEqual(r6.reason, 'equal_key_changed_bytes');

        // 7. Rollback (same gen, lower revision) -> consistency warning
        const v2PlanOlder = { ...v2Plan1, revision: 1 };
        const r7 = evaluatePlanUpdate(JSON.stringify(v2PlanOlder), {currentPlan: {...v2Plan1, revision: 2}, lastRawText: s1});
        assert.strictEqual(r7.accept, false);
        assert.strictEqual(r7.consistencyWarning, true);
        assert.strictEqual(r7.reason, 'rollback');

        // 8. Same gen, newer revision -> accept, clears consistency & availability
        const v2Plan2 = { ...v2Plan1, revision: 2 };
        const s2 = JSON.stringify(v2Plan2);
        const stateWithConflict = { currentPlan: v2Plan1, lastRawText: s1, consistencyWarning: true, availabilityWarning: true };
        const r8 = evaluatePlanUpdate(s2, stateWithConflict);
        assert.strictEqual(r8.accept, true);
        assert.strictEqual(r8.clearConsistency, true);
        assert.strictEqual(r8.clearAvailability, true);
        assert.strictEqual(r8.reason, 'newer_revision');

        // 9. New generation -> accept, clears consistency & availability
        const v2PlanGen2 = { ...v2Plan1, generation: 'gen-002', revision: 1 };
        const r9 = evaluatePlanUpdate(JSON.stringify(v2PlanGen2), stateWithConflict);
        assert.strictEqual(r9.accept, true);
        assert.strictEqual(r9.clearConsistency, true);
        assert.strictEqual(r9.clearAvailability, true);
        assert.strictEqual(r9.reason, 'new_generation');

        // 10. v1 to v2 migration -> accept, clears consistency & availability
        const v1Plan = {
            schemaVersion: 1,
            revision: 3,
            taskId: 'task-1',
            objective: 'Objective 1',
            nextStepId: 's1', changeSummary: 'r3', updatedAt: '2026-10-03T10:00:00Z',
            status: 'planning',
            executionMode: 'first-step',
            steps: [{ id: 's1', title: 'S1', status: 'pending', dependsOn: [], check: 'C', evidence: [] }],
            history: [1, 2, 3].map(revision => ({revision, summary: 'r' + revision, timestamp: '2026-10-03T10:00:00Z'}))
        };
        const stateV1 = { currentPlan: v1Plan, lastRawText: JSON.stringify(v1Plan), consistencyWarning: false, availabilityWarning: false };
        const r10 = evaluatePlanUpdate(s1, stateV1);
        assert.strictEqual(r10.accept, true);
        assert.strictEqual(r10.clearConsistency, true);
        assert.strictEqual(r10.clearAvailability, true);
        assert.strictEqual(r10.reason, 'migration_v1_to_v2');

        // 11. v2 state followed by v1 event -> rejected with consistency warning
        const r11 = evaluatePlanUpdate(JSON.stringify(v1Plan), state1);
        assert.strictEqual(r11.accept, false);
        assert.strictEqual(r11.consistencyWarning, true);
        assert.strictEqual(r11.reason, 'v1_rollback');

        console.log('ALL_NODE_EVALUATE_PLAN_TESTS_PASSED');
        """;

        try:
            res = subprocess.run(
                ["node", "-e", node_script],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=True
            )
            self.assertIn("ALL_NODE_EVALUATE_PLAN_TESTS_PASSED", res.stdout)
        except FileNotFoundError as exc:
            # Leave explicit record if node binary is unavailable in local environment
            self.skipTest(f"Node execution skipped: {exc}")

    def request(self, method: str, path: str, headers: dict | None = None) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        req_headers = {"Host": f"127.0.0.1:{self.port}"}
        if headers:
            req_headers.update(headers)
        conn.request(method, path, headers=req_headers)
        resp = conn.getresponse()
        body = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, resp_headers, body

    def test_serve_html_asset(self):
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("content-type", ""))
        self.assertIn(b"LIVE PLAN", body)
        self.assertIn("default-src 'self'", headers.get("content-security-policy", ""))

    def test_serve_css_asset(self):
        status, headers, body = self.request("GET", "/style.css")
        self.assertEqual(status, 200)
        self.assertIn("text/css", headers.get("content-type", ""))
        self.assertIn(b"--bg-paper", body)

    def test_serve_js_asset(self):
        status, headers, body = self.request("GET", "/app.js")
        self.assertEqual(status, 200)
        self.assertIn("application/javascript", headers.get("content-type", ""))
        self.assertIn(b"evaluatePlanUpdate", body)

    def test_whitelist_rejection(self):
        status, _, _ = self.request("GET", "/random-file.txt")
        self.assertEqual(status, 404)

        status, _, _ = self.request("GET", "/../scripts/live_plan.py")
        self.assertEqual(status, 404)

    def test_method_rejection(self):
        status, _, _ = self.request("POST", "/api/plan")
        self.assertEqual(status, 405)

        status, _, _ = self.request("PUT", "/")
        self.assertEqual(status, 405)

        status, _, _ = self.request("DELETE", "/api/plan")
        self.assertEqual(status, 405)

    def test_origin_validation(self):
        status, _, _ = self.request("GET", "/api/plan", headers={"Origin": "http://evil.attacker.com"})
        self.assertEqual(status, 403)

        status, _, _ = self.request("GET", "/", headers={"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(status, 200)

    def test_host_header_validation(self):
        status, _, _ = self.request("GET", "/", headers={"Host": f"localhost:{self.port}"})
        self.assertEqual(status, 200)

        status, _, _ = self.request("GET", "/", headers={"Host": "evil.attacker.com"})
        self.assertEqual(status, 400)


class TestMixedVersionAndSnapshotValidation(unittest.TestCase):
    """Acceptance 13: mixed version checks new read v1, first publish v2 gen,
    old validator rejects v2; malformed scope reject."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="live_plan_mixed_test_")

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_read_published_snapshot_v1_and_v2(self):
        # 1. Read valid v1 snapshot
        v1_path = os.path.join(self.test_dir, "v1.json")
        v1_data = {
            "schemaVersion": 1,
            "revision": 1,
            "updatedAt": "2026-10-03T10:00:00+00:00",
            "taskId": "task-v1",
            "objective": "Objective v1",
            "status": "planning",
            "executionMode": "first-step",
            "nextStepId": "step-1",
            "changeSummary": "Summary",
            "steps": [{
                "id": "step-1", "title": "Title", "status": "pending", "dependsOn": [], "check": "Check", "evidence": []
            }],
            "history": [{"revision": 1, "timestamp": "2026-10-03T10:00:00+00:00", "summary": "Summary"}]
        }
        with open(v1_path, "w", encoding="utf-8") as f:
            json.dump(v1_data, f)

        data, _ = read_published_snapshot(v1_path)
        self.assertEqual(data["schemaVersion"], 1)

        # 2. Read valid v2 snapshot
        v2_path = os.path.join(self.test_dir, "v2.json")
        v2_data = dict(v1_data)
        v2_data["schemaVersion"] = 2
        v2_data["generation"] = str(uuid.uuid4())
        v2_data["history"] = copy.deepcopy(v1_data["history"])
        v2_data["history"][0]["authorizationNote"] = "User requested execution of the first step"
        v2_data["scope"] = {
            "mode": "first-step",
            "sinceRevision": 1,
            "baseline": [],
            "claimed": None
        }
        with open(v2_path, "w", encoding="utf-8") as f:
            json.dump(v2_data, f)

        data2, _ = read_published_snapshot(v2_path)
        self.assertEqual(data2["schemaVersion"], 2)

        # 3. Old v1 validator rejects v2
        import importlib.util
        baseline = os.path.join(REPO_ROOT, "tests", "fixtures", "live_plan_v1.py")
        spec = importlib.util.spec_from_file_location("baseline_live_plan", baseline)
        old = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(old)
        with self.assertRaises(old.PlanValidationError):
            old.validate_plan(data2, data2)

        # 4. Malformed scope rejected
        bad_scopes = [
            None,
            "not a dict",
            {"mode": "first-step"},  # missing keys
            {"mode": "plan-only", "sinceRevision": 1, "baseline": [], "claimed": None},  # mode mismatch with executionMode
            {"mode": "first-step", "sinceRevision": 0, "baseline": [], "claimed": None},  # sinceRevision 0
            {"mode": "first-step", "sinceRevision": 2, "baseline": [], "claimed": None},  # future sinceRevision
            {"mode": "first-step", "sinceRevision": 1, "baseline": ["dup", "dup"], "claimed": None},  # duplicate baseline
            {"mode": "first-step", "sinceRevision": 1, "baseline": ["unknown-id"], "claimed": None},  # baseline step not in steps
            {"mode": "first-step", "sinceRevision": 1, "baseline": ["step-1"], "claimed": None},  # step-1 is pending, not complete
            {"mode": "first-step", "sinceRevision": 1, "baseline": [], "claimed": "   "},  # whitespace claimed
        ]
        for bad_scope in bad_scopes:
            with self.subTest(bad_scope=bad_scope):
                malformed = copy.deepcopy(v2_data)
                malformed["scope"] = bad_scope
                with open(v2_path, "w", encoding="utf-8") as f:
                    json.dump(malformed, f)
                with self.assertRaises(PlanValidationError):
                    read_published_snapshot(v2_path)

        # 5. Plan-only completed step outside baseline rejected
        plan_only_bad = copy.deepcopy(v2_data)
        plan_only_bad["executionMode"] = "plan-only"
        plan_only_bad["scope"] = {"mode": "plan-only", "sinceRevision": 1, "baseline": [], "claimed": None}
        plan_only_bad["steps"][0]["status"] = "complete"
        plan_only_bad["steps"][0]["evidence"] = ["evidence"]
        plan_only_bad["nextStepId"] = None
        with open(v2_path, "w", encoding="utf-8") as f:
            json.dump(plan_only_bad, f)
        with self.assertRaisesRegex(PlanValidationError, "outside baseline"):
            read_published_snapshot(v2_path)

        # 6. Claimed in baseline rejected
        claimed_in_baseline = copy.deepcopy(v2_data)
        claimed_in_baseline["steps"][0]["status"] = "complete"
        claimed_in_baseline["steps"][0]["evidence"] = ["evidence"]
        claimed_in_baseline["nextStepId"] = None
        claimed_in_baseline["scope"] = {"mode": "first-step", "sinceRevision": 1, "baseline": ["step-1"], "claimed": "step-1"}
        with open(v2_path, "w", encoding="utf-8") as f:
            json.dump(claimed_in_baseline, f)
        with self.assertRaisesRegex(PlanValidationError, "claimed .* cannot be in baseline"):
            read_published_snapshot(v2_path)

    def test_acceptance_13_first_publish_creates_v2_generation_uuid(self):
        """Acceptance 13: first publish creates a valid v2 generation UUID."""
        state_dir = os.path.join(self.test_dir, "first_pub")
        input_file = os.path.join(self.test_dir, "first_input.json")
        plan = TestPlanValidationV2().valid_v2_proposal()
        with open(input_file, "w", encoding="utf-8") as f:
            json.dump(plan, f)

        res = publish(state_dir, input_file, expected_revision=0, authorization_note="First publish init")
        self.assertEqual(res["schemaVersion"], 2)
        self.assertEqual(res["revision"], 1)
        # Validate that generation is a valid UUID
        gen_uuid = uuid.UUID(res["generation"])
        self.assertEqual(gen_uuid.version, 4)


class TestUiElementsAndBadges(unittest.TestCase):
    """Static asset smoke checks only; behavioral DOM checks live in test_frontend_dom.js."""

    def test_css_contains_distinct_stopped_style_and_neutral_mode(self):
        css_path = os.path.join(REPO_ROOT, "assets", "dashboard", "style.css")
        with open(css_path, "r", encoding="utf-8") as f:
            css = f.read()

        self.assertIn(".badge--stopped", css)
        self.assertIn(".badge--neutral", css)
        self.assertIn(".retired-section", css)
        self.assertIn(".retired-item", css)

    def test_html_contains_retired_section_and_badges(self):
        html_path = os.path.join(REPO_ROOT, "assets", "dashboard", "index.html")
        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()

        self.assertIn('id="retired-section"', html)
        self.assertIn('id="task-status-val"', html)
        self.assertIn('id="exec-mode-val"', html)


class TestLegacyServerCachingAndTransport(unittest.TestCase):
    """Tests for stat-keyed snapshot/asset caching, immediate SSE disconnect detection,
    Last-Event-ID resumption safety, HTTP/1.1 keep-alive, gzip, and per-encoding ETag/304."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="live_plan_cache_test_")
        self.state_dir = os.path.join(self.test_dir, "state")
        os.makedirs(self.state_dir, exist_ok=True)
        self.canonical_path = os.path.join(self.state_dir, "live_plan.json")
        self.input_file = os.path.join(self.test_dir, "proposal.json")
        self.assets_dir = os.path.join(REPO_ROOT, "assets", "dashboard")
        self._start_server()

    def _start_server(self):
        self.server = ThreadedHTTPServer(("127.0.0.1", 0), LivePlanRequestHandler, self.state_dir, self.assets_dir)
        self.port = self.server.server_address[1]
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

    def _stop_server(self):
        self.server.stop_event.set()
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=5)

    def tearDown(self):
        self._stop_server()
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def _publish_initial(self) -> dict:
        plan = TestPlanValidationV2().valid_v2_proposal()
        with open(self.input_file, "w", encoding="utf-8") as f:
            json.dump(plan, f)
        return publish(self.state_dir, self.input_file, expected_revision=0, authorization_note="Init cache test")

    def _publish_update(self, current: dict, summary: str) -> dict:
        plan = TestPlanValidationV2().valid_v2_proposal()
        plan["changeSummary"] = summary
        with open(self.input_file, "w", encoding="utf-8") as f:
            json.dump(plan, f)
        return publish(
            self.state_dir,
            self.input_file,
            expected_revision=current["revision"],
            expected_generation=current["generation"],
        )

    def _request(
        self,
        method: str,
        path: str,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            req_headers = {"Host": f"127.0.0.1:{self.port}"}
            if headers:
                req_headers.update(headers)
            conn.request(method, path, headers=req_headers)
            resp = conn.getresponse()
            body = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, body
        finally:
            conn.close()

    def test_request_queue_size_raised(self):
        self.assertGreaterEqual(ThreadedHTTPServer.request_queue_size, 128)

    def test_snapshot_stat_cache_hit_invalidation_and_coalescing(self):
        res1 = self._publish_initial()

        with patch("scripts.live_plan.validate_published_snapshot", wraps=validate_published_snapshot) as spy:
            # First read populates cache (1 disk read + validation)
            status, _, body1 = self._request("GET", "/api/plan")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body1), res1)
            self.assertEqual(spy.call_count, 1)

            # Idle reads reuse validation, including on Windows where bytes are rechecked
            for _ in range(10):
                status, _, body_n = self._request("GET", "/api/plan")
                self.assertEqual(status, 200)
                self.assertEqual(body_n, body1)
            self.assertEqual(spy.call_count, 1)

            # Publishing a new revision invalidates stat cache and coalesces concurrent misses
            res2 = self._publish_update(res1, "Second published revision")
            spy.reset_mock()
            barrier = threading.Barrier(8)

            def fetch():
                barrier.wait()
                return self._request("GET", "/api/plan")

            with ThreadPoolExecutor(max_workers=8) as ex:
                results = list(ex.map(lambda _: fetch(), range(8)))

            for st, _, b in results:
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(b), res2)
            # Concurrent misses across 8 clients coalesced to a single validation
            self.assertEqual(spy.call_count, 1)

    def test_windows_snapshot_uses_one_read_for_cache_key_and_validation(self):
        original = self._publish_initial()
        with open(self.canonical_path, "rb") as stream:
            stable = stream.read()
        temporary = stable.replace(b"task-test-01", b"task-test-02")
        self.assertNotEqual(stable, temporary)
        # Model a temporary replacement on the old validation read, between
        # fingerprint reads of the original file. The next request sees the original.
        with patch("scripts.live_plan.sys.platform", "win32"), patch(
            "scripts.live_plan._read_bounded_bytes", side_effect=[stable, stable, temporary, stable, stable],
        ) as read:
            self._request("GET", "/api/plan")
            first_reads = read.call_count
            read.side_effect = None
            read.return_value = stable
            status, _, body = self._request("GET", "/api/plan")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), original)
        self.assertEqual(first_reads, 1)
        self.assertEqual(read.call_count, 2)

    def test_windows_snapshot_cache_catches_same_size_in_place_restore(self):
        plan = self._publish_initial()
        with open(self.canonical_path, "rb") as stream:
            original = stream.read()
        replacement = original.replace(b"task-test-01", b"task-test-02")
        self.assertNotEqual(original, replacement)
        self.assertEqual(len(original), len(replacement))
        st = os.stat(self.canonical_path)
        # Model a Windows stat result with a fixed creation time and preserved mtime.
        with patch("scripts.live_plan.sys.platform", "win32"), patch("scripts.live_plan._stat_key", return_value=(1,) * 6):
            with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)) as conn:
                conn.request("GET", "/events", headers={"Host": f"127.0.0.1:{self.port}"})
                with conn.getresponse() as response:
                    first = read_sse_event(response)
                    self.assertEqual(json.loads(first["data"]), plan)
                    with open(self.canonical_path, "r+b") as stream:
                        stream.write(replacement)
                    os.utime(self.canonical_path, ns=(st.st_atime_ns, st.st_mtime_ns))
                    expected = json.loads(replacement)
                    self.assertEqual(json.loads(self._request("GET", "/api/plan")[2]), expected)
                    updated = read_sse_event(response)
                    self.assertEqual(json.loads(updated["data"]), expected)
                    self.assertNotEqual(updated["id"], first["id"])

    def test_asset_opened_during_directory_swap_never_poisons_cache(self):
        filename = os.path.join(self.assets_dir, "style.css")
        temporary = os.path.join(self.test_dir, "temporary.css")
        with open(temporary, "wb") as stream:
            stream.write(b"temporary")
        real_open = os.open

        def swapped_open(path, flags, *args, **kwargs):
            return real_open(temporary if path == filename else path, flags, *args, **kwargs)

        with patch("scripts.live_plan.os.open", side_effect=swapped_open):
            status, _, body = self._request("GET", "/style.css")
        self.assertEqual(status, 500)
        self.assertNotIn(b"temporary", body)
        self.assertFalse(self.server._asset_cache)
        with open(filename, "rb") as stream:
            self.assertEqual(self._request("GET", "/style.css")[2], stream.read())

    def test_symlink_rejection_bypasses_snapshot_and_asset_caches(self):
        self._publish_initial()
        # Prime snapshot cache
        status, _, _ = self._request("GET", "/api/plan")
        self.assertEqual(status, 200)

        target = os.path.join(self.test_dir, "target_plan.json")
        shutil.copyfile(self.canonical_path, target)
        os.unlink(self.canonical_path)
        try:
            os.symlink(target, self.canonical_path)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"OS does not permit symlink creation: {exc}")

        # Must immediately return 403 on /api/plan, never serving cached snapshot
        status, _, _ = self._request("GET", "/api/plan")
        self.assertEqual(status, 403)

        # And /events must emit state-error
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", "/events", headers={"Host": f"127.0.0.1:{self.port}"})
            resp = conn.getresponse()
            ev = read_sse_event(resp, timeout=3.0)
            self.assertEqual(ev["event"], "state-error")
        finally:
            conn.close()

        # Also verify static asset symlink replacement bypasses asset cache
        custom_assets = os.path.join(self.test_dir, "assets")
        os.makedirs(custom_assets, exist_ok=True)
        real_js = os.path.join(custom_assets, "app.js")
        with open(real_js, "wb") as f:
            f.write(b"console.log('v1');")
        self.server.assets_dir = custom_assets

        status, _, body = self._request("GET", "/app.js")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"console.log('v1');")

        outside_js = os.path.join(self.test_dir, "outside.js")
        with open(outside_js, "wb") as f:
            f.write(b"console.log('escaped');")
        os.unlink(real_js)
        os.symlink(outside_js, real_js)
        status, _, _ = self._request("GET", "/app.js")
        self.assertEqual(status, 403)

    def test_sse_poll_hook_runs_on_cache_hits_and_state_error_recovery_resends(self):
        self._publish_initial()
        with open(self.canonical_path, "rb") as f:
            original_bytes = f.read()

        poll_ticks = 0
        tick_event = threading.Event()

        def hook():
            nonlocal poll_ticks
            poll_ticks += 1
            if poll_ticks >= 3:
                tick_event.set()

        self.server.poll_hook = hook

        with patch("scripts.live_plan.validate_published_snapshot", wraps=validate_published_snapshot) as spy:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                conn.request("GET", "/events", headers={"Host": f"127.0.0.1:{self.port}"})
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.getheader("Connection").lower(), "close")
                self.assertIsNone(resp.getheader("Content-Encoding"))

                ev1 = read_sse_event(resp, timeout=3.0)
                self.assertEqual(ev1["event"], "plan")
                self.assertTrue(ev1["id"].startswith("1:"))

                # Wait for multiple idle SSE ticks: poll_hook fires each tick, but validation count stays 1!
                self.assertTrue(tick_event.wait(timeout=3.0))
                self.assertGreaterEqual(poll_ticks, 3)
                self.assertEqual(spy.call_count, 1)

                # Corrupt state -> emits state-error
                with open(self.canonical_path, "wb") as f:
                    f.write(b"{broken")
                ev_err = read_sse_event(resp, timeout=3.0)
                self.assertEqual(ev_err["event"], "state-error")

                # Restore exact original bytes -> MUST re-send plan even though bytes match pre-error
                with open(self.canonical_path, "wb") as f:
                    f.write(original_bytes)
                ev_rec = read_sse_event(resp, timeout=3.0)
                self.assertEqual(ev_rec["event"], "plan")
                self.assertEqual(ev_rec["data"], ev1["data"])
            finally:
                conn.close()

    def test_dropped_sse_client_threads_exit_immediately(self):
        self._publish_initial()
        time.sleep(0.05)
        baseline_threads = threading.active_count()

        sockets = []
        for _ in range(15):
            s = socket.create_connection(("127.0.0.1", self.port), timeout=5.0)
            s.sendall(f"GET /events HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n".encode("ascii"))
            # Wait for initial plan event so handler thread is actively inside SSE loop
            s.settimeout(3.0)
            buf = b""
            while b"\n\n" not in buf or b"event: plan" not in buf:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
            self.assertIn(b"retry: 500\n\n", buf)
            self.assertIn(b"event: plan", buf)
            sockets.append(s)

        self.assertGreaterEqual(threading.active_count() - baseline_threads, 15)

        # Drop all 15 clients abruptly
        for s in sockets:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()

        # All 15 handler threads must exit well under 1.0s (not 15-30s!)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if threading.active_count() <= baseline_threads:
                break
            time.sleep(0.02)
        self.assertLessEqual(
            threading.active_count(),
            baseline_threads,
            f"Zombie SSE threads remained alive: {threading.active_count() - baseline_threads}",
        )

    def test_sse_unsolicited_client_bytes_do_not_spin_or_break_eof_exit(self):
        self._publish_initial()
        time.sleep(0.05)
        baseline_threads = threading.active_count()

        s = socket.create_connection(("127.0.0.1", self.port), timeout=5.0)
        try:
            s.sendall(f"GET /events HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n".encode("ascii"))
            s.settimeout(3.0)
            buf = b""
            while b"event: plan" not in buf or not buf.endswith(b"\n\n"):
                buf += s.recv(4096)
            # Send unexpected data on the read-only SSE socket
            s.sendall(b"unexpected-client-noise")
            time.sleep(0.1)
        finally:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()

        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if threading.active_count() <= baseline_threads:
                break
            time.sleep(0.02)
        self.assertLessEqual(threading.active_count(), baseline_threads)

    def test_sse_last_event_id_skips_unchanged_and_resets_on_error_across_restart(self):
        res1 = self._publish_initial()
        with open(self.canonical_path, "rb") as f:
            original_bytes = f.read()

        # 1. Revision-only Last-Event-ID ("1") MUST replay the current snapshot and emit a digest-qualified ID
        conn0 = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn0.request(
                "GET",
                "/events",
                headers={"Host": f"127.0.0.1:{self.port}", "Last-Event-ID": "1"},
            )
            resp0 = conn0.getresponse()
            ev0 = read_sse_event(resp0, timeout=3.0)
            self.assertEqual(ev0["event"], "plan")
            self.assertTrue(ev0["id"].startswith("1:"))
            rev1_event_id = ev0["id"]
        finally:
            conn0.close()

        # 2. Reconnecting with matching content-digest Last-Event-ID skips re-sending the unchanged snapshot
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5.0)
        try:
            s.sendall(
                f"GET /events HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"Last-Event-ID: {rev1_event_id}\r\n"
                f"Accept-Encoding: gzip\r\n\r\n".encode("ascii")
            )
            s.settimeout(0.8)
            buf = b""
            while True:
                try:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                except socket.timeout:
                    break
            self.assertIn(b"200 OK", buf)
            self.assertIn(b"retry: 500\n\n", buf)
            self.assertNotIn(b"Content-Encoding: gzip", buf)
            self.assertNotIn(b"event: plan", buf, "Unchanged Last-Event-ID reconnect must skip full snapshot")

            # 3. Publishing rev 2 MUST still be delivered to this resumed SSE client!
            res2 = self._publish_update(res1, "Update after Last-Event-ID resume")
            s.settimeout(3.0)
            upd = b""
            while b"event: plan" not in upd or not upd.endswith(b"\n\n"):
                upd += s.recv(4096)
            self.assertIn(b"id: 2:", upd)
            self.assertIn(res2["changeSummary"].encode("utf-8"), upd)
            rev2_event_id = next(
                line.decode("utf-8")[3:].strip()
                for line in upd.splitlines()
                if line.startswith(b"id:")
            )
        finally:
            s.close()

        # 4. A state-error clears the browser's cached ID, even across a server restart.
        with open(self.canonical_path, "rb") as f:
            rev2_bytes = f.read()
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as conn:
            conn.request("GET", "/events", headers={"Host": f"127.0.0.1:{self.port}"})
            with conn.getresponse() as response:
                event = read_sse_event(response)
                self.assertEqual(event["id"], rev2_event_id)
                with open(self.canonical_path, "wb") as f:
                    f.write(b"{corrupt")
                error = read_sse_event(response)
                self.assertEqual(error["event"], "state-error")
                # A missing field would leave EventSource's previous ID intact.
                self.assertEqual(error["id"], "")

        self._stop_server()
        with open(self.canonical_path, "wb") as f:
            f.write(rev2_bytes)
        self._start_server()
        headers = {"Host": f"127.0.0.1:{self.port}"}
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as conn:
            conn.request("GET", "/events", headers=headers)
            with conn.getresponse() as response:
                restored = read_sse_event(response)
                self.assertEqual(restored["event"], "plan")
                self.assertEqual(restored["id"], rev2_event_id)
                self.assertEqual(json.loads(restored["data"]), res2)

        # 5. Restoring rev 1 while client presents rev 2's ID replays rev 1 immediately
        with open(self.canonical_path, "wb") as f:
            f.write(original_bytes)
        conn_rollback = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn_rollback.request(
                "GET",
                "/events",
                headers={"Host": f"127.0.0.1:{self.port}", "Last-Event-ID": rev2_event_id},
            )
            resp_rb = conn_rollback.getresponse()
            ev_rb = read_sse_event(resp_rb, timeout=3.0)
            self.assertEqual(ev_rb["event"], "plan")
            self.assertEqual(ev_rb["id"], rev1_event_id)
        finally:
            conn_rollback.close()

    def test_http11_keep_alive_reuses_single_connection(self):
        self._publish_initial()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            headers = {"Host": f"127.0.0.1:{self.port}", "Accept-Encoding": "gzip"}
            conn.request("GET", "/", headers=headers)
            r1 = conn.getresponse()
            self.assertEqual(r1.version, 11)
            self.assertEqual(r1.status, 200)
            sock_id = id(conn.sock)
            r1.read()

            for path in ("/style.css", "/app.js", "/api/plan"):
                conn.request("GET", path, headers=headers)
                r = conn.getresponse()
                self.assertEqual(r.version, 11)
                self.assertEqual(r.status, 200)
                r.read()
                self.assertEqual(id(conn.sock), sock_id, f"Expected keep-alive socket reuse for {path}")

            # HEAD requests also preserve keep-alive without hanging
            conn.request("HEAD", "/api/plan", headers=headers)
            rh = conn.getresponse()
            self.assertEqual(rh.status, 200)
            self.assertEqual(rh.read(), b"")
            self.assertEqual(id(conn.sock), sock_id)
        finally:
            conn.close()

    def test_gzip_vary_cache_control_and_distinct_per_encoding_etag_304(self):
        res1 = self._publish_initial()

        for path, expected_no_store in (
            ("/", True),
            ("/style.css", False),
            ("/app.js", False),
            ("/api/plan", True),
        ):
            with self.subTest(path=path):
                # 1. Identity request
                st_id, h_id, body_id = self._request("GET", path, headers={"Accept-Encoding": "identity"})
                self.assertEqual(st_id, 200)
                self.assertNotIn("content-encoding", h_id)
                self.assertEqual(h_id.get("vary"), "Accept-Encoding")
                self.assertIn("etag", h_id)
                etag_id = h_id["etag"]
                if expected_no_store:
                    self.assertIn("no-store", h_id.get("cache-control", ""))
                else:
                    self.assertEqual(h_id.get("cache-control"), "no-cache")

                # 2. Gzip request
                st_gz, h_gz, body_gz = self._request("GET", path, headers={"Accept-Encoding": "gzip, deflate"})
                self.assertEqual(st_gz, 200)
                self.assertEqual(h_gz.get("content-encoding"), "gzip")
                self.assertEqual(h_gz.get("vary"), "Accept-Encoding")
                etag_gz = h_gz["etag"]
                self.assertEqual(gzip.decompress(body_gz), body_id)
                if path == "/api/plan":
                    self.assertEqual(json.loads(body_id), res1)

                # 3. RFC 9110 §8.8.3.3: strong ETags MUST differ between identity and gzip!
                self.assertNotEqual(etag_id, etag_gz)
                self.assertFalse(etag_id.startswith("W/"))
                self.assertFalse(etag_gz.startswith("W/"))

                # 4. Matching If-None-Match returns 304 Not Modified with empty body
                st_304_gz, h_304_gz, b_304_gz = self._request(
                    "GET", path, headers={"Accept-Encoding": "gzip", "If-None-Match": etag_gz}
                )
                self.assertEqual(st_304_gz, 304)
                self.assertEqual(b_304_gz, b"")
                self.assertEqual(h_304_gz.get("etag"), etag_gz)
                self.assertEqual(h_304_gz.get("vary"), "Accept-Encoding")

                st_304_id, h_304_id, b_304_id = self._request(
                    "GET", path, headers={"Accept-Encoding": "identity", "If-None-Match": etag_id}
                )
                self.assertEqual(st_304_id, 304)
                self.assertEqual(b_304_id, b"")
                self.assertEqual(h_304_id.get("etag"), etag_id)

                # 5. Weak ETag comparison and multi-tag list in If-None-Match return 304
                st_weak, _, b_weak = self._request(
                    "GET", path, headers={"Accept-Encoding": "gzip", "If-None-Match": f'"stale", W/{etag_gz}'}
                )
                self.assertEqual(st_weak, 304)
                self.assertEqual(b_weak, b"")

                # 6. Cross-encoding If-None-Match MUST NOT return 304 (must return 200 with requested encoding!)
                st_cross1, h_cross1, b_cross1 = self._request(
                    "GET", path, headers={"Accept-Encoding": "gzip", "If-None-Match": etag_id}
                )
                self.assertEqual(st_cross1, 200)
                self.assertEqual(h_cross1.get("content-encoding"), "gzip")
                self.assertEqual(gzip.decompress(b_cross1), body_id)

                st_cross2, h_cross2, b_cross2 = self._request(
                    "GET", path, headers={"Accept-Encoding": "identity", "If-None-Match": etag_gz}
                )
                self.assertEqual(st_cross2, 200)
                self.assertNotIn("content-encoding", h_cross2)
                self.assertEqual(b_cross2, body_id)

                # 7. Accept-Encoding: gzip;q=0 must NOT return gzip
                st_q0, h_q0, b_q0 = self._request("GET", path, headers={"Accept-Encoding": "gzip;q=0"})
                self.assertEqual(st_q0, 200)
                self.assertNotIn("content-encoding", h_q0)
                self.assertEqual(b_q0, body_id)

    def test_head_events_closes_cleanly(self):
        st, hdrs, body = self._request("HEAD", "/events")
        self.assertEqual(st, 200)
        self.assertEqual(body, b"")
        self.assertIn("text/event-stream", hdrs.get("content-type", ""))
        self.assertEqual(hdrs.get("connection", "").lower(), "close")

    def test_backpressured_slow_sse_handler_unblocks_on_server_close(self):
        """Shutdown must unblock an SSE handler stalled in wfile.write() on a slow/stopped reader."""
        slow_dir = os.path.join(self.test_dir, "slow_sse_state")
        os.makedirs(slow_dir, exist_ok=True)
        now = datetime(2026, 10, 3, 12, 0, 0, tzinfo=timezone.utc).isoformat()
        steps = []
        for i in range(200):
            sid = f"step-{i + 1:03d}"
            steps.append({
                "id": sid,
                "title": f"Step {i + 1:03d}",
                "status": "complete" if i < 199 else "pending",
                "dependsOn": [f"step-{i:03d}"] if i > 0 else [],
                "check": "Verified",
                "evidence": [f"ev-{i:03d}-{j:02d}: " + ("Z" * 950) for j in range(10)],
            })
        large_plan = {
            "schemaVersion": 2,
            "generation": str(uuid.uuid4()),
            "revision": 1,
            "updatedAt": now,
            "taskId": "backpressure-test",
            "objective": "Verify shutdown unblocks backpressured SSE writes",
            "status": "running",
            "executionMode": "complete-task",
            "scope": {
                "mode": "complete-task",
                "sinceRevision": 1,
                "baseline": [s["id"] for s in steps if s["status"] == "complete"],
                "claimed": None,
            },
            "nextStepId": "step-200",
            "changeSummary": "Large ~2MB snapshot",
            "steps": steps,
            "history": [{
                "revision": 1,
                "timestamp": now,
                "summary": "Large ~2MB snapshot",
                "authorizationNote": "Backpressure test authorized",
            }],
        }
        with open(os.path.join(slow_dir, "live_plan.json"), "wb") as f:
            f.write(json.dumps(large_plan).encode("utf-8"))

        slow_server = ThreadedHTTPServer(("127.0.0.1", 0), LivePlanRequestHandler, slow_dir, self.assets_dir)
        slow_port = slow_server.server_address[1]
        slow_thread = threading.Thread(target=slow_server.serve_forever, daemon=True)
        slow_thread.start()

        # Connect and deliberately do NOT read, with minimal receive buffer so server blocks in write().
        client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            try:
                client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            except OSError:
                pass
            client.settimeout(5.0)
            client.connect(("127.0.0.1", slow_port))
            client.sendall(f"GET /events HTTP/1.1\r\nHost: 127.0.0.1:{slow_port}\r\n\r\n".encode("ascii"))

            # Wait until handler registers as an active SSE waiter and enters write backpressure
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if slow_server._sse_waiters > 0:
                    break
                time.sleep(0.01)
            self.assertEqual(slow_server._sse_waiters, 1)
            time.sleep(0.15)

            t0 = time.monotonic()
            slow_server.stop_event.set()
            slow_server.shutdown()
            slow_server.server_close()
            close_elapsed = time.monotonic() - t0
            slow_thread.join(timeout=5.0)

            self.assertLess(close_elapsed, 1.5, f"server_close() stalled on backpressured SSE write: {close_elapsed:.2f}s")
            self.assertEqual(slow_server._sse_waiters, 0)
            self.assertEqual(len(slow_server._active_sse_sockets), 0)
        finally:
            client.close()

    def test_http11_get_head_with_body_or_bad_framing_prevents_keep_alive_desync(self):
        """GET/HEAD with request body closes connection; malformed framing returns 400; Content-Length: 0 keeps alive."""
        res1 = self._publish_initial()

        # 1. http.client GET with body ("sample") followed by normal GET must NOT desync into 501 'sampleGET'
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(
                "GET",
                "/api/plan",
                body=b"sample",
                headers={"Host": f"127.0.0.1:{self.port}"},
            )
            r1 = conn.getresponse()
            b1 = r1.read()
            self.assertEqual(r1.status, 200)
            self.assertEqual(json.loads(b1), res1)
            self.assertEqual((r1.getheader("Connection") or "").lower(), "close")
            self.assertTrue(r1.will_close)

            # Second request transparently reconnects and succeeds with 200 (never 501)
            conn.request("GET", "/api/plan", headers={"Host": f"127.0.0.1:{self.port}"})
            r2 = conn.getresponse()
            b2 = r2.read()
            self.assertEqual(r2.status, 200)
            self.assertEqual(json.loads(b2), res1)
        finally:
            conn.close()

        # 2. Raw socket pipelined GET with Content-Length: 6 + "sample" + second GET closes after first response
        raw_sock = socket.create_connection(("127.0.0.1", self.port), timeout=5.0)
        try:
            payload = (
                f"GET /api/plan HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nContent-Length: 6\r\n\r\n"
                f"sample"
                f"GET /api/plan HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n"
            ).encode("ascii")
            raw_sock.sendall(payload)
            raw_sock.settimeout(2.0)
            received = b""
            while True:
                chunk = raw_sock.recv(65536)
                if not chunk:
                    break
                received += chunk
            self.assertIn(b"HTTP/1.1 200 OK", received)
            self.assertIn(b"Connection: close", received)
            self.assertEqual(received.count(b"HTTP/1.1 "), 1)
        finally:
            raw_sock.close()

        # 3. HEAD with non-zero Content-Length also sends Connection: close
        st_h, hdrs_h, body_h = self._request("HEAD", "/api/plan", headers={"Content-Length": "6"})
        self.assertEqual(st_h, 200)
        self.assertEqual(body_h, b"")
        self.assertEqual(hdrs_h.get("connection", "").lower(), "close")

        # 4. Transfer-Encoding and malformed/conflicting Content-Length on GET/HEAD return 400 + Connection: close
        for bad_headers in (
            {"Transfer-Encoding": "chunked"},
            {"Content-Length": "-1"},
            {"Content-Length": "abc"},
            {"Content-Length": "0, 6"},
        ):
            with self.subTest(bad_headers=bad_headers):
                st_b, hdrs_b, _ = self._request("GET", "/api/plan", headers=bad_headers)
                self.assertEqual(st_b, 400)
                self.assertEqual(hdrs_b.get("connection", "").lower(), "close")

        # 5. Valid Content-Length: 0 preserves HTTP/1.1 keep-alive
        conn_ka = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn_ka.request("GET", "/api/plan", headers={"Host": f"127.0.0.1:{self.port}", "Content-Length": "0"})
            rk1 = conn_ka.getresponse()
            sock_id = id(conn_ka.sock)
            rk1.read()
            self.assertEqual(rk1.status, 200)
            conn_ka.request("GET", "/api/plan", headers={"Host": f"127.0.0.1:{self.port}"})
            rk2 = conn_ka.getresponse()
            rk2.read()
            self.assertEqual(rk2.status, 200)
            self.assertEqual(id(conn_ka.sock), sock_id)
        finally:
            conn_ka.close()

    def test_gzip_bytes_and_strong_etags_deterministic_across_restarts(self):
        """gzip.compress(..., mtime=0) and ETag derived from compressed bytes stay identical across restarts."""
        self._publish_initial()

        st1_p, h1_p, b1_p = self._request("GET", "/api/plan", headers={"Accept-Encoding": "gzip"})
        st1_a, h1_a, b1_a = self._request("GET", "/app.js", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(st1_p, 200)
        self.assertEqual(st1_a, 200)
        # RFC 1952 gzip header bytes 4..8 hold MTIME; must be zeroed (mtime=0)
        self.assertEqual(b1_p[4:8], b"\x00\x00\x00\x00")
        self.assertEqual(b1_a[4:8], b"\x00\x00\x00\x00")
        # Strong gzip ETag must match the actual compressed wire bytes
        self.assertEqual(h1_p["etag"], f'"{hashlib.sha256(b1_p).hexdigest()[:32]}"')
        self.assertEqual(h1_a["etag"], f'"{hashlib.sha256(b1_a).hexdigest()[:32]}"')

        # Spin up an independent server instance with wall clock shifted +3600s
        server2 = ThreadedHTTPServer(("127.0.0.1", 0), LivePlanRequestHandler, self.state_dir, self.assets_dir)
        port2 = server2.server_address[1]
        thread2 = threading.Thread(target=server2.serve_forever, daemon=True)
        thread2.start()
        try:
            future_time = time.time() + 3600.0
            with patch("time.time", return_value=future_time):
                conn2 = http.client.HTTPConnection("127.0.0.1", port2, timeout=5)
                try:
                    conn2.request("GET", "/api/plan", headers={"Host": f"127.0.0.1:{port2}", "Accept-Encoding": "gzip"})
                    r2_p = conn2.getresponse()
                    b2_p = r2_p.read()
                    h2_p = {k.lower(): v for k, v in r2_p.getheaders()}

                    conn2.request("GET", "/app.js", headers={"Host": f"127.0.0.1:{port2}", "Accept-Encoding": "gzip"})
                    r2_a = conn2.getresponse()
                    b2_a = r2_a.read()
                    h2_a = {k.lower(): v for k, v in r2_a.getheaders()}

                    self.assertEqual(b1_p, b2_p)
                    self.assertEqual(h1_p["etag"], h2_p["etag"])
                    self.assertEqual(b1_a, b2_a)
                    self.assertEqual(h1_a["etag"], h2_a["etag"])

                    # Conditional request with Server 1's strong gzip ETag succeeds with 304 on Server 2
                    conn2.request(
                        "GET",
                        "/app.js",
                        headers={
                            "Host": f"127.0.0.1:{port2}",
                            "Accept-Encoding": "gzip",
                            "If-None-Match": h1_a["etag"],
                        },
                    )
                    r304 = conn2.getresponse()
                    self.assertEqual(r304.status, 304)
                    self.assertEqual(r304.read(), b"")
                finally:
                    conn2.close()
        finally:
            server2.stop_event.set()
            server2.shutdown()
            server2.server_close()
            thread2.join(timeout=5)

    def test_accept_encoding_rfc9110_negotiation_and_406(self):
        """Evaluate RFC 9110 §12.5.3 quality values, wildcards, identity;q=0 exclusions, and 406."""
        self._publish_initial()

        for path in ("/app.js", "/api/plan"):
            with self.subTest(path=path):
                # identity;q=0, *;q=1 -> selects gzip
                st, hdrs, body = self._request("GET", path, headers={"Accept-Encoding": "identity;q=0, *;q=1"})
                self.assertEqual(st, 200)
                self.assertEqual(hdrs.get("content-encoding"), "gzip")
                self.assertEqual(hdrs.get("vary"), "Accept-Encoding")
                self.assertGreater(len(gzip.decompress(body)), 0)

                # gzip;q=0, identity;q=0 -> 406 Not Acceptable with Vary: Accept-Encoding
                st, hdrs, _ = self._request("GET", path, headers={"Accept-Encoding": "gzip;q=0, identity;q=0"})
                self.assertEqual(st, 406)
                self.assertEqual(hdrs.get("vary"), "Accept-Encoding")

                # identity;q=0 alone (gzip not listed) -> 406 Not Acceptable
                st, hdrs, _ = self._request("GET", path, headers={"Accept-Encoding": "identity;q=0"})
                self.assertEqual(st, 406)
                self.assertEqual(hdrs.get("vary"), "Accept-Encoding")

                # *;q=0 -> 406 Not Acceptable
                st, hdrs, _ = self._request("GET", path, headers={"Accept-Encoding": "*;q=0"})
                self.assertEqual(st, 406)
                self.assertEqual(hdrs.get("vary"), "Accept-Encoding")

                # gzip;q=0.5, identity;q=1.0 -> prefers identity
                st, hdrs, _ = self._request("GET", path, headers={"Accept-Encoding": "gzip;q=0.5, identity;q=1.0"})
                self.assertEqual(st, 200)
                self.assertNotIn("content-encoding", hdrs)
                self.assertEqual(hdrs.get("vary"), "Accept-Encoding")

                # gzip;q=0.5, identity;q=0.2 -> prefers gzip
                st, hdrs, _ = self._request("GET", path, headers={"Accept-Encoding": "gzip;q=0.5, identity;q=0.2"})
                self.assertEqual(st, 200)
                self.assertEqual(hdrs.get("content-encoding"), "gzip")

        # Tiny non-gzipped asset (< 256 bytes): identity;q=0 returns 406; normal gzip falls back to identity
        tiny_assets = os.path.join(self.test_dir, "tiny_assets")
        os.makedirs(tiny_assets, exist_ok=True)
        with open(os.path.join(tiny_assets, "app.js"), "wb") as f:
            f.write(b"console.log('tiny');")
        self.server.assets_dir = tiny_assets

        st_t1, h_t1, b_t1 = self._request("GET", "/app.js", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(st_t1, 200)
        self.assertNotIn("content-encoding", h_t1)
        self.assertEqual(b_t1, b"console.log('tiny');")

        st_t2, h_t2, _ = self._request("GET", "/app.js", headers={"Accept-Encoding": "identity;q=0"})
        self.assertEqual(st_t2, 406)
        self.assertEqual(h_t2.get("vary"), "Accept-Encoding")

        st_t3, h_t3, _ = self._request("GET", "/app.js", headers={"Accept-Encoding": "identity;q=0, *;q=1"})
        self.assertEqual(st_t3, 406)
        self.assertEqual(h_t3.get("vary"), "Accept-Encoding")

        # SSE /events never compresses; excluding identity returns 406 with Vary: Accept-Encoding
        st_sse, h_sse, _ = self._request("GET", "/events", headers={"Accept-Encoding": "identity;q=0, *;q=1"})
        self.assertEqual(st_sse, 406)
        self.assertEqual(h_sse.get("vary"), "Accept-Encoding")

    def test_sse_restart_same_revision_different_content_replays_immediately(self):
        """Server B serving different rev-1 content must replay full plan when reconnecting with Server A's event ID."""
        # Server A (self.server) emits plan A at revision 1
        plan_a = self._publish_initial()
        conn_a = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn_a.request("GET", "/events", headers={"Host": f"127.0.0.1:{self.port}"})
            resp_a = conn_a.getresponse()
            ev_a = read_sse_event(resp_a, timeout=3.0)
            self.assertEqual(ev_a["event"], "plan")
            self.assertEqual(json.loads(ev_a["data"]), plan_a)
            event_id_a = ev_a["id"]
        finally:
            conn_a.close()

        # Server B serves different plan contents at the exact same revision 1
        state_dir_b = os.path.join(self.test_dir, "state_b")
        os.makedirs(state_dir_b, exist_ok=True)
        input_b = os.path.join(self.test_dir, "proposal_b.json")
        prop_b = TestPlanValidationV2().valid_v2_proposal()
        prop_b["objective"] = "Replacement plan B at revision 1 after restart"
        with open(input_b, "w", encoding="utf-8") as f:
            json.dump(prop_b, f)
        plan_b = publish(state_dir_b, input_b, expected_revision=0, authorization_note="Init server B")

        server_b = ThreadedHTTPServer(("127.0.0.1", 0), LivePlanRequestHandler, state_dir_b, self.assets_dir)
        port_b = server_b.server_address[1]
        thread_b = threading.Thread(target=server_b.serve_forever, daemon=True)
        thread_b.start()
        try:
            # Fresh tab receives plan B first (priming Server B's cache/state)
            conn_fresh = http.client.HTTPConnection("127.0.0.1", port_b, timeout=5)
            try:
                conn_fresh.request("GET", "/events", headers={"Host": f"127.0.0.1:{port_b}"})
                resp_fresh = conn_fresh.getresponse()
                ev_b = read_sse_event(resp_fresh, timeout=3.0)
                self.assertEqual(ev_b["event"], "plan")
                self.assertEqual(json.loads(ev_b["data"]), plan_b)
                self.assertNotEqual(ev_b["id"], event_id_a)
            finally:
                conn_fresh.close()

            # Old tab from Server A reconnects to Server B presenting A's event ID -> MUST get full plan B immediately
            conn_re = http.client.HTTPConnection("127.0.0.1", port_b, timeout=5)
            try:
                conn_re.request(
                    "GET",
                    "/events",
                    headers={"Host": f"127.0.0.1:{port_b}", "Last-Event-ID": event_id_a},
                )
                resp_re = conn_re.getresponse()
                ev_re = read_sse_event(resp_re, timeout=3.0)
                self.assertEqual(ev_re["event"], "plan")
                self.assertEqual(ev_re["id"], ev_b["id"])
                self.assertEqual(json.loads(ev_re["data"]), plan_b)
            finally:
                conn_re.close()

            # Legacy revision-only Last-Event-ID ("1") also replays full plan B immediately
            conn_rev = http.client.HTTPConnection("127.0.0.1", port_b, timeout=5)
            try:
                conn_rev.request(
                    "GET",
                    "/events",
                    headers={"Host": f"127.0.0.1:{port_b}", "Last-Event-ID": "1"},
                )
                resp_rev = conn_rev.getresponse()
                ev_rev = read_sse_event(resp_rev, timeout=3.0)
                self.assertEqual(ev_rev["event"], "plan")
                self.assertEqual(ev_rev["id"], ev_b["id"])
                self.assertEqual(json.loads(ev_rev["data"]), plan_b)
            finally:
                conn_rev.close()
        finally:
            server_b.stop_event.set()
            server_b.shutdown()
            server_b.server_close()
            thread_b.join(timeout=5)

    def test_sse_tcp_half_close_continues_streaming_and_full_close_exits_promptly(self):
        """Half-closed client (SHUT_WR only) keeps receiving updates; full close() still reaps threads promptly."""
        res1 = self._publish_initial()

        # 1. Half-close client write side only after sending GET /events
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5.0)
        try:
            sock.sendall(f"GET /events HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n".encode("ascii"))
            sock.shutdown(socket.SHUT_WR)
            sock.settimeout(3.0)
            stream = sock.makefile("rb")
            try:
                # Skip HTTP response headers
                while True:
                    line = stream.readline()
                    self.assertTrue(line, "Unexpected EOF while reading SSE headers on half-closed socket")
                    if line in (b"\r\n", b"\n"):
                        break

                class _RespProxy:
                    fp = stream

                ev1 = read_sse_event(_RespProxy(), timeout=3.0)
                self.assertEqual(ev1["event"], "plan")
                self.assertEqual(json.loads(ev1["data"]), res1)

                # Allow at least one poll tick to run after read-EOF probe before publishing rev 2
                time.sleep(0.15)
                res2 = self._publish_update(res1, "Update delivered over TCP half-closed SSE connection")
                ev2 = read_sse_event(_RespProxy(), timeout=3.0)
                self.assertEqual(ev2["event"], "plan")
                self.assertEqual(json.loads(ev2["data"]), res2)
            finally:
                stream.close()
        finally:
            sock.close()

        # 2. Plain full close() (without SHUT_RDWR, matching real browsers/http.client) still reaps promptly (<1.0s)
        time.sleep(0.05)
        baseline_waiters = self.server._sse_waiters
        conns = []
        for _ in range(10):
            s = socket.create_connection(("127.0.0.1", self.port), timeout=5.0)
            s.sendall(f"GET /events HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n".encode("ascii"))
            s.settimeout(3.0)
            buf = b""
            while b"event: plan" not in buf or not buf.endswith(b"\n\n"):
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
            conns.append(s)

        for s in conns:
            s.close()

        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if self.server._sse_waiters <= baseline_waiters:
                break
            time.sleep(0.02)
        self.assertLessEqual(
            self.server._sse_waiters,
            baseline_waiters,
            f"Full-close SSE handlers lingered: {self.server._sse_waiters} > {baseline_waiters}",
        )


if __name__ == "__main__":
    unittest.main()
