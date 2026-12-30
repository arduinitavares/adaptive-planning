"""Targeted regression tests for SQLite indexes, batch reads, and invalidation/review provenance."""
from __future__ import annotations

import asyncio
import dataclasses
import gc
import json
import sqlite3
import threading
import tracemalloc
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from adaptive_planning import admin, attempts, checkpoints, ownership, plan_tabs, plans, reviews, schema
from adaptive_planning.app import build_app
from adaptive_planning.config import Config
from adaptive_planning.store import GATE_FILENAME, Store, inspect_image
from adaptive_planning.transport import build_mcp
from adaptive_planning.types import (
    ArtifactRef, Checkpoint, DomainError, Evidence, Reassessment, Review, RoadmapStage,
)
from tests.service_fixtures import FakeClock, checkpoint, draft, make_service, step
from tests.test_service_http import call as http_call
from tests.test_service_plans import (
    complete_all_steps, insert_attempt, insert_hold, insert_owned_use, insert_store_hold, set_step_state,
)


def _eqp_text(db: sqlite3.Connection, sql: str, params=()) -> str:
    return "\n".join(row[3] for row in db.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall())


class TestCoreSqliteIndexes(unittest.TestCase):
    EXPECTED_INDEXES = (
        "idx_plans_dup_obj",
        "idx_plans_dup_fallback",
        "idx_plans_tab_cover",
        "idx_restore_attempt_origins_plan_att",
        "idx_capabilities_lookup",
        "idx_capabilities_active_orch",
        "idx_capabilities_attempt_cancel",
        "idx_capabilities_plan_attempt",
        "idx_events_plan_kind_seq",
        "idx_events_plan_has_rev_seq",
        "idx_events_lifecycle",
        "idx_events_plan_history",
        "idx_events_checkpoint_attempt",
        "idx_events_plan_invalidation_id",
        "idx_events_assign_attempt",
        "idx_events_resolve_attempt",
        "idx_reviews_plan_step_attempt",
        "idx_reviews_plan_attempt_step",
        "idx_holds_plan_active",
        "idx_holds_plan_active_source",
        "idx_holds_plan_source",
        "idx_events_host_work_declared_producer",
        "idx_holds_plan",
        "idx_requests_plan",
        "idx_store_hold_reasons_open",
        "idx_steps_unfinished",
        "idx_steps_unfinished_state",
        "idx_steps_plan_state",
        "idx_steps_plan_bad_payload",
        "idx_attempts_live_plan",
        "idx_attempts_fence_cover",
        "idx_attempts_meas_order",
        "idx_attempts_meas_cover",
        "idx_resource_uses_nonreleased_plan",
        "idx_checkpoints_plan_seq",
        "idx_checkpoints_plan_outcome_disp",
        "idx_checkpoints_passed",
        "idx_imports_plan",
        "idx_imports_host_task",
        "idx_result_versions_plan_step",
        "idx_resource_redirects_survivor",
        "idx_absent_host_work_anchor",
        "idx_host_work_declarations_work",
    )

    def test_query_plans_use_targeted_indexes(self):
        with make_service() as f:
            receipt = f.create()
            pid = receipt.current_metadata.plan_id
            epoch = f.store.installation_epoch()
            tok_hash = ownership.hash_token(receipt.private.orchestrator_token)

            def check(db: sqlite3.Connection):
                existing = {
                    row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
                }
                for name in self.EXPECTED_INDEXES:
                    self.assertIn(name, existing)
                self.assertNotIn("idx_events_plan_review_id", existing)
                self.assertNotIn("idx_events_plan_invalid_payload", existing)

                cases = (
                    ("requests", "idx_requests_plan",
                     "SELECT response_payload FROM requests WHERE plan_id = ? ORDER BY rowid LIMIT 1", (pid,)),
                    ("capabilities_lookup", "idx_capabilities_lookup",
                     "SELECT revoked, valid_until FROM capabilities WHERE plan_id = ? AND role = 'orchestrator' "
                     "AND secret_hash = ? AND epoch = ?", (pid, tok_hash, epoch)),
                    ("capabilities_active", "idx_capabilities_active_orch",
                     "SELECT payload FROM capabilities WHERE plan_id = ? AND role = 'orchestrator' AND revoked = 0 "
                     "ORDER BY rowid DESC LIMIT 1", (pid,)),
                    ("capabilities_attempt_cancel", "idx_capabilities_attempt_cancel",
                     "SELECT rowid, 0, capability_id, secret_hash, payload FROM capabilities "
                     f"WHERE epoch = ? AND plan_id = ? AND role = 'attempt' AND ({schema.CAPABILITIES_ATTEMPT_CANCEL_EXPR}) = ? "
                     "UNION ALL "
                     "SELECT rowid, 1, NULL, NULL, NULL FROM capabilities "
                     f"WHERE epoch = ? AND plan_id = ? AND role = 'attempt' AND ({schema.CAPABILITIES_ATTEMPT_CANCEL_EXPR}) IS NULL "
                     "ORDER BY 1", (epoch, pid, "att-1", epoch, pid)),
                    ("is_archived", "idx_events_lifecycle",
                     "SELECT kind FROM events WHERE plan_id = ? AND kind IN ('archive_plan', 'restore_plan') "
                     "ORDER BY sequence DESC LIMIT 1", (pid,)),
                    ("events_plan_has_rev_seq", "idx_events_plan_has_rev_seq",
                     "SELECT published_at, kind, payload FROM events "
                     "WHERE plan_id = ?1 AND (plan_revision IS NOT NULL) = 1 AND plan_revision BETWEEN 1 AND ?2 "
                     "ORDER BY sequence DESC LIMIT 100", (pid, 10)),
                    ("invalidations_count", "idx_events_plan_kind_seq",
                     "SELECT COUNT(*) FROM events WHERE plan_id = ? AND kind = 'invalidate_result'", (pid,)),
                    ("reviews_step_prefix", "idx_reviews_plan_step_attempt",
                     "SELECT review_id FROM reviews WHERE plan_id = ? AND step_id = ?",
                     (pid, "a")),
                    ("reviews_attempt_step", "idx_reviews_plan_attempt_step",
                     "SELECT review_id FROM reviews WHERE plan_id = ? AND attempt_id = ? AND step_id = ?",
                     (pid, "att-1", "a")),
                    ("holds_active", "idx_holds_plan_active",
                     "SELECT hold_id, reason FROM holds WHERE plan_id = ? AND active = 1 ORDER BY rowid", (pid,)),
                    ("store_is_held", "idx_store_hold_reasons_open",
                     "SELECT store_hold OR EXISTS(SELECT 1 FROM store_hold_reasons WHERE resolved = 0) "
                     "FROM installation WHERE id = 1", ()),
                    ("steps_unfinished", "idx_steps_unfinished_state",
                     "SELECT 1 FROM steps WHERE plan_id = ? AND state NOT IN ('complete', 'retired')", (pid,)),
                    ("steps_plan_state_group", "idx_steps_plan_state",
                     "SELECT plan_id, state, COUNT(*) FROM steps WHERE plan_id IN (?) GROUP BY plan_id, state", (pid,)),
                    ("steps_plan_bad_payload", "idx_steps_plan_bad_payload",
                     f"SELECT DISTINCT plan_id FROM steps WHERE plan_id IN (?) AND {schema.STEPS_BAD_PAYLOAD_EXPR} = 1", (pid,)),
                    ("attempts_live", "idx_attempts_live_plan",
                     f"SELECT 1 FROM attempts WHERE plan_id = ? AND state IN ({plans._LIVE_SQL})", (pid,)),
                    ("attempts_fence_cover", "idx_attempts_fence_cover",
                     f"SELECT COUNT(*), COALESCE(MAX(rowid), 0), COALESCE(SUM(version), 0), "
                     f"COALESCE(SUM(length(payload)), 0), COALESCE(SUM(state IN ({plans._LIVE_SQL})), 0), "
                     "COALESCE(SUM(started_at IS NOT NULL), 0) FROM attempts WHERE plan_id = ?", (pid,)),
                    ("attempts_meas_cover", "idx_attempts_meas_cover",
                     "SELECT rowid,plan_id,attempt_id,step_id,assignee,state,definition_version,"
                     f"started_at,stopped_at,{schema.ATTEMPTS_RESULT_VERSION_EXPR} "
                     "FROM attempts WHERE plan_id IN (?) AND typeof(attempt_id) <> 'null'", (pid,)),
                    ("uses_nonreleased", "idx_resource_uses_nonreleased_plan",
                     "SELECT COUNT(*) FROM resource_uses WHERE plan_id = ? AND status != 'released'", (pid,)),
                    ("checkpoints_plan_seq", "idx_checkpoints_plan_seq",
                     "SELECT 1 FROM checkpoints WHERE plan_id = ? AND sequence = ?", (pid, 1)),
                    ("imports_plan", "idx_imports_plan",
                     "SELECT import_id FROM imports WHERE plan_id = ?", (pid,)),
                    ("result_versions_step", "idx_result_versions_plan_step",
                     "SELECT result_version FROM result_versions WHERE plan_id = ? AND step_id = ?", (pid, "a")),
                    ("resource_redirects_survivor", "idx_resource_redirects_survivor",
                     "SELECT retired_id FROM resource_redirects WHERE survivor_id = ?", ("res-1",)),
                )
                for label, expected_idx, sql, params in cases:
                    with self.subTest(label=label):
                        plan_txt = _eqp_text(db, sql, params)
                        self.assertIn(expected_idx, plan_txt, f"{label} did not use {expected_idx}:\n{plan_txt}")

            f.store.read(check)

    def test_existing_v2_store_upgrades_missing_indexes_safely_even_with_malformed_event_json(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "planning.sqlite"
            clock = FakeClock()
            with Store(db_path, clock, host_id="h1") as store:
                store.write(lambda db: db.execute(
                    "INSERT INTO events(plan_id, kind, actor, published_at, payload) "
                    "VALUES(NULL, 'note', 'tester', '2026-01-01T00:00:00Z', '{malformed-json')"
                ))

            # Simulate an older v2 database missing the new non-unique indexes.
            with closing(sqlite3.connect(db_path)) as raw:
                for name in self.EXPECTED_INDEXES:
                    raw.execute(f"DROP INDEX IF EXISTS {name}")
                raw.commit()
                raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            # Admission inspection must NOT mutate the source database.
            before_bytes = db_path.read_bytes()
            metadata = inspect_image(db_path, host_id="h1")
            self.assertEqual(metadata["schema_version"], schema.SCHEMA_VERSION)
            self.assertEqual(db_path.read_bytes(), before_bytes)
            with closing(sqlite3.connect(db_path)) as raw:
                existing_before = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                self.assertNotIn("idx_capabilities_lookup", existing_before)

            # Opening Store on the admitted v2 authority creates all missing indexes idempotently.
            with Store(db_path, clock, host_id="h1") as upgraded:
                existing_after = upgraded.read(
                    lambda db: {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                )
                for name in self.EXPECTED_INDEXES:
                    self.assertIn(name, existing_after)

    def test_ensure_indexes_concurrent_cold_startup_and_atomic_rollback(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "planning.sqlite"
            clock = FakeClock()
            with Store(db_path, clock, host_id="h1") as store:
                expected_epoch = store.installation_epoch()

            # Simulate a pre-existing v2 DB without the new indexes and without a gate file (cold startup).
            with closing(sqlite3.connect(db_path)) as raw:
                for name in self.EXPECTED_INDEXES:
                    raw.execute(f"DROP INDEX IF EXISTS {name}")
                raw.commit()
                raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            gate = db_path.parent / GATE_FILENAME
            if gate.exists():
                gate.unlink()

            # Mid-upgrade failure inside ensure_indexes must roll back atomically leaving zero partial indexes.
            broken_list = schema.NONUNIQUE_INDEX_STATEMENTS[:3] + (
                ("idx_broken_test", "CREATE INDEX idx_broken_test ON nonexistent_table (col)"),
            )
            with closing(sqlite3.connect(db_path, isolation_level=None)) as raw:
                with mock.patch.object(schema, "NONUNIQUE_INDEX_STATEMENTS", broken_list):
                    with self.assertRaises(sqlite3.OperationalError):
                        schema.ensure_indexes(raw)
                remaining = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                for name in self.EXPECTED_INDEXES:
                    self.assertNotIn(name, remaining)

            # Four concurrent cold startups racing on the same unindexed v2 authority must all succeed cleanly.
            workers = 4
            barrier = threading.Barrier(workers)
            epochs: list[str] = []
            errors: list[BaseException] = []
            lock = threading.Lock()

            def open_store():
                try:
                    barrier.wait(timeout=5)
                    with Store(db_path, clock, host_id="h1") as s:
                        ep = s.installation_epoch()
                        present = s.read(
                            lambda db: {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                        )
                        for name in self.EXPECTED_INDEXES:
                            self.assertIn(name, present)
                        with lock:
                            epochs.append(ep)
                except BaseException as exc:
                    with lock:
                        errors.append(exc)

            threads = [threading.Thread(target=open_store) for _ in range(workers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15)
            self.assertEqual(errors, [])
            self.assertEqual(epochs, [expected_epoch] * workers)

            # Once indexed, ensure_indexes executes zero DDL statements.
            ddl_log: list[str] = []
            with closing(sqlite3.connect(db_path, isolation_level=None)) as raw:
                raw.set_trace_callback(ddl_log.append)
                created = schema.ensure_indexes(raw)
                raw.set_trace_callback(None)
            self.assertEqual(created, ())
            self.assertFalse(any("CREATE INDEX" in sql for sql in ddl_log))


class TestDuplicateCandidatesUnicode(unittest.TestCase):
    def test_unicode_and_ascii_whitespace_preserve_exact_strip_semantics_and_order(self):
        with make_service() as f:
            def create_with(creation_id: str, objective: str, workspace_refs: tuple[str, ...], intent: str | None = None):
                return f.service.execute(f.command("create_plan", {
                    "creation_id": creation_id,
                    "draft": dataclasses.replace(draft(), objective=objective, workspace_refs=workspace_refs),
                    "new_plan_intent": intent,
                }))

            # Create plans with NBSP, EM SPACE, IDEOGRAPHIC SPACE, ASCII control whitespace, and completed plan.
            p1 = create_with("u-1", "\u00a0Ship release\u2003", ("ws-a",))
            p2 = create_with("u-2", "\u3000Ship release\x1c", ("ws-a",), "second with unicode ws")
            done = create_with("u-done", "  Ship release  ", ("ws-a",), "will complete")
            complete_all_steps(f.store, done.current_metadata.plan_id)
            create_with("u-disjoint", "\u00a0Ship release\u00a0", ("ws-other",), "disjoint workspace")
            create_with("u-unrelated", "Unrelated objective", ("ws-a",))

            probe = dataclasses.replace(draft(), objective="\t\u2003Ship release\u00a0", workspace_refs=("ws-a",))
            with mock.patch.object(plans, "_load_plan", wraps=plans._load_plan) as load_spy:
                candidates = f.store.read(lambda db: plans._duplicate_candidates(db, probe))
            self.assertEqual(candidates, [p1.current_metadata.plan_id, p2.current_metadata.plan_id])
            # Unrelated and disjoint-workspace plans must never trigger _load_plan.
            self.assertEqual(load_spy.call_count, 3)

            # Distinct objective should touch zero plans via _load_plan.
            unique = dataclasses.replace(draft(), objective="Completely brand new objective", workspace_refs=("ws-a",))
            with mock.patch.object(plans, "_load_plan", wraps=plans._load_plan) as load_spy:
                self.assertEqual(f.store.read(lambda db: plans._duplicate_candidates(db, unique)), [])
                self.assertEqual(load_spy.call_count, 0)

    def test_embedded_nul_with_unicode_whitespace_triggers_python_fallback(self):
        with make_service() as f:
            def create_with(creation_id: str, objective: str, intent: str | None = None):
                return f.service.execute(f.command("create_plan", {
                    "creation_id": creation_id,
                    "draft": dataclasses.replace(draft(), objective=objective, workspace_refs=("ws-nul",)),
                    "new_plan_intent": intent,
                }))

            p_trailing = create_with("nul-1", "ok\x00ok\u2003")
            p_leading = create_with("nul-2", "\u2003ok\x00ok", "second embedded nul")
            create_with("nul-other", "different objective")

            probe = dataclasses.replace(draft(), objective="ok\x00ok", workspace_refs=("ws-nul",))
            candidates = f.store.read(lambda db: plans._duplicate_candidates(db, probe))
            self.assertEqual(candidates, [p_trailing.current_metadata.plan_id, p_leading.current_metadata.plan_id])

    def test_escaped_nul_in_objective_and_workspace_refs_on_nul_truncating_sqlite(self):
        class _NulTruncatingCursor:
            def __init__(self, cursor):
                self._cursor = cursor

            def fetchall(self):
                return [
                    tuple(val.split("\x00", 1)[0] if isinstance(val, str) else val for val in row)
                    for row in self._cursor.fetchall()
                ]

        class _NulTruncatingConn:
            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, params=()):
                cur = self._conn.execute(sql, params)
                if "json_extract(" in sql:
                    return _NulTruncatingCursor(cur)
                return cur

        with make_service() as f:
            def create_with(creation_id: str, objective: str, workspace_refs: tuple[str, ...], intent: str | None = None):
                return f.service.execute(f.command("create_plan", {
                    "creation_id": creation_id,
                    "draft": dataclasses.replace(draft(), objective=objective, workspace_refs=workspace_refs),
                    "new_plan_intent": intent,
                }))

            p_nul = create_with("esc-nul", "left\x00right", ("ws\x00a",))
            p_lit = create_with("lit-bs", r"literal\u0000text", ("ws-lit",))
            pid_nul = p_nul.current_metadata.plan_id
            pid_lit = p_lit.current_metadata.plan_id

            full_probe = dataclasses.replace(draft(), objective="left\x00right", workspace_refs=("ws\x00a",))
            prefix_obj_probe = dataclasses.replace(draft(), objective="left", workspace_refs=("ws\x00a",))
            prefix_ws_probe = dataclasses.replace(draft(), objective="left\x00right", workspace_refs=("ws",))
            lit_probe = dataclasses.replace(draft(), objective=r"literal\u0000text", workspace_refs=("ws-lit",))

            for mode, wrap in (("real", lambda db: db), ("nul_truncating", _NulTruncatingConn)):
                with self.subTest(mode=mode):
                    self.assertEqual(
                        f.store.read(lambda db, w=wrap: plans._duplicate_candidates(w(db), full_probe)),
                        [pid_nul],
                    )
                    self.assertEqual(
                        f.store.read(lambda db, w=wrap: plans._duplicate_candidates(w(db), prefix_obj_probe)),
                        [],
                    )
                    self.assertEqual(
                        f.store.read(lambda db, w=wrap: plans._duplicate_candidates(w(db), prefix_ws_probe)),
                        [],
                    )
                    self.assertEqual(
                        f.store.read(lambda db, w=wrap: plans._duplicate_candidates(w(db), lit_probe)),
                        [pid_lit],
                    )


class TestPlanIndexAndTabStatusParity(unittest.TestCase):
    def test_batch_summaries_and_tabs_match_canonical_status_across_all_branches(self):
        with make_service() as f:
            def revise(receipt, **changes):
                base = f.service.read_plan(receipt.current_metadata.plan_id).draft
                return f.service.execute(f.command("revise_plan", {
                    "draft": dataclasses.replace(base, **changes), "reason": "parity",
                    "authorization_change": None, "retire_steps": (),
                }, receipt=receipt))

            # 1. planning
            p_planning = f.create(creation_id="st-planning").current_metadata.plan_id
            # 2. running via live attempt (no holds)
            p_running_live = f.create(creation_id="st-running-live").current_metadata.plan_id
            insert_attempt(f.store, p_running_live, "att-1", "a", "active")
            # 3. running via live attempt + step-level hold on existing step (global_holds == 0)
            p_running_step_hold = f.create(creation_id="st-running-sh").current_metadata.plan_id
            insert_attempt(f.store, p_running_step_hold, "att-2", "a", "active")
            insert_hold(f.store, p_running_step_hold, "h-step", "b")
            # 4. blocked via live attempt + plan-level global hold
            p_blocked_global_hold = f.create(creation_id="st-blocked-gh").current_metadata.plan_id
            insert_attempt(f.store, p_blocked_global_hold, "att-3", "a", "active")
            insert_hold(f.store, p_blocked_global_hold, "h-global", None)
            # 5. blocked via live attempt + hold referencing nonexistent step (coerced to global hold)
            p_blocked_orphan_hold = f.create(creation_id="st-blocked-oh").current_metadata.plan_id
            insert_attempt(f.store, p_blocked_orphan_hold, "att-4", "a", "active")
            insert_hold(f.store, p_blocked_orphan_hold, "h-orphan", "nonexistent-step")
            # 6. running via started + logically executable pending step (no live attempt)
            p_running_ready = f.create(creation_id="st-running-ready",
                                       steps=(step("a"), step("b", ("a",)))).current_metadata.plan_id
            set_step_state(f.store, p_running_ready, "a", "complete", ("verified",))
            # 7. blocked via started + pending step NOT ready (missing prerequisite evidence)
            p_blocked_not_ready = f.create(creation_id="st-blocked-nr",
                                           steps=(step("a"), step("b", ("a",)))).current_metadata.plan_id
            set_step_state(f.store, p_blocked_not_ready, "a", "complete", ())
            # 8. blocked via stale attempt on started plan with pending steps
            p_blocked_stale = f.create(creation_id="st-blocked-stale",
                                       steps=(step("a"), step("b"))).current_metadata.plan_id
            set_step_state(f.store, p_blocked_stale, "a", "complete", ("verified",))
            insert_attempt(f.store, p_blocked_stale, "att-stale", "b", "stale")
            # 9. complete (all complete/retired)
            p_complete = f.create(creation_id="st-complete", steps=(step("a"), step("b"))).current_metadata.plan_id
            set_step_state(f.store, p_complete, "a", "complete", ("verified",))
            set_step_state(f.store, p_complete, "b", "retired")
            # 10. blocked on all-complete steps due to roadmap
            r_roadmap = f.create(creation_id="st-roadmap", steps=(step("a"),))
            revise(r_roadmap, roadmap=(RoadmapStage("r1", "Later", ("a",), "if needed"),))
            p_blocked_roadmap = r_roadmap.current_metadata.plan_id
            set_step_state(f.store, p_blocked_roadmap, "a", "complete", ("verified",))
            # 11. blocked on all-complete steps due to non-released resource use
            p_blocked_use = f.create(creation_id="st-use", steps=(step("a"),)).current_metadata.plan_id
            set_step_state(f.store, p_blocked_use, "a", "complete", ("verified",))
            insert_owned_use(f.store, p_blocked_use, "a", "unresolved")
            # 12. stopped
            r_stopped = f.create(creation_id="st-stopped")
            revise(r_stopped, stop_reason="paused by owner")
            p_stopped = r_stopped.current_metadata.plan_id
            # 13. explicitly blocked
            r_blocked = f.create(creation_id="st-blocked")
            revise(r_blocked, block_reason="waiting on approval")
            p_blocked = r_blocked.current_metadata.plan_id

            all_ids = [
                p_planning, p_running_live, p_running_step_hold, p_blocked_global_hold,
                p_blocked_orphan_hold, p_running_ready, p_blocked_not_ready, p_blocked_stale,
                p_complete, p_blocked_roadmap, p_blocked_use, p_stopped, p_blocked,
            ]

            def assert_parity():
                expected = {pid: f.service.read_plan(pid).status for pid in all_ids}
                with mock.patch.object(plans, "_status_kernel", wraps=plans._status_kernel) as kernel_spy:
                    index_statuses = {
                        item["plan_id"]: item["status"]
                        for item in f.service.read_plan_index(limit=100)["plans"]
                    }
                self.assertEqual(index_statuses, expected)
                # Every batch summary routes directly through the single canonical _status_kernel.
                self.assertEqual(kernel_spy.call_count, len(all_ids))

                open_tab = f.service._run_read(lambda db: plan_tabs.read_tab(db, "open", None, None, 100))
                done_tab = f.service._run_read(lambda db: plan_tabs.read_tab(db, "completed", None, None, 100))
                self.assertEqual(
                    {item["plan_id"]: item["status"] for item in open_tab["plans"] + done_tab["plans"]},
                    expected,
                )
                self.assertEqual(
                    {item["plan_id"] for item in done_tab["plans"]},
                    {pid for pid, st in expected.items() if st == "complete"},
                )

            assert_parity()
            insert_store_hold(f.store, f.epoch)
            assert_parity()

    def test_malformed_roadmap_fails_closed_uniformly_across_summary_tab_and_list_paths(self):
        with make_service() as f:
            p = f.create(creation_id="bad-rm")
            pid = p.current_metadata.plan_id
            complete_all_steps(f.store, pid)

            for bad_roadmap in ("oops", {"stage_id": "r1"}, 123, True, False, 0, "", None):
                with self.subTest(bad_roadmap=bad_roadmap):
                    def mutate(db: sqlite3.Connection, val=bad_roadmap):
                        raw = json.loads(db.execute("SELECT payload FROM plans WHERE plan_id=?", (pid,)).fetchone()[0])
                        raw["draft"]["roadmap"] = val
                        db.execute("UPDATE plans SET payload=? WHERE plan_id=?", (json.dumps(raw), pid))

                    f.store.write(mutate)
                    # Tab membership must never misclassify a malformed roadmap as completed.
                    membership = f.store.read(lambda db: list(plan_tabs._members(db)))
                    self.assertEqual(membership[0][-1], "open")

                    for label, fn in (
                        ("read_plan", lambda: f.service.read_plan(pid)),
                        ("read_plan_index", lambda: f.service.read_plan_index(limit=10)),
                        ("read_tab", lambda: f.service._run_read(lambda db: plan_tabs.read_tab(db, "open", None, None, 10))),
                        ("list_plans", lambda: f.service.list_plans(include_terminal=False)),
                    ):
                        with self.assertRaises(DomainError, msg=f"{label} accepted roadmap={bad_roadmap!r}") as ctx:
                            fn()
                        self.assertEqual(ctx.exception.code, "invalid")

            # Valid empty array and omitted roadmap both succeed uniformly as complete/completed.
            for valid_case in ("empty_list", "omitted"):
                with self.subTest(valid_case=valid_case):
                    def restore(db: sqlite3.Connection, mode=valid_case):
                        raw = json.loads(db.execute("SELECT payload FROM plans WHERE plan_id=?", (pid,)).fetchone()[0])
                        if mode == "empty_list":
                            raw["draft"]["roadmap"] = []
                        else:
                            raw["draft"].pop("roadmap", None)
                        db.execute("UPDATE plans SET payload=? WHERE plan_id=?", (json.dumps(raw), pid))

                    f.store.write(restore)
                    self.assertEqual(f.service.read_plan(pid).status, "complete")
                    self.assertEqual(f.service.read_plan_index(limit=10)["plans"][0]["status"], "complete")
                    self.assertEqual(f.store.read(lambda db: list(plan_tabs._members(db)))[0][-1], "completed")
                    self.assertEqual(f.service.list_plans(include_terminal=False), ())

    def test_plan_summaries_stream_large_drafts_without_retaining_full_payloads(self):
        with make_service() as f:
            blob = "x" * (1024 * 1024)
            for idx in range(25):
                large = dataclasses.replace(
                    draft(), objective=f"Large summary plan {idx}", facts=(blob,),
                )
                f.service.execute(f.command("create_plan", {
                    "creation_id": f"large-sum-{idx}", "draft": large, "new_plan_intent": f"distinct {idx}",
                }))

            gc.collect()
            tracemalloc.start()
            try:
                page = f.service.read_plan_index(limit=25)
                _, index_peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            self.assertEqual(len(page["plans"]), 25)
            # Peak memory stays O(1) drafts instead of retaining all 25 x 1 MiB drafts (~50 MiB).
            self.assertLess(index_peak, 10 * 1024 * 1024)

            gc.collect()
            tracemalloc.start()
            try:
                tab = f.service._run_read(lambda db: plan_tabs.read_tab(db, "open", None, None, 25))
                _, tab_peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            self.assertEqual(len(tab["plans"]), 25)
            self.assertLess(tab_peak, 10 * 1024 * 1024)

    def test_plan_summaries_batches_step_hydration_for_started_plans_awaiting_assignment(self):
        with make_service() as f:
            plan_ids = []
            for idx in range(25):
                mode = "plan-only" if idx == 24 else "complete-task"
                d = dataclasses.replace(
                    draft(mode=mode, steps=(step("a"), step("b", ("a",)))),
                    objective=f"Started plan {idx}",
                )
                rec = f.service.execute(f.command("create_plan", {
                    "creation_id": f"started-{idx}", "draft": d, "new_plan_intent": f"started {idx}",
                }))
                pid = rec.current_metadata.plan_id
                plan_ids.append(pid)
                if idx in (20, 21):
                    # Complete without evidence -> b not logically executable -> blocked.
                    set_step_state(f.store, pid, "a", "complete", ())
                else:
                    set_step_state(f.store, pid, "a", "complete", ("verified",))
                if idx == 22:
                    # Step hold on b -> blocked.
                    insert_hold(f.store, pid, f"h-b-{idx}", "b")
                elif idx == 23:
                    # Step hold on prerequisite a -> blocked.
                    insert_hold(f.store, pid, f"h-a-{idx}", "a")

            expected = {pid: f.service.read_plan(pid).status for pid in plan_ids}
            self.assertEqual(sum(st == "running" for st in expected.values()), 20)
            self.assertEqual(sum(st == "blocked" for st in expected.values()), 5)

            sql_log: list[str] = []

            def run_traced(db: sqlite3.Connection):
                db.set_trace_callback(sql_log.append)
                try:
                    return plans.read_plan_index(db, None, None, 25)
                finally:
                    db.set_trace_callback(None)

            index_page = f.service._run_read(run_traced)
            actual = {item["plan_id"]: item["status"] for item in index_page["plans"]}
            self.assertEqual(actual, expected)
            # Batched summary + batched step hydration uses ~10 queries instead of 200+ per-plan loads.
            self.assertLessEqual(len(sql_log), 15, f"Too many SQL statements ({len(sql_log)}): {sql_log}")


class TestListPlansBudgetAndEarlyStop(unittest.TestCase):
    def test_list_plans_early_stop_parity_and_export_unbounded(self):
        with make_service() as f:
            ids = []
            for idx in range(5):
                large = dataclasses.replace(
                    draft(), objective=f"Bounded list plan {idx}",
                    facts=(f"fact-{idx}-" + ("x" * 2000),) * 10,
                )
                rec = f.service.execute(f.command("create_plan", {
                    "creation_id": f"bound-{idx}", "draft": large, "new_plan_intent": f"separate {idx}",
                }))
                ids.append(rec.current_metadata.plan_id)

            all_views = f.service.list_plans(include_terminal=True)
            self.assertEqual(len(all_views), 5)
            exact_compact = len(plans.canonical_bytes({"plans": all_views}))
            one_plan_size = len(plans.canonical_bytes({"plans": all_views[:1]}))

            # Exact boundary succeeds.
            self.assertEqual(len(f.service.list_plans(include_terminal=True, max_bytes=exact_compact)), 5)
            # One byte below exact compact size raises limit_exceeded.
            with self.assertRaises(DomainError) as ctx:
                f.service.list_plans(include_terminal=True, max_bytes=exact_compact - 1)
            self.assertEqual(ctx.exception.code, "limit_exceeded")

            # Early stop: with budget enough for only 1 plan, must stop on plan #2 and never hydrate plans #3..5.
            with mock.patch.object(plans, "_plan_view_with_size", wraps=plans._plan_view_with_size) as pv_spy:
                with self.assertRaises(DomainError) as ctx:
                    f.service.list_plans(include_terminal=True, max_bytes=one_plan_size + 10)
                self.assertEqual(ctx.exception.code, "limit_exceeded")
                self.assertEqual(pv_spy.call_count, 2)

            # Bounded HTTP GET /api/plans and MCP list_plans both fail fast with patched MAX_PAGE_BYTES,
            # while admin.export_database stays unbounded.
            config = Config(f.directory)
            admin.initialize_installation(config)
            app = build_app(config)
            self.addCleanup(app.state.close)
            server = build_mcp(f.service)

            with mock.patch.object(plans, "MAX_PAGE_BYTES", one_plan_size + 10):
                with mock.patch.object(plans, "_plan_view_with_size", wraps=plans._plan_view_with_size) as pv_spy:
                    status, _, body = http_call(app, "GET", "/api/plans", [("host", b"127.0.0.1:8790")])
                    self.assertEqual(status, 413)
                    self.assertEqual(json.loads(body)["error"]["code"], "limit_exceeded")
                    self.assertEqual(pv_spy.call_count, 2)

                with mock.patch.object(plans, "_plan_view_with_size", wraps=plans._plan_view_with_size) as pv_spy:
                    mcp_result = asyncio.run(server.call_tool("list_plans", {"include_terminal": True}))
                    self.assertTrue(mcp_result.is_error)
                    self.assertEqual(mcp_result.structured_content["error"]["code"], "limit_exceeded")
                    self.assertEqual(pv_spy.call_count, 2)

                export_path = f.directory / "export-unbounded.json"
                admin.export_database(f.store, export_path)
                exported = json.loads(export_path.read_text())
                self.assertEqual(len(exported["plans"]), 5)

    def test_list_plans_bounded_streams_drafts_without_eager_memory_spike(self):
        with make_service() as f:
            blob = "z" * (1024 * 1024)
            archived_ids = []
            for idx in range(24):
                large = dataclasses.replace(
                    draft(), objective=f"Huge bounded plan {idx}", facts=(blob,),
                )
                rec = f.service.execute(f.command("create_plan", {
                    "creation_id": f"huge-bound-{idx}", "draft": large, "new_plan_intent": f"huge {idx}",
                }))
                pid = rec.current_metadata.plan_id
                if idx < 12:
                    f.store.write(lambda db, pid=pid: plans._insert_event(
                        db, pid, None, "archive_plan", "owner", f.clock().isoformat(), {"summary": "Plan archived"},
                    ))
                    archived_ids.append(pid)

            for include_terminal in (False, True):
                with self.subTest(include_terminal=include_terminal):
                    gc.collect()
                    tracemalloc.start()
                    try:
                        with self.assertRaises(DomainError) as ctx:
                            f.service.list_plans(include_terminal=include_terminal, max_bytes=plans.MAX_PAGE_BYTES)
                        _, peak = tracemalloc.get_traced_memory()
                    finally:
                        tracemalloc.stop()
                    self.assertEqual(ctx.exception.code, "limit_exceeded")
                    # With 24 x 1 MiB drafts, on-demand fetch stops near the 10 MiB budget without loading all 24.
                    self.assertLess(peak, 22 * 1024 * 1024)

    def test_omitted_completed_plan_rejects_non_object_history_payload_identically_to_read_plan(self):
        with make_service() as f:
            done = f.create(creation_id="done-bad-hist")
            pid = done.current_metadata.plan_id
            complete_all_steps(f.store, pid)
            f.store.write(lambda db: db.execute(
                "UPDATE events SET payload = '[]' "
                "WHERE plan_id = ? AND plan_revision = (SELECT revision FROM plans WHERE plan_id = ?)",
                (pid, pid),
            ))

            with self.assertRaises(AttributeError):
                f.service.read_plan(pid)
            with self.assertRaises(AttributeError):
                f.service.list_plans(include_terminal=False)


class TestReviewAndInvalidationFailClosedProvenance(unittest.TestCase):
    def _seed_submitted_with_review(self, f):
        p = f.create(steps=(step("a", review_required=True), step("b", ("a",))))
        pid = p.current_metadata.plan_id
        a = f.assign(p, "a")
        active = f.start(p, a)
        cp = checkpoint()
        f.submit(p, active, cp)
        review_cmd = f.command("record_review", {"step_id": "a", "review": Review(
            reviewer="reviewer-1", artifact=cp.artifact, verdict="passed",
            findings=(), evidence=cp.evidence, verification_use_id=None,
        )}, receipt=p)
        rev_rec = f.service.execute(review_cmd)
        return p, pid, active, cp, rev_rec.committed["review_id"]

    def test_selected_review_fails_closed_on_malformed_or_non_object_earlier_event(self):
        for bad_payload in ("{broken-json", "[1,2,3]", "123", "null", "{}\x00junk"):
            with self.subTest(bad_payload=bad_payload), make_service() as f:
                p, pid, active, cp, _ = self._seed_submitted_with_review(f)
                self.assertTrue(f.store.read(lambda db: reviews.review_satisfied(
                    db, pid, "a", active.committed["attempt_id"], "v1", cp.artifact)))

                # Insert malformed JSON (including SQLite-accepted trailing NUL garbage) on an unrelated event.
                f.store.write(lambda db: db.execute(
                    "INSERT INTO events(plan_id, kind, actor, published_at, payload) "
                    "VALUES(?, 'report_activity', 'worker-a', '2026-01-01T00:00:00Z', ?)",
                    (pid, bad_payload),
                ))
                self.assertFalse(f.store.read(lambda db: reviews.review_satisfied(
                    db, pid, "a", active.committed["attempt_id"], "v1", cp.artifact)))
                with self.assertRaises(DomainError) as ctx:
                    f.accept(p, active, cp)
                self.assertEqual(ctx.exception.code, "invalid")

    def test_duplicate_review_id_key_and_trailing_nul_fail_closed_on_accept_and_resolve_invalidation(self):
        # 1) Duplicate "review_id" key before record_review: SQLite json_extract picks the FIRST key ("other"),
        #    while Python json.loads picks the LAST key (real review_id), so accept_step must fail closed.
        with make_service() as f:
            p = f.create(steps=(step("a", review_required=True),))
            pid = p.current_metadata.plan_id
            a = f.assign(p, "a")
            active = f.start(p, a)
            cp = checkpoint()
            f.submit(p, active, cp)

            rid = "rev-dup-accept"

            def seed_dup_accept(db: sqlite3.Connection):
                plan = plans._load_plan(db, pid)
                target = reviews._resolve_review_target(db, plan, "a")
                db.execute(
                    "INSERT INTO reviews(review_id,plan_id,attempt_id,step_id,reviewer,verdict,findings,evidence,artifact,created_at) "
                    "VALUES(?,?,?,?,?,'passed','[]',?,?,?)",
                    (rid, pid, active.committed["attempt_id"], "a", "reviewer-1",
                     json.dumps(plans.to_jsonable(cp.evidence)),
                     json.dumps(plans.to_jsonable(cp.artifact)), f.clock().isoformat()),
                )
                # Raw JSON with duplicate key: SQLite sees "other", Python sees rid with no valid links.
                raw_dup = f'{{"review_id":"other","review_id":"{rid}","summary":"premature"}}'
                db.execute(
                    "INSERT INTO events(plan_id, plan_revision, kind, actor, published_at, payload) "
                    "VALUES(?, NULL, 'generic_note', 'owner', ?, ?)",
                    (pid, f.clock().isoformat(), raw_dup),
                )
                plans._insert_event(db, pid, None, "record_review", "owner", f.clock().isoformat(),
                                    {**reviews._links(target), "review_id": rid, "reviewer": "reviewer-1",
                                     "verification_use_id": None, "verdict": "passed"})

            f.store.write(seed_dup_accept)
            self.assertFalse(f.store.read(lambda db: reviews.review_satisfied(
                db, pid, "a", active.committed["attempt_id"], "v1", cp.artifact)))
            with self.assertRaises(DomainError) as ctx:
                f.accept(p, active, cp)
            self.assertEqual(ctx.exception.code, "invalid")

        # 2) Duplicate "review_id" key before invalidate_result + trailing NUL on record_review:
        #    resolve_invalidation and _require_valid_result must both fail closed identically to main.
        with make_service() as f:
            p = f.create(steps=(step("a", review_required=True), step("b", ("a",))))
            pid = p.current_metadata.plan_id
            a = f.assign(p, "a")
            active = f.start(p, a)
            cp = checkpoint()
            f.submit(p, active, cp)
            f.service.execute(f.command("record_review", {"step_id": "a", "review": Review(
                "reviewer-1", cp.artifact, "passed", (), cp.evidence, None)}, receipt=p))
            acc = f.accept(p, active, cp)
            rv = acc.committed["result_version"]

            rid_dup = "rev-dup-inv"
            rid_nul = "rev-nul-inv"
            # Premature duplicate-key mention BEFORE invalidate_result.
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id, plan_revision, kind, actor, published_at, payload) "
                "VALUES(?, NULL, 'generic_note', 'owner', ?, ?)",
                (pid, f.clock().isoformat(), f'{{"review_id":"other","review_id":"{rid_dup}"}}'),
            ))
            inv = f.service.execute(f.command("invalidate_result", {
                "step_id": "a", "result_version": rv, "reason": "re-check", "evidence": cp.evidence,
            }, receipt=p)).committed["invalidation_id"]

            def seed_post_inv_reviews(db: sqlite3.Connection):
                plan = plans._load_plan(db, pid)
                target = reviews._resolve_review_target(db, plan, "a")
                links = reviews._links(target)
                for rid in (rid_dup, rid_nul):
                    db.execute(
                        "INSERT INTO reviews(review_id,plan_id,attempt_id,step_id,reviewer,verdict,findings,evidence,artifact,created_at) "
                        "VALUES(?,?,?,?,?,'passed','[]',?,?,?)",
                        (rid, pid, active.committed["attempt_id"], "a", "reviewer-2",
                         json.dumps(plans.to_jsonable(cp.evidence)),
                         json.dumps(plans.to_jsonable(cp.artifact)), f.clock().isoformat()),
                    )
                # Legitimate post-invalidation record_review for rid_dup cannot override premature first-seen mention.
                plans._insert_event(db, pid, None, "record_review", "owner", f.clock().isoformat(),
                                    {**links, "review_id": rid_dup, "reviewer": "reviewer-2",
                                     "verification_use_id": None, "verdict": "passed"})
                # Trailing NUL payload for rid_nul is invalid JSON in Python and must not authorize revalidation.
                nul_payload = json.dumps({**links, "review_id": rid_nul, "reviewer": "reviewer-2",
                                          "verification_use_id": None, "verdict": "passed"}) + "\x00junk"
                db.execute(
                    "INSERT INTO events(plan_id, plan_revision, kind, actor, published_at, payload) "
                    "VALUES(?, NULL, 'record_review', 'owner', ?, ?)",
                    (pid, f.clock().isoformat(), nul_payload),
                )

            f.store.write(seed_post_inv_reviews)
            with self.assertRaises(DomainError) as ctx:
                f.service.execute(f.command("resolve_invalidation", {
                    "invalidation_id": inv, "affected_step_id": "a", "disposition": "revalidated",
                    "corrective_step_id": None, "corrected_result_version": rv,
                    "evidence": cp.evidence, "reason": "attempt invalid reval",
                }, receipt=p))
            self.assertEqual(ctx.exception.code, "invalid")
            with self.assertRaises(DomainError) as ctx2:
                f.store.read(lambda db: attempts._accepted_output(db, plans._load_plan(db, pid), "a", rv))
            self.assertEqual(ctx2.exception.code, "held")

    def test_non_review_event_mentioning_review_id_first_blocks_later_record_review(self):
        with make_service() as f:
            p = f.create(steps=(step("a", review_required=True),))
            pid = p.current_metadata.plan_id
            a = f.assign(p, "a")
            active = f.start(p, a)
            cp = checkpoint()
            f.submit(p, active, cp)

            # A non-review event mentions the review_id BEFORE the valid record_review event.
            pre_id = "pre-mentioned-review"
            bad_link_id = "pre-contradictory-review"
            note_seq_box = [0]

            def seed(db: sqlite3.Connection):
                plan = plans._load_plan(db, pid)
                target = reviews._resolve_review_target(db, plan, "a")
                for rid in (pre_id, bad_link_id):
                    db.execute(
                        "INSERT INTO reviews(review_id,plan_id,attempt_id,step_id,reviewer,verdict,findings,evidence,artifact,created_at) "
                        "VALUES(?,?,?,?,?,'passed','[]',?,?,?)",
                        (rid, pid, active.committed["attempt_id"], "a", "reviewer-1",
                         json.dumps(plans.to_jsonable(cp.evidence)),
                         json.dumps(plans.to_jsonable(cp.artifact)), f.clock().isoformat()),
                    )
                # Case 1: First mention is generic_note without cycle (before an invalidation boundary).
                plans._insert_event(db, pid, None, "generic_note", "owner", f.clock().isoformat(),
                                    {"review_id": pre_id, "summary": "premature reference"})
                note_seq_box[0] = plans._store_sequence(db)
                # Case 2: First mention is generic_note with contradictory link.
                plans._insert_event(db, pid, None, "generic_note", "owner", f.clock().isoformat(),
                                    {"review_id": bad_link_id, "attempt_id": "foreign-attempt"})
                # Later valid record_review events for both IDs must NOT override first-seen provenance!
                for rid in (pre_id, bad_link_id):
                    plans._insert_event(db, pid, None, "record_review", "owner", f.clock().isoformat(),
                                        {**reviews._links(target), "review_id": rid, "reviewer": "reviewer-1",
                                         "verification_use_id": None, "verdict": "passed"})
            f.store.write(seed)

            self.assertFalse(f.store.read(lambda db: reviews.review_satisfied(
                db, pid, "a", active.committed["attempt_id"], "v1", cp.artifact)))
            # After the note boundary, neither pre_id (first seen at note_seq) nor bad_link_id (contradictory first seen)
            # may satisfy invalidation_review_satisfied.
            self.assertFalse(f.store.read(lambda db: checkpoints.invalidation_review_satisfied(
                db, pid, "a", active.committed["attempt_id"], "v1", cp.artifact, note_seq_box[0])))

    def test_material_correction_classified_single_pass_detects_missing_or_duplicate_residual_holds(self):
        with make_service() as f:
            p = f.create(steps=(step("s0"), step("s1"), step("s2")))
            pid = p.current_metadata.plan_id
            a = f.assign(p, "s0")
            active = f.start(p, a)
            art = ArtifactRef("code", "s0.py", "v1", "d1", "s0")
            ev_pass = Evidence("ok", art, None, "check s0", "passed", (), ())
            ev_obs = Evidence("obs", art, None, "extra", "observation", (), ())
            mat = Reassessment("change", ("f",), ("a",), "material", "affects s1, s2", ("s1", "s2"), False, None)
            cp1 = f.submit(p, active, Checkpoint("passed", "check s0", (ev_pass, ev_obs), mat, "worker-a", None, art))
            cp_id = cp1.committed["checkpoint_id"]
            f.service.execute(f.command("resolve_reassessment", {
                "checkpoint_id": cp_id, "decision": "hold", "reason": "hold s1, s2",
                "draft": None, "affected_steps": ("s1", "s2"), "unbounded": False,
            }, receipt=p))

            self.assertTrue(f.store.read(lambda db: checkpoints._material_correction_classified(db, pid, int(cp_id))))

            # Adding an extra hold for the same source/step breaks exact 1-to-1 residual classification.
            f.store.write(lambda db: db.execute(
                "INSERT INTO holds(hold_id,plan_id,reason,active,created_at) VALUES('dup-hold',?,?,1,'ts')",
                (pid, json.dumps({"kind": "reassessment", "step_id": "s1", "source_id": cp_id, "reason": "dup"})),
            ))
            self.assertFalse(f.store.read(lambda db: checkpoints._material_correction_classified(db, pid, int(cp_id))))

            # Removing the duplicate restores True; clearing one legitimate hold breaks it.
            f.store.write(lambda db: db.execute("DELETE FROM holds WHERE hold_id='dup-hold'"))
            self.assertTrue(f.store.read(lambda db: checkpoints._material_correction_classified(db, pid, int(cp_id))))
            f.store.write(lambda db: db.execute(
                "UPDATE holds SET active=0 WHERE plan_id=? AND rowid=(SELECT MAX(rowid) FROM holds WHERE plan_id=? AND active=1)",
                (pid, pid),
            ))
            self.assertFalse(f.store.read(lambda db: checkpoints._material_correction_classified(db, pid, int(cp_id))))

    def test_matching_reviews_streams_distinct_evidence_for_one_artifact(self):
        with make_service() as f:
            _, pid, _, cp, first = self._seed_submitted_with_review(f)
            def load_reviews(db):
                producer = db.execute(
                    "SELECT attempt_id,step_id,assignee FROM attempts WHERE plan_id=?", (pid,)).fetchone()
                rows = 96
                size = 64 * 1024
                evidence = plans.to_jsonable(cp.evidence)
                for n in range(rows):
                    evidence[0]["summary"] = str(n) + "x" * size
                    db.execute(
                        "INSERT INTO reviews(review_id,plan_id,attempt_id,step_id,reviewer,verdict,findings,evidence,artifact) "
                        "SELECT ?,plan_id,attempt_id,step_id,?,'passed','[]',?,artifact FROM reviews WHERE review_id=?",
                        (f"review-{n}", f"peer-{n}", json.dumps(evidence), first))
                tracemalloc.start()
                try:
                    matched = attempts._matching_reviews(db, pid, producer, cp.artifact)
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                self.assertEqual(set(matched), {first} | {f"review-{n}" for n in range(rows)})
                self.assertLess(peak, rows * size // 2)
            f.store.write(load_reviews)

    def test_producer_revalidation_streams_evidence_and_only_latest_resolution_counts(self):
        cp = checkpoint()
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE events(sequence INTEGER PRIMARY KEY, plan_id TEXT, kind TEXT, payload TEXT)")
            def event(kind, **fields):
                db.execute("INSERT INTO events(plan_id,kind,payload) VALUES('plan',?,?)", (kind, json.dumps(fields)))

            def validate():
                attempts._require_valid_result(db, "plan", "a", "v1", cp.artifact, {},
                                               {"definition_version": "d", "review_required": False}, "attempt")

            n, size = 96, 64 * 1024
            for i in range(n):
                event("invalidate_result", invalidation_id=str(i), step_id="a", result_version="v1")
                evidence = plans.to_jsonable(cp.evidence)
                evidence[0]["summary"] = str(i) + "x" * size
                event("resolve_invalidation", invalidation_id=str(i), affected_step_id="a",
                      disposition="revalidated", corrected_result_version="v1", evidence=evidence)

            tracemalloc.start()
            try:
                validate()
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            self.assertLess(peak, n * size // 2)

            event("resolve_invalidation", invalidation_id="0", affected_step_id="a",
                  disposition="revalidated", corrected_result_version="v1", evidence=[])
            with self.assertRaises(DomainError) as held:
                validate()
            self.assertEqual(held.exception.code, "held")
            event("resolve_invalidation", invalidation_id="0", affected_step_id="a",
                  disposition="revalidated", corrected_result_version="v1", evidence=plans.to_jsonable(cp.evidence))
            event("resolve_invalidation", invalidation_id="0", affected_step_id="other", disposition="cancelled")
            validate()

    def test_multiple_invalidations_require_revalidation_and_fresh_review_after_latest(self):
        with make_service() as f:
            p = f.create(steps=(step("a", review_required=True), step("c", ("a",))))
            pid = p.current_metadata.plan_id
            a = f.assign(p, "a")
            active = f.start(p, a)
            cp = checkpoint()
            f.submit(p, active, cp)
            f.service.execute(f.command("record_review", {"step_id": "a", "review": Review(
                "reviewer-1", cp.artifact, "passed", (), cp.evidence, None)}, receipt=p))
            acc = f.accept(p, active, cp)
            rv = acc.committed["result_version"]

            # First invalidation, review, and producer revalidation.
            inv1 = f.service.execute(f.command("invalidate_result", {
                "step_id": "a", "result_version": rv, "reason": "inv 1", "evidence": cp.evidence,
            }, receipt=p)).committed["invalidation_id"]
            f.service.execute(f.command("record_review", {"step_id": "a", "review": Review(
                "reviewer-2", cp.artifact, "passed", (), cp.evidence, None)}, receipt=p))
            f.service.execute(f.command("resolve_invalidation", {
                "invalidation_id": inv1, "affected_step_id": "a", "disposition": "revalidated",
                "corrective_step_id": None, "corrected_result_version": rv,
                "evidence": cp.evidence, "reason": "reval 1",
            }, receipt=p))
            self.assertEqual(
                f.store.read(lambda db: attempts._accepted_output(db, plans._load_plan(db, pid), "a", rv)),
                cp.artifact,
            )

            # Second invalidation: review from inv1 is BEFORE inv2, so even if resolve_invalidation exists
            # without a fresh post-inv2 review, _accepted_output must fail closed with held.
            inv2 = f.service.execute(f.command("invalidate_result", {
                "step_id": "a", "result_version": rv, "reason": "inv 2", "evidence": cp.evidence,
            }, receipt=p)).committed["invalidation_id"]
            with mock.patch.object(attempts, "_object", wraps=attempts._object) as decoded:
                with self.assertRaises(DomainError) as ctx:
                    f.store.read(lambda db: attempts._accepted_output(db, plans._load_plan(db, pid), "a", rv))
            self.assertEqual(ctx.exception.code, "held")
            self.assertEqual(sum(call.args[1] == "review audit event" for call in decoded.call_args_list), 0)

            # Producer a sees inv1 (still holding consumer c) and inv2 as open; once c's inv1 hold clears, only inv2 is open.
            def check_open(expected_open):
                def run(db: sqlite3.Connection):
                    plan = plans._load_plan(db, pid)
                    hist = attempts._accepted_history(db, plan, "a", rv)
                    cycle, open_ids = reviews._accepted_cycle(db, plan, "a", hist[1], hist[2], rv)
                    self.assertEqual(open_ids, expected_open)
                    self.assertEqual(len(cycle["invalidations"]), 2)
                f.store.read(run)

            check_open([inv1, inv2])
            f.store.write(lambda db: db.execute(
                "UPDATE holds SET active=0 WHERE plan_id=? AND json_extract(reason, '$.source_id')=?",
                (pid, inv1),
            ))
            check_open([inv2])

            # Post-inv2 review + revalidation makes accepted output valid again.
            f.service.execute(f.command("record_review", {"step_id": "a", "review": Review(
                "reviewer-3", cp.artifact, "passed", (), cp.evidence, None)}, receipt=p))
            f.service.execute(f.command("resolve_invalidation", {
                "invalidation_id": inv2, "affected_step_id": "a", "disposition": "revalidated",
                "corrective_step_id": None, "corrected_result_version": rv,
                "evidence": cp.evidence, "reason": "reval 2",
            }, receipt=p))
            self.assertEqual(
                f.store.read(lambda db: attempts._accepted_output(db, plans._load_plan(db, pid), "a", rv)),
                cp.artifact,
            )

            # Later events cannot change the first link for any matched review.
            def check_tail(db):
                latest_review = db.execute(
                    "SELECT MAX(sequence) FROM events WHERE plan_id=? AND kind='record_review'", (pid,)).fetchone()[0]
                through_review = db.execute(
                    "SELECT COUNT(*) FROM events WHERE plan_id=? AND sequence<=?", (pid, latest_review)).fetchone()[0]
                through_review_provenance = db.execute(
                    f"SELECT COUNT(*) FROM events WHERE plan_id=? AND sequence<=? "
                    f"AND ({schema.EVENTS_BAD_JSON_EXPR} = 1 OR {schema.EVENTS_REVIEW_REF_EXPR} = 1)",
                    (pid, latest_review),
                ).fetchone()[0]
                db.executemany("INSERT INTO events(plan_id, kind, published_at, payload) VALUES(?, 'heartbeat', ?, '{}')",
                               [(pid, f.clock().isoformat())] * 250)
                with mock.patch.object(attempts, "_object", wraps=attempts._object) as decoded:
                    self.assertEqual(attempts._accepted_output(db, plans._load_plan(db, pid), "a", rv), cp.artifact)
                audit_reads = sum(call.args[1] == "review audit event" for call in decoded.call_args_list)
                self.assertEqual(audit_reads, through_review_provenance)
                self.assertLess(audit_reads, through_review)
            f.store.write(check_tail)

            # Duplicate invalidation_id in events must fail closed in _accepted_cycle.
            def duplicate_inv(db: sqlite3.Connection):
                raw = db.execute(
                    "SELECT payload FROM events WHERE plan_id=? AND kind='invalidate_result' ORDER BY sequence DESC LIMIT 1",
                    (pid,),
                ).fetchone()[0]
                plans._insert_event(db, pid, None, "invalidate_result", "owner", f.clock().isoformat(), json.loads(raw))
            f.store.write(duplicate_inv)
            with self.assertRaises(DomainError) as ctx:
                f.store.read(lambda db: reviews._accepted_cycle(
                    db, plans._load_plan(db, pid), "a",
                    attempts._accepted_history(db, plans._load_plan(db, pid), "a", rv)[1],
                    attempts._accepted_history(db, plans._load_plan(db, pid), "a", rv)[2],
                    rv,
                ))
            self.assertEqual(ctx.exception.code, "invalid")

    def test_accepted_cycle_streams_future_large_invalidations_with_bounded_memory_and_full_uniqueness(self):
        with make_service() as f:
            p = f.create(steps=(step("a", review_required=True), step("b", ("a",))))
            pid = p.current_metadata.plan_id
            a = f.assign(p, "a")
            active = f.start(p, a)
            cp = checkpoint()
            f.submit(p, active, cp)
            f.service.execute(f.command("record_review", {"step_id": "a", "review": Review(
                "reviewer-1", cp.artifact, "passed", (), cp.evidence, None)}, receipt=p))
            acc = f.accept(p, active, cp)
            rv = acc.committed["result_version"]
            inv1 = f.service.execute(f.command("invalidate_result", {
                "step_id": "a", "result_version": rv, "reason": "old cycle", "evidence": cp.evidence,
            }, receipt=p)).committed["invalidation_id"]
            inv1_seq = f.store.read(lambda db: db.execute(
                "SELECT MAX(sequence) FROM events WHERE plan_id=? AND kind='invalidate_result'", (pid,)
            ).fetchone()[0])

            def resolve_old_cycle(db: sqlite3.Connection):
                plan = plans._load_plan(db, pid)
                hist = attempts._accepted_history(db, plan, "a", rv)
                return reviews._accepted_cycle(db, plan, "a", hist[1], hist[2], rv, boundary=inv1_seq)

            baseline_cycle, baseline_open = f.store.read(resolve_old_cycle)

            # Append 25 unrelated future invalidations with ~512 KiB payloads (~12.8 MiB total) beyond boundary.
            big_reason = "x" * (512 * 1024)
            now = f.clock().isoformat()
            f.store.write(lambda db: db.executemany(
                "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                "VALUES(?,NULL,'invalidate_result','owner',?,?)",
                [(pid, now, json.dumps({
                    "invalidation_id": f"future-unrelated-{idx}",
                    "producer_step_id": "unrelated",
                    "result_version": "rv-unrelated",
                    "affected_steps": ["unrelated"],
                    "reason": big_reason,
                })) for idx in range(25)],
            ))

            gc.collect()
            tracemalloc.start()
            try:
                streamed_cycle, streamed_open = f.store.read(resolve_old_cycle)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()

            self.assertEqual(streamed_cycle, baseline_cycle)
            self.assertEqual(streamed_open, baseline_open)
            # Peak Python memory stays well below the 12.8 MiB of unrelated future payloads (was ~25 MiB).
            self.assertLess(peak, 4 * 1024 * 1024, f"peak={peak / 1048576:.2f} MiB")

            # A duplicate invalidation_id appended AFTER the boundary must still fail closed.
            f.store.write(lambda db: plans._insert_event(
                db, pid, None, "invalidate_result", "owner", now, {
                    "invalidation_id": inv1,
                    "producer_step_id": "unrelated",
                    "result_version": "rv-unrelated",
                    "affected_steps": ["unrelated"],
                    "reason": "duplicate after boundary",
                },
            ))
            with self.assertRaises(DomainError) as ctx:
                f.store.read(resolve_old_cycle)
            self.assertEqual(ctx.exception.code, "invalid")

    def test_read_coordination_batch_hydration_preserves_order_and_kinds(self):
        with make_service() as f:
            p = f.create(steps=(step("a", review_required=True), step("b", ("a",))))
            pid = p.current_metadata.plan_id
            a = f.assign(p, "a")
            active = f.start(p, a)
            cp = checkpoint()
            f.submit(p, active, cp)
            f.service.execute(f.command("record_review", {"step_id": "a", "review": Review(
                "reviewer-1", cp.artifact, "passed", (), cp.evidence, None)}, receipt=p))
            acc = f.accept(p, active, cp)
            rv = acc.committed["result_version"]
            f.service.execute(f.command("invalidate_result", {
                "step_id": "a", "result_version": rv, "reason": "check coord", "evidence": cp.evidence,
            }, receipt=p))

            # Full page in one shot must match stepping one item at a time.
            full = f.service.read_coordination(pid, limit=500)
            self.assertIsNone(full.next_cursor)
            kinds = {item.kind for item in full.items}
            self.assertTrue({"attempt", "hold", "review", "invalidation"} <= kinds)

            stepped = []
            cursor = None
            while True:
                page = f.service.read_coordination(pid, after=cursor, limit=1)
                stepped.extend(page.items)
                if page.next_cursor is None:
                    break
                cursor = page.next_cursor
            self.assertEqual(stepped, list(full.items))

    def test_read_coordination_ordered_streaming_bounds_peak_memory_on_large_reviews(self):
        with make_service() as f:
            p = f.create(steps=(step("a", review_required=True),))
            pid = p.current_metadata.plan_id
            a = f.assign(p, "a")
            active = f.start(p, a)
            cp = checkpoint()
            f.submit(p, active, cp)

            # Seed 80 large (~384 KiB) reviews plus small attempts ahead of them (including prio=0->1 attempt transition).
            big_finding = "f" * (384 * 1024)
            findings_json = json.dumps([big_finding])
            ev_json = json.dumps(plans.to_jsonable(cp.evidence))
            art_json = json.dumps(plans.to_jsonable(cp.artifact))
            att_id = active.committed["attempt_id"]
            now = f.clock().isoformat()

            def seed_reviews(db: sqlite3.Connection):
                for idx in range(5):
                    db.execute(
                        "INSERT INTO attempts(attempt_id,plan_id,step_id,assignee,state,version,definition_version,"
                        "started_at,payload) VALUES(?,?,?,'w','failed',1,'v1',?,'{}')",
                        (f"small-att-{idx}", pid, "a", now),
                    )
                for idx in range(80):
                    db.execute(
                        "INSERT INTO reviews(review_id,plan_id,attempt_id,step_id,reviewer,verdict,"
                        "findings,evidence,artifact,created_at) VALUES(?,?,?,?,?,'passed',?,?,?,?)",
                        (f"big-rev-{idx}", pid, att_id, "a", "reviewer-1", findings_json, ev_json, art_json, now),
                    )

            f.store.write(seed_reviews)

            gc.collect()
            tracemalloc.start()
            try:
                page = f.service.read_coordination(pid, limit=100)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()

            self.assertIsNotNone(page.next_cursor)
            self.assertLess(len(page.items), 40)
            self.assertLessEqual(len(plans.canonical_bytes(page)), plans.MAX_PAGE_BYTES)
            # Ordered single-row streaming keeps peak Python memory close to the 10 MiB page instead of 48+ MiB.
            self.assertLess(peak, 16 * 1024 * 1024)

    def test_read_coordination_mixed_size_within_kind_reviews_bounds_memory_and_preserves_cursor_parity(self):
        cases = (
            ("ascii_944kb", "a" * (944 * 1024), False),
            ("unicode_393kb_utf8", "\u2603" * (131 * 1024), False),
            ("unicode_393kb_escaped", "\U0001f600" * (98 * 1024), True),
        )
        for label, large_text, ensure_ascii in cases:
            with self.subTest(label=label), make_service() as f:
                p = f.create(steps=(step("a", review_required=True),))
                pid = p.current_metadata.plan_id
                a = f.assign(p, "a")
                active = f.start(p, a)
                cp = checkpoint()
                f.submit(p, active, cp)

                small_findings = json.dumps(["small"])
                large_findings = json.dumps([large_text], ensure_ascii=ensure_ascii)
                ev_json = json.dumps(plans.to_jsonable(cp.evidence))
                art_json = json.dumps(plans.to_jsonable(cp.artifact))
                att_id = active.committed["attempt_id"]
                now = f.clock().isoformat()

                def seed_mixed(db: sqlite3.Connection):
                    rows = [
                        (f"small-rev-{idx:02d}", pid, att_id, "a", "reviewer-1", small_findings, ev_json, art_json, now)
                        for idx in range(21)
                    ] + [
                        (f"large-rev-{idx:02d}", pid, att_id, "a", "reviewer-1", large_findings, ev_json, art_json, now)
                        for idx in range(32)
                    ]
                    db.executemany(
                        "INSERT INTO reviews(review_id,plan_id,attempt_id,step_id,reviewer,verdict,"
                        "findings,evidence,artifact,created_at) VALUES(?,?,?,?,?,'passed',?,?,?,?)",
                        rows,
                    )

                f.store.write(seed_mixed)

                # Measure peak traced memory on a single bounded page spanning all 21 small + 32 large reviews.
                sql_log: list[str] = []

                def read_once(db: sqlite3.Connection):
                    db.set_trace_callback(sql_log.append)
                    try:
                        return plans.read_coordination_page(db, pid, None, 100)
                    finally:
                        db.set_trace_callback(None)

                gc.collect()
                tracemalloc.start()
                try:
                    page1 = f.service._run_read(read_once)
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()

                self.assertIsNotNone(page1.next_cursor)
                self.assertLessEqual(len(plans.canonical_bytes(page1)), plans.MAX_PAGE_BYTES)
                # 1 submitted attempt + 21 small reviews + subset of large reviews fit under 10 MiB.
                self.assertGreater(len(page1.items), 22)
                self.assertLess(len(page1.items), 54)
                # Peak traced allocation must stay close to main (~11-15 MiB), never materializing all 32 large rows.
                self.assertLess(peak, 18 * 1024 * 1024, f"{label} peak={peak / 1048576:.2f} MiB")
                # Only ONE review query should be issued for the contiguous ascending review run.
                review_queries = [q for q in sql_log if "FROM reviews r" in q]
                self.assertEqual(len(review_queries), 1, f"Expected 1 streamed review query, got {len(review_queries)}")

                # Verify exact cursor parity: page1 + page2 matches stepping limit=1 across the same prefix.
                page2 = f.service.read_coordination(pid, after=page1.next_cursor, limit=2)
                self.assertEqual(len(page2.items), 2)
                combined = list(page1.items) + list(page2.items)
                stepped = []
                cursor = None
                while len(stepped) < len(combined):
                    step_page = f.service.read_coordination(pid, after=cursor, limit=1)
                    stepped.extend(step_page.items)
                    cursor = step_page.next_cursor
                self.assertEqual(stepped, combined)


if __name__ == "__main__":
    unittest.main()
