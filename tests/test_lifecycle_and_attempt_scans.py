"""Comprehensive parity, EQP, upgraded-ANALYZE, and corruption tests for Build 38 indexes and scans."""
from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from adaptive_planning import attempts, lifecycle, measurement_lifecycle, ownership, plans, schema
from adaptive_planning.store import Store
from adaptive_planning.types import ArtifactRef, DomainError, Evidence, Review
from tests.service_fixtures import FakeClock, make_service, seed_accepted_result, step as make_step


def _eqp_lines(db: sqlite3.Connection, sql: str, params=()) -> list[str]:
    return [row[3] for row in db.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]


def _capture(fn):
    try:
        return ("ok", fn())
    except BaseException as exc:
        if isinstance(exc, DomainError):
            return ("DomainError", exc.code, str(exc))
        return (type(exc).__name__,)


def _base_projection_size_upper_bound(
    db: sqlite3.Connection,
    plan: plans._Plan,
    revision: int,
    epoch: str,
    restore_cutoff: str | None,
    actor: str,
    dashboard_url: str,
) -> int:
    """Exact pre-Build-38 reference implementation of lifecycle._projection_size_upper_bound."""
    history_bytes, rv_bytes = db.execute(
        "SELECT "
        "(SELECT COALESCE(SUM("
        "  6 * (LENGTH(CAST(published_at AS BLOB)) + LENGTH(CAST(kind AS BLOB))) "
        "  + LENGTH(CAST(payload AS BLOB)) + 128"
        "), 0) FROM ("
        "  SELECT published_at, kind, payload FROM events "
        "  WHERE plan_id = ?1 AND plan_revision BETWEEN 1 AND ?2 "
        "  ORDER BY sequence DESC LIMIT 100"
        ")), "
        "(SELECT COALESCE(SUM("
        "  6 * (LENGTH(CAST(step_id AS BLOB)) + LENGTH(CAST(result_version AS BLOB))) + 16"
        "), 0) FROM result_versions WHERE plan_id = ?1)",
        (plan.plan_id, revision),
    ).fetchone()
    step_count = len(plan.steps)
    draft_upper = plan.raw_bytes + 256 * step_count + 2048
    snapshot_upper = plan.raw_bytes + 256 * step_count + history_bytes + 512
    plan_id_bytes = len(plan.plan_id.encode("utf-8"))
    epoch_bytes = len(epoch.encode("utf-8"))
    scalar_raw = (
        3 * plan_id_bytes
        + epoch_bytes
        + 3 * len(plan.generation.encode("utf-8"))
        + len(dashboard_url.encode("utf-8"))
        + len(actor.encode("utf-8"))
        + (len(restore_cutoff.encode("utf-8")) if restore_cutoff else 0)
    )
    cursor_upper = 8 * (epoch_bytes + plan_id_bytes) + 256
    return draft_upper + 2 * snapshot_upper + rv_bytes + 6 * scalar_raw + cursor_upper + 8192


def _base_review_after_invalidation(connection, plan_id, invalidation_sequence, reviews, links) -> bool:
    """Exact pre-Build-38 full-scan reference implementation of attempts._review_after_invalidation."""
    if not reviews:
        return False
    seen = set()
    for sequence, raw in connection.execute(
        "SELECT sequence,payload FROM events WHERE plan_id=? ORDER BY sequence", (plan_id,)
    ):
        try:
            data = attempts._object(raw, "review audit event")
        except DomainError:
            continue
        review_id = data.get("review_id")
        if not attempts._nonblank(review_id) or review_id not in reviews or review_id in seen:
            continue
        seen.add(review_id)
        if sequence > invalidation_sequence and attempts._audit_links(data, **links):
            return True
        if len(seen) == len(reviews):
            break
    return False


def _base_cancel_capability_ids(connection, epoch, plan_id, attempt_id, generation) -> list[str]:
    """Exact pre-Build-38 full-scan reference for capability matching inside attempts.cancel_attempt."""
    capability_ids = []
    for cid, secret_hash, raw in connection.execute(
        "SELECT capability_id,secret_hash,payload FROM capabilities WHERE epoch=? AND plan_id=? AND role='attempt'",
        (epoch, plan_id),
    ):
        try:
            binding = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if (
            isinstance(binding, dict)
            and binding.get("attempt_id") == attempt_id
            and binding.get("generation") == generation
            and isinstance(secret_hash, str)
            and len(secret_hash) == 64
        ):
            capability_ids.append(cid)
    return capability_ids


def _actual_cancel_capability_ids(connection, epoch, plan_id, attempt_id, generation) -> list[str]:
    capability_ids = []
    with closing(attempts._iter_attempt_cancel_capabilities(connection, epoch, plan_id, attempt_id)) as caps:
        for cid, secret_hash, raw in caps:
            try:
                binding = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if (
                isinstance(binding, dict)
                and binding.get("attempt_id") == attempt_id
                and binding.get("generation") == generation
                and isinstance(secret_hash, str)
                and len(secret_hash) == 64
            ):
                capability_ids.append(cid)
    return capability_ids


