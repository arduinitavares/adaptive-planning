"""Local lifecycle behavior through the planning service and existing MCP handlers."""
import asyncio
import json
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from adaptive_planning.admin import export_database
from adaptive_planning.app import PlanningService
from adaptive_planning.lifecycle import is_archived
from adaptive_planning.plans import to_jsonable
from adaptive_planning.transport import build_mcp
from adaptive_planning.types import DomainError, Review
from tests.service_fixtures import checkpoint, context, make_service, seed_accepted_result, step
from tests.test_service_plans import insert_attempt, insert_hold, insert_owned_use, insert_store_hold, table_rows


class TestPlanLifecycle(unittest.TestCase):
    def setUp(self):
        self.f = self.enterContext(make_service())
        self.service = self.f.service

    def target(self, owner, **changes):
        metadata = self.service.read_plan(owner.current_metadata.plan_id).metadata
        return {
            "plan_id": metadata.plan_id,
            "epoch": metadata.epoch,
            "generation": metadata.generation,
            "revision": metadata.revision,
            "ownership_version": metadata.ownership_version,
            "key": uuid.uuid4().hex,
            "orchestrator_token": owner.private.orchestrator_token,
            **changes,
        }

    def manage(self, action, owner, **changes):
        return self.service.manage_plan(action, self.target(owner, **changes))

    def denied(self, action, target, code, message=None):
        with self.assertRaises(DomainError) as failure:
            self.service.manage_plan(action, target)
        self.assertEqual(failure.exception.code, code)
        if message:
            self.assertIn(message, failure.exception.message)
        return failure.exception

    def revise(self, owner, **changes):
        draft = self.service.read_plan(owner.current_metadata.plan_id).draft
        return self.f.command("revise_plan", {
            "draft": replace(draft, **changes), "reason": "Synthetic adjustment",
            "authorization_change": None, "retire_steps": (),
        }, receipt=owner)

    def takeover(self, owner):
        return self.f.command("takeover", {
            "expected_ownership_version": owner.current_metadata.ownership_version,
            "reason": "Synthetic owner change",
        }, receipt=owner)

    def test_current_owner_and_exact_replay_precede_revision_check(self):
        owner = self.f.create()
        other = self.f.create(creation_id="different-plan")
        target = self.target(owner, key="private-fixture-key")
        self.denied("pause", {**target, "epoch": "wrong-epoch"}, "stale_epoch")
        self.denied("pause", {**target, "generation": "wrong-generation"}, "stale")
        self.denied("pause", {**target, "plan_id": other.current_metadata.plan_id}, "forbidden")
        self.denied("pause", {**target, "revision": 0}, "conflict")
        self.denied("pause", {**target, "ownership_version": 0}, "conflict")
        self.denied("pause", {**target, "revision": True}, "invalid")
        self.denied("pause", {**target, "unexpected": "private-input"}, "invalid")
        result = self.service.manage_plan("pause", target)
        self.assertEqual(result, {"plan_id": target["plan_id"], "ok": True, "action": "pause",
                                  "status": "stopped", "archived": False, "revision": target["revision"] + 1,
                                  "replayed": False})
        self.manage("resume", owner)
        other_client = PlanningService(self.f.store, base_url="http://127.0.0.1:8790", clock=self.f.clock)
        self.assertEqual(other_client.manage_plan("pause", target), {**result, "replayed": True})
        self.denied("pause", {**target, "orchestrator_token": "wrong-token"}, "forbidden")
        conflict = self.denied("resume", target, "conflict")
        self.assertNotIn(target["key"], conflict.message)
        receipt_row = self.f.store.read(lambda db: db.execute(
            "SELECT command_digest, response_payload FROM requests WHERE key = ?", (target["key"],)).fetchone())
        self.assertNotIn(target["orchestrator_token"], "".join(receipt_row))
        self.assertIsNone(json.loads(receipt_row[1])["private"])
        successor = self.service.execute(self.takeover(owner))
        self.denied("pause", target, "fenced")
        self.denied("pause", {**target, "orchestrator_token": successor.private.orchestrator_token}, "conflict")

    def test_concurrent_archive_from_one_revision_has_one_winner(self):
        owner = self.f.create()
        target = self.target(owner)

        def attempt(value):
            try:
                return self.service.manage_plan("archive", value)
            except DomainError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(attempt, (target, {**target, "key": "other-archive-request"})))
        self.assertIn("conflict", outcomes)
        result = next(value for value in outcomes if isinstance(value, dict))
        self.assertEqual((result["archived"], result["revision"]), (True, target["revision"] + 1))
        self.assertEqual([event.kind for event in self.service.read_events(target["plan_id"])],
                         ["create_plan", "archive_plan"])

    def test_finish_reports_counts_without_mutation(self):
        owner = self.f.create()
        plan_id = owner.current_metadata.plan_id
        self.manage("pause", owner)
        insert_attempt(self.f.store, plan_id, "fixture-attempt", "a", "stale")
        insert_owned_use(self.f.store, plan_id, "b")
        insert_hold(self.f.store, plan_id, "fixture-hold", "c")
        insert_store_hold(self.f.store, self.f.epoch)
        tables = ("plans", "steps", "attempts", "resource_uses", "holds", "events", "requests")
        before = table_rows(self.f.store, *tables)
        failure = self.denied("finish", self.target(owner), "conflict")
        for text in ("3 unfinished steps", "1 live attempt", "1 unresolved resource use",
                     "1 active plan hold", "1 active store hold"):
            self.assertIn(text, failure.message)
        self.assertEqual(table_rows(self.f.store, *tables), before)
        empty = self.f.create(creation_id="empty-plan", steps=())
        self.denied("finish", self.target(empty), "conflict", "1 required plan step")

    def test_finish_of_paused_terminal_history_changes_only_stop(self):
        owner = self.f.create(steps=(step("a"),))
        plan_id = owner.current_metadata.plan_id
        self.manage("pause", owner)
        seed_accepted_result(self.f, plan_id, "a", checkpoint().artifact)
        before = self.service.read_plan(plan_id)
        tables = ("steps", "attempts", "checkpoints", "reviews", "result_versions", "capabilities")
        history = table_rows(self.f.store, *tables)
        result = self.manage("finish", owner)
        self.assertEqual((result["status"], result["revision"]), ("complete", before.metadata.revision + 1))
        self.assertEqual(self.service.read_plan(plan_id).draft, replace(before.draft, stop_reason=None))
        self.assertEqual(table_rows(self.f.store, *tables), history)
        self.assertEqual(self.manage("finish", owner)["revision"], result["revision"])
        self.assertEqual(self.service.read_events(plan_id)[-1].kind, "finish_plan")

    def test_pause_and_resume_retain_live_work_and_scope(self):
        owner = self.f.create(steps=(step("a"), step("b")))
        plan_id = owner.current_metadata.plan_id
        assigned = self.f.assign(owner)
        self.f.start(owner, assigned)
        before = self.service.read_plan(plan_id)
        tables = ("steps", "attempts", "resource_uses", "capabilities")
        work = table_rows(self.f.store, *tables)
        self.assertEqual(self.manage("pause", owner)["status"], "stopped")
        self.assertFalse(any(item.ready for item in self.service.list_ready(plan_id)))
        with self.assertRaises(DomainError) as refusal:
            self.f.assign(owner, "b")
        self.assertEqual(refusal.exception.code, "held")
        self.assertEqual(self.manage("resume", owner)["status"], "running")
        self.assertTrue(any(item.ready for item in self.service.list_ready(plan_id)))
        self.assertEqual(self.service.read_plan(plan_id).draft, before.draft)
        self.assertEqual(table_rows(self.f.store, *tables), work)

    def test_existing_block_and_stop_controls_are_preserved(self):
        owner = self.f.create()
        plan_id = owner.current_metadata.plan_id
        self.service.execute(self.revise(owner, block_reason="Waiting for an upstream decision"))
        self.assertEqual(self.manage("pause", owner)["status"], "stopped")
        self.assertEqual(self.manage("resume", owner)["status"], "blocked")
        self.service.execute(self.revise(owner, stop_reason="Owner stop already in place"))
        prior_draft = self.service.read_plan(plan_id).draft
        self.assertEqual(self.manage("pause", owner)["revision"], self.target(owner)["revision"])
        self.assertEqual(self.manage("archive", owner)["status"], "stopped")
        self.assertEqual(self.manage("restore", owner)["status"], "stopped")
        self.assertEqual(self.service.read_plan(plan_id).draft, prior_draft)
        self.assertEqual(self.manage("resume", owner)["status"], "blocked")
        self.assertEqual(self.manage("archive", owner)["status"], "stopped")
        self.assertEqual(self.manage("restore", owner)["status"], "stopped")
        self.assertEqual(self.service.read_plan(plan_id).draft.block_reason, prior_draft.block_reason)

    def test_archive_rejects_each_plan_obligation_and_leaves_other_plans_eligible(self):
        for state in ("assigned", "active", "submitted", "stale", "active use", "unresolved", "hold"):
            with self.subTest(state=state):
                owner = self.f.create(creation_id=f"obligation-{state}")
                plan_id = owner.current_metadata.plan_id
                if state == "hold":
                    insert_hold(self.f.store, plan_id, "fixture-hold", "a")
                    reason = "active plan hold"
                elif state in ("active use", "unresolved"):
                    insert_owned_use(self.f.store, plan_id, status=state.split()[0])
                    reason = "active reservation" if state == "active use" else "unresolved resource use"
                else:
                    insert_attempt(self.f.store, plan_id, "fixture-attempt", "a", state)
                    reason = "live attempt"
                self.denied("archive", self.target(owner), "held", reason)
                self.assertFalse(self.f.store.read(lambda db: is_archived(db, plan_id)))
        other = self.f.create(creation_id="unencumbered")
        self.assertTrue(self.manage("archive", other)["archived"])

    def test_archived_mcp_plan_allows_reads_exact_replay_and_takeover(self):
        owner = self.f.create()
        plan_id = owner.current_metadata.plan_id
        command = self.revise(owner)
        self.service.execute(command)
        server = build_mcp(self.service)
        server.measurement_sink = None

        async def call(kind, **arguments):
            result = await server.call_tool(kind, arguments)
            return json.loads(result.content[0].text)

        async def check():
            self.assertNotIn("manage_plan", {tool.name for tool in await server.list_tools()})
            archived = self.manage("archive", owner)
            self.assertEqual(archived["status"], "stopped")
            self.assertEqual((await call("list_plans"))["plans"], [])
            self.assertEqual([p["plan_id"] for p in (await call("read_plan_index"))["plans"]], [plan_id])
            self.assertEqual(len((await call("list_plans", include_terminal=True))["plans"]), 1)
            self.assertEqual((await call("read_plan", plan_id=plan_id))["status"], "stopped")
            self.assertEqual((await call("list_ready", plan_id=plan_id))["steps"], [])
            self.assertTrue((await call("revise_plan", command=to_jsonable(command)))["replayed"])
            new_revision = await call("revise_plan", command=to_jsonable(self.revise(owner)))
            self.assertEqual(new_revision["error"]["code"], "held")
            assignment = self.f.command("assign_step", {
                "step_id": "a", "assignee": "worker-a", "context": context(None, writes=False),
            }, receipt=owner)
            self.assertEqual((await call("assign_step", command=to_jsonable(assignment)))["error"]["code"], "held")
            self.denied("resume", self.target(owner), "held", "Restore")
            takeover = await call("takeover", command=to_jsonable(self.takeover(owner)))
            self.assertNotIn("error", takeover)
            self.denied("restore", self.target(owner), "fenced")
            restored = self.manage("restore", owner, orchestrator_token=takeover["private"]["orchestrator_token"])
            self.assertEqual((restored["archived"], restored["status"]), (False, "stopped"))
            self.assertFalse(any(item.ready for item in self.service.list_ready(plan_id)))
            self.assertFalse(self.f.store.read(lambda db: is_archived(db, plan_id)))

        asyncio.run(check())

    def test_completed_archive_restore_retains_proof_history_and_measurements(self):
        owner = self.f.create(steps=(step("a", review_required=True),))
        plan_id = owner.current_metadata.plan_id
        assigned = self.f.assign(owner)
        active = self.f.start(owner, assigned)
        value = checkpoint()
        self.f.submit(owner, active, value)
        review = Review("reviewer", value.artifact, "passed", (), value.evidence, None)
        self.service.execute(self.f.command("record_review", {"step_id": "a", "review": review}, receipt=owner))
        self.f.accept(owner, active, value)
        self.service.record_measurement(dict(
            source_record_id="fixture-context", epoch=self.f.epoch, plan_id=plan_id, kind="context",
            step_id=None, attempt_id=None, checkpoint_sequence=None, observed_at=self.f.clock().isoformat(),
            data={"case_kind": "fixture", "skill_version": "sha256:test"},
        ))
        before = self.service.read_plan(plan_id)
        history = self.service.read_events(plan_id)
        observations = self.service.read_measurements(plan_id)["observations"]
        target = self.target(owner)
        archived = self.service.manage_plan("archive", target)
        self.assertEqual(archived["status"], "complete")
        self.assertEqual(self.manage("restore", owner)["status"], "complete")
        self.assertEqual(self.service.manage_plan("archive", target), {**archived, "replayed": True})
        self.assertFalse(self.f.store.read(lambda db: is_archived(db, plan_id)))
        after = self.service.read_plan(plan_id)
        self.assertEqual(after.draft, before.draft)
        self.assertEqual(after.legacy_snapshot["steps"], before.legacy_snapshot["steps"])
        self.assertEqual(after.coordination.reviews, before.coordination.reviews)
        self.assertEqual(after.coordination.result_versions, before.coordination.result_versions)
        self.assertEqual(self.service.read_events(plan_id)[:-2], history)
        self.assertEqual(self.service.read_measurements(plan_id)["observations"], observations)
        destination = self.f.directory / "fixture-export.json"
        export_database(self.f.store, destination)
        events = json.loads(destination.read_text())["events"]
        self.assertEqual([(event["kind"], event["payload"]) for event in events[-2:]],
                         [("archive_plan", {"summary": "Plan archived"}),
                          ("restore_plan", {"summary": "Plan restored"})])
