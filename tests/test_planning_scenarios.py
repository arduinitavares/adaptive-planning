"""Offline service checks for the scenarios in fixtures/planning-quality/scenarios.md."""
from dataclasses import replace
import unittest

from adaptive_planning.types import DocumentRef, DomainError, RoadmapStage
from tests.service_fixtures import checkpoint, draft, make_service, step


class PlanningScenarios(unittest.TestCase):
    def setUp(self):
        self.f = self.enterContext(make_service())
        self.service = self.f.service

    def create(self, proposed, name="scenario"):
        self.owner = self.service.execute(self.f.command("create_plan", {
            "creation_id": name, "draft": proposed, "new_plan_intent": "Independent planning scenario.",
        }))
        self.plan_id = self.owner.current_metadata.plan_id

    def ready(self):
        return {item.step_id for item in self.service.list_ready(self.plan_id) if item.ready}

    def test_roadmap_is_visible_but_never_assignable_in_either_mode(self):
        for name, horizon, steps, stages in (
            ("csv", 10, ("inspect",), (
                RoadmapStage("preview", "Preview input", ("inspect",), "The format is known."),
                RoadmapStage("validate", "Check rows", ("preview",), "A preview is available."),
                RoadmapStage("commit", "Apply valid rows atomically", ("validate",), "All rows pass."),
                RoadmapStage("recover", "Check interruption recovery", ("commit",), "Writes can be interrupted."),
            )),
            ("workshop", 10, ("manual", "permissions", "costs"), (
                RoadmapStage("commission", "Commission the machine", ("manual",), "The manual is available."),
                RoadmapStage("measure", "Measure repeatability", ("commission", "permissions"),
                             "The machine is ready and the design is authorized."),
                RoadmapStage("estimate", "Estimate unit cost", ("measure", "costs"), "Output is repeatable."),
                RoadmapStage("trial", "Decide on a trial", ("estimate",), "The operator supplied results."),
            )),
            ("reporting", 2, ("source", "delivery"), (
                RoadmapStage("qualify", "Qualify the source", ("source",), "Access is confirmed."),
                RoadmapStage("reconcile", "Reconcile records", ("qualify",), "The source is qualified."),
                RoadmapStage("publish", "Publish the report", ("reconcile", "delivery"),
                             "Totals agree and the format is known."),
                RoadmapStage("repeat", "Schedule delivery", ("publish",), "Publication is verified."),
            )),
        ):
            for mode in ("plan-only", "complete-task"):
                with self.subTest(case=name, mode=mode):
                    proposed = replace(draft(mode, tuple(step(s) for s in steps)), horizon=horizon, roadmap=stages)
                    self.create(proposed, f"{name}-{mode}")
                    view = self.service.read_plan(self.plan_id)
                    self.assertEqual(view.draft.steps, proposed.steps)
                    self.assertEqual(view.draft.horizon, horizon)
                    self.assertEqual(view.draft.roadmap, stages)
                    self.assertEqual(self.ready(), set() if mode == "plan-only" else set(steps))
                    for stage in stages:
                        with self.assertRaises(DomainError) as denied:
                            self.f.assign(self.owner, stage.stage_id)
                        self.assertEqual(denied.exception.code, "not_found")
                    self.assertEqual(self.service.read_plan(self.plan_id), view)

    def test_replan_retains_accepted_inspection_and_independent_report(self):
        contract = DocumentRef("plan.md", None, None, "v1", "parse")
        steps = (step("inspect"), replace(step("parse", ("inspect",)), document=contract),
                 step("import", ("parse",)), step("report"))
        self.create(replace(draft(steps=steps), documents=(contract,), horizon=3))
        active = self.f.start(self.owner, self.f.assign(self.owner, "inspect"))
        cp = checkpoint(affected=("parse",))
        submitted = self.f.submit(self.owner, active, cp)
        self.f.accept(self.owner, submitted, cp)
        before = self.service.read_plan(self.plan_id)
        self.assertEqual({h.step_id for h in before.coordination.holds}, {"parse", "import"})
        self.assertEqual(self.ready(), {"report"})

        inspect, parse, _, report = before.draft.steps
        updated = replace(contract, version="v2")
        parse = replace(parse, title="Verify the new encoding", definition_version="v2", document=updated)
        revised = replace(before.draft, steps=(inspect, parse, report), documents=(updated,), roadmap=(
            RoadmapStage("implement", "Adapt the parser", ("parse",), "The encoding is confirmed."),
            RoadmapStage("import", "Import rows", ("implement",), "Parser tests pass."),
        ))
        self.service.execute(self.f.command("resolve_reassessment", {
            "checkpoint_id": submitted.committed["checkpoint_id"], "decision": "apply",
            "draft": revised, "reason": "The encoding changed.", "affected_steps": (), "unbounded": False,
        }, receipt=self.owner))
        after = self.service.read_plan(self.plan_id)
        self.assertEqual(after.draft, revised)
        self.assertEqual(after.legacy_snapshot["steps"][0], before.legacy_snapshot["steps"][0])
        self.assertEqual(after.legacy_snapshot["steps"][0]["status"], "complete")
        self.assertFalse(after.coordination.holds)
        self.assertEqual(self.ready(), {"parse", "report"})

    def test_first_step_material_change_waits_for_owner_resolution(self):
        self.create(draft("first-step", (step("inspect"), step("transform", ("inspect",)),
                                          step("publish", ("transform",)))))
        active = self.f.start(self.owner, self.f.assign(self.owner, "inspect"))
        before = self.service.read_plan(self.plan_id)
        self.f.submit(self.owner, active, checkpoint(affected=("transform",)))
        after = self.service.read_plan(self.plan_id)
        self.assertEqual(after.draft, before.draft)
        self.assertEqual({h.step_id for h in after.coordination.holds}, {"transform", "publish"})
        self.assertEqual(after.legacy_snapshot["steps"][0]["status"], "in-progress")
        self.assertFalse(self.ready())

    def test_unchanged_checkpoint_keeps_the_roadmap_without_holds(self):
        stage = RoadmapStage("preview", "Preview rows", ("inspect",), "The source is known.")
        self.create(replace(draft(steps=(step("inspect"),)), roadmap=(stage,)))
        active = self.f.start(self.owner, self.f.assign(self.owner, "inspect"))
        before = self.service.read_plan(self.plan_id)
        self.f.submit(self.owner, active, checkpoint())
        after = self.service.read_plan(self.plan_id)
        self.assertEqual(after.draft, before.draft)
        self.assertFalse(after.coordination.holds)
        self.assertEqual(after.legacy_snapshot["steps"][0]["status"], "in-progress")