class TestEQPAndZeroDisplacementAcrossAnalyzeStates(unittest.TestCase):
    NEW_INDEXES = (
        "idx_events_plan_has_rev_seq",
        "idx_capabilities_attempt_cancel",
    )

    def _assert_all_eqps(self, db: sqlite3.Connection, pid: str, epoch: str, gen: str, orch_hash: str, phase: str) -> None:
        # 1. lifecycle._projection_size_upper_bound -> idx_events_plan_has_rev_seq (2 equality keys, no temp B-tree)
        proj_sql = (
            "SELECT published_at, kind, payload FROM events "
            "WHERE plan_id = ?1 AND (plan_revision IS NOT NULL) = 1 AND plan_revision BETWEEN 1 AND ?2 "
            "ORDER BY sequence DESC LIMIT 100"
        )
        proj_qp = _eqp_lines(db, proj_sql, (pid, 50))
        self.assertTrue(
            any("idx_events_plan_has_rev_seq (plan_id=? AND <expr>=?)" in ln for ln in proj_qp),
            f"{phase} proj_upper_bound: {proj_qp}",
        )
        self.assertFalse(any("SCAN " in ln or "TEMP B-TREE" in ln for ln in proj_qp), f"{phase} proj: {proj_qp}")

        # 2. attempts._review_after_invalidation -> MERGE (UNION ALL) of bad_json + review_ref
        rev_sql = (
            f"SELECT sequence, payload FROM events WHERE plan_id=? AND {schema.EVENTS_BAD_JSON_EXPR} = 1 "
            f"UNION ALL "
            f"SELECT sequence, payload FROM events WHERE plan_id=? AND {schema.EVENTS_REVIEW_REF_EXPR} = 1 "
            f"ORDER BY sequence"
        )
        rev_qp = _eqp_lines(db, rev_sql, (pid, pid))
        rev_txt = "\n".join(rev_qp)
        self.assertIn("MERGE (UNION ALL)", rev_txt, f"{phase} rev_prov: {rev_qp}")
        self.assertIn("idx_events_plan_bad_json", rev_txt, f"{phase} rev_prov: {rev_qp}")
        self.assertIn("idx_events_plan_review_ref", rev_txt, f"{phase} rev_prov: {rev_qp}")
        self.assertNotIn("SCAN ", rev_txt, f"{phase} rev_prov: {rev_qp}")
        self.assertNotIn("TEMP B-TREE", rev_txt, f"{phase} rev_prov: {rev_qp}")

        # 3. attempts.cancel_attempt -> MERGE (UNION ALL) on idx_capabilities_attempt_cancel (zero temp B-tree)
        cancel_sql = (
            "SELECT rowid, 0, capability_id, secret_hash, payload FROM capabilities "
            f"WHERE epoch=? AND plan_id=? AND role='attempt' AND ({schema.CAPABILITIES_ATTEMPT_CANCEL_EXPR})=? "
            "UNION ALL "
            "SELECT rowid, 1, NULL, NULL, NULL FROM capabilities "
            f"WHERE epoch=? AND plan_id=? AND role='attempt' AND ({schema.CAPABILITIES_ATTEMPT_CANCEL_EXPR}) IS NULL "
            "ORDER BY 1"
        )
        cancel_qp = _eqp_lines(db, cancel_sql, (epoch, pid, "att-0", epoch, pid))
        cancel_txt = "\n".join(cancel_qp)
        self.assertIn("MERGE (UNION ALL)", cancel_txt, f"{phase} cancel: {cancel_qp}")
        self.assertNotIn("SCAN ", cancel_txt, f"{phase} cancel: {cancel_qp}")
        self.assertNotIn("TEMP B-TREE", cancel_txt, f"{phase} cancel: {cancel_qp}")
        search_lines = [ln for ln in cancel_qp if "SEARCH " in ln]
        self.assertEqual(len(search_lines), 2, f"{phase} cancel: {cancel_qp}")
        for ln in search_lines:
            self.assertIn("idx_capabilities_attempt_cancel (epoch=? AND plan_id=? AND <expr>=?)", ln, f"{phase}: {ln}")

        # 3b. Non-ASCII attempt_id single IS NULL probe arm
        cancel_null_sql = (
            "SELECT 1 FROM capabilities "
            f"WHERE epoch=? AND plan_id=? AND role='attempt' AND ({schema.CAPABILITIES_ATTEMPT_CANCEL_EXPR}) IS NULL "
            "LIMIT 1"
        )
        cancel_null_qp = _eqp_lines(db, cancel_null_sql, (epoch, pid))
        self.assertTrue(
            any("idx_capabilities_attempt_cancel (epoch=? AND plan_id=? AND <expr>=?)" in ln for ln in cancel_null_qp),
            f"{phase} cancel_null: {cancel_null_qp}",
        )
        self.assertFalse(any("TEMP B-TREE" in ln for ln in cancel_null_qp), f"{phase} cancel_null: {cancel_null_qp}")

        # 3c. Base fallback query still selects idx_capabilities_lookup (exact base scan order)
        cancel_base_qp = _eqp_lines(db, attempts._BASE_CANCEL_CAPS_SQL, (epoch, pid))
        self.assertTrue(
            any("idx_capabilities_lookup" in ln for ln in cancel_base_qp),
            f"{phase} cancel_base: {cancel_base_qp}",
        )

        # 4. Zero displacement of existing events, capabilities, and attempts indexes!
        existing_cases = (
            ("events_top40", "idx_events_plan",
             "SELECT plan_id,sequence,kind,published_at,payload FROM events WHERE plan_id=? ORDER BY sequence DESC LIMIT 40",
             (pid,)),
            ("events_lifecycle", "idx_events_lifecycle",
             "SELECT kind FROM events WHERE plan_id=? AND kind IN ('archive_plan', 'restore_plan') ORDER BY sequence DESC LIMIT 1",
             (pid,)),
            ("events_kind_seq", "idx_events_plan_kind_seq",
             "SELECT sequence,payload FROM events WHERE plan_id=? AND kind='invalidate_result' ORDER BY sequence",
             (pid,)),
            ("cap_lookup_orch", "idx_capabilities_lookup",
             "SELECT revoked, valid_until FROM capabilities WHERE plan_id=? AND role='orchestrator' AND secret_hash=? AND epoch=?",
             (pid, orch_hash, epoch)),
            ("cap_lookup_att", "idx_capabilities_lookup",
             "SELECT revoked,valid_until,payload FROM capabilities WHERE epoch=? AND plan_id=? AND role='attempt' AND secret_hash=?",
             (epoch, pid, "0" * 64)),
            ("cap_active_orch", "idx_capabilities_active_orch",
             "SELECT payload FROM capabilities WHERE plan_id=? AND role='orchestrator' AND revoked=0 ORDER BY rowid DESC LIMIT 1",
             (pid,)),
            ("cap_active_attempt", "idx_capabilities_active_attempt",
             "SELECT COUNT(*) FROM capabilities WHERE epoch=? AND plan_id=? AND role='attempt' AND revoked=0 "
             "AND valid_until IS NULL AND json_valid(payload) AND json_extract(payload,'$.attempt_id')=? "
             "AND json_extract(payload,'$.generation')=?",
             (epoch, pid, "att-0", gen)),
            ("attempts_live", "idx_attempts_live_plan",
             f"SELECT step_id, state FROM attempts WHERE plan_id=? AND state IN ({plans._LIVE_SQL})",
             (pid,)),
            ("attempts_step_history", "idx_attempts_step_history",
             "SELECT EXISTS(SELECT 1 FROM attempts WHERE plan_id=?1 AND step_id=?2 AND state='accepted')",
             (pid, "a")),
        )
        for label, expected_idx, sql, params in existing_cases:
            with self.subTest(phase=phase, label=label):
                qp = _eqp_lines(db, sql, params)
                self.assertTrue(
                    any(expected_idx in ln for ln in qp),
                    f"{phase} {label} displaced {expected_idx}: {qp}",
                )

        # Measurement ordered attempt scan keeps idx_attempts_meas_order with zero temp B-tree.
        captured: list[str] = []
        db.set_trace_callback(captured.append)
        try:
            measurement_lifecycle._attempt_rows(db, [pid]).close()
        finally:
            db.set_trace_callback(None)
        meas_qp = _eqp_lines(db, captured[-1])
        self.assertTrue(any("idx_attempts_meas_order" in ln for ln in meas_qp), f"{phase} meas: {meas_qp}")
        self.assertFalse(any("TEMP B-TREE" in ln for ln in meas_qp), f"{phase} meas: {meas_qp}")

    def test_eqp_pre_analyze_post_analyze_and_upgraded_with_growth(self):
        nonunique_names = {name for name, _ in schema.NONUNIQUE_INDEX_STATEMENTS}
        for name in self.NEW_INDEXES:
            self.assertIn(name, nonunique_names)
        self.assertNotIn("idx_attempts_plan_started", nonunique_names)

        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "planning.sqlite"
            clock = FakeClock()
            with make_service() as f:
                p = f.create(steps=(make_step("a"), make_step("b")))
                pid = p.current_metadata.plan_id
                p2 = f.create(steps=(make_step("a"), make_step("b")), creation_id="eqp-p2")
                p3 = f.create(steps=(make_step("a"), make_step("b")), creation_id="eqp-p3")
                epoch = f.store.installation_epoch()
                gen = p.current_metadata.generation
                orch_hash = ownership.hash_token(p.private.orchestrator_token)
                ts = f.clock().isoformat()

                def seed_bulk(db: sqlite3.Connection, n_act: int, n_caps: int, offset: int = 0) -> None:
                    db.executemany(
                        "INSERT INTO events(plan_id,plan_revision,kind,actor,origin_worker,relay,published_at,payload) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        [(pid, offset + i + 2, "revise_plan", "owner", None, None, ts, '{"summary":"rev"}')
                         for i in range(10)]
                        + [(pid, None, "report_activity", "w", "w", None, ts, '{"attempt_id":"x"}')
                           for _ in range(n_act)],
                    )
                    db.executemany(
                        "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        [(f"cap-{offset}-{i}", epoch, pid, "attempt", f"{offset + i:064x}", None, 0 if i == 0 else 1,
                          json.dumps({"attempt_id": f"att-{offset + i}", "generation": gen}, sort_keys=True))
                         for i in range(n_caps)],
                    )
                    for other_pid in (pid, p2.current_metadata.plan_id, p3.current_metadata.plan_id):
                        db.executemany(
                            "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,started_at,payload) "
                            "VALUES(?,?,?,'w',?,1,'v1',?,'{}')",
                            [(other_pid, f"att-{offset}-{i}", "a" if i % 2 == 0 else "b",
                              "active" if (offset == 0 and i == 0) else "released", ts)
                             for i in range(min(n_caps, 200))],
                        )

                f.store.write(lambda db: seed_bulk(db, 5_000, 1_000, 0))
                f.store.read(lambda db: self._assert_all_eqps(db, pid, epoch, gen, orch_hash, "pre-analyze"))
                f.store.write(lambda db: db.execute("ANALYZE"))
                f.store.read(lambda db: self._assert_all_eqps(db, pid, epoch, gen, orch_hash, "post-analyze"))

            # Upgraded-with-growth scenario: analyze on tiny DB (10 rows) without new indexes, grow to 20k events + 3k caps,
            # then upgrade via Store(ensure_indexes) and verify ALL EQPs deterministically pick the new indexes!
            with Store(db_path, clock, host_id="h1") as store:
                ep = store.installation_epoch()
                ts = clock().isoformat()

                def init_tiny(db: sqlite3.Connection):
                    for k in range(3):
                        db.execute("INSERT INTO plans VALUES(?,?,5,'running','T',1,?,?,?)", (f"p{k}", f"g{k}", ts, ts, "{}"))
                        db.execute("INSERT INTO steps VALUES(?,'a','A','in-progress','v1','{}')", (f"p{k}",))
                        db.execute("INSERT INTO steps VALUES(?,'b','B','pending','v1','{}')", (f"p{k}",))
                        db.executemany(
                            "INSERT INTO attempts VALUES(?,?,?,'w',?,1,'v1',?,NULL,'{}')",
                            [(f"p{k}", f"att-{k}-{i}", "a" if i % 2 == 0 else "b",
                              "active" if i == 0 else "released", ts)
                             for i in range(40)],
                        )
                    db.execute(
                        "INSERT INTO capabilities VALUES('orch-0',?,'p0','orchestrator',?,NULL,0,'{\"actor\":\"owner\"}')",
                        (ep, "b" * 64),
                    )
                    db.executemany(
                        "INSERT INTO events(plan_id,plan_revision,kind,actor,origin_worker,relay,published_at,payload) "
                        "VALUES('p0',?,'report_activity','w','w',NULL,?,'{\"ok\":true}')",
                        [(1, ts), (2, ts)] + [(None, ts)] * 8,
                    )
                    db.executemany(
                        "INSERT INTO capabilities VALUES(?,?,'p0','attempt',?,NULL,1,?)",
                        [(f"tiny-cap-{i}", ep, f"{i:064x}", json.dumps({"attempt_id": f"att-{i}", "generation": "g0"}))
                         for i in range(5)],
                    )

                store.write(init_tiny)

            # Drop new indexes, ANALYZE on tiny state, then grow table massively without re-analyzing.
            with closing(sqlite3.connect(db_path)) as raw:
                for name in self.NEW_INDEXES:
                    raw.execute(f"DROP INDEX IF EXISTS {name}")
                raw.execute("ANALYZE")
                raw.executemany(
                    "INSERT INTO events(plan_id,plan_revision,kind,actor,origin_worker,relay,published_at,payload) "
                    "VALUES('p0',NULL,'report_activity','w','w',NULL,?,'{\"ok\":true}')",
                    [(ts,)] * 20_000,
                )
                raw.executemany(
                    "INSERT INTO capabilities VALUES(?,?,'p0','attempt',?,NULL,1,?)",
                    [(f"grown-cap-{i}", ep, f"{100 + i:064x}",
                      json.dumps({"attempt_id": f"att-{100 + i}", "generation": "g0"}))
                     for i in range(3_000)],
                )
                raw.commit()
                raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            with Store(db_path, clock, host_id="h1") as upgraded:
                upgraded.read(lambda db: self._assert_all_eqps(db, "p0", ep, "g0", "b" * 64, "upgraded-with-growth"))


