"""Comprehensive EQP, upgrade, corruption, differential parity, memory, and render tests.

Covers:
1. Streaming covering expression index `idx_attempts_meas_cover` for `read_measurements`
   (pre-/post-ANALYZE, upgraded-with-growth analyzed stores, empty-table-safe table-level
   ANALYZE in `ensure_indexes()`, steady-state zero-ANALYZE/zero-data_version on empty &
   populated tables, zero displacement of planning indexes, zero overflow/table reads on
   clean non-accepted rows, single-parse winning accepted rows, hostile/corrupt column
   differential parity, and bounded streaming memory).
2. ISO-timestamp parse caching in `measurement_lifecycle._span`.
3. Single-pass cohort aggregation, bounded top-20 trace tie-breaking, and combined
   cached `_caveman_ultra` byte-for-byte HTML parity in `render_measurements()`.
"""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import gc
from html import escape as html_escape
import json
import math
from pathlib import Path
import random
import re
import sqlite3
from statistics import median
import sys
from tempfile import TemporaryDirectory
import tracemalloc
import unittest
from unittest.mock import patch
from urllib.parse import quote, urlencode

from adaptive_planning import measurement_dashboard, measurement_lifecycle, plans, schema
from adaptive_planning.store import Store
from adaptive_planning.types import DomainError, Review
from tests.service_fixtures import FakeClock, checkpoint, make_service, step
from tests.test_measurement_dashboard import example_report


def _eqp_lines(db: sqlite3.Connection, sql: str, params=()) -> list[str]:
    return [row[3] for row in db.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]


def _cursor0_column_ops(db: sqlite3.Connection, sql: str, params=()) -> list[tuple]:
    return [row for row in db.execute(f"EXPLAIN {sql}", params).fetchall() if row[1] == "Column" and row[2] == 0]


def _cover_query(n_plans: int) -> str:
    in_c = ",".join("?" * n_plans)
    return (
        "SELECT rowid,plan_id,attempt_id,step_id,assignee,state,definition_version,"
        f"started_at,stopped_at,{schema.ATTEMPTS_RESULT_VERSION_EXPR} "
        f"FROM attempts WHERE plan_id IN ({in_c}) AND typeof(attempt_id) <> 'null'"
    )


def _complete_reviewed(f, creation_id: str, steps_spec=None):
    plan = f.create(steps=steps_spec or (step("a", review_required=True), step("b")), creation_id=creation_id)
    pid = plan.current_metadata.plan_id
    att = f.start(plan, f.assign(plan))
    cp = checkpoint()
    f.submit(plan, att, cp)
    rev = Review("distinct-reviewer", cp.artifact, "passed", (), cp.evidence, None)
    f.service.execute(f.command("record_review", {"step_id": "a", "review": rev}, receipt=plan))
    acc = f.accept(plan, att, cp)
    return plan, pid, att.committed["attempt_id"], acc.committed["result_version"]


class TestAttemptCoverIndexEQPAndAnalyzeUpgrades(unittest.TestCase):
    def _assert_eqp_invariants(self, db: sqlite3.Connection, pids: list[str], phase: str) -> None:
        # 1. Covering index scan: zero TEMP B-TREE, zero cursor-0 table reads for n=1, 5, all
        for n in (1, min(5, len(pids)), len(pids)):
            sub = pids[:n]
            sql = _cover_query(n)
            qp = _eqp_lines(db, sql, sub)
            self.assertTrue(
                any("INDEX idx_attempts_meas_cover (plan_id=?)" in line for line in qp),
                f"{phase} cover(n={n}) did not use idx_attempts_meas_cover: {qp}",
            )
            self.assertFalse(any("TEMP B-TREE" in line for line in qp), f"{phase} cover(n={n}): {qp}")
            self.assertEqual(
                _cursor0_column_ops(db, sql, sub), [],
                f"{phase} cover(n={n}) read table cursor 0 unexpectedly",
            )

        # 2. Planning & ordered-stream queries MUST NEVER be displaced by idx_attempts_meas_cover
        live_qp = _eqp_lines(
            db,
            f"SELECT step_id, state FROM attempts WHERE plan_id=? AND state IN ({plans._LIVE_SQL})",
            (pids[0],),
        )
        self.assertTrue(any("idx_attempts_live_plan" in line for line in live_qp), f"{phase} live: {live_qp}")
        self.assertFalse(any("idx_attempts_meas_cover" in line for line in live_qp), f"{phase} live: {live_qp}")

        step_hist_qp = _eqp_lines(
            db,
            "SELECT EXISTS(SELECT 1 FROM attempts WHERE plan_id=?1 AND step_id=?2 AND state='accepted')",
            (pids[0], "a"),
        )
        self.assertTrue(any("idx_attempts_step_history" in line for line in step_hist_qp), f"{phase} hist: {step_hist_qp}")
        self.assertFalse(any("idx_attempts_meas_cover" in line for line in step_hist_qp), f"{phase} hist: {step_hist_qp}")

        live_unclaimed_qp = _eqp_lines(
            db,
            f"SELECT 1 FROM attempts WHERE plan_id=? AND step_id=? AND state IN ({plans._LIVE_SQL})",
            (pids[0], "b"),
        )
        self.assertTrue(
            any("idx_attempts_live_plan" in line or "idx_attempts_step_history" in line for line in live_unclaimed_qp),
            f"{phase} live_unclaimed: {live_unclaimed_qp}",
        )
        self.assertFalse(any("idx_attempts_meas_cover" in line for line in live_unclaimed_qp), f"{phase} live_unclaimed: {live_unclaimed_qp}")

        meas_order_qp = _eqp_lines(
            db,
            "SELECT plan_id,attempt_id,step_id,assignee,state,definition_version,started_at,stopped_at,payload "
            "FROM attempts WHERE plan_id IN (?) AND typeof(plan_id) <> 'null' ORDER BY plan_id, rowid",
            (pids[0],),
        )
        self.assertTrue(any("idx_attempts_meas_order" in line for line in meas_order_qp), f"{phase} meas_order: {meas_order_qp}")
        self.assertFalse(any("TEMP B-TREE" in line for line in meas_order_qp), f"{phase} meas_order: {meas_order_qp}")

    def test_pre_analyze_post_analyze_and_upgraded_with_growth_eqp(self):
        with TemporaryDirectory() as td:
            db_path = Path(td) / "planning.sqlite"
            clock = FakeClock()
            now = clock().isoformat()

            with Store(db_path, clock, host_id="h1") as store:
                def seed_tiny(db: sqlite3.Connection):
                    db.execute("INSERT INTO plans VALUES('p0','g0',1,'running','P0',1,?,?,'{}')", (now, now))
                    db.execute("INSERT INTO steps VALUES('p0','a','A','in-progress','v1','{}')")
                    db.execute("INSERT INTO steps VALUES('p0','b','B','pending','v1','{}')")
                    db.execute(
                        "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,"
                        "started_at,stopped_at,payload) VALUES('p0','att-0','a','w','rejected',1,'v1',?,?,'{}')",
                        (now, now),
                    )
                    db.execute(
                        "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,"
                        "started_at,stopped_at,payload) VALUES('p0','att-1','a','w','accepted',1,'v1',?,?,'{}')",
                        (now, now),
                    )

                store.write(seed_tiny)
                # Phase 1: pre-ANALYZE
                store.read(lambda db: self._assert_eqp_invariants(db, ["p0"], "pre-ANALYZE"))

                # Simulate an older analyzed v2 DB (before idx_attempts_meas_cover existed) that then grew 40x!
                def simulate_pre_upgrade_analyzed_and_grown(db: sqlite3.Connection):
                    db.execute("DROP INDEX idx_attempts_meas_cover")
                    db.execute("ANALYZE")
                    pad_pay = json.dumps({"epoch": "e1", "pad": "x" * 2048})
                    for i in range(1, 30):
                        pid = f"p{i}"
                        db.execute("INSERT INTO plans VALUES(?,?,1,'running','T',1,?,?,'{}')", (pid, f"g{i}", now, now))
                        db.execute("INSERT INTO steps VALUES(?,'a','A','in-progress','v1','{}')", (pid,))
                        db.execute("INSERT INTO steps VALUES(?,'b','B','pending','v1','{}')", (pid,))
                        db.executemany(
                            "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,"
                            "started_at,stopped_at,payload) VALUES(?,?,'a','w','rejected',1,'v1',?,?,?)",
                            [(pid, f"att-{k:04d}", now, now, pad_pay) for k in range(80)],
                        )

                store.write(simulate_pre_upgrade_analyzed_and_grown)

            # Re-open Store -> ensure_indexes creates idx_attempts_meas_cover + runs table-level ANALYZE attempts!
            pids = [f"p{i}" for i in range(30)]
            with Store(db_path, clock, host_id="h1") as upgraded:
                upgraded.read(lambda db: self._assert_eqp_invariants(db, pids, "upgraded-with-growth"))
                stat1_attempts = upgraded.read(
                    lambda db: dict(db.execute("SELECT idx, stat FROM sqlite_stat1 WHERE tbl='attempts'").fetchall())
                )
                self.assertIn("idx_attempts_meas_cover", stat1_attempts)
                self.assertIn("idx_attempts_step_history", stat1_attempts)
                # Both old and new indexes share fresh row counts (no stale '2' on step_history!).
                self.assertEqual(
                    int(stat1_attempts["idx_attempts_meas_cover"].split()[0]),
                    int(stat1_attempts["idx_attempts_step_history"].split()[0]),
                )

                # Phase 3: full post-ANALYZE
                upgraded.write(lambda db: db.execute("ANALYZE"))
                upgraded.read(lambda db: self._assert_eqp_invariants(db, pids, "post-ANALYZE"))

    def test_ensure_indexes_steady_state_zero_analyze_zero_data_version_empty_and_populated(self):
        with TemporaryDirectory() as td:
            db_path = Path(td) / "planning.sqlite"
            clock = FakeClock()
            now = clock().isoformat()

            # Create empty store, run ANALYZE on empty tables, then test steady-state ensure_indexes.
            with Store(db_path, clock, host_id="h1") as store:
                store.write(lambda db: db.execute("ANALYZE"))

            def assert_steady_state_noop(label: str):
                with (
                    closing(sqlite3.connect(db_path, isolation_level=None)) as writer,
                    closing(sqlite3.connect(db_path, isolation_level=None)) as observer,
                ):
                    dv_before = observer.execute("PRAGMA data_version").fetchone()[0]
                    sql_log: list[str] = []
                    writer.set_trace_callback(sql_log.append)
                    try:
                        created = schema.ensure_indexes(writer)
                    finally:
                        writer.set_trace_callback(None)
                    dv_after = observer.execute("PRAGMA data_version").fetchone()[0]
                    self.assertEqual(created, (), f"{label}: created={created}")
                    self.assertEqual(dv_after, dv_before, f"{label}: PRAGMA data_version bumped!")
                    for sql in sql_log:
                        upper = sql.upper()
                        self.assertNotIn("ANALYZE", upper, f"{label}: unexpected ANALYZE: {sql}")
                        self.assertNotIn("CREATE INDEX", upper, f"{label}: unexpected DDL: {sql}")
                        self.assertNotIn("BEGIN", upper, f"{label}: unexpected tx: {sql}")

            # 1. Empty analyzed store steady-state
            assert_steady_state_noop("empty-analyzed-steady")

            # 2. Empty analyzed store upgraded (drop idx_attempts_meas_cover, run ensure_indexes -> empty-table-safe!)
            with closing(sqlite3.connect(db_path)) as raw:
                raw.execute("DROP INDEX idx_attempts_meas_cover")
                raw.commit()
            with closing(sqlite3.connect(db_path, isolation_level=None)) as raw:
                created = schema.ensure_indexes(raw)
                self.assertEqual(created, ("idx_attempts_meas_cover",))
            assert_steady_state_noop("empty-post-upgrade-steady")

            # 3. Populated analyzed store steady-state
            with Store(db_path, clock, host_id="h1") as store:
                def seed_one(db: sqlite3.Connection):
                    db.execute("INSERT INTO plans VALUES('p1','g1',1,'running','P1',1,?,?,'{}')", (now, now))
                    db.execute("INSERT INTO steps VALUES('p1','a','A','in-progress','v1','{}')")
                    db.execute(
                        "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
                        "VALUES('p1','a1','a','w','rejected',1,'v1','{}')"
                    )
                    db.execute("ANALYZE")

                store.write(seed_one)
            assert_steady_state_noop("populated-analyzed-steady")

            # 4. Healing case: analyzed populated table where idx_attempts_meas_cover exists but was never analyzed
            with closing(sqlite3.connect(db_path)) as raw:
                raw.execute("DELETE FROM sqlite_stat1 WHERE tbl='attempts' AND idx='idx_attempts_meas_cover'")
                raw.commit()
            with closing(sqlite3.connect(db_path, isolation_level=None)) as raw:
                self.assertEqual(schema.ensure_indexes(raw), ())
                has_stat = raw.execute(
                    "SELECT 1 FROM sqlite_stat1 WHERE tbl='attempts' AND idx='idx_attempts_meas_cover'"
                ).fetchone()
                self.assertIsNotNone(has_stat)
            assert_steady_state_noop("populated-healed-steady")

            # 5. Stale stat1 on now-empty table (all rows deleted after ANALYZE, then upgrade) -> cleans up & steady!
            with closing(sqlite3.connect(db_path)) as raw:
                raw.execute("DELETE FROM attempts")
                raw.execute("DROP INDEX idx_attempts_meas_cover")
                raw.commit()
            with closing(sqlite3.connect(db_path, isolation_level=None)) as raw:
                self.assertEqual(schema.ensure_indexes(raw), ("idx_attempts_meas_cover",))
            assert_steady_state_noop("emptied-after-analyze-steady")

    def test_clean_non_accepted_skip_json_loads_and_winning_accepted_parsed_once(self):
        with make_service() as f:
            _, pid, winner_aid, _ = _complete_reviewed(f, "single-parse")

            def seed_extra(db: sqlite3.Connection):
                now = f.clock().isoformat()
                rej_payload = json.dumps({"marker": "rej-blob", "pad": "r" * 4000})
                superseded_acc = json.dumps({"marker": "old-acc-blob", "result_version": "rv-superseded", "pad": "s" * 4000})
                non_complete_acc = json.dumps({"marker": "incomplete-step-acc", "result_version": "rv-b", "pad": "b" * 4000})
                # Mark winning accepted attempt payload with a traceable ASCII marker
                win_raw = db.execute(
                    "SELECT payload FROM attempts WHERE plan_id=? AND attempt_id=?", (pid, winner_aid)
                ).fetchone()[0]
                win_obj = json.loads(win_raw)
                win_obj["marker"] = "winner-acc-blob"
                db.execute(
                    "UPDATE attempts SET payload=? WHERE plan_id=? AND attempt_id=?",
                    (json.dumps(win_obj), pid, winner_aid),
                )
                # 50 clean rejected attempts + 5 superseded accepted attempts on step 'a' + 3 accepted on pending step 'b'
                db.executemany(
                    "INSERT INTO attempts(rowid,plan_id,attempt_id,step_id,assignee,state,version,definition_version,"
                    "started_at,stopped_at,payload) VALUES(?,?,?,?,?,'rejected',1,'v1',?,?,?)",
                    [(-(k + 1), pid, f"rej-{k}", "a", "w", now, now, rej_payload) for k in range(50)],
                )
                db.executemany(
                    "INSERT INTO attempts(rowid,plan_id,attempt_id,step_id,assignee,state,version,definition_version,"
                    "started_at,stopped_at,payload) VALUES(?,?,?,?,?,'accepted',1,'v1',?,?,?)",
                    [(-(100 + k), pid, f"old-acc-{k}", "a", "w", now, now, superseded_acc) for k in range(5)],
                )
                db.executemany(
                    "INSERT INTO attempts(rowid,plan_id,attempt_id,step_id,assignee,state,version,definition_version,"
                    "started_at,stopped_at,payload) VALUES(?,?,?,?,?,'accepted',1,'v1',?,?,?)",
                    [(-(200 + k), pid, f"inc-acc-{k}", "b", "w", now, now, non_complete_acc) for k in range(3)],
                )

            f.store.write(seed_extra)

            seen_markers: list[str] = []
            real_loads = json.loads

            def spy_loads(raw, *args, **kwargs):
                obj = real_loads(raw, *args, **kwargs)
                if isinstance(obj, dict) and isinstance(obj.get("marker"), str):
                    seen_markers.append(obj["marker"])
                return obj

            with patch.object(measurement_lifecycle.json, "loads", side_effect=spy_loads):
                rep_fast = f.service.read_measurements(pid)

            with patch.object(measurement_lifecycle, "_can_use_json_index_expr", return_value=False):
                rep_legacy = f.service.read_measurements(pid)

            self.assertEqual(rep_fast, rep_legacy)
            self.assertEqual(rep_fast["plans"][0]["lifecycle"]["accepted_with_linked_review"], 1)
            self.assertEqual(rep_fast["plans"][0]["lifecycle"]["unresolved_review_bindings"], 0)
            # Zero rejected, zero superseded accepted, zero incomplete-step accepted decoded;
            # winning accepted attempt decoded EXACTLY ONCE (not twice!).
            self.assertEqual(seen_markers, ["winner-acc-blob"])

    def test_unupgraded_snapshot_without_cover_index_falls_back_cleanly(self):
        with make_service() as f:
            _, pid, _, _ = _complete_reviewed(f, "no-cover-idx")
            f.store.write(lambda db: db.execute("DROP INDEX idx_attempts_meas_cover"))
            rep = f.service.read_measurements(pid)
            self.assertEqual(rep["plans"][0]["lifecycle"]["accepted_with_linked_review"], 1)
            self.assertEqual(rep["plans"][0]["lifecycle"]["attempts"], 1)


