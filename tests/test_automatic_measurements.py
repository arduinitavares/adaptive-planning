"""Useful lifecycle measurements require no extra client receipts."""
import json
import unittest

from adaptive_planning.types import Review
from tests.service_fixtures import checkpoint, make_service, step


class AutomaticMeasurements(unittest.TestCase):
    def setUp(self):
        self.f = self.enterContext(make_service())

    def complete(self, reviewed=False, creation_id=None):
        kwargs = {"steps": (step("a", review_required=reviewed),)}
        if creation_id is not None:
            kwargs["creation_id"] = creation_id
        plan = self.f.create(**kwargs)
        attempt = self.f.start(plan, self.f.assign(plan))
        value = checkpoint()
        self.f.submit(plan, attempt, value)
        if reviewed:
            review = Review("other-reviewer", value.artifact, "passed", (), value.evidence, None)
            self.f.service.execute(self.f.command("record_review", {"step_id": "a", "review": review}, receipt=plan))
        self.f.accept(plan, attempt, value)
        return plan.current_metadata.plan_id

    def test_normal_calls_populate_lifecycle_without_receipts(self):
        pid = self.complete()
        before = self.f.store.read(lambda db: list(db.iterdump()))
        result = self.f.service.read_measurements(pid)
        item = result["plans"][0]
        self.assertEqual(item["observation_count"], 0)
        self.assertEqual(item["case_kind"], "unknown")
        self.assertEqual(item["lifecycle"]["accepted_steps"], 1)
        self.assertEqual(item["lifecycle"]["accepted_with_linked_review"], 0)
        self.assertEqual(item["lifecycle"]["checkpoints"], {"passed": 1, "failed": 0, "blocked": 0})
        self.assertEqual(item["lifecycle"]["reassessments"]["unchanged"], 1)
        self.assertEqual(item["lifecycle"]["attempts"], 1)
        checkpoint_event = next(e for e in item["lifecycle"]["trace"] if e["kind"] == "record_checkpoint")
        self.assertEqual(checkpoint_event["outcome"], "passed")
        self.assertEqual(checkpoint_event["disposition"], "unchanged")
        self.assertEqual(len(item["lifecycle"]["acceptance_elapsed_seconds"]), 1)
        self.assertIsNone(item["resources"]["input_tokens"]["known_sum"])
        self.assertEqual(before, self.f.store.read(lambda db: list(db.iterdump())))

    def test_exact_accepted_review_is_derived_without_new_attestation(self):
        pid = self.complete(reviewed=True)
        item = self.f.service.read_measurements(pid)["plans"][0]
        self.assertEqual(item["lifecycle"]["accepted_with_linked_review"], 1)
        self.assertEqual(item["outcomes"]["verified"], 0)
        self.assertIn("model family", item["lifecycle"]["review_basis"])

    def test_old_artifact_review_cannot_count_for_current_result(self):
        pid = self.complete(reviewed=True)
        # Deliberate corruption in this owned fixture proves the measurement fails closed.
        self.f.store.write(lambda db: db.execute("UPDATE reviews SET artifact=? WHERE plan_id=?", (json.dumps({"kind": "code", "identity": "wrong"}), pid)))
        life = self.f.service.read_measurements(pid)["plans"][0]["lifecycle"]
        self.assertEqual(life["accepted_with_linked_review"], 0)
        self.assertEqual(life["unresolved_review_bindings"], 1)

    def test_review_from_another_submission_cycle_cannot_count(self):
        pid = self.complete(reviewed=True)
        def damage(db):
            sequence, raw = db.execute("SELECT sequence,payload FROM events WHERE plan_id=? AND kind='record_review'", (pid,)).fetchone()
            data = json.loads(raw)
            data["cycle"]["checkpoint_sequence"] = -1
            db.execute("UPDATE events SET payload=? WHERE sequence=?", (json.dumps(data), sequence))
        self.f.store.write(damage)
        life = self.f.service.read_measurements(pid)["plans"][0]["lifecycle"]
        self.assertEqual(life["accepted_with_linked_review"], 0)
        self.assertEqual(life["unresolved_review_bindings"], 1)

    def test_optional_review_dangling_pointer_is_visible(self):
        pid = self.complete()
        def damage(db):
            aid, raw = db.execute("SELECT attempt_id,payload FROM attempts WHERE plan_id=?", (pid,)).fetchone()
            data = json.loads(raw)
            data["review_id"] = "missing-review"
            db.execute("UPDATE attempts SET payload=? WHERE attempt_id=?", (json.dumps(data), aid))
        self.f.store.write(damage)
        life = self.f.service.read_measurements(pid)["plans"][0]["lifecycle"]
        self.assertEqual(life["accepted_with_linked_review"], 0)
        self.assertEqual(life["unresolved_review_bindings"], 1)

    def test_remote_contract_explains_keys_auth_and_unknown_values(self):
        pid = self.complete()
        contract = self.f.service.read_measurements(pid)["receipt_contract"]
        self.assertEqual(contract["schema"], 1)
        self.assertIn("source_record_id", contract["envelope"])
        self.assertIn("context", contract["kinds"])
        self.assertIn("effort", contract["kinds"])
        self.assertIn("orchestrator_token", contract["authentication"])
        self.assertNotIn(self.f._cached_grants[pid].orchestrator_token, json.dumps(contract))

    def test_client_versions_can_be_recorded_without_guessing_usage(self):
        pid = self.complete()
        observation = dict(source_record_id="codex:fixture:context:v1", epoch=self.f.epoch, plan_id=pid,
                           kind="context", observed_at=self.f.clock().isoformat(), step_id=None, attempt_id=None,
                           checkpoint_sequence=None, data={"client_name": "Codex", "client_version": "fixture-version",
                           "client_os": "windows", "collector_version": "agent-receipts-v1", "case_kind": "fixture"})
        self.f.service.record_measurement(observation)
        self.assertTrue(self.f.service.record_measurement(observation)["replayed"])
        item = self.f.service.read_measurements(pid)["plans"][0]
        self.assertEqual(item["versions"][0]["client_os"], "windows")
        self.assertIsNone(item["resources"]["input_tokens"]["known_sum"])

    def test_failed_check_is_not_automatically_a_defect_or_rework(self):
        plan = self.f.create(steps=(step("a"),))
        attempt = self.f.start(plan, self.f.assign(plan))
        self.f.submit(plan, attempt, checkpoint("failed"))
        item = self.f.service.read_measurements(plan.current_metadata.plan_id)["plans"][0]
        self.assertEqual(item["lifecycle"]["checkpoints"]["failed"], 1)
        self.assertIsNone(item["regressions"]["caught"])
        self.assertIsNone(item["rework"]["worker_seconds"]["known_sum"])
        self.assertEqual(item["lifecycle"]["accepted_steps"], 0)

    def test_batched_lifecycle_preserves_fail_closed_tamper_checks_and_multiplan_parity(self):
        from adaptive_planning.measurement_lifecycle import derive

        p_valid = self.complete(reviewed=True, creation_id="tamper-valid")
        p_unreviewed = self.complete(reviewed=False, creation_id="tamper-unreviewed")
        p_live_conflict = self.complete(reviewed=True, creation_id="tamper-live")
        p_bad_rv_meta = self.complete(reviewed=True, creation_id="tamper-rv")
        p_same_reviewer = self.complete(reviewed=True, creation_id="tamper-reviewer")
        p_bad_event_link = self.complete(reviewed=True, creation_id="tamper-event")
        p_bad_checkpoint = self.complete(reviewed=True, creation_id="tamper-cp")
        p_empty = self.f.create(steps=(step("a"),), creation_id="tamper-empty").current_metadata.plan_id

        def tamper(db):
            # 1. Live attempt contradicts accepted output
            db.execute(
                "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
                "VALUES(?,'live-extra','a','worker','active',1,'v1','{}')",
                (p_live_conflict,),
            )
            # 2. result_versions summary contradicts attempt artifact
            db.execute("UPDATE result_versions SET summary='tampered-summary' WHERE plan_id=?", (p_bad_rv_meta,))
            # 3. reviewer == assignee (not distinct!)
            assignee = db.execute("SELECT assignee FROM attempts WHERE plan_id=?", (p_same_reviewer,)).fetchone()[0]
            db.execute("UPDATE reviews SET reviewer=? WHERE plan_id=?", (assignee, p_same_reviewer))
            # 4. Contradictory step_id on accept_step audit event
            seq, raw = db.execute("SELECT sequence,payload FROM events WHERE plan_id=? AND kind='accept_step'", (p_bad_event_link,)).fetchone()
            ev = json.loads(raw)
            ev["step_id"] = "wrong-step"
            db.execute("UPDATE events SET payload=? WHERE sequence=?", (json.dumps(ev), seq))
            # 5. Checkpoint origin_worker corrupted
            db.execute("UPDATE checkpoints SET origin_worker='impostor' WHERE plan_id=?", (p_bad_checkpoint,))

        self.f.store.write(tamper)

        overview = self.f.service.read_measurements(None)
        by_id = {p["plan_id"]: p["lifecycle"] for p in overview["plans"]}

        self.assertEqual(by_id[p_valid]["accepted_with_linked_review"], 1)
        self.assertEqual(by_id[p_valid]["unresolved_review_bindings"], 0)
        self.assertEqual(by_id[p_unreviewed]["accepted_with_linked_review"], 0)
        self.assertEqual(by_id[p_unreviewed]["unresolved_review_bindings"], 0)
        self.assertEqual(by_id[p_empty]["accepted_steps"], 0)

        for tampered_pid in (p_live_conflict, p_bad_rv_meta, p_same_reviewer, p_bad_event_link, p_bad_checkpoint):
            with self.subTest(pid=tampered_pid):
                self.assertEqual(by_id[tampered_pid]["accepted_with_linked_review"], 0)
                self.assertEqual(by_id[tampered_pid]["unresolved_review_bindings"], 1)

        # Multi-plan overview lifecycle must match single-plan reads and single-case derive() 100% identically
        for pid, life in by_id.items():
            single = self.f.service.read_measurements(pid)["plans"][0]["lifecycle"]
            self.assertEqual(life, single)
            # Also verify direct derive(db, case) parity
            def run_single(db):
                row = db.execute("SELECT title,status,created_at FROM plans WHERE plan_id=?", (pid,)).fetchone()
                steps = []
                for sid, st in db.execute("SELECT step_id,state FROM steps WHERE plan_id=? ORDER BY step_id", (pid,)):
                    cur = db.execute("SELECT attempt_id,payload FROM attempts WHERE plan_id=? AND step_id=? ORDER BY rowid DESC LIMIT 1", (pid, sid)).fetchone()
                    d = json.loads(cur[1]) if cur else {}
                    rv = d.get("result_version")
                    acc = db.execute("SELECT created_at FROM result_versions WHERE plan_id=? AND result_version=?", (pid, rv)).fetchone() if rv else None
                    steps.append({"step_id": sid, "state": st, "attempt_id": cur[0] if cur else None, "result_version": rv, "accepted_at": acc[0] if acc else None})
                return derive(db, {"plan_id": pid, "title": row[0], "status": row[1], "created_at": row[2], "steps": steps})
            self.assertEqual(life, self.f.store.read(run_single))

    def test_overview_loads_proofs_only_for_the_accepted_producer(self):
        from unittest.mock import patch
        from adaptive_planning import measurement_lifecycle

        pid = self.complete(reviewed=True)

        def seed(db):
            producer = db.execute("SELECT attempt_id FROM attempts WHERE plan_id=?", (pid,)).fetchone()[0]
            for i in range(20):
                old = f"superseded-{i}"
                # The latest row for the step must remain the accepted producer.
                db.execute("INSERT INTO attempts (rowid, plan_id, attempt_id, step_id, state) "
                           "VALUES (?, ?, ?, 'a', 'cancelled')", (-i - 1, pid, old))
                db.execute(
                    "INSERT INTO checkpoints SELECT plan_id, ?, sequence, outcome, check_name, evidence, "
                    "origin_worker, relay, artifact, reassessment, created_at FROM checkpoints "
                    "WHERE plan_id=? AND attempt_id=?", (old, pid, producer))
                db.execute(
                    "INSERT INTO reviews SELECT ?, plan_id, ?, step_id, reviewer, verdict, findings, evidence, "
                    "artifact, verification_use_id, created_at FROM reviews WHERE plan_id=? AND attempt_id=?",
                    ("review-" + old, old, pid, producer))
            return producer

        producer = self.f.store.write(seed)
        seen = {"checkpoints": [], "reviews": []}
        validate = measurement_lifecycle._validate_plan_chunk

        def observe(db, *args, **kwargs):
            class Reader:
                def execute(self, sql, params):
                    rows = db.execute(sql, params)
                    for table in seen:
                        if f"FROM {table}" in sql:
                            rows = list(rows)
                            seen[table].extend(row[1] for row in rows)
                    return rows
            return validate(Reader(), *args, **kwargs)

        with patch.object(measurement_lifecycle, "_validate_plan_chunk", observe):
            life = self.f.service.read_measurements(None)["plans"][0]["lifecycle"]
        self.assertEqual(life["accepted_with_linked_review"], 1)
        self.assertEqual(life["unresolved_review_bindings"], 0)
        self.assertEqual(seen, {"checkpoints": [producer], "reviews": [producer]})

    def test_overview_trace_fetches_only_newest_40_payloads_per_plan(self):
        from unittest.mock import patch
        from adaptive_planning import measurement_lifecycle

        p1 = self.f.create(steps=(step("a"),), creation_id="trace-cap-1").current_metadata.plan_id
        p2 = self.f.create(steps=(step("a"),), creation_id="trace-cap-2").current_metadata.plan_id

        def seed_events(db):
            ts = self.f.clock().isoformat()
            for i in range(55):
                for pid in (p1, p2):
                    db.execute(
                        "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) VALUES(?,?,?,?,?,?)",
                        (pid, 1, "report_activity", "worker", ts, json.dumps({"step_id": f"ev-{i}", "marker": f"trace-payload-{pid}-{i}"})),
                    )
        self.f.store.write(seed_events)

        # Capture the actual trace SQL emitted by overview read_measurements(None) -> derive_batch(),
        # verify its EXPLAIN QUERY PLAN uses per-plan reverse idx_events_plan seeks (zero temp B-trees),
        # and instrument payload reads to assert only the newest 40 per plan are decoded.
        captured_trace_sql = []
        qplans = []
        decoded_markers = []
        real_loads = json.loads
        real_derive_batch = measurement_lifecycle.derive_batch

        def tracking_loads(raw, *args, **kwargs):
            obj = real_loads(raw, *args, **kwargs)
            if isinstance(obj, dict) and isinstance(obj.get("marker"), str) and obj["marker"].startswith("trace-payload-"):
                decoded_markers.append(obj["marker"])
            return obj

        def wrapped_derive_batch(db, *args, **kwargs):
            def on_sql(sql):
                if "FROM events WHERE plan_id=" in sql and "LIMIT 40" in sql:
                    captured_trace_sql.append(sql)
            db.set_trace_callback(on_sql)
            try:
                res = real_derive_batch(db, *args, **kwargs)
            finally:
                db.set_trace_callback(None)
            for sql in captured_trace_sql:
                qplans.append([r[3] for r in db.execute(f"EXPLAIN QUERY PLAN {sql}").fetchall()])
            return res

        with (
            patch.object(measurement_lifecycle, "derive_batch", side_effect=wrapped_derive_batch),
            patch.object(measurement_lifecycle.json, "loads", side_effect=tracking_loads),
        ):
            overview = self.f.service.read_measurements(None)

        self.assertEqual(len(captured_trace_sql), 2)
        self.assertEqual(len(qplans), 2)
        for qp in qplans:
            self.assertTrue(any("idx_events_plan" in line for line in qp), qp)
            self.assertFalse(any("TEMP B-TREE" in line for line in qp), qp)
        self.assertFalse(any("ROW_NUMBER()" in sql for sql in captured_trace_sql))
        self.assertEqual(len(decoded_markers), 80)  # 40 per plan, NOT 110
        by_id = {p["plan_id"]: p["lifecycle"]["trace"] for p in overview["plans"]}
        for pid in (p1, p2):
            trace = by_id[pid]
            self.assertEqual(len(trace), 40)
            seqs = [row["sequence"] for row in trace]
            self.assertEqual(seqs, sorted(seqs, reverse=True))
            self.assertEqual([row["step_id"] for row in trace], [f"ev-{i}" for i in range(54, 14, -1)])


if __name__ == "__main__":
    unittest.main()