class TestEnsureIndexesAnalyzedSafety(unittest.TestCase):
    def test_non_analyzed_and_steady_state_reopens_execute_zero_ddl_analyze_and_data_version(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "planning.sqlite"
            clock = FakeClock()
            with Store(db_path, clock, host_id="h1") as store:
                ts = clock().isoformat()
                ep = store.installation_epoch()
                store.write(lambda db: (
                    db.execute("INSERT INTO plans VALUES('p1','g1',1,'planning','T',1,?,?,?)", (ts, ts, "{}")),
                    db.execute("INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                               "VALUES('p1',1,'create_plan','o',?,'{}')", (ts,)),
                    db.execute("INSERT INTO capabilities VALUES('c1',?,'p1','attempt',?,NULL,0,?)",
                               (ep, "a" * 64, '{"attempt_id":"a1","generation":"g1"}')),
                ))
            # Note: `imports`, `holds`, `reviews`, `checkpoints`, `attempts` remain EMPTY while `plans`, `events`, `capabilities` are POPULATED.

            # 1) Non-analyzed store: drop new indexes, upgrade via ensure_indexes -> 0 ANALYZE, creates missing indexes.
            with closing(sqlite3.connect(db_path)) as raw:
                raw.execute("DROP INDEX IF EXISTS idx_events_plan_has_rev_seq")
                raw.execute("DROP INDEX IF EXISTS idx_capabilities_attempt_cancel")
                raw.commit()
                raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            with closing(sqlite3.connect(db_path, isolation_level=None)) as raw, \
                    closing(sqlite3.connect(db_path, isolation_level=None)) as peer:
                trace: list[str] = []
                raw.set_trace_callback(trace.append)
                created = schema.ensure_indexes(raw)
                raw.set_trace_callback(None)
                self.assertEqual(set(created), {"idx_events_plan_has_rev_seq", "idx_capabilities_attempt_cancel"})
                self.assertFalse(any("ANALYZE" in s.upper() for s in trace), trace)
                self.assertEqual(
                    raw.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_stat1'").fetchone(),
                    None,
                )

                # Steady-state non-analyzed ensure_indexes -> 0 CREATE INDEX, 0 ANALYZE, 0 data_version increment.
                dv_before = peer.execute("PRAGMA data_version").fetchone()[0]
                trace.clear()
                raw.set_trace_callback(trace.append)
                self.assertEqual(schema.ensure_indexes(raw), ())
                raw.set_trace_callback(None)
                dv_after = peer.execute("PRAGMA data_version").fetchone()[0]
                self.assertEqual(dv_after, dv_before)
                self.assertFalse(any("CREATE INDEX" in s.upper() or "ANALYZE" in s.upper() for s in trace), trace)

            # Full Store reopen on non-analyzed store -> 0 data_version increment.
            with closing(sqlite3.connect(db_path, isolation_level=None)) as peer:
                dv_before = peer.execute("PRAGMA data_version").fetchone()[0]
                with Store(db_path, clock, host_id="h1"):
                    pass
                self.assertEqual(peer.execute("PRAGMA data_version").fetchone()[0], dv_before)

            # 2) Analyzed store: run ANALYZE (with BOTH empty and populated tables!).
            with closing(sqlite3.connect(db_path)) as raw:
                raw.execute("ANALYZE")
                raw.commit()
                raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            # Steady-state analyzed reopen -> 0 CREATE INDEX, 0 ANALYZE, 0 data_version increment!
            with closing(sqlite3.connect(db_path, isolation_level=None)) as raw, \
                    closing(sqlite3.connect(db_path, isolation_level=None)) as peer:
                dv_before = peer.execute("PRAGMA data_version").fetchone()[0]
                trace = []
                raw.set_trace_callback(trace.append)
                self.assertEqual(schema.ensure_indexes(raw), ())
                raw.set_trace_callback(None)
                self.assertEqual(peer.execute("PRAGMA data_version").fetchone()[0], dv_before)
                self.assertFalse(any("CREATE INDEX" in s.upper() or "ANALYZE" in s.upper() for s in trace), trace)

                # Full Store reopen on analyzed store -> 0 data_version increment!
                with Store(db_path, clock, host_id="h1"):
                    pass
                self.assertEqual(peer.execute("PRAGMA data_version").fetchone()[0], dv_before)

            # 3) Analyzed store upgrade with MULTIPLE missing indexes on SAME table `events` + 1 on `capabilities`:
            #    must run deduplicated `ANALYZE "events"` (once!) and `ANALYZE "capabilities"` (once!) in the same tx.
            with closing(sqlite3.connect(db_path)) as raw:
                raw.execute("DROP INDEX IF EXISTS idx_events_plan_has_rev_seq")
                raw.execute("DROP INDEX IF EXISTS idx_events_plan_bad_json")
                raw.execute("DROP INDEX IF EXISTS idx_capabilities_attempt_cancel")
                raw.commit()
                raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            with closing(sqlite3.connect(db_path, isolation_level=None)) as raw, \
                    closing(sqlite3.connect(db_path, isolation_level=None)) as peer:
                trace = []
                raw.set_trace_callback(trace.append)
                created = schema.ensure_indexes(raw)
                raw.set_trace_callback(None)
                self.assertEqual(
                    set(created),
                    {"idx_events_plan_has_rev_seq", "idx_events_plan_bad_json", "idx_capabilities_attempt_cancel"},
                )
                analyze_stmts = [s.strip() for s in trace if s.strip().upper().startswith("ANALYZE")]
                self.assertEqual(analyze_stmts, ['ANALYZE "capabilities"', 'ANALYZE "events"'])

                # Next steady-state call executes 0 ANALYZE, 0 CREATE INDEX, 0 data_version increment.
                dv_before = peer.execute("PRAGMA data_version").fetchone()[0]
                trace.clear()
                raw.set_trace_callback(trace.append)
                self.assertEqual(schema.ensure_indexes(raw), ())
                raw.set_trace_callback(None)
                self.assertEqual(peer.execute("PRAGMA data_version").fetchone()[0], dv_before)
                self.assertFalse(any("CREATE INDEX" in s.upper() or "ANALYZE" in s.upper() for s in trace), trace)

            # 4) Non-empty analyzed table missing sqlite_stat1 row for an expected NON-PARTIAL index (missing == ()):
            #    must re-analyze that table ONCE, while empty analyzed tables are strictly skipped!
            with closing(sqlite3.connect(db_path)) as raw:
                raw.execute("DELETE FROM sqlite_stat1 WHERE tbl='events' AND idx='idx_events_plan_kind_published'")
                # Ensure an empty table (`attempts`) has a partial-index stat1 row yet zero table rows.
                self.assertEqual(raw.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 0)
                raw.commit()

            with closing(sqlite3.connect(db_path, isolation_level=None)) as raw, \
                    closing(sqlite3.connect(db_path, isolation_level=None)) as peer:
                trace = []
                raw.set_trace_callback(trace.append)
                self.assertEqual(schema.ensure_indexes(raw), ())
                raw.set_trace_callback(None)
                analyze_stmts = [s.strip() for s in trace if s.strip().upper().startswith("ANALYZE")]
                self.assertEqual(analyze_stmts, ['ANALYZE "events"'])

                # Subsequent reopen is steady-state: 0 ANALYZE, 0 data_version increment.
                dv_before = peer.execute("PRAGMA data_version").fetchone()[0]
                trace.clear()
                raw.set_trace_callback(trace.append)
                self.assertEqual(schema.ensure_indexes(raw), ())
                raw.set_trace_callback(None)
                self.assertEqual(peer.execute("PRAGMA data_version").fetchone()[0], dv_before)
                self.assertFalse(any("ANALYZE" in s.upper() for s in trace), trace)

            # 5) Analyzed store with ALL tables empty (except installation):
            #    upgrading missing indexes on empty tables skips ANALYZE, and steady-state reopens are write-free!
            db_empty_path = Path(tmp) / "empty-analyzed.sqlite"
            with Store(db_empty_path, clock, host_id="h1"):
                pass
            with closing(sqlite3.connect(db_empty_path)) as raw:
                raw.execute("DROP INDEX IF EXISTS idx_events_plan_has_rev_seq")
                raw.execute("DROP INDEX IF EXISTS idx_capabilities_attempt_cancel")
                raw.execute("ANALYZE")
                raw.commit()
                raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            with closing(sqlite3.connect(db_empty_path, isolation_level=None)) as raw, \
                    closing(sqlite3.connect(db_empty_path, isolation_level=None)) as peer:
                trace = []
                raw.set_trace_callback(trace.append)
                created = schema.ensure_indexes(raw)
                raw.set_trace_callback(None)
                self.assertEqual(set(created), {"idx_events_plan_has_rev_seq", "idx_capabilities_attempt_cancel"})
                self.assertFalse(any("ANALYZE" in s.upper() for s in trace), trace)

                dv_before = peer.execute("PRAGMA data_version").fetchone()[0]
                trace.clear()
                raw.set_trace_callback(trace.append)
                self.assertEqual(schema.ensure_indexes(raw), ())
                raw.set_trace_callback(None)
                self.assertEqual(peer.execute("PRAGMA data_version").fetchone()[0], dv_before)
                self.assertFalse(any("CREATE INDEX" in s.upper() or "ANALYZE" in s.upper() for s in trace), trace)

                with Store(db_empty_path, clock, host_id="h1"):
                    pass
                self.assertEqual(peer.execute("PRAGMA data_version").fetchone()[0], dv_before)

    def test_ensure_indexes_upgrade_atomic_rollback_and_hostile_rows_integrity(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "hostile.sqlite"
            clock = FakeClock()
            with Store(db_path, clock, host_id="h1") as store:
                ep = store.installation_epoch()
                ts = clock().isoformat()

                def seed_hostile(db: sqlite3.Connection):
                    db.execute("INSERT INTO plans VALUES('p1','g1',2,'planning','T',1,?,?,?)", (ts, ts, "{}"))
                    for rev, payload in (
                        (None, "{broken"),
                        (1, '{"ok":true}'),
                        ("text-rev", "text"),
                        (b"\xff\x00", b"\xff\xfe"),
                        (0, '{"n":' + "9" * 4301 + "}"),
                    ):
                        db.execute(
                            "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                            "VALUES('p1',?,'note','a',?,?)",
                            (rev, ts, payload),
                        )
                    db.execute(
                        "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                        "VALUES('p1',CAST(X'FF' AS TEXT),'note','a',CAST(X'FF' AS TEXT),CAST(X'FF' AS TEXT))"
                    )
                    for idx, (cid, sh, pl) in enumerate((
                        ("cap-bad-json", "a" * 64, "{broken"),
                        ("cap-null-sh", None, '{"attempt_id":"a1","generation":"g1"}'),
                        ("cap-blob-pl", "a" * 64, b"\xff\xfe\x00"),
                        ("cap-int-sh", 12345, '{"attempt_id":"a1"}'),
                        ("cap-4301", "a" * 64, '{"attempt_id":"a1","n":' + "9" * 4301 + "}"),
                        ("cap-nul", "a" * 64, '{"attempt_id":"a1"}\x00junk'),
                    )):
                        db.execute(
                            "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                            "VALUES(?,?, 'p1', 'attempt', ?, NULL, 0, ?)",
                            (cid, ep, sh, pl),
                        )
                    db.execute(
                        "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                        "VALUES(CAST(X'FF' AS TEXT),?,'p1','attempt',CAST(X'FF' AS TEXT),NULL,0,CAST(X'FF' AS TEXT))",
                        (ep,),
                    )

                store.write(seed_hostile)

            with closing(sqlite3.connect(db_path)) as raw:
                raw.execute("DROP INDEX IF EXISTS idx_events_plan_has_rev_seq")
                raw.execute("DROP INDEX IF EXISTS idx_capabilities_attempt_cancel")
                raw.execute("ANALYZE")
                raw.commit()
                raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            # Mid-upgrade failure rolls back BOTH CREATE INDEX and ANALYZE atomically.
            broken = (
                next(item for item in schema.NONUNIQUE_INDEX_STATEMENTS if item[0] == "idx_events_plan_has_rev_seq"),
                ("idx_broken_b38", "CREATE INDEX idx_broken_b38 ON nonexistent_table (col)"),
            )
            with closing(sqlite3.connect(db_path, isolation_level=None)) as raw:
                with mock.patch.object(schema, "NONUNIQUE_INDEX_STATEMENTS", broken):
                    with self.assertRaises(sqlite3.OperationalError):
                        schema.ensure_indexes(raw)
                existing = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                self.assertNotIn("idx_events_plan_has_rev_seq", existing)

            # A default sqlite3 connection doesn't implicitly begin on DDL.
            # Refuse ANALYZE *after* both CREATEs and verify the retry from a new connection.
            expected = {"idx_events_plan_has_rev_seq", "idx_capabilities_attempt_cancel"}
            with closing(sqlite3.connect(db_path)) as raw:
                stats = raw.execute("SELECT * FROM sqlite_stat1 ORDER BY tbl, idx").fetchall()
                raw.set_authorizer(lambda action, *_: (
                    sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_ANALYZE else sqlite3.SQLITE_OK
                ))
                with self.assertRaises(sqlite3.DatabaseError):
                    schema.ensure_indexes(raw)
                self.assertFalse(raw.in_transaction)
            with closing(sqlite3.connect(db_path)) as raw:
                existing = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                self.assertFalse(expected & existing)
                self.assertEqual(raw.execute("SELECT * FROM sqlite_stat1 ORDER BY tbl, idx").fetchall(), stats)
                self.assertEqual(set(schema.ensure_indexes(raw)), expected)
                self.assertFalse(raw.in_transaction)
                self.assertTrue(expected <= {r[0] for r in raw.execute("SELECT idx FROM sqlite_stat1")})

            # Successful upgrade over hostile rows + subsequent DML preserves integrity_check == ok.
            with Store(db_path, clock, host_id="h1") as upgraded:
                def verify_dml(db: sqlite3.Connection):
                    existing = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                    self.assertIn("idx_events_plan_has_rev_seq", existing)
                    self.assertIn("idx_capabilities_attempt_cancel", existing)
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                    db.execute("UPDATE events SET plan_revision = 99 WHERE plan_id = 'p1' AND plan_revision IS NULL")
                    db.execute("UPDATE capabilities SET payload = '{still-bad' WHERE capability_id = 'cap-bad-json'")
                    db.execute("DELETE FROM capabilities WHERE capability_id = 'cap-blob-pl'")
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

                upgraded.write(verify_dml)


class TestLifecycleProjectionUpperBoundParity(unittest.TestCase):
    def test_projection_size_upper_bound_differential_parity_including_corrupt_and_boundary_revisions(self):
        with make_service() as f:
            p = f.create(steps=(make_step("a"), make_step("b", ("a",))))
            pid = p.current_metadata.plan_id
            ts = f.clock().isoformat()

            def seed_mixed_revisions(db: sqlite3.Connection):
                rows = [
                    (pid, None, "report_activity", "w", ts, '{"ok":true}'),
                    (pid, 0, "revise_plan", "o", ts, '{"summary":"zero rev"}'),
                    (pid, -5, "revise_plan", "o", ts, '{"summary":"neg rev"}'),
                    (pid, 1.5, "revise_plan", "o", ts, '{"summary":"float rev"}'),
                    (pid, "5", "revise_plan", "o", ts, '{"summary":"text rev"}'),
                    (pid, b"\x00\xff", "revise_plan", "o", ts, b"\x80\xff"),
                ]
                for rev in range(2, 135):
                    rows.append((pid, rev, "revise_plan", "o", ts, json.dumps({"summary": f"rev-{rev}-café"}, ensure_ascii=False)))
                    rows.append((pid, None, "report_activity", "w", ts, '{"attempt_id":"a1"}'))
                db.executemany(
                    "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) VALUES(?,?,?,?,?,?)",
                    rows,
                )
                # Invalid UTF-8 bytes stored as TEXT in published_at, kind, payload, and plan_revision.
                db.execute(
                    "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                    "VALUES(?, 140, CAST(X'FF' AS TEXT), 'o', CAST(X'FE' AS TEXT), CAST(X'FD' AS TEXT))",
                    (pid,),
                )
                db.execute(
                    "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                    "VALUES(?, CAST(X'FF' AS TEXT), 'revise_plan', 'o', ?, '{}')",
                    (pid, ts),
                )

            f.store.write(seed_mixed_revisions)

            def check_revisions(db: sqlite3.Connection):
                epoch, _, restore_cutoff = lifecycle._installation_state(db)
                plan = plans._load_plan(db, pid)
                actor, _ = lifecycle.current_ownership(db, pid)
                for rev in (0, 1, 2, 50, 120, 140, 200):
                    with self.subTest(revision=rev):
                        actual = lifecycle._projection_size_upper_bound(
                            db, plan, rev, epoch, restore_cutoff, actor, "http://127.0.0.1:8790",
                        )
                        expected = _base_projection_size_upper_bound(
                            db, plan, rev, epoch, restore_cutoff, actor, "http://127.0.0.1:8790",
                        )
                        self.assertEqual(actual, expected)

            f.store.read(check_revisions)
            f.store.write(lambda db: db.execute("ANALYZE"))
            f.store.read(check_revisions)

    def test_projection_upper_bound_unindexed_memory_table_and_e2e_manage_plan(self):
        with make_service() as f:
            p = f.create(steps=(make_step("a"),))
            pid = p.current_metadata.plan_id
            ts = f.clock().isoformat()
            f.store.write(lambda db: db.executemany(
                "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                "VALUES(?,NULL,'report_activity','w',?,'{\"ok\":true}')",
                [(pid, ts)] * 500,
            ))
            target = {
                "plan_id": pid,
                "epoch": f.store.installation_epoch(),
                "generation": p.current_metadata.generation,
                "revision": p.current_metadata.revision,
                "ownership_version": p.current_metadata.ownership_version,
                "key": "lc-e2e-pause",
                "orchestrator_token": p.private.orchestrator_token,
            }
            paused = f.service.manage_plan("pause", target)
            self.assertTrue(paused["ok"])
            self.assertEqual(paused["status"], "stopped")
            resumed = f.service.manage_plan("resume", {**target, "revision": paused["revision"], "key": "lc-e2e-resume"})
            self.assertTrue(resumed["ok"])
            self.assertEqual(resumed["status"], "planning")

            # Also verify exact parity on a bare unindexed :memory: table.
            plan = f.store.read(lambda db: plans._load_plan(db, pid))
            with closing(sqlite3.connect(":memory:")) as mem:
                mem.execute("CREATE TABLE events(sequence INTEGER PRIMARY KEY, plan_id TEXT, plan_revision INTEGER, published_at TEXT, kind TEXT, payload TEXT)")
                mem.execute("CREATE TABLE result_versions(plan_id TEXT, step_id TEXT, result_version TEXT)")
                mem.execute("INSERT INTO events VALUES(1, ?, 1, '2026-01-01T00:00:00Z', 'create_plan', '{}')", (pid,))
                mem.execute("INSERT INTO events VALUES(2, ?, NULL, '2026-01-01T00:00:01Z', 'report_activity', '{}')", (pid,))
                self.assertEqual(
                    lifecycle._projection_size_upper_bound(mem, plan, 2, "ep", None, "owner", "http://x"),
                    _base_projection_size_upper_bound(mem, plan, 2, "ep", None, "owner", "http://x"),
                )


class TestReviewAfterInvalidationParityAndCorruption(unittest.TestCase):
    def _seed_invalidation_context(self, f):
        p = f.create(steps=(make_step("a", review_required=True), make_step("b", ("a",))))
        pid = p.current_metadata.plan_id
        art = ArtifactRef("observation", "obs-a", "v1", None, "Accepted obs")
        res = seed_accepted_result(f, pid, "a", art)
        ev = (Evidence("inv", res.artifact, None, "check-a", "passed", (), ()),)
        f.service.execute(f.command("invalidate_result", {
            "step_id": "a", "result_version": res.result_version, "reason": "re-check", "evidence": ev,
        }, receipt=p))
        inv_seq = f.store.read(lambda db: db.execute(
            "SELECT MAX(sequence) FROM events WHERE plan_id=? AND kind='invalidate_result'", (pid,)
        ).fetchone()[0])

        def get_links(db: sqlite3.Connection):
            plan = plans._load_plan(db, pid)
            artifact, producer_id, definition, reviews_map = attempts._accepted_history(db, plan, "a", res.result_version)
            links = dict(
                step_id="a", attempt_id=producer_id, result_version=res.result_version,
                artifact=artifact, definition=definition,
            )
            return links, reviews_map

        links, reviews_map = f.store.read(get_links)
        return p, pid, res, ev, inv_seq, links, reviews_map

    def _assert_parity(self, db: sqlite3.Connection, pid: str, inv_seq: int, reviews_map: dict, links: dict):
        actual = _capture(lambda: attempts._review_after_invalidation(db, pid, inv_seq, reviews_map, links))
        expected = _capture(lambda: _base_review_after_invalidation(db, pid, inv_seq, reviews_map, links))
        self.assertEqual(actual, expected)
        return actual

    def test_differential_parity_duplicate_keys_escapes_corrupt_blobs_large_and_ordering(self):
        # Test matrix of valid, premature, escaped, duplicate-key, corrupt, and >4300B review mentions.
        cases = (
            ("valid_plain", lambda rid, links: json.dumps({**links, "review_id": rid}), True),
            ("valid_escaped_key", lambda rid, links: '{"\\u0072eview_id":"' + rid + '",' + json.dumps(links)[1:], True),
            ("valid_escaped_val", lambda rid, links: json.dumps(links)[:-1] + ',"review_id":"\\u0072' + rid[1:] + '"}', True),
            ("valid_dup_last_wins", lambda rid, links: '{"review_id":"other","review_id":"' + rid + '",' + json.dumps(links)[1:], True),
            ("dup_first_overridden", lambda rid, links: '{"review_id":"' + rid + '","review_id":"other",' + json.dumps(links)[1:], False),
            ("valid_large_both_arms", lambda rid, links: json.dumps({**links, "review_id": rid, "pad": "p" * 5000}), True),
            ("valid_utf8_blob", lambda rid, links: json.dumps({**links, "review_id": rid}).encode("utf-8"), True),
            ("non_ascii_review_id", lambda rid, links: json.dumps({**links, "review_id": rid}, ensure_ascii=False), True),
            ("bad_json_ignored", lambda rid, links: "{broken-json", False),
            ("non_object_array", lambda rid, links: "[1, 2, 3]", False),
            ("trailing_nul", lambda rid, links: json.dumps({**links, "review_id": rid}) + "\x00junk", False),
            ("invalid_utf8_blob", lambda rid, links: b"\xff\xfe", False),
            ("int_payload", lambda rid, links: 12345, False),
            ("contradictory_links", lambda rid, links: json.dumps({**links, "review_id": rid, "attempt_id": "wrong"}), False),
        )
        for label, build_payload, expected_ok in cases:
            with self.subTest(label=label), make_service() as f:
                _, pid, res, ev, inv_seq, links, base_reviews = self._seed_invalidation_context(f)
                rid = "rev-café" if label == "non_ascii_review_id" else f"r-{label}"
                reviews_map = {**base_reviews, rid: "reviewer-2"}
                raw_links = {
                    "step_id": "a", "attempt_id": res.attempt_id, "result_version": res.result_version,
                    "definition_version": links["definition"]["definition_version"],
                    "definition": links["definition"], "artifact": plans.to_jsonable(res.artifact),
                }
                payload = build_payload(rid, raw_links)
                f.store.write(lambda db, p=payload: db.execute(
                    "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'generic_note','owner','ts',?)",
                    (pid, p),
                ))
                outcome = f.store.read(lambda db: self._assert_parity(db, pid, inv_seq, reviews_map, links))
                self.assertEqual(outcome, ("ok", expected_ok))

        # Premature duplicate-key / escaped-key / cross-kind mention BEFORE inv_seq blocks later valid record_review!
        for label, build_pre in (
            ("premature_dup", lambda rid: f'{{"review_id":"other","review_id":"{rid}"}}'),
            ("premature_escaped", lambda rid: f'{{"\\u0072eview_id":"{rid}"}}'),
            ("premature_blob", lambda rid: json.dumps({"review_id": rid}).encode("utf-8")),
        ):
            with self.subTest(premature=label), make_service() as f:
                p, pid, res, ev, _, links, base_reviews = self._seed_invalidation_context(f)
                rid = f"r-{label}"
                reviews_map = {**base_reviews, rid: "reviewer-2"}
                f.store.write(lambda db, raw=build_pre(rid): db.execute(
                    "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'generic_note','owner','ts',?)",
                    (pid, raw),
                ))
                # Second invalidation AFTER the premature mention.
                f.service.execute(f.command("invalidate_result", {
                    "step_id": "a", "result_version": res.result_version, "reason": "inv2", "evidence": ev,
                }, receipt=p))
                inv2_seq = f.store.read(lambda db: db.execute(
                    "SELECT MAX(sequence) FROM events WHERE plan_id=? AND kind='invalidate_result'", (pid,)
                ).fetchone()[0])
                raw_links = {
                    "step_id": "a", "attempt_id": res.attempt_id, "result_version": res.result_version,
                    "definition_version": links["definition"]["definition_version"],
                    "definition": links["definition"], "artifact": plans.to_jsonable(res.artifact),
                }
                f.store.write(lambda db: db.execute(
                    "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'record_review','owner','ts',?)",
                    (pid, json.dumps({**raw_links, "review_id": rid})),
                ))
                outcome = f.store.read(lambda db: self._assert_parity(db, pid, inv2_seq, reviews_map, links))
                self.assertEqual(outcome, ("ok", False))

    def test_corrupt_utf8_error_precedence_and_early_stopping_parity(self):
        # 1) Corrupt UTF-8 TEXT BEFORE matching post-invalidation review -> OperationalError identically to base.
        with make_service() as f:
            p, pid, res, ev, inv_seq, links, _ = self._seed_invalidation_context(f)
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,published_at,payload) "
                "VALUES(?,'report_activity','w','ts',CAST(X'FF' AS TEXT))",
                (pid,),
            ))
            f.service.execute(f.command("record_review", {
                "step_id": "a", "review": Review("reviewer-2", res.artifact, "passed", (), ev, None),
            }, receipt=p))
            reviews_map = f.store.read(lambda db: attempts._accepted_history(
                db, plans._load_plan(db, pid), "a", res.result_version
            )[3])
            outcome = f.store.read(lambda db: self._assert_parity(db, pid, inv_seq, reviews_map, links))
            self.assertEqual(outcome, ("OperationalError",))

        # 2) Corrupt UTF-8 TEXT AFTER matching post-invalidation review -> lazy early return True!
        with make_service() as f:
            p, pid, res, ev, inv_seq, links, _ = self._seed_invalidation_context(f)
            f.service.execute(f.command("record_review", {
                "step_id": "a", "review": Review("reviewer-2", res.artifact, "passed", (), ev, None),
            }, receipt=p))
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,published_at,payload) "
                "VALUES(?,'report_activity','w','ts',CAST(X'FF' AS TEXT))",
                (pid,),
            ))
            reviews_map = f.store.read(lambda db: attempts._accepted_history(
                db, plans._load_plan(db, pid), "a", res.result_version
            )[3])
            outcome = f.store.read(lambda db: self._assert_parity(db, pid, inv_seq, reviews_map, links))
            self.assertEqual(outcome, ("ok", True))

        # 3) Corrupt UTF-8 TEXT AFTER all reviews have been seen before inv_seq -> early break returns False!
        with make_service() as f:
            _, pid, res, _, inv_seq, links, reviews_map = self._seed_invalidation_context(f)
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,published_at,payload) "
                "VALUES(?,'report_activity','w','ts',CAST(X'FF' AS TEXT))",
                (pid,),
            ))
            outcome = f.store.read(lambda db: self._assert_parity(db, pid, inv_seq, reviews_map, links))
            self.assertEqual(outcome, ("ok", False))

    def test_int_max_str_digits_default_lowered_and_unlimited_parity(self):
        old_limit = sys.get_int_max_str_digits()
        try:
            with make_service() as f:
                _, pid, res, _, inv_seq, links, base_reviews = self._seed_invalidation_context(f)
                rid_4301 = "rev-4301"
                rid_700 = "rev-700"
                raw_links = {
                    "step_id": "a", "attempt_id": res.attempt_id, "result_version": res.result_version,
                    "definition_version": links["definition"]["definition_version"],
                    "definition": links["definition"], "artifact": plans.to_jsonable(res.artifact),
                }
                base_4301 = json.dumps({**raw_links, "review_id": rid_4301})
                raw_4301 = '{"big":' + ("9" * 4301) + "," + base_4301[1:]
                base_700 = json.dumps({**raw_links, "review_id": rid_700})
                raw_700 = '{"big":' + ("9" * 700) + "," + base_700[1:]
                self.assertLess(len(raw_700), schema.EVENTS_BAD_JSON_BYTE_LIMIT)

                f.store.write(lambda db: (
                    db.execute("INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'record_review','o','ts',?)", (pid, raw_4301)),
                    db.execute("INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'record_review','o','ts',?)", (pid, raw_700)),
                ))

                # Default 4300: rid_4301 rejected, rid_700 accepted.
                sys.set_int_max_str_digits(4300)
                self.assertEqual(
                    f.store.read(lambda db: self._assert_parity(db, pid, inv_seq, {rid_4301: "r2"}, links)),
                    ("ok", False),
                )
                self.assertEqual(
                    f.store.read(lambda db: self._assert_parity(db, pid, inv_seq, {rid_700: "r2"}, links)),
                    ("ok", True),
                )

                # Lowered 640: BOTH rid_4301 and rid_700 rejected identically to base!
                sys.set_int_max_str_digits(640)
                self.assertEqual(
                    f.store.read(lambda db: self._assert_parity(db, pid, inv_seq, {rid_700: "r2"}, links)),
                    ("ok", False),
                )

                # Unlimited 0: BOTH rid_4301 and rid_700 accepted identically to base!
                sys.set_int_max_str_digits(0)
                self.assertEqual(
                    f.store.read(lambda db: self._assert_parity(db, pid, inv_seq, {rid_4301: "r2"}, links)),
                    ("ok", True),
                )
        finally:
            sys.set_int_max_str_digits(old_limit)


