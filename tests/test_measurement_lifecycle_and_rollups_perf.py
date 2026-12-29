"""Regression, parity, corruption, migration, and EQP tests for measurement lifecycle and interval rollups."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import gc
import json
from pathlib import Path
import random
import sqlite3
import sys
from tempfile import TemporaryDirectory
import tracemalloc
import unittest
from unittest.mock import patch

from adaptive_planning import measurement_lifecycle, measurements, plans, schema
from adaptive_planning.store import Store
from adaptive_planning.types import Review
from tests.service_fixtures import FakeClock, checkpoint, make_service, step


def _eqp_lines(db: sqlite3.Connection, sql: str, params=()) -> list[str]:
    return [row[3] for row in db.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]


def _cursor0_column_ops(db: sqlite3.Connection, sql: str, params=()) -> list[tuple]:
    return [row for row in db.execute(f"EXPLAIN {sql}", params).fetchall() if row[1] == "Column" and row[2] == 0]


def _reference_checkpoint_counts(db: sqlite3.Connection, plan_ids: list[str]):
    outcomes = {pid: {"passed": 0, "failed": 0, "blocked": 0} for pid in plan_ids}
    reassessments = {pid: {"material": 0, "unchanged": 0} for pid in plan_ids}
    in_plans = ",".join("?" * len(plan_ids))
    for pid, outcome, raw in db.execute(
        f"SELECT plan_id, outcome, reassessment FROM checkpoints WHERE plan_id IN ({in_plans})",
        plan_ids,
    ):
        outcomes[pid][outcome] = outcomes[pid].get(outcome, 0) + 1
        value = json.loads(raw) if raw else {}
        disp = value.get("disposition") if isinstance(value, dict) else None
        if disp in ("material", "unchanged"):
            reassessments[pid][disp] += 1
    return outcomes, reassessments


def _make_interval_obs(
    key: str,
    start: datetime,
    end: datetime,
    *,
    epoch: str = "ep-test",
    plan_id: str = "p1",
    time_kind: str = "active",
    source: str = "client_measured",
) -> dict:
    return {
        "source_record_id": key,
        "epoch": epoch,
        "plan_id": plan_id,
        "kind": "effort",
        "observed_at": end.isoformat(),
        "step_id": None,
        "attempt_id": None,
        "checkpoint_sequence": None,
        "data": {
            "activity_kind": "implement",
            "corrective_rework": False,
            "started_at": start.isoformat(),
            "ended_at": end.isoformat(),
            "time_kind": time_kind,
            "source": source,
            "evidence": f"ev-{key}",
        },
    }


class TestCoveringIndexesAndQueryPlans(unittest.TestCase):
    def test_pre_and_post_analyze_eqp_for_all_hot_paths(self):
        with make_service() as f:
            pids = []
            accepted_pairs = []
            for idx in range(12):
                p = f.create(steps=(step("a", review_required=True), step("b")), creation_id=f"eqp-{idx}")
                pid = p.current_metadata.plan_id
                pids.append(pid)
                att = f.start(p, f.assign(p))
                cp = checkpoint()
                f.submit(p, att, cp)
                rev = Review("other-reviewer", cp.artifact, "passed", (), cp.evidence, None)
                f.service.execute(f.command("record_review", {"step_id": "a", "review": rev}, receipt=p))
                f.accept(p, att, cp)

            def seed_volume(db: sqlite3.Connection):
                now = f.clock().isoformat()
                big_reass = json.dumps({"disposition": "material", "proposed_draft": {"blob": "x" * 10_000}})
                big_att = json.dumps({"epoch": f.epoch, "blob": "y" * 10_000})
                for pid in pids:
                    aid = db.execute("SELECT attempt_id FROM attempts WHERE plan_id=?", (pid,)).fetchone()[0]
                    accepted_pairs.append((pid, aid))
                    # Add a second step with an accepted attempt so plan_id has multiple accepted attempts
                    # (realistic stat1 cardinality for idx_checkpoints_passed).
                    db.execute(
                        "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,started_at,stopped_at,payload) "
                        "VALUES(?,'att-b','b','w','accepted',1,'v1',?,?,?)",
                        (pid, now, now, big_att),
                    )
                    db.execute(
                        "INSERT INTO checkpoints(plan_id,attempt_id,sequence,outcome,check_name,evidence,origin_worker,reassessment,created_at) "
                        "VALUES(?,'att-b',9999,'passed','chk','[]','w',?,?)",
                        (pid, big_reass, now),
                    )
                    db.executemany(
                        "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) VALUES(?,1,'report_activity','w',?,'{}')",
                        [(pid, now)] * 60,
                    )
                    db.executemany(
                        "INSERT INTO checkpoints(plan_id,attempt_id,sequence,outcome,check_name,evidence,origin_worker,reassessment,created_at) "
                        "VALUES(?,?,?,'failed','chk','[]','w',?,?)",
                        [(pid, aid, 10_000 + k, big_reass, now) for k in range(30)],
                    )
                    db.executemany(
                        "INSERT INTO attempts(rowid,plan_id,attempt_id,step_id,assignee,state,version,definition_version,started_at,stopped_at,payload) "
                        "VALUES(?,?,?,?,?,'rejected',1,'v1',?,?,?)",
                        [(-(pids.index(pid) * 100 + k + 1), pid, f"rej-{k}", "a", "w", now, now, big_att) for k in range(25)],
                    )

            f.store.write(seed_volume)

            def assert_all_plans(db: sqlite3.Connection, phase: str):
                # 1. Per-plan top-40 trace seek (zero temp B-trees)
                trace_sql = (
                    "SELECT plan_id,sequence,kind,published_at,payload "
                    "FROM events WHERE plan_id=? ORDER BY sequence DESC LIMIT 40"
                )
                qp = _eqp_lines(db, trace_sql, (pids[0],))
                self.assertTrue(any("idx_events_plan" in line for line in qp), f"{phase} trace: {qp}")
                self.assertFalse(any("TEMP B-TREE" in line for line in qp), f"{phase} trace: {qp}")

                # 2. Checkpoint disposition covering index GROUP BY (zero table cursor 0 reads)
                cp_expr = schema.CHECKPOINT_DISPOSITION_EXPR
                for n in (1, 5, len(pids)):
                    sub = pids[:n]
                    in_c = ",".join("?" * n)
                    cp_sql = (
                        f"SELECT plan_id,outcome,MIN({cp_expr}),COUNT(*) "
                        f"FROM checkpoints WHERE plan_id IN ({in_c}) "
                        f"GROUP BY plan_id, outcome, {cp_expr}"
                    )
                    qp = _eqp_lines(db, cp_sql, sub)
                    self.assertTrue(
                        # Older SQLite omits COVERING. Check cursor reads below.
                        any("INDEX idx_checkpoints_plan_outcome_disp (plan_id=?)" in line for line in qp),
                        f"{phase} cp(n={n}): {qp}",
                    )
                    self.assertFalse(any("TEMP B-TREE" in line for line in qp), f"{phase} cp(n={n}): {qp}")
                    self.assertEqual(_cursor0_column_ops(db, cp_sql, sub), [], f"{phase} cp(n={n}) read table cursor 0")

                # 2b. Checkpoint NULL fallback exact 3-column index seek
                cp_fb_sql = f"SELECT reassessment FROM checkpoints WHERE plan_id=? AND outcome=? AND ({cp_expr}) IS NULL"
                qp_fb = _eqp_lines(db, cp_fb_sql, (pids[0], "passed"))
                self.assertTrue(
                    any("idx_checkpoints_plan_outcome_disp (plan_id=? AND outcome=? AND <expr>=?)" in line for line in qp_fb),
                    f"{phase} cp fallback: {qp_fb}",
                )

                # 3. Attempt summary covering index scan with rowid (zero table cursor 0 reads)
                rv_expr = schema.ATTEMPT_RESULT_VERSION_EXPR
                for n in (1, 5, len(pids)):
                    sub = pids[:n]
                    in_c = ",".join("?" * n)
                    att_sql = (
                        "SELECT rowid,plan_id,attempt_id,step_id,assignee,state,definition_version,"
                        f"started_at,stopped_at,{rv_expr} "
                        f"FROM attempts INDEXED BY idx_attempts_meas_summary "
                        f"WHERE plan_id IN ({in_c}) AND typeof(plan_id) <> 'null' ORDER BY plan_id, rowid"
                    )
                    qp = _eqp_lines(db, att_sql, sub)
                    self.assertTrue(
                        any("INDEX idx_attempts_meas_summary (plan_id=?)" in line for line in qp),
                        f"{phase} att(n={n}): {qp}",
                    )
                    self.assertEqual(_cursor0_column_ops(db, att_sql, sub), [], f"{phase} att(n={n}) read table cursor 0")

                # 3b. Planning queries on attempts MUST keep original planning indexes (never displaced by idx_attempts_meas_summary)
                live_state_qp = _eqp_lines(
                    db,
                    f"SELECT step_id, state FROM attempts WHERE plan_id=? AND state IN ({plans._LIVE_SQL})",
                    (pids[0],),
                )
                self.assertTrue(any("idx_attempts_live_plan" in line for line in live_state_qp), f"{phase} live_state: {live_state_qp}")
                self.assertFalse(any("idx_attempts_meas_summary" in line for line in live_state_qp), f"{phase} live_state: {live_state_qp}")

                live_unclaimed_qp = _eqp_lines(
                    db,
                    f"SELECT 1 FROM attempts WHERE plan_id=? AND step_id=? AND state IN ({plans._LIVE_SQL})",
                    (pids[0], "b"),
                )
                self.assertTrue(
                    any("idx_attempts_live_plan" in line or "idx_attempts_step_history" in line for line in live_unclaimed_qp),
                    f"{phase} live_unclaimed: {live_unclaimed_qp}",
                )
                self.assertFalse(any("idx_attempts_meas_summary" in line for line in live_unclaimed_qp), f"{phase} live_unclaimed: {live_unclaimed_qp}")

                accepted_exists_qp = _eqp_lines(
                    db,
                    "SELECT EXISTS(SELECT 1 FROM attempts WHERE plan_id=?1 AND step_id=?2 AND state='accepted')",
                    (pids[0], "b"),
                )
                self.assertTrue(any("idx_attempts_step_history" in line for line in accepted_exists_qp), f"{phase} accepted_exists: {accepted_exists_qp}")
                self.assertFalse(any("idx_attempts_meas_summary" in line for line in accepted_exists_qp), f"{phase} accepted_exists: {accepted_exists_qp}")

                # 4. Partial covering index idx_checkpoints_passed lookup in _validate_plan_chunk
                passed_sql = (
                    "SELECT plan_id,attempt_id,sequence,outcome,check_name,evidence,origin_worker,artifact "
                    "FROM checkpoints WHERE rowid IN ("
                    "  SELECT c.rowid FROM json_each(?) j "
                    "  CROSS JOIN checkpoints c "
                    "    ON c.plan_id = json_extract(j.value, '$[0]') "
                    "   AND c.attempt_id = json_extract(j.value, '$[1]') "
                    "  WHERE c.outcome = 'passed'"
                    ")"
                )
                qp_passed = _eqp_lines(db, passed_sql, (json.dumps(accepted_pairs),))
                self.assertTrue(
                    any("INDEX idx_checkpoints_passed (plan_id=? AND attempt_id=?)" in line for line in qp_passed),
                    f"{phase} idx_checkpoints_passed: {qp_passed}",
                )
                self.assertTrue(
                    any("INTEGER PRIMARY KEY (rowid=?)" in line for line in qp_passed),
                    f"{phase} idx_checkpoints_passed pk: {qp_passed}",
                )

            f.store.read(lambda db: assert_all_plans(db, "pre-ANALYZE"))
            f.store.write(lambda db: db.execute("ANALYZE"))
            f.store.read(lambda db: assert_all_plans(db, "post-ANALYZE"))

    def test_ensure_indexes_upgrades_v2_store_with_corrupt_blobs_and_malformed_json(self):
        with TemporaryDirectory() as td:
            db_path = Path(td) / "planning.sqlite"
            clock = FakeClock()
            with Store(db_path, clock, host_id="h1") as store:
                now = clock().isoformat()

                def seed_corrupt(db: sqlite3.Connection):
                    db.execute("INSERT INTO plans VALUES('p1','g1',1,'running','T',1,?,?,?)", (now, now, "{}"))
                    db.execute("INSERT INTO steps VALUES('p1','s1','S1','in-progress','v1','{}')")
                    db.execute(
                        "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
                        "VALUES('p1','a1','s1','w','rejected',1,'v1',?)",
                        ("{broken-json",),
                    )
                    db.execute(
                        "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
                        "VALUES('p1','a2','s1','w','rejected',1,'v1',?)",
                        (b"\xff\xfe\x00not-utf8",),
                    )
                    db.execute(
                        "INSERT INTO checkpoints(plan_id,attempt_id,sequence,outcome,check_name,evidence,origin_worker,reassessment,created_at) "
                        "VALUES('p1','a1',1,'failed','c','[]','w',?,?)",
                        ('{"disposition":"material"}\x00junk', now),
                    )
                    db.execute(
                        "INSERT INTO checkpoints(plan_id,attempt_id,sequence,outcome,check_name,evidence,origin_worker,reassessment,created_at) "
                        "VALUES('p1','a1',2,'failed','c','[]','w',?,?)",
                        (b"\x80\x81", now),
                    )

                store.write(seed_corrupt)

            with closing(sqlite3.connect(db_path)) as raw:
                raw.execute("DROP INDEX IF EXISTS idx_checkpoints_plan_outcome_disp")
                raw.execute("DROP INDEX IF EXISTS idx_attempts_meas_summary")
                raw.commit()
                raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            with Store(db_path, clock, host_id="h1") as upgraded:
                indexes = upgraded.read(
                    lambda db: {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                )
                self.assertIn("idx_checkpoints_plan_outcome_disp", indexes)
                self.assertIn("idx_attempts_meas_summary", indexes)
                # All corrupt rows must evaluate to NULL (fail-closed fallback sentinel) in the indexes.
                disp_vals = upgraded.read(
                    lambda db: [r[0] for r in db.execute(f"SELECT {schema.CHECKPOINT_DISPOSITION_EXPR} FROM checkpoints")]
                )
                rv_vals = upgraded.read(
                    lambda db: [r[0] for r in db.execute(f"SELECT {schema.ATTEMPT_RESULT_VERSION_EXPR} FROM attempts")]
                )
                self.assertEqual(disp_vals, [None, None])
                self.assertEqual(rv_vals, [None, None])


class TestCheckpointDispositionParityAndCorruption(unittest.TestCase):
    def _seed_single_plan_db(self, db: sqlite3.Connection, reass_values: list):
        schema.initialize_schema(db)
        now = "2026-10-18T00:00:00+00:00"
        db.execute("INSERT INTO plans VALUES('p1','g1',1,'running','P1',1,?,?,?)", (now, now, "{}"))
        db.execute("INSERT INTO steps VALUES('p1','a','A','in-progress','v1','{}')")
        db.execute(
            "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
            "VALUES('p1','att-1','a','w','submitted',1,'v1','{}')"
        )
        for seq, (outcome, raw) in enumerate(reass_values, 1):
            db.execute(
                "INSERT INTO checkpoints(plan_id,attempt_id,sequence,outcome,check_name,evidence,origin_worker,reassessment,created_at) "
                "VALUES('p1','att-1',?,?,'chk','[]','w',?,?)",
                (seq, outcome, raw, now),
            )
        return [{"plan_id": "p1", "title": "P1", "status": "running", "created_at": now, "steps": []}]

    def test_valid_and_fallback_reassessment_shapes_match_reference(self):
        cases_with_expected_expr = [
            # (outcome, raw_reassessment, expected_sql_expr)
            ("passed", None, ""),
            ("passed", "", ""),
            ("passed", '{"disposition":"material","proposed_draft":{"blob":"' + "x" * 5000 + '"}}', "material"),
            ("failed", '{"disposition":"unchanged"}', "unchanged"),
            ("blocked", '{"disposition":"other"}', ""),
            ("passed", '{"disposition":null}', ""),
            ("passed", '{"disposition":true}', ""),
            ("passed", '{"disposition":123}', ""),
            ("passed", '{"nested":{"disposition":"material"}}', ""),
            ("passed", "{}", ""),
            # Fail-closed NULL fallback cases (still valid JSON for Python):
            ("passed", '{"disposition":"material","disposition":"unchanged"}', None),
            ("failed", '{"disposition":"unchanged","disposition":"material"}', None),
            ("blocked", '{"disposition":"material","disposition":"other"}', None),
            ("passed", '{"dis\\u0070osition":"material"}', None),
            ("passed", '{"disposition":"mater\\u0069al"}', None),
            ("passed", '{"a":"x\\u0000y","disposition":"unchanged"}', None),
            ("passed", '{"note":"caf\u00e9","disposition":"material"}', None),
            ("passed", '{\n\t"disposition": "unchanged"\n}', None),
            ("passed", '["material"]', None),
            ("passed", "123", None),
            ("passed", "null", None),
            ("passed", "true", None),
            ("passed", '"material"', None),
            ("passed", b'{"disposition":"material"}', None),
            ("passed", b"", None),
            ("passed", '{"n":' + ("1" * 4300) + ',"disposition":"material"}', None),
        ]
        with closing(sqlite3.connect(":memory:")) as db:
            cases = self._seed_single_plan_db(db, [(o, r) for o, r, _ in cases_with_expected_expr])
            sql_vals = [
                r[0] for r in db.execute(
                    f"SELECT {schema.CHECKPOINT_DISPOSITION_EXPR} FROM checkpoints ORDER BY sequence"
                )
            ]
            self.assertEqual(sql_vals, [exp for _, _, exp in cases_with_expected_expr])

            ref_out, ref_reass = _reference_checkpoint_counts(db, ["p1"])
            life = measurement_lifecycle.derive_batch(db, cases)["p1"]
            self.assertEqual(life["checkpoints"], ref_out["p1"])
            self.assertEqual(life["reassessments"], ref_reass["p1"])

    def test_clean_ascii_checkpoints_skip_json_loads_completely(self):
        with closing(sqlite3.connect(":memory:")) as db:
            big_mat = json.dumps({"disposition": "material", "marker": "cp-blob-marker", "pad": "x" * 20_000})
            big_unc = json.dumps({"disposition": "unchanged", "marker": "cp-blob-marker", "pad": "y" * 20_000})
            cases = self._seed_single_plan_db(db, [("passed", big_mat)] * 10 + [("failed", big_unc)] * 10)
            cp_decodes = []
            real_loads = json.loads

            def spy(raw, *args, **kwargs):
                if isinstance(raw, str) and "cp-blob-marker" in raw:
                    cp_decodes.append(raw)
                return real_loads(raw, *args, **kwargs)

            with patch.object(measurement_lifecycle.json, "loads", side_effect=spy):
                life = measurement_lifecycle.derive_batch(db, cases)["p1"]
            self.assertEqual(cp_decodes, [])
            self.assertEqual(life["checkpoints"], {"passed": 10, "failed": 10, "blocked": 0})
            self.assertEqual(life["reassessments"], {"material": 10, "unchanged": 10})

    def test_corrupt_reassessment_and_int_max_str_digits_raise_identically(self):
        corrupt_cases = [
            ("malformed_json", "{broken", json.JSONDecodeError),
            ("trailing_nul", '{"disposition":"material"}\x00junk', json.JSONDecodeError),
            ("int_4301_digits", '{"x":' + ("9" * 4301) + ',"disposition":"material"}', ValueError),
            ("non_text_blob_malformed", b"{bad-blob", json.JSONDecodeError),
        ]
        for label, bad_raw, exc_type in corrupt_cases:
            with self.subTest(label=label), closing(sqlite3.connect(":memory:")) as db:
                cases = self._seed_single_plan_db(db, [("passed", bad_raw)])
                self.assertIsNone(
                    db.execute(f"SELECT {schema.CHECKPOINT_DISPOSITION_EXPR} FROM checkpoints").fetchone()[0]
                )
                with self.assertRaises(exc_type):
                    measurement_lifecycle.derive_batch(db, cases)

        # Runtime lowered sys.get_int_max_str_digits() (< 4300) must fall back to Python and raise ValueError.
        with closing(sqlite3.connect(":memory:")) as db:
            short_big_int = '{"x":' + ("7" * 700) + ',"disposition":"material"}'
            cases = self._seed_single_plan_db(db, [("passed", short_big_int)])
            prev_limit = sys.get_int_max_str_digits()
            try:
                sys.set_int_max_str_digits(640)
                with self.assertRaises(ValueError):
                    measurement_lifecycle.derive_batch(db, cases)
            finally:
                sys.set_int_max_str_digits(prev_limit)


class TestAttemptSummaryRowidOrderSingleParseAndCorruption(unittest.TestCase):
    def test_large_attempt_history_keeps_only_a_batch_of_metadata(self):
        with make_service() as f:
            plan = f.create(steps=(step("a"), step("b")), creation_id="large-history")
            pid = plan.current_metadata.plan_id
            start = f.clock()
            count = 8000

            def seed(db):
                db.executemany(
                    "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,"
                    "started_at,stopped_at,payload) VALUES(?,?,?,'w','rejected',1,'v1',?,?,'{}')",
                    ((pid, f"att-{count - i}", "ab"[i % 2], start.isoformat(),
                      (start + timedelta(seconds=i % 61)).isoformat()) for i in range(count)),
                )

            f.store.write(seed)

            def read(db):
                return measurement_lifecycle._load_attempt_summary(db, [pid], {}, {})

            with patch.object(measurement_lifecycle, "_can_use_json_index_expr", return_value=False):
                legacy = f.store.read(read)
            gc.collect()
            tracemalloc.start()
            try:
                current = f.store.read(read)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertEqual(current, legacy)
            self.assertEqual(current[0][pid, "b"], ("att-1", None))
            self.assertEqual(current[1][pid], count)
            self.assertEqual(len(current[2][pid]), count)
            # The output durations grow with history. The metadata need not.
            self.assertLess(peak, 2 * 1024 * 1024)

    def test_fallback_history_releases_old_payloads_and_keeps_completion_proof(self):
        with make_service() as f:
            plan = f.create(steps=(step("a", review_required=True),), creation_id="fallback-history")
            pid = plan.current_metadata.plan_id
            attempt = f.start(plan, f.assign(plan))
            cp = checkpoint()
            f.submit(plan, attempt, cp)
            review = Review("other-reviewer", cp.artifact, "passed", (), cp.evidence, None)
            f.service.execute(f.command("record_review", {"step_id": "a", "review": review}, receipt=plan))
            f.accept(plan, attempt, cp)
            now = f.clock().isoformat()
            raw = json.dumps({"note": "café", "pad": "a" * 32768})

            def seed(db):
                db.executemany(
                    "INSERT INTO attempts(rowid,plan_id,attempt_id,step_id,assignee,state,version,"
                    "definition_version,started_at,stopped_at,payload) "
                    "VALUES(?,?,?,'a','w','rejected',1,'v1',?,?,?)",
                    ((-i, pid, f"old-{i}", now, now, raw) for i in range(1, 129)),
                )
                # The accepted attempt must also take the Unicode fallback.
                db.execute(
                    "UPDATE attempts SET payload=substr(payload,1,length(payload)-1) || ? "
                    "WHERE plan_id=? AND state='accepted'",
                    (', "note": "caf\\u00e9"}', pid),
                )

            f.store.write(seed)
            gc.collect()
            tracemalloc.start()
            try:
                life = f.service.read_measurements(None)["plans"][0]["lifecycle"]
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertEqual(life["attempts"], 129)
            self.assertEqual(life["accepted_with_linked_review"], 1)
            self.assertEqual(life["unresolved_review_bindings"], 0)
            # Allow three chunks plus overview overhead, less than one full raw copy.
            self.assertLess(peak, 2 * 1024 * 1024)

            f.store.write(lambda db: db.execute("DROP INDEX idx_attempts_meas_summary"))
            self.assertEqual(f.service.read_measurements(None)["plans"][0]["lifecycle"], life)

    def test_rowid_order_preserved_when_attempt_id_lexical_order_contradicts_rowid(self):
        with make_service() as f:
            p = f.create(steps=(step("a"),), creation_id="rowid-order")
            pid = p.current_metadata.plan_id
            base = datetime(2026, 10, 18, 0, 0, 0, tzinfo=timezone.utc)

            def seed(db: sqlite3.Connection):
                # Lexically: att-02 < att-10 < att-99
                # By rowid:  rowid 10 (att-99, 10s), rowid 20 (att-02, 20s, rv-old), rowid 30 (att-10, 30s, rv-latest)
                rows = [
                    (10, pid, "att-99", "a", "w", "rejected", 1, "v1",
                     base.isoformat(), (base + timedelta(seconds=10)).isoformat(), '{"epoch":"e"}'),
                    (20, pid, "att-02", "a", "w", "rejected", 1, "v1",
                     base.isoformat(), (base + timedelta(seconds=20)).isoformat(), '{"result_version":"rv-old"}'),
                    (30, pid, "att-10", "a", "w", "rejected", 1, "v1",
                     base.isoformat(), (base + timedelta(seconds=30)).isoformat(), '{"result_version":"rv-latest"}'),
                ]
                db.executemany(
                    "INSERT INTO attempts(rowid,plan_id,attempt_id,step_id,assignee,state,version,definition_version,"
                    "started_at,stopped_at,payload) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    rows,
                )

            f.store.write(seed)

            rep_overview = f.service.read_measurements(None)["plans"][0]
            rep_single = f.service.read_measurements(pid)["plans"][0]
            self.assertEqual(rep_overview["lifecycle"], rep_single["lifecycle"])
            # Closed elapsed spans MUST be in exact rowid order [10.0, 20.0, 30.0], NOT lexical [20.0, 30.0, 10.0]!
            self.assertEqual(rep_overview["lifecycle"]["closed_attempt_elapsed_seconds"], [10.0, 20.0, 30.0])

            # Verify latest_attempt picked att-10 (rowid 30) with rv-latest, not att-99 (lexically last).
            latest = f.store.read(
                lambda db: measurement_lifecycle._load_attempt_summary(db, [pid], {}, {})[0]
            )
            self.assertEqual(latest[(pid, "a")], ("att-10", "rv-latest"))

    def test_accepted_attempt_parsed_once_and_non_winning_attempts_never_decoded(self):
        with make_service() as f:
            p = f.create(steps=(step("a", review_required=True),), creation_id="single-parse")
            pid = p.current_metadata.plan_id
            att = f.start(p, f.assign(p))
            cp = checkpoint()
            f.submit(p, att, cp)
            rev = Review("other-reviewer", cp.artifact, "passed", (), cp.evidence, None)
            f.service.execute(f.command("record_review", {"step_id": "a", "review": rev}, receipt=p))
            acc = f.accept(p, att, cp)
            win_aid = att.committed["attempt_id"]
            win_rv = acc.committed["result_version"]

            def seed_extra_attempts(db: sqlite3.Connection):
                now = f.clock().isoformat()
                # Tag winning accepted attempt payload so we can count exact json.loads calls on it.
                raw_win = db.execute("SELECT payload FROM attempts WHERE plan_id=? AND attempt_id=?", (pid, win_aid)).fetchone()[0]
                obj_win = json.loads(raw_win)
                obj_win["test_marker"] = "WINNER_ATTEMPT"
                db.execute("UPDATE attempts SET payload=? WHERE plan_id=? AND attempt_id=?", (json.dumps(obj_win), pid, win_aid))
                # Insert 20 rejected/cancelled attempts and 1 older superseded accepted attempt with negative rowids.
                for k in range(20):
                    db.execute(
                        "INSERT INTO attempts(rowid,plan_id,attempt_id,step_id,assignee,state,version,definition_version,started_at,stopped_at,payload) "
                        "VALUES(?,?,?,?,?,?,1,'v1',?,?,?)",
                        (-(k + 2), pid, f"old-rej-{k}", "a", "w", "rejected" if k % 2 == 0 else "cancelled",
                         now, now, json.dumps({"test_marker": f"REJECTED_{k}", "pad": "z" * 4096})),
                    )
                db.execute(
                    "INSERT INTO attempts(rowid,plan_id,attempt_id,step_id,assignee,state,version,definition_version,started_at,stopped_at,payload) "
                    "VALUES(-100,?,?,'a','w','accepted',1,'v1',?,?,?)",
                    (pid, "old-accepted", now, now, json.dumps({"test_marker": "OLD_ACCEPTED", "result_version": "rv-superseded"})),
                )

            f.store.write(seed_extra_attempts)

            markers_seen: list[str] = []
            real_loads = json.loads

            def spy(raw, *args, **kwargs):
                obj = real_loads(raw, *args, **kwargs)
                if isinstance(obj, dict) and "test_marker" in obj:
                    markers_seen.append(obj["test_marker"])
                return obj

            with patch.object(measurement_lifecycle.json, "loads", side_effect=spy):
                life = f.service.read_measurements(None)["plans"][0]["lifecycle"]

            self.assertEqual(life["attempts"], 22)
            self.assertEqual(life["accepted_steps"], 1)
            self.assertEqual(life["accepted_with_linked_review"], 1)
            self.assertEqual(life["unresolved_review_bindings"], 0)
            # Winning accepted attempt decoded EXACTLY ONCE; zero non-winning / superseded attempts decoded!
            self.assertEqual(markers_seen, ["WINNER_ATTEMPT"])
            self.assertTrue(win_rv)

    def test_attempt_rv_expr_edge_cases_and_corruption_fallback(self):
        with closing(sqlite3.connect(":memory:")) as db:
            schema.initialize_schema(db)
            now = "2026-10-18T00:00:00+00:00"
            db.execute("INSERT INTO plans VALUES('p1','g1',1,'running','P1',1,?,?,?)", (now, now, "{}"))
            db.execute("INSERT INTO steps VALUES('p1','a','A','complete','v1','{}')")

            cases = [
                ("a01", "{}", 0, None),
                ("a02", '{"result_version":null}', 0, None),
                ("a03", '{"result_version":""}', "", ""),
                ("a04", '{"result_version":"rv-1"}', "rv-1", "rv-1"),
                ("a05", '{"result_version":"rv\\n\\"\\\\1"}', 'rv\n"\\1', 'rv\n"\\1'),
                # Fail-closed NULL fallback cases (valid JSON for Python):
                ("a06", '{"result_version":"first","result_version":"second"}', None, "second"),
                ("a07", '{"result_\\u0076ersion":"rv-esc"}', None, "rv-esc"),
                ("a08", '{"result_version":123}', None, 123),
                ("a09", '{"result_version":true}', None, True),
                ("a10", "[]", None, None),
                # JSON-encoded string whose text looks like JSON must NOT be double-decoded!
                ("a11", json.dumps('{"result_version":"fake"}'), None, None),
                ("a12", '{"note":"caf\u00e9","result_version":"rv-uni"}', None, "rv-uni"),
                ("a13", b'{"result_version":"rv-blob"}', None, "rv-blob"),
            ]
            for idx, (aid, raw, _, _) in enumerate(cases, 1):
                db.execute(
                    "INSERT INTO attempts(rowid,plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
                    "VALUES(?,'p1',?,'a','w','rejected',1,'v1',?)",
                    (idx, aid, raw),
                )

            expr_rows = dict(
                db.execute(f"SELECT attempt_id, {schema.ATTEMPT_RESULT_VERSION_EXPR} FROM attempts").fetchall()
            )
            for aid, _, expected_expr, _ in cases:
                with self.subTest(expr_aid=aid):
                    self.assertEqual(expr_rows[aid], expected_expr)
                    self.assertIs(type(expr_rows[aid]), type(expected_expr))

            # Verify each attempt's decoded rv via _load_attempt_summary when it is the sole attempt.
            for aid, raw, _, expected_rv in cases:
                with self.subTest(summary_aid=aid):
                    with closing(sqlite3.connect(":memory:")) as sub_db:
                        schema.initialize_schema(sub_db)
                        sub_db.execute("INSERT INTO plans VALUES('p1','g1',1,'running','P1',1,?,?,?)", (now, now, "{}"))
                        sub_db.execute("INSERT INTO steps VALUES('p1','a','A','complete','v1','{}')")
                        sub_db.execute(
                            "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
                            "VALUES('p1',?,'a','w','accepted',1,'v1',?)",
                            (aid, raw),
                        )
                        latest, cnt, _, _, accepted_parsed = measurement_lifecycle._load_attempt_summary(
                            sub_db, ["p1"], {}, {("p1", "a"): "{}"},
                        )
                        self.assertEqual(cnt["p1"], 1)
                        self.assertEqual(latest[("p1", "a")], (aid, expected_rv))
                        if aid == "a11":
                            # Non-dict JSON string must NOT produce a dict producer!
                            self.assertEqual(accepted_parsed.get(("p1", "a"), []), [])

        # Corrupt / malformed / huge-int attempt payloads must raise identically.
        for label, bad_raw, exc_type in (
            ("empty", "", json.JSONDecodeError),
            ("malformed", "{bad", json.JSONDecodeError),
            ("trailing_nul", '{"result_version":"rv"}\x00junk', json.JSONDecodeError),
            ("int_4301", '{"x":' + ("5" * 4301) + ',"result_version":"rv"}', ValueError),
        ):
            with self.subTest(corrupt=label), closing(sqlite3.connect(":memory:")) as db:
                schema.initialize_schema(db)
                now = "2026-10-18T00:00:00+00:00"
                db.execute("INSERT INTO plans VALUES('p1','g1',1,'running','P1',1,?,?,?)", (now, now, "{}"))
                db.execute("INSERT INTO steps VALUES('p1','a','A','in-progress','v1','{}')")
                db.execute(
                    "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
                    "VALUES('p1','a1','a','w','rejected',1,'v1',?)",
                    (bad_raw,),
                )
                self.assertIsNone(db.execute(f"SELECT {schema.ATTEMPT_RESULT_VERSION_EXPR} FROM attempts").fetchone()[0])
                with self.assertRaises(exc_type):
                    measurement_lifecycle._load_attempt_summary(db, ["p1"], {}, {})

        # Runtime lowered sys.get_int_max_str_digits() (< 4300) must fall back and raise ValueError.
        with closing(sqlite3.connect(":memory:")) as db:
            schema.initialize_schema(db)
            now = "2026-10-18T00:00:00+00:00"
            db.execute("INSERT INTO plans VALUES('p1','g1',1,'running','P1',1,?,?,?)", (now, now, "{}"))
            db.execute("INSERT INTO steps VALUES('p1','a','A','in-progress','v1','{}')")
            db.execute(
                "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
                "VALUES('p1','a1','a','w','rejected',1,'v1',?)",
                ('{"x":' + ("8" * 700) + '}',),
            )
            prev_limit = sys.get_int_max_str_digits()
            try:
                sys.set_int_max_str_digits(640)
                with self.assertRaises(ValueError):
                    measurement_lifecycle._load_attempt_summary(db, ["p1"], {}, {})
            finally:
                sys.set_int_max_str_digits(prev_limit)

    def test_blob_attempt_id_with_fallback_payloads_preserves_base_parity(self):
        # BLOB attempt_id (X'6131' = b'a1') with fallback payloads must fetch by integer rowid
        # instead of failing json.dumps() with TypeError: Object of type bytes is not JSON serializable.
        now = "2026-10-18T00:00:00+00:00"
        blob_aid = b"a1"
        for raw_payload, expected_rv in (("[]", None), ('{"note":"\u00e9"}', None), ('{"note":"\u00e9","result_version":"rv-uni"}', "rv-uni")):
            with self.subTest(raw_payload=raw_payload), closing(sqlite3.connect(":memory:")) as db:
                schema.initialize_schema(db)
                db.execute("INSERT INTO plans VALUES('p1','g1',1,'running','P1',1,?,?,?)", (now, now, "{}"))
                db.execute("INSERT INTO steps VALUES('p1','a','A','in-progress','v1','{}')")
                db.execute(
                    "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
                    "VALUES('p1',?,'a','w','rejected',1,'v1',?)",
                    (blob_aid, raw_payload),
                )
                latest, cnt, _, _, _ = measurement_lifecycle._load_attempt_summary(db, ["p1"], {}, {})
                self.assertEqual(cnt["p1"], 1)
                self.assertEqual(latest[("p1", "a")], (blob_aid, expected_rv))
                # Full derive_batch must also succeed cleanly.
                case = {"plan_id": "p1", "title": "P1", "status": "running", "created_at": now, "steps": []}
                life = measurement_lifecycle.derive_batch(db, [case])["p1"]
                self.assertEqual(life["attempts"], 1)

        with closing(sqlite3.connect(":memory:")) as db:
            schema.initialize_schema(db)
            db.execute("INSERT INTO plans VALUES('p1','g1',1,'running','P1',1,?,?,?)", (now, now, "{}"))
            db.execute("INSERT INTO steps VALUES('p1','a','A','in-progress','v1','{}')")
            db.execute(
                "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
                "VALUES('p1',?,'a','w','rejected',1,'v1','{')",
                (blob_aid,),
            )
            with self.assertRaises(json.JSONDecodeError):
                measurement_lifecycle._load_attempt_summary(db, ["p1"], {}, {})


class TestValidatePlanChunkPassedIndexAndParity(unittest.TestCase):
    def _complete_reviewed(self, f, creation_id: str):
        p = f.create(steps=(step("a", review_required=True),), creation_id=creation_id)
        pid = p.current_metadata.plan_id
        att = f.start(p, f.assign(p))
        cp = checkpoint()
        f.submit(p, att, cp)
        rev = Review("other-reviewer", cp.artifact, "passed", (), cp.evidence, None)
        f.service.execute(f.command("record_review", {"step_id": "a", "review": rev}, receipt=p))
        f.accept(p, att, cp)
        return pid, att.committed["attempt_id"]

    def test_passed_index_skips_failed_validates_all_passing_checkpoints_and_handles_edge_cases(self):
        with make_service() as f:
            p_ok, a_ok = self._complete_reviewed(f, "pk-ok")
            p_missing, a_missing = self._complete_reviewed(f, "pk-missing-ptr")
            p_malformed, a_malformed = self._complete_reviewed(f, "pk-malformed-ptr")
            p_bool, a_bool = self._complete_reviewed(f, "pk-bool-ptr")
            p_mismatch, a_mismatch = self._complete_reviewed(f, "pk-mismatch-ev")
            p_points_failed, a_points_failed = self._complete_reviewed(f, "pk-points-failed")
            p_dup_missing_ev, a_dup_missing_ev = self._complete_reviewed(f, "pk-dup-missing-ev")
            p_dup_bad_aid, a_dup_bad_aid = self._complete_reviewed(f, "pk-dup-bad-aid")

            def mutate(db: sqlite3.Connection):
                now = f.clock().isoformat()
                # Add 80 failed checkpoints to p_ok
                db.executemany(
                    "INSERT INTO checkpoints(plan_id,attempt_id,sequence,outcome,check_name,evidence,origin_worker,reassessment,created_at) "
                    "VALUES(?,?,?,'failed','chk','[]','worker-a','{}',?)",
                    [(p_ok, a_ok, 50_000 + k, now) for k in range(80)],
                )
                # p_missing: remove checkpoint_sequence from attempts.payload (still finds passing cp cleanly)
                raw = json.loads(db.execute("SELECT payload FROM attempts WHERE plan_id=? AND attempt_id=?", (p_missing, a_missing)).fetchone()[0])
                orig_cp = raw.pop("checkpoint_sequence")
                raw.pop("review_id", None)
                raw.pop("review_sequence", None)
                db.execute("UPDATE attempts SET payload=? WHERE plan_id=? AND attempt_id=?", (json.dumps(raw), p_missing, a_missing))
                # p_malformed / p_bool: non-int checkpoint_sequence fails closed
                for pid, aid, bad_val in ((p_malformed, a_malformed, "bad"), (p_bool, a_bool, True)):
                    d = json.loads(db.execute("SELECT payload FROM attempts WHERE plan_id=? AND attempt_id=?", (pid, aid)).fetchone()[0])
                    d["checkpoint_sequence"] = bad_val
                    db.execute("UPDATE attempts SET payload=? WHERE plan_id=? AND attempt_id=?", (json.dumps(d), pid, aid))
                # p_mismatch: accepted_event has a different checkpoint_sequence than attempt payload
                seq, ev_raw = db.execute("SELECT sequence, payload FROM events WHERE plan_id=? AND kind='accept_step'", (p_mismatch,)).fetchone()
                ev = json.loads(ev_raw)
                ev["checkpoint_sequence"] = ev["checkpoint_sequence"] + 999
                db.execute("UPDATE events SET payload=? WHERE sequence=?", (json.dumps(ev), seq))
                # p_points_failed: point attempt at a failed checkpoint while real passing cp still exists
                db.execute(
                    "INSERT INTO checkpoints(plan_id,attempt_id,sequence,outcome,check_name,evidence,origin_worker,reassessment,created_at) "
                    "VALUES(?,?,99999,'failed','chk','[]','worker-a','{}',?)",
                    (p_points_failed, a_points_failed, now),
                )
                d = json.loads(db.execute("SELECT payload FROM attempts WHERE plan_id=? AND attempt_id=?", (p_points_failed, a_points_failed)).fetchone()[0])
                d["checkpoint_sequence"] = 99999
                db.execute("UPDATE attempts SET payload=? WHERE plan_id=? AND attempt_id=?", (json.dumps(d), p_points_failed, a_points_failed))
                # p_dup_missing_ev: second passing checkpoint on accepted producer has NO audit event -> MUST fail closed (0, 1)
                db.execute(
                    "INSERT INTO checkpoints(plan_id,attempt_id,sequence,outcome,check_name,evidence,origin_worker,relay,artifact,reassessment,created_at) "
                    "SELECT plan_id,attempt_id,88888,outcome,check_name,evidence,origin_worker,relay,artifact,reassessment,created_at "
                    "FROM checkpoints WHERE plan_id=? AND attempt_id=? AND outcome='passed' LIMIT 1",
                    (p_dup_missing_ev, a_dup_missing_ev),
                )
                # p_dup_bad_aid: second passing checkpoint on accepted producer has audit event with contradictory attempt_id -> MUST fail closed (0, 1)
                cur = db.execute(
                    "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) VALUES(?,1,'record_checkpoint','worker-a',?,?)",
                    (p_dup_bad_aid, now, json.dumps({"attempt_id": "foreign-attempt", "step_id": "a"})),
                )
                bad_seq = cur.lastrowid
                db.execute(
                    "INSERT INTO checkpoints(plan_id,attempt_id,sequence,outcome,check_name,evidence,origin_worker,relay,artifact,reassessment,created_at) "
                    "SELECT plan_id,attempt_id,?,outcome,check_name,evidence,origin_worker,relay,artifact,reassessment,created_at "
                    "FROM checkpoints WHERE plan_id=? AND attempt_id=? AND outcome='passed' LIMIT 1",
                    (bad_seq, p_dup_bad_aid, a_dup_bad_aid),
                )
                assert orig_cp >= 1

            f.store.write(mutate)

            overview = {item["plan_id"]: item["lifecycle"] for item in f.service.read_measurements(None)["plans"]}
            self.assertEqual(overview[p_ok]["accepted_with_linked_review"], 1)
            self.assertEqual(overview[p_ok]["unresolved_review_bindings"], 0)
            self.assertEqual(overview[p_missing]["accepted_with_linked_review"], 0)
            self.assertEqual(overview[p_missing]["unresolved_review_bindings"], 0)
            for bad_pid in (p_malformed, p_bool, p_mismatch, p_points_failed, p_dup_missing_ev, p_dup_bad_aid):
                with self.subTest(bad_pid=bad_pid):
                    self.assertEqual(overview[bad_pid]["accepted_with_linked_review"], 0)
                    self.assertEqual(overview[bad_pid]["unresolved_review_bindings"], 1)

    def test_int64_overflow_audit_pointers_preserve_base_overflow_error(self):
        for ptr_name in ("checkpoint_sequence", "review_sequence"):
            with self.subTest(ptr_name=ptr_name), make_service() as f:
                pid, aid = self._complete_reviewed(f, f"overflow-{ptr_name}")

                def set_huge(db: sqlite3.Connection):
                    d = json.loads(db.execute("SELECT payload FROM attempts WHERE plan_id=? AND attempt_id=?", (pid, aid)).fetchone()[0])
                    d[ptr_name] = 1 << 63
                    db.execute("UPDATE attempts SET payload=? WHERE plan_id=? AND attempt_id=?", (json.dumps(d), pid, aid))

                f.store.write(set_huge)
                with self.assertRaises(OverflowError):
                    f.service.read_measurements(pid)


class TestNormalizedRollupIntervalSpans(unittest.TestCase):
    def _assert_spans_invariant(self, led: measurements.Ledger, epoch: str, plan_id: str, time_kind: str):
        with led._read_connect() as db:
            rows = db.execute(
                "SELECT start_us, end_us FROM rollup_interval_spans "
                "WHERE epoch=? AND plan_id=? AND time_kind=? ORDER BY start_us",
                (epoch, plan_id, time_kind),
            ).fetchall()
            summary = db.execute(
                "SELECT total_us, total_seconds FROM rollup_interval_totals "
                "WHERE epoch=? AND plan_id=? AND time_kind=?",
                (epoch, plan_id, time_kind),
            ).fetchone()
        self.assertIsNotNone(summary)
        total_us = 0
        prev_end = None
        for s, e in rows:
            self.assertLessEqual(s, e)
            if prev_end is not None:
                self.assertLess(prev_end, s, f"Adjacent or overlapping spans retained: prev_end={prev_end}, start={s}")
            total_us += e - s
            prev_end = e
        self.assertEqual(summary[0], total_us)
        self.assertEqual(summary[1], total_us / 1_000_000)

    def test_interval_merge_edge_cases_and_exact_float_parity(self):
        with TemporaryDirectory() as td:
            led = measurements.Ledger(Path(td) / "measurements.sqlite")
            self.addCleanup(led.close)
            base = datetime(2026, 10, 18, 0, 0, 0, tzinfo=timezone.utc)
            pre_epoch = datetime(1969, 12, 31, 23, 59, 0, tzinfo=timezone.utc)
            case = {"plan_id": "p1", "title": "P1", "status": "running", "created_at": base.isoformat(), "steps": []}
            seq_id = 0

            def add_span(s: datetime, e: datetime, tk: str = "active", *, catchup: bool = True):
                nonlocal seq_id
                seq_id += 1
                led.record(_make_interval_obs(f"iv-{seq_id}", s, e, time_kind=tk), {"role": "orchestrator"}, e.isoformat(), {"code": "t"})
                if catchup:
                    rep, _, _, _ = led.aggregate_report("ep-test", [case], {"code": "t"}, plan_id="p1")
                    ref = measurements.report([case], led.rows("ep-test", "p1"), {"code": "t"})
                    self.assertEqual(rep, ref)
                    self._assert_spans_invariant(led, "ep-test", "p1", tk)

            # 1. Zero-length span alone, then expanded from left, then zero-length at edges and inside
            add_span(base, base)
            add_span(base, base + timedelta(seconds=10))
            add_span(base, base)  # contained at start
            add_span(base + timedelta(seconds=10), base + timedelta(seconds=10))  # contained at end
            add_span(base + timedelta(seconds=5), base + timedelta(seconds=5))  # contained in middle

            # 2. Disjoint reverse order + adjacent reverse order
            add_span(base + timedelta(seconds=50), base + timedelta(seconds=60))
            add_span(base + timedelta(seconds=40), base + timedelta(seconds=50))  # adjacent left
            add_span(base + timedelta(seconds=30), base + timedelta(seconds=35))
            add_span(base + timedelta(seconds=20), base + timedelta(seconds=25))

            # 3. Exact duplicate and strictly contained interval must perform zero span mutations
            with led._read_connect() as db:
                before_spans = [(r[0], r[1]) for r in db.execute(
                    "SELECT start_us, end_us FROM rollup_interval_spans ORDER BY start_us"
                ).fetchall()]
            add_span(base + timedelta(seconds=42), base + timedelta(seconds=48))
            add_span(base + timedelta(seconds=40), base + timedelta(seconds=60))
            with led._read_connect() as db:
                after_spans = [(r[0], r[1]) for r in db.execute(
                    "SELECT start_us, end_us FROM rollup_interval_spans ORDER BY start_us"
                ).fetchall()]
            self.assertEqual(after_spans, before_spans)

            # 4. Multi-bridge swallowing 4 existing spans at once
            add_span(base + timedelta(seconds=5), base + timedelta(seconds=55))
            with led._read_connect() as db:
                merged_spans = [(r[0], r[1]) for r in db.execute(
                    "SELECT start_us, end_us FROM rollup_interval_spans WHERE time_kind='active' ORDER BY start_us"
                ).fetchall()]
            self.assertEqual(len(merged_spans), 1)

            # 5. Pre-1970 negative timestamps and microsecond precision
            add_span(pre_epoch, pre_epoch + timedelta(seconds=2, microseconds=123456), tk="wait")
            add_span(pre_epoch + timedelta(seconds=1, microseconds=500000),
                     pre_epoch + timedelta(seconds=4, microseconds=654321), tk="wait")

            # 6. Multi-interval batch where first span merges into existing interval covering second span
            add_span(base + timedelta(seconds=100), base + timedelta(seconds=150), tk="blocked", catchup=True)
            add_span(base + timedelta(seconds=90), base + timedelta(seconds=105), tk="blocked", catchup=False)
            add_span(base + timedelta(seconds=120), base + timedelta(seconds=160), tk="blocked", catchup=True)

            # 7. _fold_tail_in_snapshot parity across overlapping, contained, adjacent, and disjoint tail spans
            add_span(base + timedelta(seconds=55), base + timedelta(seconds=70), tk="active", catchup=False)
            add_span(base + timedelta(seconds=200), base + timedelta(seconds=205), tk="active", catchup=False)
            add_span(base + timedelta(seconds=10), base + timedelta(seconds=20), tk="active", catchup=False)
            with led._read_connect() as db:
                by_plan = led._load_rollups_snapshot(db, "ep-test", "p1")
                max_seq = db.execute("SELECT MAX(sequence) FROM observations").fetchone()[0]
                w_seq = db.execute("SELECT last_sequence FROM rollup_plan WHERE epoch='ep-test' AND plan_id='p1'").fetchone()[0]
                led._fold_tail_in_snapshot(db, "ep-test", "p1", w_seq, max_seq, by_plan)
            folded = measurements._assemble_report([case], by_plan, {"code": "t"})
            expected = measurements.report([case], led.rows("ep-test", "p1"), {"code": "t"})
            self.assertEqual(folded, expected)

    def test_randomized_incremental_and_batch_interval_parity_no_float_drift(self):
        with TemporaryDirectory() as td:
            led = measurements.Ledger(Path(td) / "measurements.sqlite")
            self.addCleanup(led.close)
            rng = random.Random(313131)
            base = datetime(2026, 10, 18, 0, 0, 0, tzinfo=timezone.utc)
            case = {"plan_id": "p1", "title": "P1", "status": "running", "created_at": base.isoformat(), "steps": []}
            counter = 0
            for round_idx in range(30):
                batch_sz = rng.choice([1, 1, 1, 2, 5, 12])
                for _ in range(batch_sz):
                    counter += 1
                    start_off = rng.randint(0, 600)
                    dur = rng.choice([0, 1, 3, 7, 19, 45])
                    s = base + timedelta(seconds=start_off, microseconds=rng.choice([0, 111111, 333333, 777777]))
                    e = s + timedelta(seconds=dur, microseconds=rng.choice([0, 222222, 666666]))
                    tk = rng.choice(["active", "wait", "blocked"])
                    led.record(_make_interval_obs(f"rnd-{counter}", s, e, time_kind=tk), {"role": "orchestrator"}, e.isoformat(), {"code": "r"})
                rep, _, _, _ = led.aggregate_report("ep-test", [case], {"code": "r"}, plan_id="p1")
                ref = measurements.report([case], led.rows("ep-test", "p1"), {"code": "r"})
                self.assertEqual(rep, ref)
                for tk in ("active", "wait", "blocked"):
                    if rep["plans"][0]["time"]["measured_wall_seconds"][tk] is not None:
                        self._assert_spans_invariant(led, "ep-test", "p1", tk)

    def test_v2_to_v3_rollup_migration_preserves_observations_and_rebuilds_cleanly(self):
        with TemporaryDirectory() as td:
            db_path = Path(td) / "measurements.sqlite"
            base = datetime(2026, 10, 18, 0, 0, 0, tzinfo=timezone.utc)
            epoch, pid = "ep-mig", "p1"
            case = {"plan_id": pid, "title": "Migrated", "status": "running", "created_at": base.isoformat(), "steps": []}

            # Construct an authentic v2 measurements.sqlite DB with spans_json and rollup_state.version = 2.
            obs1 = {**_make_interval_obs("m1", base, base + timedelta(seconds=60), epoch=epoch, plan_id=pid),
                    "provenance": {"role": "orchestrator"}, "recorded_at": base.isoformat(), "service_version": {"code": "v2"}}
            obs2 = {**_make_interval_obs("m2", base + timedelta(seconds=30), base + timedelta(seconds=90), epoch=epoch, plan_id=pid),
                    "provenance": {"role": "orchestrator"}, "recorded_at": base.isoformat(), "service_version": {"code": "v2"}}
            with closing(sqlite3.connect(db_path)) as raw:
                raw.execute(
                    "CREATE TABLE observations(sequence INTEGER PRIMARY KEY AUTOINCREMENT, epoch TEXT NOT NULL, "
                    "plan_id TEXT NOT NULL, source_record_id TEXT NOT NULL, digest TEXT NOT NULL, payload TEXT NOT NULL, "
                    "UNIQUE(epoch,source_record_id))"
                )
                raw.execute("CREATE INDEX observation_plan ON observations(epoch,plan_id,sequence)")
                raw.execute("CREATE INDEX observation_epoch_seq ON observations(epoch,sequence)")
                raw.execute(
                    "CREATE TABLE calls(sequence INTEGER PRIMARY KEY AUTOINCREMENT, observed_at TEXT NOT NULL, "
                    "tool TEXT NOT NULL, duration_ms REAL NOT NULL, outcome TEXT NOT NULL, service_code TEXT NOT NULL)"
                )
                raw.execute("CREATE TABLE call_stats(id INTEGER PRIMARY KEY CHECK(id=1), total_count INTEGER NOT NULL, dirty INTEGER NOT NULL DEFAULT 0)")
                raw.execute("CREATE TABLE rollup_state(id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL, dirty INTEGER NOT NULL DEFAULT 0)")
                raw.execute("CREATE TABLE rollup_epoch(epoch TEXT PRIMARY KEY, last_sequence INTEGER NOT NULL DEFAULT 0)")
                raw.execute(
                    "CREATE TABLE rollup_plan(epoch TEXT NOT NULL, plan_id TEXT NOT NULL, last_sequence INTEGER NOT NULL DEFAULT 0, "
                    "observation_count INTEGER NOT NULL DEFAULT 0, case_kind TEXT NOT NULL DEFAULT 'unknown', "
                    "defect_max_seq INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(epoch,plan_id))"
                )
                raw.execute(
                    "CREATE TABLE rollup_intervals(epoch TEXT NOT NULL, plan_id TEXT NOT NULL, time_kind TEXT NOT NULL, "
                    "spans_json TEXT NOT NULL, total_seconds REAL NOT NULL, PRIMARY KEY(epoch,plan_id,time_kind))"
                )
                raw.execute("INSERT INTO call_stats(id,total_count,dirty) VALUES(1,0,0)")
                raw.execute("INSERT INTO rollup_state(id,version,dirty) VALUES(1,2,0)")
                raw.execute("INSERT INTO rollup_epoch(epoch,last_sequence) VALUES(?,2)", (epoch,))
                raw.execute("INSERT INTO rollup_plan(epoch,plan_id,last_sequence,observation_count) VALUES(?,?,2,2)", (epoch, pid))
                raw.execute(
                    "INSERT INTO rollup_intervals(epoch,plan_id,time_kind,spans_json,total_seconds) VALUES(?,?,'active','[[0,90000000]]',90.0)",
                    (epoch, pid),
                )
                for idx, o in enumerate((obs1, obs2), 1):
                    raw.execute(
                        "INSERT INTO observations(epoch,plan_id,source_record_id,digest,payload) VALUES(?,?,?,?,?)",
                        (epoch, pid, o["source_record_id"], f"dig-{idx}", json.dumps(o)),
                    )
                raw.execute("PRAGMA user_version=1")
                raw.commit()
                orig_obs = raw.execute("SELECT sequence,epoch,plan_id,source_record_id,digest,payload FROM observations ORDER BY sequence").fetchall()

            # Open with v3 Ledger: observations untouched, schema migrated cleanly, rollups auto-rebuilt.
            with measurements.Ledger(db_path) as led:
                with led._read_connect() as db:
                    self.assertEqual(db.execute("SELECT version, dirty FROM rollup_state WHERE id=1").fetchone()[:], (3, 1))
                    cols = {r[1] for r in db.execute("PRAGMA table_info(rollup_intervals)").fetchall()}
                    self.assertIn("spans_json", cols)
                    self.assertNotIn("total_us", cols)
                    totals = {r[1] for r in db.execute("PRAGMA table_info(rollup_interval_totals)")}
                    self.assertIn("total_us", totals)
                    self.assertEqual(
                        [tuple(r) for r in db.execute("SELECT sequence,epoch,plan_id,source_record_id,digest,payload FROM observations ORDER BY sequence")],
                        orig_obs,
                    )

                rep, _, _, _ = led.aggregate_report(epoch, [case], {"code": "v3"}, plan_id=pid)
                self.assertEqual(rep["plans"][0]["time"]["measured_wall_seconds"]["active"], 90.0)
                self.assertEqual(rep, measurements.report([case], led.rows(epoch, pid), {"code": "v3"}))
                self._assert_spans_invariant(led, epoch, pid, "active")

                # Subsequent incremental +1 interval merge works cleanly on migrated DB.
                led.record(
                    _make_interval_obs("m3", base + timedelta(seconds=80), base + timedelta(seconds=120), epoch=epoch, plan_id=pid),
                    {"role": "orchestrator"},
                    base.isoformat(),
                    {"code": "v3"},
                )
                rep2, _, _, _ = led.aggregate_report(epoch, [case], {"code": "v3"}, plan_id=pid)
                self.assertEqual(rep2["plans"][0]["time"]["measured_wall_seconds"]["active"], 120.0)
                self._assert_spans_invariant(led, epoch, pid, "active")

            # A v2 rollback rebuilds its own cache from observations. Exercise
            # its actual write and read column lists, then upgrade once more.
            with closing(sqlite3.connect(db_path)) as raw:
                raw.execute("UPDATE rollup_state SET version=2,dirty=0 WHERE id=1")
                raw.execute(
                    "INSERT OR REPLACE INTO rollup_intervals(epoch,plan_id,time_kind,spans_json,total_seconds) "
                    "VALUES(?,?,'active','[[0,120000000]]',120.0)", (epoch, pid),
                )
                self.assertEqual(raw.execute(
                    "SELECT spans_json FROM rollup_intervals WHERE epoch=? AND plan_id=? AND time_kind='active'",
                    (epoch, pid),
                ).fetchone()[0], "[[0,120000000]]")
                raw.commit()
            with measurements.Ledger(db_path) as led:
                restored, *_ = led.aggregate_report(epoch, [case], {"code": "v3"}, plan_id=pid)
                self.assertEqual(restored, rep2)
                self._assert_spans_invariant(led, epoch, pid, "active")

    def test_v2_to_v3_interrupted_migration_rolls_back_atomically(self):
        with TemporaryDirectory() as td:
            db_path = Path(td) / "measurements.sqlite"
            base = datetime(2026, 10, 18, 0, 0, 0, tzinfo=timezone.utc)
            end = base + timedelta(seconds=3, microseconds=1)
            epoch, pid = "ep-abort", "p1"
            case = {"plan_id": pid, "title": "Atomic", "status": "running", "created_at": base.isoformat(), "steps": []}

            obs1 = {
                **_make_interval_obs("a1", base, end, epoch=epoch, plan_id=pid),
                "provenance": {"role": "orchestrator"},
                "recorded_at": end.isoformat(),
                "service_version": {"code": "v2"},
            }
            with closing(sqlite3.connect(db_path)) as raw:
                raw.execute(
                    "CREATE TABLE observations(sequence INTEGER PRIMARY KEY AUTOINCREMENT, epoch TEXT NOT NULL, "
                    "plan_id TEXT NOT NULL, source_record_id TEXT NOT NULL, digest TEXT NOT NULL, payload TEXT NOT NULL, "
                    "UNIQUE(epoch,source_record_id))"
                )
                raw.execute("CREATE INDEX observation_plan ON observations(epoch,plan_id,sequence)")
                raw.execute("CREATE INDEX observation_epoch_seq ON observations(epoch,sequence)")
                raw.execute(
                    "CREATE TABLE calls(sequence INTEGER PRIMARY KEY AUTOINCREMENT, observed_at TEXT NOT NULL, "
                    "tool TEXT NOT NULL, duration_ms REAL NOT NULL, outcome TEXT NOT NULL, service_code TEXT NOT NULL)"
                )
                raw.execute("CREATE TABLE call_stats(id INTEGER PRIMARY KEY CHECK(id=1), total_count INTEGER NOT NULL, dirty INTEGER NOT NULL DEFAULT 0)")
                raw.execute("CREATE TABLE rollup_state(id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL, dirty INTEGER NOT NULL DEFAULT 0)")
                raw.execute("CREATE TABLE rollup_epoch(epoch TEXT PRIMARY KEY, last_sequence INTEGER NOT NULL DEFAULT 0)")
                raw.execute(
                    "CREATE TABLE rollup_plan(epoch TEXT NOT NULL, plan_id TEXT NOT NULL, last_sequence INTEGER NOT NULL DEFAULT 0, "
                    "observation_count INTEGER NOT NULL DEFAULT 0, case_kind TEXT NOT NULL DEFAULT 'unknown', "
                    "defect_max_seq INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(epoch,plan_id))"
                )
                raw.execute(
                    "CREATE TABLE rollup_intervals(epoch TEXT NOT NULL, plan_id TEXT NOT NULL, time_kind TEXT NOT NULL, "
                    "spans_json TEXT NOT NULL, total_seconds REAL NOT NULL, PRIMARY KEY(epoch,plan_id,time_kind))"
                )
                raw.execute("INSERT INTO call_stats(id,total_count,dirty) VALUES(1,0,0)")
                raw.execute("INSERT INTO rollup_state(id,version,dirty) VALUES(1,2,0)")
                raw.execute("INSERT INTO rollup_epoch(epoch,last_sequence) VALUES(?,1)", (epoch,))
                raw.execute("INSERT INTO rollup_plan(epoch,plan_id,last_sequence,observation_count) VALUES(?,?,1,1)", (epoch, pid))
                raw.execute(
                    "INSERT INTO rollup_intervals(epoch,plan_id,time_kind,spans_json,total_seconds) VALUES(?,?,'active','[[0,3000001]]',3.000001)",
                    (epoch, pid),
                )
                raw.execute(
                    "INSERT INTO observations(epoch,plan_id,source_record_id,digest,payload) VALUES(?,?,?,?,?)",
                    (epoch, pid, obs1["source_record_id"], "dig-1", json.dumps(obs1)),
                )
                raw.execute("PRAGMA user_version=1")
                raw.commit()

            # Interrupt after creating the new tables, before changing the cache version.
            orig_open = measurements.Ledger._open_raw_connection

            class _InterruptingConn:
                def __init__(self, inner: sqlite3.Connection):
                    self._inner = inner

                def execute(self, sql, *args, **kwargs):
                    if "UPDATE rollup_state SET version=" in sql:
                        raise RuntimeError("simulated interruption after DDL")
                    return self._inner.execute(sql, *args, **kwargs)

                def __getattr__(self, name):
                    return getattr(self._inner, name)

            with patch.object(
                measurements.Ledger,
                "_open_raw_connection",
                side_effect=lambda self_led, *, readonly=False: _InterruptingConn(orig_open(self_led, readonly=readonly)),
                autospec=True,
            ):
                with self.assertRaisesRegex(RuntimeError, "simulated interruption"):
                    measurements.Ledger(db_path)

            # After rolled-back interruption, v2 schema + (version=2, dirty=0) + 3.000001s interval row MUST remain intact!
            with closing(sqlite3.connect(db_path)) as raw:
                self.assertEqual(raw.execute("SELECT version, dirty FROM rollup_state WHERE id=1").fetchone(), (2, 0))
                cols = [r[1] for r in raw.execute("PRAGMA table_info(rollup_intervals)").fetchall()]
                self.assertIn("spans_json", cols)
                self.assertNotIn("total_us", cols)
                self.assertEqual(
                    raw.execute("SELECT spans_json, total_seconds FROM rollup_intervals WHERE epoch=? AND plan_id=? AND time_kind='active'", (epoch, pid)).fetchone(),
                    ("[[0,3000001]]", 3.000001),
                )
                self.assertIsNone(
                    raw.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='rollup_interval_spans'").fetchone()
                )

            # Subsequent uninterrupted open migrates cleanly to v3 and preserves the exact 3.000001s total.
            with measurements.Ledger(db_path) as led:
                rep, _, _, _ = led.aggregate_report(epoch, [case], {"code": "v3"}, plan_id=pid)
                self.assertEqual(rep["plans"][0]["time"]["measured_wall_seconds"]["active"], 3.000001)
                self._assert_spans_invariant(led, epoch, pid, "active")

    def test_incremental_interval_catchup_uses_bounded_memory_and_pk_seek(self):
        with TemporaryDirectory() as td:
            led = measurements.Ledger(Path(td) / "measurements.sqlite")
            self.addCleanup(led.close)
            base = datetime(2026, 10, 18, 0, 0, 0, tzinfo=timezone.utc)
            epoch, pid = "ep-mem", "p1"
            case = {"plan_id": pid, "title": "Mem", "status": "running", "created_at": base.isoformat(), "steps": []}

            obs_rows = []
            for i in range(5000):
                s = base + timedelta(seconds=i * 10)
                e = s + timedelta(seconds=5)
                payload = {
                    **_make_interval_obs(f"s-{i}", s, e, epoch=epoch, plan_id=pid),
                    "provenance": {"role": "orchestrator"}, "recorded_at": e.isoformat(), "service_version": {"code": "m"},
                }
                obs_rows.append((epoch, pid, f"s-{i}", f"d-{i}", json.dumps(payload)))
            with led._connect() as db:
                db.executemany(
                    "INSERT INTO observations(epoch,plan_id,source_record_id,digest,payload) VALUES(?,?,?,?,?)",
                    obs_rows,
                )
            rep0, _, _, _ = led.aggregate_report(epoch, [case], {"code": "m"}, plan_id=pid)
            self.assertEqual(rep0["plans"][0]["time"]["measured_wall_seconds"]["active"], 25_000.0)

            # Verify EQP for predecessor & successor queries on rollup_interval_spans uses PRIMARY KEY.
            with led._read_connect() as db:
                pred_qp = _eqp_lines(
                    db,
                    "SELECT start_us, end_us FROM rollup_interval_spans "
                    "WHERE epoch=? AND plan_id=? AND time_kind=? AND start_us<=? ORDER BY start_us DESC LIMIT 1",
                    (epoch, pid, "active", 1000),
                )
                succ_qp = _eqp_lines(
                    db,
                    "SELECT start_us, end_us FROM rollup_interval_spans "
                    "WHERE epoch=? AND plan_id=? AND time_kind=? AND start_us>? AND start_us<=? ORDER BY start_us ASC",
                    (epoch, pid, "active", 1000, 2000),
                )
            self.assertTrue(any("PRIMARY KEY" in line for line in pred_qp), pred_qp)
            self.assertFalse(any("TEMP B-TREE" in line for line in pred_qp), pred_qp)
            self.assertTrue(any("PRIMARY KEY" in line for line in succ_qp), succ_qp)
            self.assertFalse(any("TEMP B-TREE" in line for line in succ_qp), succ_qp)

            # Record 1 new interval and measure _catch_up peak traced memory (must stay tiny, O(1) vs 5000 existing spans).
            s_new = base + timedelta(seconds=50_000)
            e_new = s_new + timedelta(seconds=5)
            led.record(_make_interval_obs("s-new", s_new, e_new, epoch=epoch, plan_id=pid), {"role": "orchestrator"}, e_new.isoformat(), {"code": "m"})
            gc.collect()
            tracemalloc.start()
            try:
                led._catch_up(epoch, pid)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            self.assertLess(peak, 256 * 1024, f"Expected O(1) peak memory for +1 interval catch-up, got {peak} bytes")
            rep1, _, _, _ = led.aggregate_report(epoch, [case], {"code": "m"}, plan_id=pid)
            self.assertEqual(rep1["plans"][0]["time"]["measured_wall_seconds"]["active"], 25_005.0)


if __name__ == "__main__":
    unittest.main()