class TestAttemptCoverDifferentialParityAndCorruption(unittest.TestCase):
    def test_hostile_payloads_and_columns_differential_parity(self):
        with make_service() as f:
            p = f.create(steps=(step("a"), step("b")), creation_id="hostile-parity")
            pid = p.current_metadata.plan_id
            base = datetime(2026, 10, 18, 0, 0, 0, tzinfo=timezone.utc)

            def ts(off: int) -> str:
                return (base + timedelta(seconds=off)).isoformat()

            # Non-crashing valid & fallback rows covering BLOB attempt_id, non-ASCII, \uXXXX,
            # duplicate result_version, non-string result_version, string "0", empty string "",
            # non-object JSON, 4300-digit int, BLOB payload, and reversed rowid vs lexical order.
            # (rowid, aid, sid, assignee, state, def_ver, start, stop, payload, expected_expr)
            cases = [
                (100, "att-z-clean-absent", "a", "worker", "rejected", "v1", ts(0), ts(10),
                 '{"epoch":"e1","pad":"' + "a" * 5000 + '"}', 0),
                (101, "att-y-clean-null", "a", "worker", "rejected", "v1", ts(0), ts(11),
                 '{"result_version":null}', 0),
                (102, "att-x-clean-str", "a", "worker", "rejected", "v1", ts(0), ts(12),
                 '{"result_version":"rv-str"}', "rv-str"),
                (103, "att-w-clean-str-zero", "a", "worker", "rejected", "v1", ts(0), ts(13),
                 '{"result_version":"0"}', "0"),
                (104, "att-v-clean-empty-str", "a", "worker", "rejected", "v1", ts(0), ts(14),
                 '{"result_version":""}', ""),
                (105, "att-u-nested-only", "a", "worker", "rejected", "v1", ts(0), ts(15),
                 '{"nested":{"result_version":"inner"}}', 0),
                (106, "att-t-escaped-quote", "a", "worker", "rejected", "v1", ts(0), ts(16),
                 '{"result_version":"a\\"b\\\\c"}', 'a"b\\c'),
                # Fallback cases (expected_expr is None):
                (107, b"blob-attempt-id", "a", "worker", "rejected", "v1", ts(0), ts(17),
                 '{"result_version":"rv-blob-aid"}', None),
                (108, b"\xff\xfe-raw-blob-aid", "a", "worker", "rejected", "v1", ts(0), ts(18),
                 '{"result_version":"rv-raw-blob-aid"}', None),
                (109, "att-dup-rv", "a", "worker", "rejected", "v1", ts(0), ts(19),
                 '{"result_version":"first","result_version":"last"}', None),
                (110, "att-unicode-escape-key", "a", "worker", "rejected", "v1", ts(0), ts(20),
                 r'{"result\u005fversion":"rv-escaped-key"}', None),
                (111, "att-unicode-escape-val", "a", "worker", "rejected", "v1", ts(0), ts(21),
                 r'{"result_version":"rv-\u0078"}', None),
                (112, "att-non-ascii-payload", "a", "worker", "rejected", "v1", ts(0), ts(22),
                 '{"note":"café","result_version":"rv-utf8"}', None),
                (113, "att-non-ascii-assignee", "a", "wørker", "rejected", "v1", ts(0), ts(23),
                 '{"result_version":"rv-assignee-utf8"}', None),
                (114, "att-nul-assignee", "a", "w\x00x", "rejected", "v1", ts(0), ts(24),
                 '{"result_version":"rv-assignee-nul"}', None),
                (115, "att-int-rv", "a", "worker", "rejected", "v1", ts(0), ts(25),
                 '{"result_version":123}', None),
                (116, "att-bool-rv", "a", "worker", "rejected", "v1", ts(0), ts(26),
                 '{"result_version":true}', None),
                (117, "att-list-payload", "a", "worker", "rejected", "v1", ts(0), ts(27),
                 '["not-an-object"]', None),
                (118, "att-scalar-payload", "a", "worker", "rejected", "v1", ts(0), ts(28),
                 'null', None),
                (119, "att-blob-payload", "a", "worker", "rejected", "v1", ts(0), ts(29),
                 b'{"result_version":"rv-blob-pay"}', None),
                (120, "att-4300-digits", "a", "worker", "rejected", "v1", ts(0), ts(30),
                 '{"n":' + ("9" * 4300) + ',"result_version":"rv-4300"}', None),
                (121, "att-tab-payload", "a", "worker", "rejected", "v1", ts(0), ts(31),
                 '{\t"result_version": "rv-tab"\n}', None),
                # Latest row for step 'b' has negative vs positive rowids out of lexical order
                (-50, "att-zzz-neg", "b", "worker", "rejected", "v1", ts(0), ts(5),
                 '{"result_version":"rv-b-old"}', "rv-b-old"),
                (200, "att-000-latest", "b", "worker", "rejected", "v1", ts(0), ts(32),
                 '{"result_version":"rv-b-latest"}', "rv-b-latest"),
            ]

            def seed(db: sqlite3.Connection):
                db.execute(
                    "INSERT INTO result_versions(plan_id,result_version,step_id,artifact_kind,identity,summary,created_at) "
                    "VALUES(?,'rv-b-latest','b','code','id','sum',?)",
                    (pid, ts(55)),
                )
                for rid, aid, sid, assg, st, dv, s_at, e_at, pay, _ in cases:
                    db.execute(
                        "INSERT INTO attempts(rowid,plan_id,attempt_id,step_id,assignee,state,version,"
                        "definition_version,started_at,stopped_at,payload) VALUES(?,?,?,?,?,?,1,?,?,?,?)",
                        (rid, pid, aid, sid, assg, st, dv, s_at, e_at, pay),
                    )

            f.store.write(seed)

            # Verify exact SQL expression output for every row
            got_expr = f.store.read(lambda db: dict(db.execute(
                f"SELECT rowid, {schema.ATTEMPTS_RESULT_VERSION_EXPR} FROM attempts WHERE plan_id=?",
                (pid,),
            ).fetchall()))
            for row in cases:
                with self.subTest(rowid=row[0], aid=row[1]):
                    self.assertEqual(got_expr[row[0]], row[9])
                    self.assertIs(type(got_expr[row[0]]), type(row[9]))

            # Verify 100% differential parity on _load_attempt_summary (including BLOB attempt_id!)
            def run_summary(db: sqlite3.Connection):
                rv_created = dict(db.execute(
                    "SELECT result_version, created_at FROM result_versions WHERE plan_id=?", (pid,)
                ).fetchall())
                rv_map = {(pid, k): v for k, v in rv_created.items()}
                return measurement_lifecycle._load_attempt_summary(db, [pid], rv_map, {})

            fast_summary = f.store.read(run_summary)
            with patch.object(measurement_lifecycle, "_can_use_json_index_expr", return_value=False):
                legacy_summary = f.store.read(run_summary)
            self.assertEqual(fast_summary, legacy_summary)

            # Check latest_attempt on 'b' picked rowid 200 (not lexical 'att-zzz-neg') and closed span used rv_created (55s)
            self.assertEqual(fast_summary[0][(pid, "b")], ("att-000-latest", "rv-b-latest"))
            self.assertEqual(fast_summary[2][pid][0], 5.0)
            self.assertEqual(fast_summary[2][pid][-1], 55.0)

    def test_invalid_utf8_in_every_selected_column_raises_identically(self):
        columns = (
            "attempt_id",
            "step_id",
            "assignee",
            "state",
            "definition_version",
            "started_at",
            "stopped_at",
            "payload",
        )
        for col in columns:
            with self.subTest(column=col), make_service() as f:
                p = f.create(steps=(step("a"),), creation_id=f"bad-utf8-{col}")
                pid = p.current_metadata.plan_id
                now = f.clock().isoformat()

                def seed_valid(db: sqlite3.Connection):
                    db.execute(
                        "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,"
                        "definition_version,started_at,stopped_at,payload) "
                        "VALUES(?,'att-1','a','worker','rejected',1,'v1',?,?,'{}')",
                        (pid, now, now),
                    )

                f.store.write(seed_valid)
                # Mutate via a raw connection with foreign_keys=OFF before BEGIN so even step_id
                # can be corrupted in attempts alone without touching steps.
                with closing(sqlite3.connect(f.store.path)) as raw:
                    raw.execute("PRAGMA foreign_keys = OFF")
                    raw.execute(
                        f"UPDATE attempts SET {col} = CAST(X'FFFE' AS TEXT) WHERE plan_id = ?",
                        (pid,),
                    )
                    raw.commit()

                # Expression evaluates to NULL (never crashes SQLite index build or query)
                expr_val = f.store.read(
                    lambda db: db.execute(
                        f"SELECT {schema.ATTEMPTS_RESULT_VERSION_EXPR} FROM attempts WHERE plan_id=?", (pid,)
                    ).fetchone()[0]
                )
                self.assertIsNone(expr_val)

                # Both fast path and legacy path raise sqlite3.OperationalError on read
                with self.assertRaises(sqlite3.OperationalError):
                    f.service.read_measurements(pid)
                with patch.object(measurement_lifecycle, "_can_use_json_index_expr", return_value=False):
                    with self.assertRaises(sqlite3.OperationalError):
                        f.service.read_measurements(pid)

    def test_corrupt_payloads_4301_digits_and_lowered_int_max_str_digits(self):
        corrupt_cases = [
            ("malformed_json", "{broken", json.JSONDecodeError),
            ("trailing_nul", '{"result_version":"v1"}\x00junk', json.JSONDecodeError),
            ("int_4301_digits", '{"x":' + ("9" * 4301) + ',"result_version":"v1"}', ValueError),
            ("utf16_bom_empty_blob", b"\xff\xfe", json.JSONDecodeError),
            ("invalid_utf8_blob_payload", b"\x80\x81", UnicodeDecodeError),
        ]
        for label, bad_raw, exc_type in corrupt_cases:
            with self.subTest(label=label), make_service() as f:
                p = f.create(steps=(step("a"),), creation_id=f"corrupt-{label}")
                pid = p.current_metadata.plan_id
                f.store.write(lambda db, raw=bad_raw: db.execute(
                    "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
                    "VALUES(?,'a1','a','w','rejected',1,'v1',?)",
                    (pid, raw),
                ))
                self.assertIsNone(
                    f.store.read(lambda db: db.execute(
                        f"SELECT {schema.ATTEMPTS_RESULT_VERSION_EXPR} FROM attempts WHERE plan_id=?", (pid,)
                    ).fetchone()[0])
                )
                with self.assertRaises(exc_type):
                    f.service.read_measurements(pid)
                with patch.object(measurement_lifecycle, "_can_use_json_index_expr", return_value=False):
                    with self.assertRaises(exc_type):
                        f.service.read_measurements(pid)

        # Runtime lowered sys.set_int_max_str_digits(640) must bypass index expression & raise ValueError
        with make_service() as f:
            p = f.create(steps=(step("a"),), creation_id="lowered-digits")
            pid = p.current_metadata.plan_id
            payload_700 = '{"n":' + ("7" * 700) + ',"result_version":"v1"}'
            f.store.write(lambda db: db.execute(
                "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
                "VALUES(?,'a1','a','w','rejected',1,'v1',?)",
                (pid, payload_700),
            ))
            # At default 4300, index fast path succeeds (rv="v1")
            self.assertEqual(
                f.store.read(lambda db: db.execute(
                    f"SELECT {schema.ATTEMPTS_RESULT_VERSION_EXPR} FROM attempts WHERE plan_id=?", (pid,)
                ).fetchone()[0]),
                "v1",
            )
            prev_limit = sys.get_int_max_str_digits()
            try:
                sys.set_int_max_str_digits(640)
                with self.assertRaises(ValueError):
                    f.service.read_measurements(pid)
            finally:
                sys.set_int_max_str_digits(prev_limit)

    def test_multiple_accepted_and_non_accepted_varying_rowid_order_parity(self):
        with make_service() as f:
            # 1. Valid reviewed step with earlier superseded accepted & rejected rows in inverted lexical order
            _, p_valid, _, _ = _complete_reviewed(f, "multi-valid")
            # 2. Duplicate matching accepted rows for same result_version -> unresolved
            _, p_dup, dup_aid, dup_rv = _complete_reviewed(f, "multi-dup")
            # 3. Valid accepted row + non-dict JSON accepted row on same step -> poisoned -> unresolved
            _, p_poison, _, _ = _complete_reviewed(f, "multi-poison")

            def mutate(db: sqlite3.Connection):
                now = f.clock().isoformat()
                db.execute(
                    "INSERT INTO attempts(rowid,plan_id,attempt_id,step_id,assignee,state,version,definition_version,"
                    "started_at,stopped_at,payload) VALUES(-10,?,'zzz-old-acc','a','w','accepted',1,'v1',?,?,?)",
                    (p_valid, now, now, '{"result_version":"rv-superseded"}'),
                )
                db.execute(
                    "INSERT INTO attempts(rowid,plan_id,attempt_id,step_id,assignee,state,version,definition_version,"
                    "started_at,stopped_at,payload) VALUES(-5,?,'aaa-old-rej','a','w','rejected',1,'v1',?,?,'{}')",
                    (p_valid, now, now),
                )
                # Duplicate matching accepted attempt (lower rowid, so latest_attempt stays dup_aid)
                dup_pay = db.execute(
                    "SELECT payload FROM attempts WHERE plan_id=? AND attempt_id=?", (p_dup, dup_aid)
                ).fetchone()[0]
                db.execute(
                    "INSERT INTO attempts(rowid,plan_id,attempt_id,step_id,assignee,state,version,definition_version,"
                    "started_at,stopped_at,payload) VALUES(-20,?,'aaa-dup-acc','a','w','accepted',1,'v1',?,?,?)",
                    (p_dup, now, now, dup_pay),
                )
                # Poisoned non-dict accepted attempt (lower rowid)
                db.execute(
                    "INSERT INTO attempts(rowid,plan_id,attempt_id,step_id,assignee,state,version,definition_version,"
                    "started_at,stopped_at,payload) VALUES(-30,?,'aaa-poison','a','w','accepted',1,'v1',?,?,'[]')",
                    (p_poison, now, now),
                )

            f.store.write(mutate)

            fast_overview = f.service.read_measurements(None)
            with patch.object(measurement_lifecycle, "_can_use_json_index_expr", return_value=False):
                legacy_overview = f.service.read_measurements(None)

            self.assertEqual(fast_overview, legacy_overview)
            by_pid = {p["plan_id"]: p["lifecycle"] for p in fast_overview["plans"]}
            self.assertEqual(by_pid[p_valid]["accepted_with_linked_review"], 1)
            self.assertEqual(by_pid[p_valid]["unresolved_review_bindings"], 0)
            self.assertEqual(by_pid[p_dup]["accepted_with_linked_review"], 0)
            self.assertEqual(by_pid[p_dup]["unresolved_review_bindings"], 1)
            self.assertEqual(by_pid[p_poison]["accepted_with_linked_review"], 0)
            self.assertEqual(by_pid[p_poison]["unresolved_review_bindings"], 1)

            # Direct derive() parity for every plan
            for pid in (p_valid, p_dup, p_poison):
                single_fast = f.service.read_measurements(pid)["plans"][0]["lifecycle"]
                self.assertEqual(single_fast, by_pid[pid])

    def test_streaming_memory_stays_bounded_with_large_payloads_and_reverse_rowids(self):
        with make_service() as f:
            plan = f.create(steps=(step("a"), step("b")), creation_id="bounded-stream-mem")
            pid = plan.current_metadata.plan_id
            start = f.clock()
            count = 4000
            big_payload = json.dumps({"epoch": f.epoch, "pad": "x" * 12_000})

            def seed(db: sqlite3.Connection):
                db.executemany(
                    "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,"
                    "started_at,stopped_at,payload) VALUES(?,?,?,'w','rejected',1,'v1',?,?,?)",
                    (
                        (
                            pid,
                            f"att-{count - i:05d}",
                            "ab"[i % 2],
                            start.isoformat(),
                            (start + timedelta(seconds=i % 61)).isoformat(),
                            big_payload,
                        )
                        for i in range(count)
                    ),
                )

            f.store.write(seed)

            gc.collect()
            tracemalloc.start()
            try:
                rep = f.service.read_measurements(pid)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()

            life = rep["plans"][0]["lifecycle"]
            self.assertEqual(life["attempts"], count)
            self.assertEqual(life["closed_attempt_elapsed_seconds"], [i % 61 for i in range(count)])
            # 4,000 x 12 KB = ~48 MB of payload blobs in DB; covering scan reads ZERO of them!
            self.assertLess(peak, 4 * 1024 * 1024, f"Peak traced memory too high: {peak:,} bytes")

    def test_timestamp_cache_hits_and_error_parity(self):
        measurement_lifecycle._cached_timestamp.cache_clear()
        t0 = "2026-10-18T12:00:00Z"
        t1 = "2026-10-18T12:01:30+00:00"
        self.assertEqual(measurement_lifecycle._span(t0, t1), 90.0)
        self.assertEqual(measurement_lifecycle._span(t0, t0), 0)
        self.assertIs(type(measurement_lifecycle._span(t0, t0)), int)
        self.assertEqual(measurement_lifecycle._span(t1, t0), 0)
        self.assertIs(type(measurement_lifecycle._span(t1, t0)), int)
        self.assertIsNone(measurement_lifecycle._span(None, t1))
        self.assertIsNone(measurement_lifecycle._span(t0, ""))
        info = measurement_lifecycle._cached_timestamp.cache_info()
        self.assertGreaterEqual(info.hits, 4)
        self.assertEqual(info.misses, 2)

        # Invalid, naive, non-string, and unhashable timestamps raise DomainError without polluting cache
        for bad in ("not-a-timestamp", "2026-10-18T12:00:00", 12345, ["unhashable"], b"2026-10-18T12:00:00Z"):
            with self.subTest(bad=bad):
                with self.assertRaises(DomainError) as ctx:
                    measurement_lifecycle._span(t0, bad)
                self.assertEqual(ctx.exception.code, "invalid")
        self.assertEqual(measurement_lifecycle._cached_timestamp.cache_info().currsize, 2)

    def test_error_precedence_matches_base_rowid_order_and_propagates_real_sqlite_errors(self):
        base_ts = "2026-10-18T12:00:00+00:00"

        # 1. Malformed JSON at rowid 1 (attempt_id='z') + invalid timestamp at rowid 2 (attempt_id='a')
        #    -> base raises JSONDecodeError; covering path must match (NOT DomainError!).
        with make_service() as f:
            pid = f.create(steps=(step("a"),), creation_id="err-prec-1").current_metadata.plan_id
            f.store.write(lambda db: db.executemany(
                "INSERT INTO attempts(rowid,plan_id,attempt_id,step_id,assignee,state,version,definition_version,"
                "started_at,stopped_at,payload) VALUES(?,?,?,?,?,'rejected',1,'v1',?,?,?)",
                [
                    (1, pid, "att-z", "a", "w", base_ts, base_ts, "{broken-json"),
                    (2, pid, "att-a", "a", "w", "not-a-timestamp", base_ts, "{}"),
                ],
            ))
            with self.assertRaises(json.JSONDecodeError):
                f.service.read_measurements(pid)
            with patch.object(measurement_lifecycle, "_can_use_json_index_expr", return_value=False):
                with self.assertRaises(json.JSONDecodeError):
                    f.service.read_measurements(pid)

        # 2. Invalid timestamp at rowid 1 (attempt_id='z') + malformed JSON at rowid 2 (attempt_id='a')
        #    -> base raises DomainError; covering path must match (NOT JSONDecodeError!).
        with make_service() as f:
            pid = f.create(steps=(step("a"),), creation_id="err-prec-2").current_metadata.plan_id
            f.store.write(lambda db: db.executemany(
                "INSERT INTO attempts(rowid,plan_id,attempt_id,step_id,assignee,state,version,definition_version,"
                "started_at,stopped_at,payload) VALUES(?,?,?,?,?,'rejected',1,'v1',?,?,?)",
                [
                    (1, pid, "att-z", "a", "w", "not-a-timestamp", base_ts, "{}"),
                    (2, pid, "att-a", "a", "w", base_ts, base_ts, "{broken-json"),
                ],
            ))
            with self.assertRaises(DomainError) as fast_err:
                f.service.read_measurements(pid)
            self.assertEqual(fast_err.exception.code, "invalid")
            with patch.object(measurement_lifecycle, "_can_use_json_index_expr", return_value=False):
                with self.assertRaises(DomainError) as base_err:
                    f.service.read_measurements(pid)
                self.assertEqual(base_err.exception.code, "invalid")

        # 3. Earlier rowid malformed JSON + later rowid invalid UTF-8 payload in the SAME fallback batch
        #    -> base hits rowid 1 first (JSONDecodeError); covering path must match (NOT OperationalError!).
        with make_service() as f:
            pid = f.create(steps=(step("a"),), creation_id="err-prec-3").current_metadata.plan_id
            f.store.write(lambda db: db.executemany(
                "INSERT INTO attempts(rowid,plan_id,attempt_id,step_id,assignee,state,version,definition_version,"
                "started_at,stopped_at,payload) VALUES(?,?,?,?,?,'rejected',1,'v1',?,?,?)",
                [
                    (1, pid, "att-z", "a", "w", base_ts, base_ts, "{broken-json"),
                    (2, pid, "att-a", "a", "w", base_ts, base_ts, "{}"),
                ],
            ))
            with closing(sqlite3.connect(f.store.path)) as raw:
                raw.execute("UPDATE attempts SET payload = CAST(X'FFFE' AS TEXT) WHERE rowid = 2")
                raw.commit()
            with self.assertRaises(json.JSONDecodeError):
                f.service.read_measurements(pid)
            with patch.object(measurement_lifecycle, "_can_use_json_index_expr", return_value=False):
                with self.assertRaises(json.JSONDecodeError):
                    f.service.read_measurements(pid)

        # 4. Earlier rowid malformed JSON + later rowid invalid UTF-8 non-payload column (assignee)
        #    -> covering cursor.fetchmany() hits UTF-8 OperationalError first; must delegate to base
        #       so rowid 1's JSONDecodeError wins identically to base!
        with make_service() as f:
            pid = f.create(steps=(step("a"),), creation_id="err-prec-4").current_metadata.plan_id
            f.store.write(lambda db: db.executemany(
                "INSERT INTO attempts(rowid,plan_id,attempt_id,step_id,assignee,state,version,definition_version,"
                "started_at,stopped_at,payload) VALUES(?,?,?,?,?,'rejected',1,'v1',?,?,?)",
                [
                    (1, pid, "att-z", "a", "w", base_ts, base_ts, "{broken-json"),
                    (2, pid, "att-a", "a", "w", base_ts, base_ts, "{}"),
                ],
            ))
            with closing(sqlite3.connect(f.store.path)) as raw:
                raw.execute("UPDATE attempts SET assignee = CAST(X'FFFE' AS TEXT) WHERE rowid = 2")
                raw.commit()
            with self.assertRaises(json.JSONDecodeError):
                f.service.read_measurements(pid)
            with patch.object(measurement_lifecycle, "_can_use_json_index_expr", return_value=False):
                with self.assertRaises(json.JSONDecodeError):
                    f.service.read_measurements(pid)

        # 5. Genuine SQLite engine OperationalError (non-zero sqlite_errorcode, e.g. SQLITE_BUSY=5)
        #    MUST propagate immediately without retrying via _load_attempt_summary_base.
        with make_service() as f:
            pid = f.create(steps=(step("a"),), creation_id="err-prec-sqlite").current_metadata.plan_id
            f.store.write(lambda db: db.execute(
                "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
                "VALUES(?,'att-1','a','w','rejected',1,'v1','{}')",
                (pid,),
            ))

            class _BusyCursor:
                def fetchmany(self, _n):
                    err = sqlite3.OperationalError("database is locked")
                    err.sqlite_errorcode = sqlite3.SQLITE_BUSY
                    err.sqlite_errorname = "SQLITE_BUSY"
                    raise err

                def close(self):
                    pass

            class _BusyConn:
                def __init__(self, inner):
                    self._inner = inner

                def execute(self, sql, params=()):
                    if "FROM attempts WHERE plan_id IN" in sql and "typeof(attempt_id)" in sql:
                        return _BusyCursor()
                    return self._inner.execute(sql, params)

            with closing(sqlite3.connect(f.store.path)) as raw:
                with patch.object(measurement_lifecycle, "_load_attempt_summary_base") as base_spy:
                    with self.assertRaises(sqlite3.OperationalError) as busy_ctx:
                        measurement_lifecycle._load_attempt_summary(_BusyConn(raw), [pid], {}, {})
                    self.assertEqual(busy_ctx.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                    self.assertEqual(base_spy.call_count, 0)


# ---- Reference pre-optimization render_measurements (exact 9e85ea90 logic) ----

_REF_COHORTS = {"operational": "Operational", "fixture": "Fixtures", "unknown": "Unclassified", "all": "All plans"}
_REF_STOP = {
    "the", "a", "an", "into", "with", "for", "from", "by", "to", "and", "of", "in",
    "on", "at", "is", "are", "be", "been", "this", "that", "its", "their", "current",
    "future", "optional", "authorized", "remaining", "work", "system", "initial",
}
_REF_PARENS = re.compile(r"\s*\([^)]*\)")
_REF_SUBS = tuple(
    (re.compile(pat, re.IGNORECASE), rep)
    for pat, rep in (
        (r"\bwithout\s+(\w+)ing\b", r"no-\1"),
        (r"\bwithout\b", "no"),
        (r"\barchitecture\b", "arch"),
        (r"\bconfiguration\b", "config"),
        (r"\bcomputer vision\b", "CV"),
        (r"\bcalibration\b", "calib"),
        (r"\bcontinuation\b", "cont"),
        (r"\bpersistence\b", "persist"),
        (r"\bacceptance\b", "accept"),
        (r"\bsynchronization\b", "sync"),
        (r"\binspection\b", "inspect"),
        (r"\bcontainer-specific\b", "container"),
        (r"\bzero-downtime\b", "0-downtime"),
    )
)


def _ref_caveman(text: str, max_words: int = 7) -> str:
    cleaned = _REF_PARENS.sub("", str(text).strip()).rstrip(".")
    for pat, rep in _REF_SUBS:
        cleaned = pat.sub(rep, cleaned)
    words = [w.strip(",;:") for w in cleaned.split()]
    kept: list[str] = []
    seen: set[str] = set()
    for word in words:
        lw = word.lower()
        if not word or lw in _REF_STOP:
            continue
        if lw in seen and len(lw) > 3:
            continue
        seen.add(lw)
        kept.append(word)
    if not kept:
        kept = words
    result = " ".join(kept[:max_words])
    return result + "…" if len(kept) > max_words else result


def _ref_render_measurements(data: dict, cohort: str = "operational", query: dict | None = None,
                             *, json_bytes: int | None = None, base_path: str = "") -> str:
    md = measurement_dashboard

    def _get(value, *path):
        for key in path:
            if not isinstance(value, dict):
                return None
            value = value.get(key)
        return value

    def _sum(plans, *path):
        values = [_get(plan, *path) for plan in plans]
        return sum(values) if values and all(value is not None for value in values) else None

    def _quantity(plans, group, name):
        values = [_get(plan, group, name) or {} for plan in plans]
        known = [value["known_sum"] for value in values if value.get("known_sum") is not None]
        complete = bool(values) and all(value.get("coverage") == "client_attested_complete" for value in values)
        label = ("Client-attested complete" if complete else
                 f"Lower bound · receipts in {len(known)} of {len(plans)} plans" if known else "No receipts")
        return sum(known) if known else None, label

    def _defects(plans, name):
        values = [_get(plan, "regressions", name) for plan in plans]
        known = [value for value in values if value is not None]
        complete = bool(plans) and all(_get(plan, "regressions", "coverage") == "client_attested_complete" for plan in plans)
        note = ("Client-attested complete" if complete else
                f"Lower bound · {len(known)} of {len(plans)} plans with defect evidence" if known else "No defect receipts")
        return sum(known) if known else None, note

    def _spans(plans, name):
        return [value for plan in plans for value in (_get(plan, "lifecycle", name) or [])
                if type(value) in (float, int) and math.isfinite(value) and value >= 0]

    def _e(v):
        return html_escape(str(v), quote=True)

    def _coverage(plans):
        count = len(plans)
        canonical = sum(_get(plan, "lifecycle", "source") == "canonical_records" for plan in plans)
        token = sum(any(_get(plan, "resources", key, "known_sum") is not None
                        for key in ("input_tokens", "output_tokens")) for plan in plans)
        person = sum(any(_get(plan, "resources", key, "known_sum") is not None
                         for key in ("worker_seconds", "human_seconds", "reviewer_seconds")) for plan in plans)
        version = sum(any(any(row.get(key) for key in ("workflow_version", "skill_version", "model_id"))
                          for row in plan.get("versions", [])) for plan in plans)
        rows = (("Canonical lifecycle", canonical, "Automatic from persisted records"),
                ("Token receipts", token, f"{token} of {count} plans with token receipts"),
                ("Person time", person, "Measured receipts only"),
                ("Version context", version, "Client-reported workflow, skill or model"))
        items, notes = [], []
        for label, value, note in rows:
            ratio = (value / count) if count else 0.0
            tone = "teal" if value > 0 else "muted"
            pct = f"{ratio:.0%}" if count else "0%"
            items.append(
                f'<li data-covered="{"true" if value > 0 else "false"}">'
                f'<div class="cov-row-top"><span>{label}</span><strong>{value}<span> / {count} ({pct})</span></strong></div>'
                + md._svg_bar(ratio, tone, 240, 7) + '</li>'
            )
            notes.append(f"<li><strong>{label}:</strong> {_e(note)}</li>")
        return (f'<aside class="coverage" aria-labelledby="coverage-title">'
                '<div class="card-head-row"><h2 id="coverage-title">Evidence coverage</h2>'
                f'<span class="caveman-chip">{count} plans</span></div>'
                f'<ul>{"".join(items)}</ul>'
                '<details class="caveman-details"><summary>Rich description</summary>'
                '<p>Plans with evidence in this view</p>'
                f'<ul class="cov-notes-list">{"".join(notes)}</ul>'
                '<p class="coverage-note">A receipt can cover part of a plan. Missing data remains unknown.</p>'
                '</details></aside>')

    def _overview(plans, cohort):
        accepted = _sum(plans, "lifecycle", "accepted_steps")
        total = _sum(plans, "lifecycle", "total_steps")
        reviewed = _sum(plans, "lifecycle", "accepted_with_linked_review")
        progress = ""
        if not plans:
            name = "operational" if cohort == "operational" else _REF_COHORTS[cohort].lower()
            headline = f"No {name} plans in this report"
            caption = "Classification requires an explicit context receipt. Select another cohort to inspect its evidence."
            caveman_stat = f"0 {name} plans"
        elif accepted is None or total is None:
            headline = "Acceptance is unknown"
            caption = "Canonical lifecycle evidence is not available for every plan in this view."
            caveman_stat = "Acceptance unknown"
        else:
            headline = f"{md._number(accepted)} of {md._number(total)} steps accepted"
            caption = f"{md._number(total - accepted)} steps remain unaccepted. Acceptance describes the recorded plan state."
            caveman_stat = f"{md._number(accepted)} / {md._number(total)} steps accepted"
            if total:
                progress = (f'<progress max="{total}" value="{accepted}" aria-label="Accepted steps">'
                            f'{accepted} of {total}</progress><p class="progress-caption">'
                            f'{accepted / total:.0%} accepted <span>{_REF_COHORTS[cohort]} cohort</span></p>')
        review_text = (f"{md._number(reviewed)} of {md._number(accepted)} accepted steps have a linked review"
                       if reviewed is not None and accepted is not None else "Linked review coverage is unknown")
        rev_short = (f"{md._number(reviewed)} / {md._number(accepted)} reviewed"
                     if reviewed is not None and accepted is not None else "Review unknown")
        rem_short = (f"{md._number(total - accepted)} remaining"
                     if accepted is not None and total is not None else "—")
        unresolved = _sum(plans, "lifecycle", "unresolved_review_bindings")
        unresolved_note = (f'<p>{md._number(unresolved)} accepted results have unresolved review bindings.</p>'
                           if unresolved else "")
        return (f'<section id="overview" class="overview" aria-labelledby="overview-title"><div class="acceptance">'
                '<div class="card-head-row"><h2 id="overview-title">Acceptance progress</h2>'
                f'<span class="caveman-chip">{_e(_REF_COHORTS[cohort])}</span></div>'
                '<div class="donut-layout">'
                + md._svg_donut(accepted, total, reviewed)
                + '<div class="donut-stats">'
                f'<p class="acceptance-value">{_e(headline)}</p>'
                f'<div class="stat-pills">'
                f'<span class="stat-pill stat-pill--teal">● {_e(caveman_stat)}</span>'
                f'<span class="stat-pill stat-pill--blue">● {_e(rev_short)}</span>'
                f'<span class="stat-pill stat-pill--neutral">○ {_e(rem_short)}</span>'
                '</div>' + progress + '</div></div>'
                '<details class="caveman-details"><summary>Rich description</summary>'
                f'<p class="overview-description">{_e(caption)}</p>'
                f'<div class="review-evidence"><strong>{_e(review_text)}</strong>'
                '<p>Exact accepted result and recorded review binding. Cross-family independence is unknown unless separately attested.</p>'
                + unresolved_note + '</div></details></div>' + _coverage(plans) + '</section>')

    def _money(plans):
        buckets = {}
        for plan in plans:
            for key, value in (plan.get("money") or {}).items():
                if value.get("known_sum") is not None:
                    buckets[key] = buckets.get(key, 0) + value["known_sum"]
        if not buckets:
            return '<p class="no-billing">No billing receipts. Cost is unknown.</p>'
        rows = []
        for key, value in sorted(buckets.items()):
            field, currency, scope = key.split(":", 2)
            label = "Billed" if field == "billing_amount" else "Estimate"
            rows.append(f'<li><span>{label} · {_e(currency)} · {_e(scope)}</span>'
                        f'<strong>{_e(md._number(value))} {_e(currency)}</strong><small>Partial receipts</small></li>')
        return '<ul class="billing">' + "".join(rows) + '</ul>'

    def _volume(plans):
        passed = _sum(plans, "lifecycle", "checkpoints", "passed")
        failed = _sum(plans, "lifecycle", "checkpoints", "failed")
        blocked = _sum(plans, "lifecycle", "checkpoints", "blocked")
        checkpoint_values = [passed, failed, blocked]
        checkpoints = sum(checkpoint_values) if all(v is not None for v in checkpoint_values) else None
        material = _sum(plans, "lifecycle", "reassessments", "material")
        unchanged = _sum(plans, "lifecycle", "reassessments", "unchanged")
        attempts = _sum(plans, "lifecycle", "attempts")
        events = _sum(plans, "lifecycle", "event_count")
        revisions = _sum(plans, "lifecycle", "revisions")
        holds = _sum(plans, "lifecycle", "active_holds")
        entries = ((attempts, "attempts", "teal"), (checkpoints, "checkpoints", "green"),
                   (events, "events", "blue"), (revisions, "revisions", "amber"),
                   (holds, "active holds", "red"))
        numeric_vals = [v for v, _, _ in entries if isinstance(v, (int, float)) and v > 0]
        max_val = max(numeric_vals) if numeric_vals else 1.0
        items = []
        for value, label, tone in entries:
            ratio = (float(value) / float(max_val)) if isinstance(value, (int, float)) and max_val else 0.0
            items.append(
                f'<li><div class="vol-item-top"><strong>{md._number(value)} {_e(label)}</strong></div>'
                + md._svg_bar(ratio, tone, 180, 6) + '</li>'
            )
        return ('<section class="canonical-volume" aria-label="Canonical activity volume">'
                '<div class="volume-header"><h2>Canonical activity volume</h2>'
                '<details class="caveman-details"><summary>Rich description</summary>'
                '<p>Automatic counts across all recorded history in this view.</p>'
                f'<p class="volume-footnote">{md._number(material)} material and {md._number(unchanged)} unchanged reassessments. '
                'Counts describe activity, not efficiency.</p></details></div>'
                f'<ul>{"".join(items)}</ul></section>')

    def _kpis(plans):
        accepted = _sum(plans, "lifecycle", "accepted_steps")
        total = _sum(plans, "lifecycle", "total_steps")
        reviewed = _sum(plans, "lifecycle", "accepted_with_linked_review")
        acc_ratio = (float(accepted) / float(total)) if (accepted is not None and total) else 0.0
        outcomes = (md._metric("Accepted steps", f"{md._number(accepted)} / {md._number(total)}", "Canonical plan state", "positive")
                    + md._metric("With a linked review", f"{md._number(reviewed)} / {md._number(accepted)}", "Denominator: accepted steps")
                    + md._metric("Client verification attestations", md._number(_sum(plans, "outcomes", "verified")),
                                 "Separate receipt evidence"))
        groups = [md._group("Outcomes", "What reached acceptance?", outcomes,
                            "A distinct recorded reviewer does not establish model-family independence or production correctness.",
                            acc_ratio, "teal")]
        caught, caught_note = _defects(plans, "caught")
        escaped, escaped_note = _defects(plans, "escaped")
        inv = _sum(plans, "lifecycle", "invalidations")
        regressions = (md._metric("Result invalidations", md._number(inv), "Canonical withdrawn results")
                       + md._metric("Caught defects", md._number(caught), caught_note)
                       + md._metric("Escaped defects", md._number(escaped), escaped_note))
        failed = _sum(plans, "lifecycle", "checkpoints", "failed")
        blocked = _sum(plans, "lifecycle", "checkpoints", "blocked")
        passed = _sum(plans, "lifecycle", "checkpoints", "passed")
        chk_total = (passed or 0) + (failed or 0) + (blocked or 0)
        pass_ratio = (float(passed or 0) / float(chk_total)) if chk_total else 0.0
        groups.append(md._group("Regressions", "What evidence identifies a defect?", regressions,
                                f"{md._number(failed)} failed and {md._number(blocked)} blocked checkpoints. These do not automatically count as defects or wasted work.",
                                pass_ratio, "green"))
        rework = []
        has_rework = False
        for key, label in (("worker_seconds", "Worker person time"), ("human_seconds", "Human person time"),
                           ("reviewer_seconds", "Reviewer person time")):
            value, coverage = _quantity(plans, "rework", key)
            has_rework |= value is not None
            rework.append(md._metric(label, md._duration(value), coverage))
        groups.append(md._group("Corrective rework", "Effort linked to a recorded defect", "".join(rework),
                                "Only explicitly attributed corrective effort is included. Person time differs from calendar time."
                                if has_rework else "No measured rework effort. Missing receipts do not establish zero rework.",
                                1.0 if has_rework else 0.0, "muted"))
        closed = _spans(plans, "closed_attempt_elapsed_seconds")
        acceptance = _spans(plans, "acceptance_elapsed_seconds")
        attempts = _sum(plans, "lifecycle", "attempts")
        unclosed = max(0, attempts - len(closed)) if attempts is not None else None
        closed_ratio = (len(closed) / float(attempts)) if (attempts and attempts > 0) else 0.0
        worker, worker_coverage = _quantity(plans, "resources", "worker_seconds")
        time_html = (md._metric("Median closed attempt", md._duration(median(closed) if closed else None), f"{len(closed)} closed attempt spans")
                     + md._metric("Median creation to acceptance", md._duration(median(acceptance) if acceptance else None),
                                  f"{len(acceptance)} acceptance spans")
                     + md._metric("Measured worker person time", md._duration(worker), worker_coverage))
        groups.append(md._group("Time", "Calendar spans and measured effort", time_html,
                                f"{md._number(unclosed)} attempts without a closed span. Calendar spans include gaps and waiting. They do not measure active work.",
                                closed_ratio, "blue"))
        resource = []
        has_res = False
        for key, label in (("input_tokens", "Input tokens"), ("output_tokens", "Output tokens"), ("tool_calls", "Client tool calls")):
            value, coverage = _quantity(plans, "resources", key)
            has_res |= value is not None
            resource.append(md._metric(label, md._number(value), coverage))
        groups.append(md._group("Resources", "Observed usage and billing", "".join(resource),
                                "Partial sums are lower bounds. Cached input and reasoning tokens are subsets. Estimates and shared billing stay separate.",
                                1.0 if has_res else 0.0, "muted"))
        groups.append(_money(plans))
        return ('<section id="kpis" class="section" aria-labelledby="kpis-title"><div class="section-heading">'
                '<h2 id="kpis-title">The five KPI groups</h2>'
                '<details class="caveman-details"><summary>Rich description</summary>'
                '<p>Evidence first. Unknown is a useful result.</p></details></div>'
                '<div class="kpi-list">' + "".join(groups) + '</div></section>')

    def _comparison(plans):
        rows, medians = [], []
        for plan in plans:
            spans = _get(plan, "lifecycle", "closed_attempt_elapsed_seconds") or []
            medians.append(median(spans) if spans else 0.0)
        max_med = max(medians) if medians and max(medians) > 0 else 1.0
        for plan, med_val in zip(plans, medians):
            lifecycle = plan.get("lifecycle") or {}
            spans = lifecycle.get("closed_attempt_elapsed_seconds") or []
            accepted, total = lifecycle.get("accepted_steps"), lifecycle.get("total_steps")
            reviewed = lifecycle.get("accepted_with_linked_review")
            input_tokens, coverage = _quantity([plan], "resources", "input_tokens")
            href = "/plans/" + quote(plan["plan_id"], safe="")
            status = plan.get("status", "unknown")
            raw_title = plan.get("title") or plan["plan_id"]
            caveman_title = _ref_caveman(raw_title, 7)
            tok_str = md._number(input_tokens)
            tok_cls = ' class="cell-unknown"' if tok_str == "Unknown" else ""
            med_str = md._duration(median(spans) if spans else None)
            med_cls = ' class="cell-unknown"' if med_str == "Unknown" else ""
            acc_ratio = (float(accepted) / float(total)) if (accepted is not None and total) else 0.0
            rev_ratio = (float(reviewed) / float(accepted)) if (reviewed is not None and accepted) else 0.0
            dur_ratio = (float(med_val) / float(max_med)) if (spans and max_med) else 0.0
            rows.append(
                f'<tr><th scope="row">'
                f'<details class="plan-row-details"><summary>'
                f'<small class="plan-status-tag" data-status="{_e(status)}">{_e(status)} · {_e(_REF_COHORTS.get(plan.get("case_kind"), "Unclassified"))}</small>'
                f'<span class="caveman-plan-title">{_e(caveman_title)}</span>'
                f'</summary><div class="plan-rich-box">'
                f'<p>{_e(raw_title)}</p>'
                f'<a class="open-plan-link" href="{_e(href)}">Open plan DAG →</a>'
                f'</div></details></th>'
                f'<td data-label="Accepted"><div class="cell-bar-wrap"><strong>{md._number(accepted)} / {md._number(total)}</strong><small>steps</small>'
                + md._svg_bar(acc_ratio, "teal", 120, 6) + '</div></td>'
                f'<td data-label="Linked reviews"><div class="cell-bar-wrap"><strong>{md._number(reviewed)}</strong><small>accepted results</small>'
                + md._svg_bar(rev_ratio, "blue", 100, 6) + '</div></td>'
                f'<td data-label="Median attempt"{med_cls}><div class="cell-bar-wrap"><strong>{med_str}</strong><small>{len(spans)} closed spans</small>'
                + (md._svg_bar(dur_ratio, "amber", 120, 6) if spans else "") + '</div></td>'
                f'<td data-label="Input tokens"{tok_cls}>{tok_str}<small>{_e(coverage)}</small></td></tr>'
            )
        content = ('<div class="table-card"><table class="plan-table"><caption class="sr-only">Plan comparison for the selected cohort</caption>'
                   '<thead><tr><th scope="col">Plan (click row for rich description)</th><th scope="col">Accepted</th><th scope="col">Linked reviews</th>'
                   '<th scope="col">Median attempt</th><th scope="col">Input tokens</th></tr></thead>'
                   '<tbody>' + "".join(rows) + '</tbody></table></div>') if rows else '<p class="empty">No plans in this cohort.</p>'
        return ('<section id="comparison" class="section" aria-labelledby="comparison-title"><div class="section-heading">'
                '<h2 id="comparison-title">Plan comparison</h2>'
                '<details class="caveman-details"><summary>Rich description</summary>'
                '<p>Current recorded state. Different scope can explain different results.</p></details></div>'
                + content + '</section>')

    def _trace(plans):
        events = [(event, plan) for plan in plans for event in (_get(plan, "lifecycle", "trace") or [])]
        events.sort(key=lambda pair: pair[0].get("sequence", 0), reverse=True)
        events = events[:md.TRACE_LIMIT]
        rows = []
        for event, plan in events:
            outcome = event.get("outcome") or event.get("disposition")
            tone = "warning" if outcome in ("failed", "blocked", "rejected") else "neutral"
            title = str(event.get("kind", "unknown")).replace("_", " ")
            plan_title = plan.get("title") or plan["plan_id"]
            caveman_plan = _ref_caveman(plan_title, 5)
            step_id = event.get("step_id")
            full_label = f"{plan_title} · {step_id}" if step_id else str(plan_title)
            rows.append(
                f'<li><details class="event-details"><summary>'
                f'<div class="event-heading"><strong>{_e(title)}</strong>'
                + (f'<span class="badge {tone}">{_e(outcome)}</span>' if outcome else "")
                + (f'<code class="step-chip">{_e(step_id)}</code>' if step_id else "")
                + f'<span class="event-caveman-plan">{_e(caveman_plan)}</span></div>'
                + f'<div class="event-meta">{md._time(event.get("at"))}<span>Event #{_e(event.get("sequence", "unknown"))}</span></div>'
                + f'</summary><div class="event-rich-body">'
                + f'<p class="event-plan" title="{_e(full_label)}">{_e(plan_title)}'
                + (f' · {_e(step_id)}' if step_id else "")
                + '</p></div></details></li>'
            )
        content = '<ol class="activity">' + "".join(rows) + '</ol>' if rows else '<p class="empty">No canonical activity is available for this view.</p>'
        return ('<section id="activity" class="activity-section" aria-labelledby="activity-title"><div class="column-card-header"><h2 id="activity-title">Recorded activity</h2>'
                f'<p class="muted">Latest {len(events)} canonical events · at most {md.TRACE_LIMIT} shown</p></div>'
                + content + '<details class="caveman-details"><summary>Rich description</summary>'
                '<p class="footnote">Actual persisted activity. Event volume does not show improvement.</p></details></section>')

    def _versions(plans, data, query, inline_raw, base_path):
        query = query or {}
        base_api_query = {key: value for key, value in query.items() if key in ("after", "limit")}
        api_path = md._prefix_path(base_path, "/api/measurements")
        rows, missing = [], 0
        for plan in plans:
            versions = plan.get("versions") or []
            latest = {}
            for row in versions:
                for key in ("workflow_version", "skill_version", "model_id", "provider", "effort"):
                    if row.get(key):
                        latest[key] = row[key]
            if not latest:
                missing += 1
            values = "".join(f'<dt>{label}</dt><dd>{_e(latest.get(key, "Unknown"))}</dd>'
                             for key, label in (("workflow_version", "Workflow"), ("skill_version", "Skill"),
                                                ("model_id", "Model"), ("provider", "Provider"), ("effort", "Effort")))
            raw_title = plan.get("title") or plan["plan_id"]
            caveman_title = _ref_caveman(raw_title, 6)
            if inline_raw:
                contexts_body = md._raw(versions)
            else:
                plan_href = api_path + "?" + urlencode({"plan_id": plan["plan_id"], **base_api_query})
                count = len(versions)
                noun = "context receipt" if count == 1 else "context receipts"
                contexts_body = (
                    f'<p>{md._number(count)} {noun} omitted inline to keep this page responsive. '
                    f'<a href="{_e(plan_href)}">Open plan JSON</a>.</p>'
                )
            rows.append(f'<details class="version-plan"><summary><span class="caveman-version-title">{_e(caveman_title)}</span></summary>'
                        f'<p class="version-full-title">{_e(raw_title)}</p>'
                        f'<dl class="version-values">{values}</dl><details><summary>All reported contexts</summary>'
                        + contexts_body + '</details></details>')
        version = data.get("service_version") or {}
        return ('<section id="versions" class="version-section" aria-labelledby="versions-title">'
                '<div class="column-card-header"><h2 id="versions-title">Version evidence</h2>'
                '<details class="caveman-details"><summary>Rich description</summary>'
                '<p class="muted">Latest reported values per field. A plan can use multiple versions.</p>'
                + (f'<p class="evidence-notice">{missing} of {len(plans)} plans lack version context. Version comparisons have incomplete coverage.</p>'
                   if missing else '<p class="evidence-notice">Version context is descriptive. It does not establish which version caused an outcome.</p>')
                + '</details></div>'
                + "".join(rows) + '<details class="service-version"><summary>Service fingerprint</summary>'
                + md._raw(version) + '</details></section>')

    query = query or {}
    compact_bytes = (
        json_bytes if json_bytes is not None
        else len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    )
    inline_raw = compact_bytes <= md._INLINE_RAW_LIMIT
    measurements_path = md._prefix_path(base_path, "/measurements")
    api_path = md._prefix_path(base_path, "/api/measurements")
    all_plans = data.get("plans", [])
    plans_sel = [plan for plan in all_plans if cohort == "all" or plan.get("case_kind", "unknown") == cohort]
    counts = {kind: sum(plan.get("case_kind", "unknown") == kind for plan in all_plans)
              for kind in _REF_COHORTS if kind != "all"}
    counts["all"] = len(all_plans)
    cohort_links = []
    for key, label in _REF_COHORTS.items():
        values = {name: value for name, value in query.items() if name in ("plan_id", "limit")}
        href = md._target(measurements_path, {**values, "cohort": key})
        current = ' aria-current="page"' if cohort == key else ""
        cohort_links.append(f'<a href="{_e(href)}" data-cohort="{key}" data-count="{counts[key]}"{current}>'
                            f'{label}<span class="cohort-count">{counts[key]}</span></a>')
    api_query = {key: value for key, value in query.items() if key in ("plan_id", "after", "limit")}
    scope = 'Selected plan' if query.get("plan_id") else 'All plans'
    scope_link = f'<a href="{_e(measurements_path)}">Clear plan selection</a>' if query.get("plan_id") else ""
    return (md._PAGE_START +
            '<div class="top-command-bar">'
            '<div class="page-heading"><div><h1>Planning measurements</h1>'
            '<details class="caveman-details"><summary>Rich description</summary>'
            '<p>A clear view of progress, effort and the evidence behind them.</p></details></div>'
            f'<a class="export-link" href="{_e(md._target(api_path, api_query))}">JSON report</a></div>'
            '<div class="scope-bar"><p><strong>All recorded history</strong><span>No date filter applied</span></p>'
            f'<p>{scope} · {len(all_plans)} in report {scope_link}</p>'
            f'<p>Canonical snapshot <strong>#{_e(data.get("canonical_store_sequence", "unknown"))}</strong></p></div>'
            '<nav class="cohorts" aria-label="Measurement cohorts">' + "".join(cohort_links) + '</nav>'
            '</div>'
            + _overview(plans_sel, cohort) + _volume(plans_sel) + _comparison(plans_sel) + _kpis(plans_sel)
            + '<div class="evidence-columns">' + _trace(plans_sel) + _versions(plans_sel, data, query, inline_raw, base_path) + '</div>'
            + md._details(data, query, cohort, plans_sel, compact_bytes=compact_bytes, inline_raw=inline_raw, base_path=base_path)
            + '<footer>Read-only measurements · Missing means unknown · Partial sums are lower bounds</footer>'
            '</main></body></html>')


class TestRenderMeasurementsByteParityAndCavemanCache(unittest.TestCase):
    def _build_fixture(self, n_plans: int, *, seed: int = 42) -> dict:
        rng = random.Random(seed)
        base = example_report()
        tpl = base["plans"][0]
        titles = [
            "Implement zero-downtime architecture (with calibration) without breaking persistence.",
            "Configure computer vision synchronization & inspection without container-specific hacks",
            "Perſiſtence ſynchronization wıthout runnıng & wİthout archıtecture (café)",
            "Plan <script>alert(1)</script> & \"quotes\" 'single' without withouting without architectureing",
            "the a an into with for from by",
            "",
        ]
        plans_list = []
        for i in range(n_plans):
            p = deepcopy(tpl)
            p["plan_id"] = f"plan {i}#?%&<>" if i == 0 else f"plan-{i:04d}"
            p["title"] = titles[i % len(titles)] + (f" #{i}" if i % 3 else "")
            p["case_kind"] = ("operational", "fixture", "unknown", "custom_other")[i % 4]
            p["status"] = ("running", "complete", "blocked", "<weird>")[i % 4]
            if i % 7 == 0:
                p.pop("lifecycle", None)
            else:
                lc = p["lifecycle"]
                lc["closed_attempt_elapsed_seconds"] = (
                    [] if i % 5 == 0 else
                    [0.0] if i % 5 == 1 else
                    [-5.0, float("nan"), float("inf"), 12.0, 24.5, 0] if i % 5 == 2 else
                    [10.0 + k for k in range(1 + (i % 6))]
                )
                lc["acceptance_elapsed_seconds"] = [] if i % 3 == 0 else [float("inf"), -1, 0, 300.0 + i]
                lc["trace"] = [
                    {
                        # Deliberate duplicate sequences to stress exact stable tie-breaking!
                        "sequence": rng.choice([50, 50, 50, 49, 49, 10, 0, -3]) if k % 4 else 50,
                        "kind": f"ev_{i}_{k}",
                        "at": "2026-10-18T15:00:00+00:00",
                        "step_id": f"s-{k}" if k % 2 == 0 else None,
                        "outcome": ("passed", "failed", "blocked", None)[k % 4],
                        "disposition": ("material", "unchanged", None)[k % 3],
                    }
                    for k in range(5)
                ]
                if i % 6 == 0:
                    lc["trace"].append({"kind": "no_sequence_event", "at": None})
            if i % 2 == 0:
                p["resources"]["input_tokens"] = {"known_sum": 0 if i % 4 == 0 else 500 + i, "coverage": "partial"}
                p["resources"]["human_seconds"] = {"known_sum": 15.0, "coverage": "client_attested_complete"}
                p["rework"]["worker_seconds"] = {"known_sum": 30.0, "coverage": "partial"}
                p["regressions"].update(caught=1, escaped=0, coverage="partial")
                p["money"] = {"billing_amount:USD:isolated": {"known_sum": 1.25}, "estimated_amount:EUR:shared": {"known_sum": 0.5}}
                p["time"]["measured_wall_seconds"] = {"active": 12.0, "wait": None}
                p["estimated_resources"] = {"input_tokens": 100}
            else:
                p["resources"]["input_tokens"] = {"known_sum": None, "coverage": "client_attested_complete"}
            p["versions"] = (
                [] if i % 4 == 0 else
                [{"workflow_version": f"wf-{i}", "skill_version": "sk<1>", "model_id": "m1", "provider": "p1", "effort": "high"}]
            )
            plans_list.append(p)
        data = deepcopy(base)
        data["plans"] = plans_list
        data["next_after"] = 25
        return data

    def test_byte_for_byte_html_parity_small_100_1000_edge_cases_and_tie_breaks(self):
        # 1. Small report (inline raw), empty report, and all-complete receipts
        small = example_report()
        empty = {**example_report(), "plans": []}
        all_complete = example_report()
        for p in all_complete["plans"]:
            for k in ("input_tokens", "output_tokens", "tool_calls", "worker_seconds"):
                p["resources"][k] = {"known_sum": None, "coverage": "client_attested_complete"}
            p["regressions"]["coverage"] = "client_attested_complete"

        for label, fixture, query, base_path in (
            ("small", small, {"after": "2", "limit": "50"}, ""),
            ("empty", empty, {}, "/sub"),
            ("all_complete_none_sums", all_complete, {"plan_id": "op"}, "/prefix/v1"),
            ("mixed_100", self._build_fixture(100), {"limit": "25", "after": "10"}, "/tools"),
            ("mixed_1000", self._build_fixture(1000), {"after": "5", "limit": "100"}, ""),
        ):
            jb = len(json.dumps(fixture, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            for cohort in ("operational", "fixture", "unknown", "all"):
                with self.subTest(label=label, cohort=cohort):
                    measurement_dashboard._caveman_tokens_cached.cache_clear()
                    measurement_dashboard._caveman_ultra_cached.cache_clear()
                    expected = _ref_render_measurements(fixture, cohort, query, json_bytes=jb, base_path=base_path)
                    actual_cold = measurement_dashboard.render_measurements(
                        fixture, cohort, query, json_bytes=jb, base_path=base_path,
                    )
                    actual_warm = measurement_dashboard.render_measurements(
                        fixture, cohort, query, json_bytes=jb, base_path=base_path,
                    )
                    self.assertEqual(actual_cold, expected)
                    self.assertEqual(actual_warm, expected)

    def test_caveman_combined_regex_unicode_casefold_and_cache_bounds(self):
        measurement_dashboard._caveman_tokens_cached.cache_clear()
        measurement_dashboard._caveman_ultra_cached.cache_clear()

        unicode_cases = [
            "ſynchronization perſiſtence inſpection container-ſpecific computer viſion",
            "wıthout runnıng wİthout runnİng archıtecture confıguratıon calıbratıon",
            "without withouting without architectureing without running",
            "Zero-Downtime Architecture Configuration Persistence Acceptance",
            ["unhashable", "list"],
            {"unhashable": "dict"},
            None,
            42,
        ]
        for case in unicode_cases:
            for mw in (1, 5, 6, 7):
                with self.subTest(case=case, mw=mw):
                    self.assertEqual(
                        measurement_dashboard._caveman_ultra(case, mw),
                        _ref_caveman(case, mw),
                    )

        # Strings longer than _CAVEMAN_CACHE_MAX_LEN bypass the LRU cache so adversarial
        # huge titles cannot bloat memory or evict real cached titles.
        size_before = measurement_dashboard._caveman_tokens_cached.cache_info().currsize
        long_title = "Implement architecture " + ("word " * 400)
        self.assertGreater(len(long_title), measurement_dashboard._CAVEMAN_CACHE_MAX_LEN)
        self.assertEqual(measurement_dashboard._caveman_ultra(long_title, 7), _ref_caveman(long_title, 7))
        self.assertEqual(measurement_dashboard._caveman_tokens_cached.cache_info().currsize, size_before)

        # Bounded maxsize=2048 holds steady even after 2,500 distinct titles
        for i in range(2500):
            measurement_dashboard._caveman_ultra(f"Unique plan title number {i} for calibration", 7)
        self.assertLessEqual(measurement_dashboard._caveman_tokens_cached.cache_info().currsize, 2048)
        self.assertLessEqual(measurement_dashboard._caveman_ultra_cached.cache_info().currsize, 2048)

    def test_fractional_receipt_neumaier_sum_parity_resource_and_rework(self):
        # In Python 3.12+, sum([10.2, 21.9, 27.9]) == 60.0 ("1 min") via Neumaier summation,
        # whereas naive += yields 59.99999999999999 ("60.00 sec"). Verify exact byte-for-byte
        # parity with base for both resource and rework fractional receipts (and via Ledger).
        base = example_report()
        tpl = base["plans"][0]
        fracs = (10.2, 21.9, 27.9)
        plans_list = []
        for idx, val in enumerate(fracs):
            p = deepcopy(tpl)
            p["plan_id"] = f"frac-{idx}"
            p["case_kind"] = "operational"
            p["resources"]["worker_seconds"] = {"known_sum": val, "coverage": "partial"}
            p["rework"]["worker_seconds"] = {"known_sum": val, "coverage": "partial"}
            p["rework"]["human_seconds"] = {"known_sum": val, "coverage": "partial"}
            p["rework"]["reviewer_seconds"] = {"known_sum": val, "coverage": "partial"}
            plans_list.append(p)
        data = {**base, "plans": plans_list}

        expected = _ref_render_measurements(data, "operational")
        actual = measurement_dashboard.render_measurements(data, "operational")
        self.assertEqual(actual, expected)
        self.assertIn("1 min", actual)
        self.assertNotIn("60.00 sec", actual)

        # Also exercise end-to-end through Service + measurement Ledger with 3 operational plans!
        with make_service() as f:
            obs_time = f.clock().isoformat()
            for idx, val in enumerate(fracs):
                rec = f.create(creation_id=f"ledger-frac-{idx}")
                pid = rec.current_metadata.plan_id
                tok = rec.private.orchestrator_token
                f.service.record_measurement({
                    "source_record_id": f"ctx-{idx}", "epoch": f.epoch, "plan_id": pid,
                    "kind": "context", "observed_at": obs_time, "step_id": None,
                    "attempt_id": None, "checkpoint_sequence": None,
                    "data": {"case_kind": "operational"},
                })
                f.service.record_measurement({
                    "source_record_id": f"eff-{idx}", "epoch": f.epoch, "plan_id": pid,
                    "kind": "effort", "observed_at": obs_time, "step_id": None,
                    "attempt_id": None, "checkpoint_sequence": None,
                    "data": {
                        "activity_kind": "implement", "corrective_rework": False,
                        "metrics": {"worker_seconds": val}, "source": "client_measured",
                        "evidence": f"frac-{idx}",
                    },
                }, orchestrator_token=tok)
                f.service.record_measurement({
                    "source_record_id": f"def-{idx}", "epoch": f.epoch, "plan_id": pid,
                    "kind": "defect", "observed_at": obs_time, "step_id": None,
                    "attempt_id": None, "checkpoint_sequence": None,
                    "data": {
                        "defect_id": f"def-{idx}", "cause": "regression",
                        "stage": "caught", "status": "resolved",
                        "evidence": f"defect-{idx}",
                    },
                }, orchestrator_token=tok)
                f.service.record_measurement({
                    "source_record_id": f"rw-{idx}", "epoch": f.epoch, "plan_id": pid,
                    "kind": "effort", "observed_at": obs_time, "step_id": None,
                    "attempt_id": None, "checkpoint_sequence": None,
                    "data": {
                        "activity_kind": "implement", "corrective_rework": True,
                        "cause_id": f"def-{idx}",
                        "metrics": {"worker_seconds": val}, "source": "client_measured",
                        "evidence": f"frac-rw-{idx}",
                    },
                }, orchestrator_token=tok)
            ledger_rep = f.service.read_measurements(None)
            expected_html = _ref_render_measurements(ledger_rep, "operational")
            actual_html = measurement_dashboard.render_measurements(ledger_rep, "operational")
            self.assertEqual(actual_html, expected_html)
            self.assertIn("1 min", actual_html)
            self.assertNotIn("60.00 sec", actual_html)

    def test_malformed_metric_shapes_and_invalid_then_missing_counters_match_base(self):
        # 1. Non-dict measured_wall_seconds=[3] on inline report (<= 64 KiB) must render identically to base
        #    without raising AttributeError on .values().
        data_wall = example_report()
        data_wall["plans"][0]["time"]["measured_wall_seconds"] = [3]
        self.assertEqual(
            measurement_dashboard.render_measurements(data_wall, "operational"),
            _ref_render_measurements(data_wall, "operational"),
        )

        # 2. Invalid non-numeric counter on plan 0 followed by None (missing) on plan 1 must short-circuit
        #    to None (Unknown) identically to base instead of raising TypeError via eager +=.
        base = example_report()
        p0 = deepcopy(base["plans"][0])
        p1 = deepcopy(base["plans"][0])
        p0["plan_id"] = "bad-first"
        p1["plan_id"] = "none-second"
        p0["lifecycle"].update(
            attempts="not-an-int",
            unresolved_review_bindings="bad",
            event_count="bad",
            revisions="bad",
            active_holds="bad",
            invalidations="bad",
            checkpoints={"passed": "bad", "failed": "bad", "blocked": "bad"},
            reassessments={"material": "bad", "unchanged": "bad"},
        )
        p0["outcomes"]["verified"] = "bad"
        p1["lifecycle"].update(
            attempts=None,
            unresolved_review_bindings=None,
            event_count=None,
            revisions=None,
            active_holds=None,
            invalidations=None,
            checkpoints={"passed": None, "failed": None, "blocked": None},
            reassessments={"material": None, "unchanged": None},
        )
        p1["outcomes"]["verified"] = None
        data_invalid_none = {**base, "plans": [p0, p1]}
        self.assertEqual(
            measurement_dashboard.render_measurements(data_invalid_none, "operational"),
            _ref_render_measurements(data_invalid_none, "operational"),
        )
        # Also verify _aggregate_cohort directly short-circuits accepted_steps/total_steps/reviewed on invalid+None
        p0_steps = deepcopy(p0)
        p1_steps = deepcopy(p1)
        p0_steps["lifecycle"].update(accepted_steps="bad", total_steps="bad", accepted_with_linked_review="bad")
        p1_steps["lifecycle"].update(accepted_steps=None, total_steps=None, accepted_with_linked_review=None)
        agg_steps = measurement_dashboard._aggregate_cohort([p0_steps, p1_steps])
        self.assertIsNone(agg_steps.accepted_steps)
        self.assertIsNone(agg_steps.total_steps)
        self.assertIsNone(agg_steps.accepted_with_linked_review)

        # 3. Malformed money / versions shapes render safely without raising AttributeError/TypeError.
        data_malformed = example_report()
        data_malformed["plans"][0]["money"] = ["not-a-dict"]
        data_malformed["plans"][0]["versions"] = ["not-a-dict", {"model_id": "m-ok"}]
        html_malformed = measurement_dashboard.render_measurements(data_malformed, "operational")
        self.assertIn("m-ok", html_malformed)
        self.assertIn("No billing receipts", html_malformed)

        data_malformed_bucket = example_report()
        data_malformed_bucket["plans"][0]["money"] = {"billing_amount:USD:isolated": "not-a-dict"}
        data_malformed_bucket["plans"][0]["versions"] = None
        html_malformed_bucket = measurement_dashboard.render_measurements(data_malformed_bucket, "operational")
        self.assertIn("No billing receipts", html_malformed_bucket)


if __name__ == "__main__":
    unittest.main()
