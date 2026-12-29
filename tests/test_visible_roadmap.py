"""End-to-end publication, discovery, and promotion of provisional outcomes."""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import unittest
import uuid

from adaptive_planning import plans
from adaptive_planning.admin import initialize_installation
from adaptive_planning.app import build_app
from adaptive_planning.config import Config
from adaptive_planning.transport import build_mcp
from adaptive_planning.types import DomainError, RetirementRequest, RoadmapStage
from tests.service_fixtures import checkpoint, draft, make_service, step
from tests.test_service_http import call


def inspection_draft(mode="complete-task"):
    inspect = replace(step("inspect"), title="Inspect the source data")
    return replace(
        draft(mode, (inspect,)), objective="Validate a prototype against the source data",
        horizon=1,
        roadmap=(
            RoadmapStage("prototype", "Build a prototype", ("inspect",), "The input format is known."),
            RoadmapStage("validate", "Validate the prototype", ("prototype",), "A prototype is available."),
            RoadmapStage("review", "Independent review", ("validate",), "The validation report is ready."),
        ),
    )


class VisibleRoadmap(unittest.TestCase):
    def setUp(self):
        self.f = self.enterContext(make_service())
        self.service = self.f.service
        self.config = Config(self.f.directory)
        initialize_installation(self.config)
        self.app = self.client()

    def client(self):
        app = build_app(self.config)
        self.addCleanup(app.state.close)
        return app

    def create(self, proposed):
        self.creation = self.f.command("create_plan", {
            "creation_id": "inspection", "draft": proposed, "new_plan_intent": "Test the initial publication.",
        })
        self.owner = self.service.execute(self.creation)
        self.plan_id = self.owner.current_metadata.plan_id
        self.path = "/api/plans/" + self.plan_id

    def get(self, query=b"readiness=1", *, path=None, app=None, expect=200):
        status, _, body = call(app or self.app, "GET", path or self.path, [("host", b"127.0.0.1:8790")], query)
        self.assertEqual(status, expect)
        self.assertNotIn(self.owner.private.orchestrator_token.encode(), body)
        return json.loads(body)

    def revise(self, proposed, reason):
        return self.service.execute(self.f.command("revise_plan", {
            "draft": proposed, "reason": reason, "retire_steps": (), "authorization_change": None,
        }, receipt=self.owner))

    def test_published_skill_example_round_trips_through_mcp(self):
        text = Path("references/superpowers-planning.md").read_text()
        example = json.loads(text.split("```json\n", 1)[1].split("\n```", 1)[0])
        body = plans.to_jsonable(self.f.command("create_plan", {
            "creation_id": "guide", "draft": draft(), "new_plan_intent": None,
        }))
        body["payload"]["draft"].update(example)
        server = build_mcp(self.service)
        server.measurement_sink = None

        async def invoke(kind, **args):
            result = await server.call_tool(kind, args)
            self.assertFalse(result.is_error)
            return json.loads(result.content[0].text)

        async def check():
            receipt = await invoke("create_plan", command=body)
            plan_id = receipt["current_metadata"]["plan_id"]
            published = await invoke("read_plan", plan_id=plan_id)
            self.assertEqual(published["draft"]["roadmap"], example["roadmap"])
            self.assertEqual(published["draft"]["steps"], example["steps"])
            eligible = await invoke("list_ready", plan_id=plan_id)
            self.assertEqual([s["step_id"] for s in eligible["steps"] if s["ready"]], ["inspect"])
            self.assertTrue((await invoke("create_plan", command=body))["replayed"])

        asyncio.run(check())

    def test_first_view_and_reassessment_preserve_evidence_and_explain_new_dependency(self):
        self.create(inspection_draft())
        first = self.get()
        self.assertEqual(first["metadata"]["revision"], 1)
        self.assertEqual(first["ready_step_ids"], ["inspect"])
        self.assertEqual(first["draft"]["horizon"], 1)
        self.assertEqual([r["stage_id"] for r in first["draft"]["roadmap"]], ["prototype", "validate", "review"])
        self.assertEqual([s["id"] for s in first["legacy_snapshot"]["steps"]], ["inspect"])
        self.assertEqual([s.step_id for s in self.service.list_ready(self.plan_id)], ["inspect"])
        with self.assertRaises(DomainError):
            self.f.assign(self.owner, "prototype")
        self.assertEqual(self.get(), first)
        active = self.f.start(self.owner, self.f.assign(self.owner, "inspect"))
        self.assertEqual(self.get()["ready_step_ids"], [])

        before = self.service.read_plan(self.plan_id).draft
        recovery = replace(step("recover", ("inspect",)), title="Recover the missing input")
        updated = replace(before, steps=(*before.steps, recovery),
                          roadmap=(replace(before.roadmap[0], dependencies=("recover",)), *before.roadmap[1:]))
        reason = "Inspection found a missing input. Recover it before building the prototype."
        cp = checkpoint(unbounded=True)
        cp = replace(cp, reassessment=replace(cp.reassessment, reason=reason, proposed_draft=updated))
        submitted = self.f.submit(self.owner, active, cp)
        published = self.get()["legacy_snapshot"]["steps"][0]["evidence"]
        self.assertTrue(published)
        self.service.execute(self.f.command("resolve_reassessment", {
            "checkpoint_id": submitted.committed["checkpoint_id"], "decision": "apply",
            "draft": updated, "reason": reason, "affected_steps": (), "unbounded": False,
        }, receipt=self.owner))
        self.assertEqual(self.get()["ready_step_ids"], [])
        self.f.accept(self.owner, submitted, cp)
        current = self.get(app=self.client())
        self.assertEqual(current["ready_step_ids"], ["recover"])
        self.assertEqual(current["draft"]["roadmap"][0]["dependencies"], ["recover"])
        steps = current["legacy_snapshot"]["steps"]
        self.assertEqual([(s["id"], s["status"]) for s in steps], [("inspect", "complete"), ("recover", "pending")])
        self.assertEqual(steps[0]["evidence"][:len(published)], published)
        self.assertIn(reason, [e["summary"] for e in current["legacy_snapshot"]["history"]])
        self.assertEqual(current["draft"]["authorization"], first["draft"]["authorization"])

    def test_outstanding_stages_prevent_false_completion_and_cannot_be_lost_by_old_clients(self):
        self.create(inspection_draft())
        active = self.f.start(self.owner, self.f.assign(self.owner, "inspect"))
        cp = checkpoint()
        self.f.accept(self.owner, self.f.submit(self.owner, active, cp), cp)
        view = self.service.read_plan(self.plan_id)
        self.assertEqual(view.status, "blocked")
        self.assertEqual(plans.derive_plan_status(view), view.status)
        self.assertEqual(self.get()["ready_step_ids"], [])
        self.assertEqual(self.get(b"tab=open", path="/api/plan-index")["counts"],
                         dict(open=1, completed=0, archived=0))
        self.assertEqual(self.service.list_plans()[0].plan_id, self.plan_id)
        target = {k: getattr(view.metadata, k)
                  for k in ("plan_id", "epoch", "generation", "revision", "ownership_version")}
        with self.assertRaisesRegex(DomainError, "provisional stage"):
            self.service.manage_plan("finish", dict(target, key=str(uuid.uuid4()),
                                                   orchestrator_token=self.owner.private.orchestrator_token))
        with self.assertRaisesRegex(DomainError, "roadmap"):
            self.revise(replace(view.draft, roadmap=None), "An older client omitted the outline.")
        self.assertEqual(self.service.read_plan(self.plan_id), view)
        promoted = replace(step("prototype", ("inspect",)), title="Build a verified prototype")
        self.revise(replace(view.draft, steps=(*view.draft.steps, promoted), roadmap=view.draft.roadmap[1:]),
                    "Inspection established the input format.")
        next_view = self.get()
        self.assertEqual(next_view["ready_step_ids"], ["prototype"])
        self.assertEqual([s["stage_id"] for s in next_view["draft"]["roadmap"]], ["validate", "review"])
        self.assertEqual(next_view["draft"]["roadmap"][0]["dependencies"], ["prototype"])

    def test_human_progress_survives_resume_without_granting_worker_access(self):
        check = step("availability")
        reserve = step("reserve", ("availability",))
        verify = step("verify", ("reserve",))
        self.create(replace(draft("plan-only", (check, reserve, verify)),
                            facts=(), next_check="Check availability."))
        initial = self.service.read_plan(self.plan_id)

        def read_back(expected, next_id):
            saved = self.service.read_plan(self.plan_id)
            page = self.get(app=self.client())
            self.assertEqual(page["metadata"]["revision"], saved.metadata.revision)
            self.assertEqual(saved.draft, expected)
            self.assertEqual(page["draft"], plans.to_jsonable(expected))
            self.assertEqual(saved.draft.authorization, initial.draft.authorization)
            self.assertFalse(saved.coordination.attempts)
            self.assertFalse(saved.coordination.result_versions)
            self.assertEqual(page["ready_step_ids"], [])
            self.assertEqual(saved.legacy_snapshot["nextStepId"], next_id)
            visible = [s for s in page["legacy_snapshot"]["steps"] if s["status"] != "retired"]
            self.assertEqual(visible[0]["id"], next_id)
            self.assertEqual(visible[0]["dependsOn"], [])
            self.assertTrue(all(s["status"] == "pending" for s in visible))
            return saved

        # A listing alone does not prove capacity. Reading it again needs no revision.
        partial = replace(initial.draft, facts=("The user found the workspace listing.",),
                          next_check="Confirm an available slot.")
        self.revise(partial, "The listing gives no slot count.")
        first = read_back(partial, "availability")
        self.assertEqual(read_back(partial, "availability").metadata, first.metadata)

        available = "The user checked availability. The calendar confirms a free slot."
        reserve = replace(reserve, dependencies=(), definition_version="v2")
        second = replace(first.draft, facts=(*first.draft.facts, available),
                         steps=(check, reserve, verify), next_check="Reserve the slot.")
        self.service.execute(self.f.command("revise_plan", {
            "draft": second, "reason": available, "authorization_change": None,
            "retire_steps": (RetirementRequest("availability", available),),
        }, receipt=self.owner))
        read_back(second, "reserve")

        # Resume from the saved draft and use the dashboard guide's owner revision.
        with make_service(self.f.directory, self.f.clock) as resumed:
            current = resumed.service.read_plan(self.plan_id)
            self.assertEqual([e.kind for e in resumed.service.read_events(self.plan_id)],
                             ["create_plan", "revise_plan", "revise_plan"])
        guide = Path("references/live-dashboard.md").read_text()
        section = guide.split("### Human progress between turns\n", 1)[1].split("\n### ", 1)[0]
        fields = json.loads(section.split("```json\n", 1)[1].split("\n```", 1)[0])
        final = replace(current.draft, facts=(*current.draft.facts, fields["reason"]),
                        next_check="Verify the workspace.", steps=(
                            *current.draft.steps[:2],
                            replace(current.draft.steps[2], dependencies=(), definition_version="v2"),
                        ))
        stale = self.f.command("revise_plan", {"draft": final, **fields}, receipt=self.owner,
                               expected_revision=first.metadata.revision)
        with self.assertRaises(DomainError) as refused:
            self.service.execute(stale)
        self.assertEqual(refused.exception.code, "conflict")
        read_back(second, "reserve")

        self.service.execute(self.f.command("revise_plan", {"draft": final, **fields}, receipt=self.owner))
        last = read_back(final, "verify")
        self.assertEqual([s["status"] for s in last.legacy_snapshot["steps"]],
                         ["retired", "retired", "pending"])
        events = self.service.read_events(self.plan_id)
        self.assertEqual([e.kind for e in events], ["create_plan", "revise_plan", "revise_plan", "revise_plan"])
        self.assertEqual(events[-1].payload["retired_steps"], fields["retire_steps"])

    def test_plan_only_and_legacy_payloads_and_exact_replay(self):
        self.create(draft("plan-only", (step("inspect"),)))
        plain = self.get(b"")
        self.assertNotIn("roadmap", plain["draft"])
        self.assertNotIn("ready_step_ids", plain)
        self.assertNotIn(b'"roadmap"', plans.canonical_bytes(self.creation))
        self.assertTrue(self.service.execute(self.creation).replayed)
        for query in (b"readiness=0", b"readiness=", b"readiness=1&readiness=1"):
            self.get(query, expect=400)
        original = self.service.read_plan(self.plan_id).draft
        self.revise(replace(original, roadmap=inspection_draft().roadmap), "Show the remaining outcomes.")
        self.assertEqual(self.get()["ready_step_ids"], [])
        self.revise(replace(original, roadmap=()), "Remove the proposed follow-up stages.")
        self.assertEqual(self.get()["draft"]["roadmap"], [])
        self.assertEqual(self.get()["ready_step_ids"], [])
        with self.assertRaises(DomainError):
            self.f.assign(self.owner, "inspect")