class TestCancelAttemptParityAndCorruption(unittest.TestCase):
    def _seed_active_attempt(self, f):
        p = f.create(steps=(make_step("a"), make_step("b")))
        pid = p.current_metadata.plan_id
        a = f.assign(p, "a")
        act = f.start(p, a)
        aid = act.committed["attempt_id"]
        epoch = f.store.installation_epoch()
        gen = p.current_metadata.generation
        return p, pid, aid, epoch, gen

    def test_differential_parity_active_revoked_duplicates_escapes_nonascii_nan_blobs_and_order(self):
        with make_service() as f:
            _, pid, aid, epoch, gen = self._seed_active_attempt(f)
            sh = "a" * 64
            nonascii_sh = "é" * 64
            large_safe_pad = "x" * 5000  # >= 4300 bytes, NO 16-digit run -> stays indexed!

            def seed_cases(db: sqlite3.Connection):
                rows = [
                    # Revoked capability for target attempt (must STILL match & stay in order!)
                    ("cap-revoked-target", epoch, pid, "attempt", sh, "2026-01-02T00:00:00Z", 1,
                     json.dumps({"attempt_id": aid, "generation": gen})),
                    # Large >=4300B payload without 16-digit run for another attempt -> must stay indexed (not NULL)!
                    ("cap-large-safe-other", epoch, pid, "attempt", sh, None, 1,
                     json.dumps({"attempt_id": "other-large", "generation": gen, "pad": large_safe_pad})),
                    # Duplicate "attempt_id" key: Python last key matches aid, SQLite first sees "other".
                    ("cap-dup-match", epoch, pid, "attempt", sh, None, 0,
                     f'{{"attempt_id":"other","attempt_id":"{aid}","generation":"{gen}"}}'),
                    # Duplicate "attempt_id" key: SQLite first sees aid, Python last sees "other" -> must NOT match!
                    ("cap-dup-nomatch", epoch, pid, "attempt", sh, None, 0,
                     f'{{"attempt_id":"{aid}","attempt_id":"other","generation":"{gen}"}}'),
                    # \u-escaped key matching aid
                    ("cap-esc-key", epoch, pid, "attempt", sh, None, 0,
                     f'{{"\\u0061ttempt_id":"{aid}","generation":"{gen}"}}'),
                    # Non-ASCII payload matching aid
                    ("cap-utf8-payload", epoch, pid, "attempt", sh, None, 0,
                     json.dumps({"attempt_id": aid, "generation": gen, "note": "café"}, ensure_ascii=False)),
                    # Non-ASCII capability_id + non-ASCII 64-char secret_hash matching aid
                    ("cap-café", epoch, pid, "attempt", nonascii_sh, None, 0,
                     json.dumps({"attempt_id": aid, "generation": gen})),
                    # NaN JSON accepted by Python json.loads, rejected by SQLite json_valid -> matches via IS NULL!
                    ("cap-nan", epoch, pid, "attempt", sh, None, 0,
                     f'{{"attempt_id":"{aid}","generation":"{gen}","x":NaN}}'),
                    # Valid UTF-8 BLOB payload matching aid (json.loads(bytes) succeeds in Python!)
                    ("cap-utf8-blob", epoch, pid, "attempt", sh, None, 0,
                     json.dumps({"attempt_id": aid, "generation": gen}).encode("utf-8")),
                    # Normal ASCII capability AFTER anomalous ones to verify rowid merge order!
                    ("cap-norm-tail", epoch, pid, "attempt", sh, None, 0,
                     json.dumps({"attempt_id": aid, "generation": gen})),
                    # Malformed / non-matching / anomalous rows that must NOT match and must NOT break scan:
                    ("cap-malformed", epoch, pid, "attempt", sh, None, 0, "{broken-json"),
                    ("cap-array", epoch, pid, "attempt", sh, None, 0, '["not","dict"]'),
                    ("cap-nul-trail", epoch, pid, "attempt", sh, None, 0,
                     json.dumps({"attempt_id": aid, "generation": gen}) + "\x00junk"),
                    ("cap-bad-blob", epoch, pid, "attempt", sh, None, 0, b"\xff\xfe"),
                    ("cap-null-sh", epoch, pid, "attempt", None, None, 0,
                     json.dumps({"attempt_id": aid, "generation": gen})),
                    ("cap-short-sh", epoch, pid, "attempt", "short", None, 0,
                     json.dumps({"attempt_id": aid, "generation": gen})),
                    ("cap-int-sh", epoch, pid, "attempt", 12345, None, 0,
                     json.dumps({"attempt_id": aid, "generation": gen})),
                    ("cap-wrong-gen", epoch, pid, "attempt", sh, None, 0,
                     json.dumps({"attempt_id": aid, "generation": "other-gen"})),
                    ("cap-num-01", epoch, pid, "attempt", sh, None, 0,
                     json.dumps({"attempt_id": "01", "generation": gen})),
                    ("cap-int-aid", epoch, pid, "attempt", sh, None, 0,
                     json.dumps({"attempt_id": 123, "generation": gen})),
                    # Non-ASCII attempt_id
                    ("cap-nonascii-aid", epoch, pid, "attempt", sh, None, 0,
                     json.dumps({"attempt_id": "att-café", "generation": gen}, ensure_ascii=False)),
                    # Control-char ASCII attempt_id
                    ("cap-ctrl-aid", epoch, pid, "attempt", sh, None, 0,
                     json.dumps({"attempt_id": "att\n1", "generation": gen})),
                ]
                db.executemany(
                    "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    rows,
                )

            f.store.write(seed_cases)

            def verify_all(db: sqlite3.Connection):
                # Confirm large safe payload (>4300B, no 16-digit run) stays indexed, NOT in IS NULL sentinel bucket!
                expr_val = db.execute(
                    f"SELECT ({schema.CAPABILITIES_ATTEMPT_CANCEL_EXPR}) FROM capabilities WHERE capability_id='cap-large-safe-other'"
                ).fetchone()[0]
                self.assertEqual(expr_val, "other-large")

                for probe in (aid, "other-large", "01", "1", "att-café", "att\n1", "\ud800", "a\x00b", None, 123, "missing"):
                    with self.subTest(probe=probe):
                        actual = _actual_cancel_capability_ids(db, epoch, pid, probe, gen)
                        expected = _base_cancel_capability_ids(db, epoch, pid, probe, gen)
                        self.assertEqual(actual, expected)
                        self.assertEqual(len(actual), len(set(actual)))

                # Confirm all expected anomalous and normal capabilities matched for target attempt.
                orig_cid = db.execute(
                    "SELECT capability_id FROM capabilities WHERE plan_id=? AND role='attempt' AND capability_id NOT LIKE 'cap-%'",
                    (pid,),
                ).fetchone()[0]
                matched = _actual_cancel_capability_ids(db, epoch, pid, aid, gen)
                self.assertEqual(set(matched), {
                    orig_cid,
                    "cap-revoked-target",
                    "cap-dup-match",
                    "cap-esc-key",
                    "cap-utf8-payload",
                    "cap-café",
                    "cap-nan",
                    "cap-utf8-blob",
                    "cap-norm-tail",
                })

            f.store.read(verify_all)

            # Full E2E cancel_attempt revokes EVERY matched capability and leaves unrelated ones active!
            def run_cancel(db: sqlite3.Connection):
                matched = _actual_cancel_capability_ids(db, epoch, pid, aid, gen)
                attempts.cancel_attempt(db, pid, aid, "cancel with mixed capabilities")
                for cid in matched:
                    rev = db.execute("SELECT revoked FROM capabilities WHERE capability_id=?", (cid,)).fetchone()[0]
                    self.assertEqual(rev, 1, f"{cid} was not revoked")
                # Unrelated active capability remains unrevoked.
                self.assertEqual(
                    db.execute("SELECT revoked FROM capabilities WHERE capability_id='cap-dup-nomatch'").fetchone()[0],
                    0,
                )

            f.service._run_write(run_cancel)

    def test_cancel_attempt_succeeds_when_only_revoked_capability_exists_and_nonascii_attempt_id(self):
        # 1) Only an already-revoked capability exists for the attempt -> cancel_attempt succeeds identically to base!
        with make_service() as f:
            _, pid, aid, _, _ = self._seed_active_attempt(f)
            f.store.write(lambda db: db.execute(
                "UPDATE capabilities SET revoked=1 WHERE plan_id=? AND role='attempt'", (pid,)
            ))
            f.service._run_write(lambda db: attempts.cancel_attempt(db, pid, aid, "already revoked cap"))
            state = f.store.read(lambda db: db.execute(
                "SELECT state FROM attempts WHERE plan_id=? AND attempt_id=?", (pid, aid)
            ).fetchone()[0])
            self.assertEqual(state, "released")

        # 2) Non-ASCII attempt_id cancelled E2E via IS NULL arm.
        with make_service() as f:
            _, pid, aid, epoch, gen = self._seed_active_attempt(f)
            nonascii_aid = "att-café-42"

            def swap_to_nonascii(db: sqlite3.Connection):
                db.execute("PRAGMA foreign_keys = OFF")
                db.execute("UPDATE attempts SET attempt_id=? WHERE plan_id=? AND attempt_id=?", (nonascii_aid, pid, aid))
                db.execute("UPDATE resource_uses SET attempt_id=? WHERE plan_id=? AND attempt_id=?", (nonascii_aid, pid, aid))
                db.execute(
                    "UPDATE capabilities SET payload=? WHERE plan_id=? AND role='attempt'",
                    (json.dumps({"attempt_id": nonascii_aid, "generation": gen}, ensure_ascii=False), pid),
                )
                db.execute("PRAGMA foreign_keys = ON")

            f.store.write(swap_to_nonascii)
            f.service._run_write(lambda db: attempts.cancel_attempt(db, pid, nonascii_aid, "cancel non-ascii"))
            row = f.store.read(lambda db: db.execute(
                "SELECT state FROM attempts WHERE plan_id=? AND attempt_id=?", (pid, nonascii_aid)
            ).fetchone())
            self.assertEqual(row[0], "released")
            revoked = f.store.read(lambda db: db.execute(
                "SELECT revoked FROM capabilities WHERE plan_id=? AND role='attempt'", (pid,)
            ).fetchone()[0])
            self.assertEqual(revoked, 1)

    def test_invalid_utf8_in_each_selected_column_fails_identically_and_unrelated_scope_ignored(self):
        # Corrupt UTF-8 TEXT in capability_id, secret_hash, OR payload on an unrelated same-(epoch, plan_id, 'attempt')
        # row MUST raise sqlite3.OperationalError identically to base without mutating the attempt!
        bad_cols = (
            ("capability_id", "CAST(X'FF' AS TEXT)", f"'{'b' * 64}'", "'{\"attempt_id\":\"other\",\"generation\":\"g\"}'"),
            ("secret_hash", "'cap-bad-sh'", "CAST(X'FF' AS TEXT)", "'{\"attempt_id\":\"other\",\"generation\":\"g\"}'"),
            ("payload", "'cap-bad-pl'", f"'{'b' * 64}'", "CAST(X'FF' AS TEXT)"),
        )
        for col, cid_sql, sh_sql, pl_sql in bad_cols:
            with self.subTest(corrupt_col=col), make_service() as f:
                _, pid, aid, epoch, gen = self._seed_active_attempt(f)
                f.store.write(lambda db, c=cid_sql, s=sh_sql, p=pl_sql: db.execute(
                    f"INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                    f"VALUES({c},?,?,'attempt',{s},NULL,1,{p})",
                    (epoch, pid),
                ))
                base_res = f.store.read(lambda db: _capture(lambda: _base_cancel_capability_ids(db, epoch, pid, aid, gen)))
                act_res = f.store.read(lambda db: _capture(lambda: _actual_cancel_capability_ids(db, epoch, pid, aid, gen)))
                self.assertEqual(act_res, base_res)
                self.assertEqual(act_res, ("OperationalError",))
                with self.assertRaises(sqlite3.OperationalError):
                    f.service._run_write(lambda db: attempts.cancel_attempt(db, pid, aid, "must fail"))
                # Attempt state was rolled back and remains active.
                self.assertEqual(
                    f.store.read(lambda db: db.execute(
                        "SELECT state FROM attempts WHERE plan_id=? AND attempt_id=?", (pid, aid)
                    ).fetchone()[0]),
                    "active",
                )

        # Corrupt UTF-8 on a DIFFERENT role ('orchestrator') or DIFFERENT epoch is ignored identically to base!
        with make_service() as f:
            _, pid, aid, epoch, gen = self._seed_active_attempt(f)
            f.store.write(lambda db: (
                db.execute(
                    "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                    "VALUES('bad-orch',?,?,'orchestrator',CAST(X'FF' AS TEXT),NULL,1,CAST(X'FF' AS TEXT))",
                    (epoch, pid),
                ),
                db.execute(
                    "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                    "VALUES('bad-old-ep','old-epoch',?,'attempt',CAST(X'FF' AS TEXT),NULL,1,CAST(X'FF' AS TEXT))",
                    (pid,),
                ),
            ))
            f.service._run_write(lambda db: attempts.cancel_attempt(db, pid, aid, "other scope ignored"))
            self.assertEqual(
                f.store.read(lambda db: db.execute(
                    "SELECT state FROM attempts WHERE plan_id=? AND attempt_id=?", (pid, aid)
                ).fetchone()[0]),
                "released",
            )

    def test_multi_row_malformed_capability_error_precedence_matches_base_in_both_orderings(self):
        # Regression for Round 1 P2 finding: with two malformed capabilities whose rowid order
        # disagrees with idx_capabilities_lookup (secret_hash) order — one invalid UTF-8 capability_id
        # raising OperationalError, one invalid UTF-8 payload containing "blocked" (mapped to
        # DomainError("busy") by Store._write because "locked" in str(exc).lower()) — cancel_attempt
        # MUST raise the exact same exception type and message as the base full-scan query in BOTH
        # opposite orderings, pre- and post-ANALYZE!
        def _capture_exc_detail(fn):
            try:
                fn()
                return ("ok", None, None)
            except DomainError as exc:
                return ("DomainError", exc.code, str(exc))
            except BaseException as exc:
                return (type(exc).__name__, None, str(exc))

        def _base_cancel_via_service(f, pid, aid):
            def run(db):
                plan = plans._load_plan(db, pid)
                epoch = plans._installation_epoch(db)
                _base_cancel_capability_ids(db, epoch, pid, aid, plan.generation)
            return _capture_exc_detail(lambda: f.service._run_write(run))

        orderings = (
            # Case A: rowid 1 has blocked payload (high secret_hash 'z'*64),
            #         rowid 2 has invalid UTF-8 capability_id (low secret_hash '0'*64).
            # Base visits low secret_hash first -> OperationalError (not DomainError("busy")).
            ("blocked_first_rowid_bad_cid_first_hash", "z" * 64, "0" * 64, "OperationalError", None),
            # Case B: rowid 1 has invalid UTF-8 capability_id (high secret_hash 'z'*64),
            #         rowid 2 has blocked payload (low secret_hash '0'*64).
            # Base visits low secret_hash first -> Store._write maps "blocked" OperationalError -> DomainError("busy").
            ("bad_cid_first_rowid_blocked_first_hash", "0" * 64, "z" * 64, "DomainError", "busy"),
        )
        for label, blocked_hash, bad_cid_hash, expected_type, expected_code in orderings:
            for analyze in (False, True):
                with self.subTest(ordering=label, analyze=analyze), make_service() as f:
                    _, pid, aid, epoch, gen = self._seed_active_attempt(f)

                    def seed_pair(db: sqlite3.Connection):
                        if label.startswith("blocked_first"):
                            db.execute(
                                "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                                "VALUES('cap-blocked',?,?,'attempt',?,NULL,1,CAST(X'626C6F636B6564FF' AS TEXT))",
                                (epoch, pid, blocked_hash),
                            )
                            db.execute(
                                "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                                "VALUES(CAST(X'FF' AS TEXT),?,?,'attempt',?,NULL,1,'{\"attempt_id\":\"other\"}')",
                                (epoch, pid, bad_cid_hash),
                            )
                        else:
                            db.execute(
                                "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                                "VALUES(CAST(X'FF' AS TEXT),?,?,'attempt',?,NULL,1,'{\"attempt_id\":\"other\"}')",
                                (epoch, pid, bad_cid_hash),
                            )
                            db.execute(
                                "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                                "VALUES('cap-blocked',?,?,'attempt',?,NULL,1,CAST(X'626C6F636B6564FF' AS TEXT))",
                                (epoch, pid, blocked_hash),
                            )
                        if analyze:
                            db.execute("ANALYZE")

                    f.store.write(seed_pair)

                    # Direct DB-level exception type & exact message parity.
                    base_db = f.store.read(lambda db: _capture_exc_detail(
                        lambda: _base_cancel_capability_ids(db, epoch, pid, aid, gen)
                    ))
                    actual_db = f.store.read(lambda db: _capture_exc_detail(
                        lambda: _actual_cancel_capability_ids(db, epoch, pid, aid, gen)
                    ))
                    self.assertEqual(actual_db, base_db)
                    self.assertEqual(actual_db[0], "OperationalError")

                    # Full Store._write / cancel_attempt exception type, code, and message parity!
                    base_svc = _base_cancel_via_service(f, pid, aid)
                    actual_svc = _capture_exc_detail(
                        lambda: f.service._run_write(lambda db: attempts.cancel_attempt(db, pid, aid, "precedence check"))
                    )
                    self.assertEqual(actual_svc, base_svc)
                    self.assertEqual(actual_svc[0], expected_type)
                    self.assertEqual(actual_svc[1], expected_code)

        # Clean production plan (zero IS NULL rows): fast path runs ONLY the indexed UNION ALL query (0 base fallback scans).
        with make_service() as f:
            _, pid, aid, epoch, gen = self._seed_active_attempt(f)
            f.store.write(lambda db: db.executemany(
                "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                "VALUES(?,?,?,'attempt',?,NULL,1,?)",
                [(f"clean-{i}", epoch, pid, f"{i:064x}", json.dumps({"attempt_id": f"old-{i}", "generation": gen}))
                 for i in range(200)],
            ))
            sql_log: list[str] = []

            def check_fast_path(db: sqlite3.Connection):
                db.set_trace_callback(sql_log.append)
                try:
                    return _actual_cancel_capability_ids(db, epoch, pid, aid, gen)
                finally:
                    db.set_trace_callback(None)

            matched = f.store.read(check_fast_path)
            self.assertEqual(len(matched), 1)
            self.assertEqual(len(sql_log), 1, f"Expected 1 indexed query on clean plan, got {len(sql_log)}: {sql_log}")
            self.assertIn("UNION ALL", sql_log[0])

    def test_int_max_str_digits_4301_and_lowered_limit_parity(self):
        old_limit = sys.get_int_max_str_digits()
        try:
            with make_service() as f:
                _, pid, aid, epoch, gen = self._seed_active_attempt(f)
                sh = "c" * 64
                raw_4301 = f'{{"attempt_id":"{aid}","generation":"{gen}","big":' + ("9" * 4301) + "}"
                raw_700 = f'{{"attempt_id":"{aid}","generation":"{gen}","big":' + ("9" * 700) + "}"
                self.assertLess(len(raw_700), schema.SAFE_JSON_BYTE_LIMIT)

                # Replace original clean capability with ONLY raw_4301 and raw_700 capabilities.
                f.store.write(lambda db: (
                    db.execute("DELETE FROM capabilities WHERE plan_id=? AND role='attempt'", (pid,)),
                    db.execute(
                        "INSERT INTO capabilities VALUES('cap-4301',?,?,'attempt',?,NULL,0,?)",
                        (epoch, pid, sh, raw_4301),
                    ),
                    db.execute(
                        "INSERT INTO capabilities VALUES('cap-700',?,?,'attempt',?,NULL,0,?)",
                        (epoch, pid, sh, raw_700),
                    ),
                ))

                for limit, expected_ids in (
                    (4300, ["cap-700"]),
                    (640, []),
                    (0, ["cap-4301", "cap-700"]),
                ):
                    with self.subTest(int_max_str_digits=limit):
                        sys.set_int_max_str_digits(limit)
                        actual = f.store.read(lambda db: _actual_cancel_capability_ids(db, epoch, pid, aid, gen))
                        expected = f.store.read(lambda db: _base_cancel_capability_ids(db, epoch, pid, aid, gen))
                        self.assertEqual(actual, expected)
                        self.assertEqual(actual, expected_ids)

                # Under limit=640, cancel_attempt fails with DomainError("invalid") (no bound capability), matching base!
                sys.set_int_max_str_digits(640)
                with self.assertRaises(DomainError) as ctx:
                    f.service._run_write(lambda db: attempts.cancel_attempt(db, pid, aid, "lowered digit limit"))
                self.assertEqual(ctx.exception.code, "invalid")
        finally:
            sys.set_int_max_str_digits(old_limit)

    def test_cancel_attempt_capabilities_unindexed_memory_table_compatibility(self):
        with closing(sqlite3.connect(":memory:")) as mem:
            mem.execute(
                "CREATE TABLE capabilities(capability_id TEXT PRIMARY KEY, epoch TEXT, plan_id TEXT, "
                "role TEXT, secret_hash TEXT, valid_until TEXT, revoked INTEGER, payload TEXT)"
            )
            sh = "d" * 64
            mem.execute(
                "INSERT INTO capabilities VALUES('c1','ep','p1','attempt',?,NULL,0,'{\"attempt_id\":\"a1\",\"generation\":\"g1\"}')",
                (sh,),
            )
            mem.execute(
                "INSERT INTO capabilities VALUES('c2','ep','p1','attempt',?,NULL,1,'{\"attempt_id\":\"other\",\"attempt_id\":\"a1\",\"generation\":\"g1\"}')",
                (sh,),
            )
            self.assertEqual(
                _actual_cancel_capability_ids(mem, "ep", "p1", "a1", "g1"),
                _base_cancel_capability_ids(mem, "ep", "p1", "a1", "g1"),
            )
            self.assertEqual(_actual_cancel_capability_ids(mem, "ep", "p1", "a1", "g1"), ["c1", "c2"])


if __name__ == "__main__":
    unittest.main()
