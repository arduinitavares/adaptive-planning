"""Regression, parity, and pre-/post-ANALYZE EQP tests for Build 32 optimizations.

Covers:
1. plan_tabs covering index (idx_plans_tab_cover) & exact base parity.
2. Shared store-global orphan precomputation & terminal-plan parity in plans.iter_plan_views.
3. Linear admin.resolve_store_hold / _declare_inventory_work & O(1) scoped invalidation.
4. All 7 secondary/partial index fixes including host_work_declared fail-closed fallback and
   upgraded analyzed-store (`sqlite_stat1`) index selection.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest import mock

from adaptive_planning import admin, plan_tabs, plans, recovery, resources, schema
from adaptive_planning.config import Config
from adaptive_planning.store import Store
from adaptive_planning.types import DomainError, HostWork, ResourceResolution, RoadmapStage
from tests.service_fixtures import FakeClock, checkpoint, context, draft, make_service, step, workspace
from tests.test_service_plans import complete_all_steps, insert_attempt


def _eqp_text(db: sqlite3.Connection, sql: str, params=()) -> str:
    return "\n".join(row[3] for row in db.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall())


def _restored_fixture(tc: unittest.TestCase, directory: Path):
    with make_service(directory) as f:
        backup = directory / "backup.sqlite"
        admin.backup_database(f.store, backup)
    admin.restore_database(Config(directory), backup, preserve_current=directory / "preserved.sqlite")
    restored = make_service(directory)
    tc.addCleanup(restored.cleanup)
    owner = restored.create(creation_id="owner")
    return restored, owner


def _run_inventory(f, owner, works=(), resolutions=(), complete=True):
    return f.service.execute(f.command(
        "resolve_store_hold",
        {
            "backup_cutoff": f.service.read_service_info().restore_cutoff,
            "inventory_complete": complete,
            "absent_work_inventory": works,
            "resource_resolutions": resolutions,
            "reason": "test inventory",
        },
        receipt=owner,
    ))


class TestPlanTabsCoveringIndexAndParity(unittest.TestCase):
    def test_plan_tabs_uses_covering_index_pre_and_post_analyze(self):
        with make_service() as f:
            ids = []
            for idx in range(20):
                d = replace(
                    draft(),
                    objective=f"Tab plan {idx}",
                    facts=("x" * 8000,),
                    roadmap=(RoadmapStage("r1", "Later", ("a",), "if needed"),) if idx == 5 else None,
                )
                rec = f.service.execute(f.command(
                    "create_plan", {"creation_id": f"tab-eqp-{idx}", "draft": d, "new_plan_intent": f"p{idx}"}
                ))
                pid = rec.current_metadata.plan_id
                ids.append(pid)
                if idx % 3 == 0:
                    complete_all_steps(f.store, pid)
                if idx == 2:
                    rev_draft = replace(f.service.read_plan(pid).draft, stop_reason="paused by owner")
                    f.service.execute(f.command(
                        "revise_plan",
                        {"draft": rev_draft, "reason": "pause", "authorization_change": None, "retire_steps": ()},
                        receipt=rec,
                    ))
                if idx == 4:
                    f.store.write(lambda db, pid=pid: plans._insert_event(
                        db, pid, None, "archive_plan", "owner", f.clock().isoformat(), {"summary": "archived"}
                    ))

            def check_eqp(db: sqlite3.Connection, stage: str):
                sql = f"""
                    WITH last_action AS (
                        SELECT plan_id, MAX(sequence) AS seq FROM events
                        WHERE kind IN ('archive_plan', 'restore_plan') GROUP BY plan_id
                    )
                    SELECT p.rowid, p.plan_id, p.generation, p.ownership_version,
                           {plan_tabs._PAUSED_SQL} AS paused,
                           CASE WHEN e.kind = 'archive_plan' THEN 'archived'
                                WHEN NOT ?
                                     AND {plan_tabs._UNBLOCKED_SQL} = 1
                                     AND EXISTS (SELECT 1 FROM steps s WHERE s.plan_id = p.plan_id)
                                     AND NOT EXISTS (
                                         SELECT 1 FROM steps s
                                         WHERE s.plan_id = p.plan_id AND s.state NOT IN ('complete', 'retired')
                                     )
                                     AND NOT EXISTS (
                                         SELECT 1 FROM attempts a
                                         WHERE a.plan_id = p.plan_id AND a.state IN ({plans._LIVE_SQL})
                                     )
                                     AND NOT EXISTS (
                                         SELECT 1 FROM holds h
                                         WHERE h.plan_id = p.plan_id AND h.active = 1
                                     )
                                     AND NOT EXISTS (
                                         SELECT 1 FROM resource_uses u
                                         WHERE u.plan_id = p.plan_id AND u.status != 'released'
                                     )
                                THEN 'completed'
                                ELSE 'open' END
                    FROM plans p
                    LEFT JOIN last_action a ON p.plan_id = a.plan_id
                    LEFT JOIN events e ON e.sequence = a.seq
                """
                eqp = _eqp_text(db, sql, (0,))
                self.assertIn("COVERING INDEX idx_plans_tab_cover", eqp, f"{stage}:\n{eqp}")
                self.assertNotIn("USE TEMP B-TREE FOR ORDER BY", eqp, f"{stage}:\n{eqp}")
                self.assertIn("idx_steps_unfinished", eqp, f"{stage}:\n{eqp}")
                self.assertIn("idx_attempts_live_plan", eqp, f"{stage}:\n{eqp}")
                self.assertIn("idx_holds_plan_active", eqp, f"{stage}:\n{eqp}")
                self.assertIn("idx_resource_uses_nonreleased_plan", eqp, f"{stage}:\n{eqp}")

                # Verify descending rowid ordering and pagination parity.
                members = plan_tabs._members(db)
                rowids = [r[0] for r in members]
                self.assertEqual(rowids, sorted(rowids, reverse=True))

            f.store.read(lambda db: check_eqp(db, "pre-ANALYZE"))
            f.store.write(lambda db: db.execute("ANALYZE"))
            f.store.read(lambda db: check_eqp(db, "post-ANALYZE"))

            # Verify read_tab counts & pagination match canonical read_plan status.
            open_p1 = f.service._run_read(lambda db: plan_tabs.read_tab(db, "open", None, None, 5))
            open_p2 = f.service._run_read(lambda db: plan_tabs.read_tab(db, "open", open_p1["next_cursor"], None, 20))
            open_back = f.service._run_read(lambda db: plan_tabs.read_tab(db, "open", None, open_p2["previous_cursor"], 5))
            self.assertEqual([p["plan_id"] for p in open_back["plans"]], [p["plan_id"] for p in open_p1["plans"]])
            done_tab = f.service._run_read(lambda db: plan_tabs.read_tab(db, "completed", None, None, 50))
            arch_tab = f.service._run_read(lambda db: plan_tabs.read_tab(db, "archived", None, None, 50))
            self.assertEqual(open_p1["counts"], {
                "open": len(open_p1["plans"]) + len(open_p2["plans"]),
                "completed": len(done_tab["plans"]),
                "archived": len(arch_tab["plans"]),
            })
            self.assertEqual([p["plan_id"] for p in arch_tab["plans"]], [ids[4]])
            paused_map = {p["plan_id"]: p["paused"] for p in open_p1["plans"] + open_p2["plans"]}
            self.assertTrue(paused_map[ids[2]])
            self.assertFalse(paused_map[ids[1]])

    def test_plan_tabs_exact_base_parity_for_empty_blobs_nul_malformed_and_cursor_fences(self):
        # 1. Valid escaped \u0000 in objective still uses covering index cleanly.
        with make_service() as f:
            p = f.service.execute(f.command(
                "create_plan",
                {"creation_id": "esc-nul", "draft": replace(draft(), objective="left\x00right"), "new_plan_intent": None},
            ))
            pid = p.current_metadata.plan_id
            complete_all_steps(f.store, pid)
            rows = f.store.read(plan_tabs._members)
            self.assertEqual(rows[0][4], 0)
            self.assertEqual(rows[0][5], "completed")

        # 2. Replacing an off-page completed plan's payload with '{}' or '[]' preserves
        #    exact base counts and cursor fences (Finding #4).
        for off_page_payload in ("{}", "[]"):
            with self.subTest(off_page_payload=off_page_payload), make_service() as f:
                done_ids = []
                for idx in range(10):
                    pid = f.create(creation_id=f"c-{idx}").current_metadata.plan_id
                    complete_all_steps(f.store, pid)
                    done_ids.append(pid)
                for idx in range(6):
                    f.create(creation_id=f"o-{idx}")
                page1 = f.service._run_read(lambda db: plan_tabs.read_tab(db, "open", None, None, 2))
                self.assertEqual(page1["counts"], {"open": 6, "completed": 10, "archived": 0})
                cursor = page1["next_cursor"]
                f.store.write(lambda db, raw=off_page_payload: db.execute(
                    "UPDATE plans SET payload=? WHERE plan_id=?", (raw, done_ids[0])
                ))
                page2 = f.service._run_read(lambda db: plan_tabs.read_tab(db, "open", cursor, None, 2))
                self.assertEqual(page2["counts"], {"open": 6, "completed": 10, "archived": 0})
                self.assertEqual(len(page2["plans"]), 2)

        # 3. Duplicate-key BLOBs and trailing raw NUL TEXT preserve exact SQLite base semantics.
        sqlite_parity_cases = (
            ("dup_blob_null_first", b'{"draft":{"stop_reason":null,"stop_reason":"paused"}}', 0, "completed"),
            ("dup_blob_str_first", b'{"draft":{"stop_reason":"paused","stop_reason":null}}', 1, "open"),
            ("trailing_nul_unpaused", '{"draft":{"stop_reason":null}}\x00junk', 0, "completed"),
            ("trailing_nul_paused", '{"draft":{"stop_reason":"p"}}\x00junk', 1, "open"),
            ("json5_extension", "{a:1}", 0, "completed"),
        )
        for label, raw_val, expected_paused, expected_tab in sqlite_parity_cases:
            with self.subTest(label=label), make_service() as f:
                pid = f.create(creation_id=f"par-{label}").current_metadata.plan_id
                complete_all_steps(f.store, pid)
                f.store.write(lambda db, v=raw_val: db.execute("UPDATE plans SET payload=? WHERE plan_id=?", (v, pid)))
                rows = f.store.read(plan_tabs._members)
                self.assertEqual(rows[0][4], expected_paused)
                self.assertEqual(rows[0][5], expected_tab)

        # 4. Malformed JSON, invalid UTF-8 BLOB, and invalid UTF-8 TEXT raise sqlite3.OperationalError
        #    identically to base while still allowing ensure_indexes to create idx_plans_tab_cover safely.
        for label, sql_expr, param in (
            ("malformed", "?", "{not-json"),
            ("invalid_utf8_blob", "?", b"\xff\xfe"),
            ("invalid_utf8_text", "CAST(x'FF' AS TEXT)", None),
        ):
            with self.subTest(label=label), TemporaryDirectory() as tmp:
                db_path = Path(tmp) / "planning.sqlite"
                clock = FakeClock()
                with Store(db_path, clock, host_id="h1") as store:
                    def seed_bad(db: sqlite3.Connection, expr=sql_expr, p=param):
                        if p is None:
                            db.execute(
                                f"INSERT INTO plans VALUES('p-bad','g-bad',1,'planning','t',1,'2026-01-01','2026-01-01',{expr})"
                            )
                        else:
                            db.execute(
                                f"INSERT INTO plans VALUES('p-bad','g-bad',1,'planning','t',1,'2026-01-01','2026-01-01',{expr})",
                                (p,),
                            )
                        db.execute(
                            "INSERT INTO steps VALUES('p-bad','a','A','complete','v1','{\"definition\":{},\"evidence\":[\"ok\"],\"ordinal\":0}')"
                        )
                    store.write(seed_bad)
                with closing(sqlite3.connect(db_path)) as raw:
                    raw.execute("DROP INDEX IF EXISTS idx_plans_tab_cover")
                    raw.commit()
                    raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                with Store(db_path, clock, host_id="h1") as upgraded:
                    with self.assertRaises(sqlite3.OperationalError):
                        upgraded.read(plan_tabs._members)


class TestSharedGlobalOrphansAndOmittedTerminalPlans(unittest.TestCase):
    def test_missing_orphan_declaration_fails_closed_for_list_and_single_plan(self):
        with TemporaryDirectory() as td:
            f, owner = _restored_fixture(self, Path(td))
            work = HostWork("w-0", "actor-0", "running", (), (workspace("/synthetic/sh-0", 101),), checkpoint().evidence)
            _run_inventory(f, owner, (work,), complete=True)
            other = f.create(creation_id="another")
            self.assertEqual(len(f.service.list_plans(include_terminal=True)), 2)
            f.store.write(lambda db: db.execute("DELETE FROM host_work_declarations"))
            with self.assertRaises(DomainError) as single:
                f.service.read_plan(other.current_metadata.plan_id)
            with self.assertRaises(DomainError) as listed:
                f.service.list_plans(include_terminal=True)
            self.assertEqual(listed.exception.code, single.exception.code)

    def test_iter_plan_views_computes_orphan_cohorts_once_and_preserves_immutability(self):
        with TemporaryDirectory() as td:
            f, owner = _restored_fixture(self, Path(td))
            works = (
                HostWork("w-0", "actor-0", "running", (), (workspace("/synthetic/sh-0", 101),), checkpoint().evidence),
                HostWork("w-1", "actor-1", "running", (), (workspace("/synthetic/sh-1", 102), workspace("/synthetic/sh-1b", 103)), checkpoint().evidence),
                HostWork("w-2", "actor-2", "running", (), (workspace("/synthetic/sh-2", 104),), checkpoint().evidence),
            )
            _run_inventory(f, owner, works, complete=True)
            extra_plans = [f.create(creation_id=f"plan-{i}") for i in range(7)]
            # Give one plan an owned resource use as well to test mixed plan + orphan merge.
            rid_owned = f.register(workspace("/synthetic/owned-merge", 110), extra_plans[0])
            f.service.execute(f.command(
                "assign_step",
                {"step_id": "a", "assignee": "worker-a", "context": context(rid_owned)},
                receipt=extra_plans[0],
            ))

            with mock.patch.object(resources, "orphan_cohort", wraps=resources.orphan_cohort) as cohort_spy, \
                    mock.patch.object(resources, "orphan_reservation_projections", wraps=resources.orphan_reservation_projections) as orph_spy:
                views = f.service.list_plans(include_terminal=True)
            self.assertEqual(len(views), 8)
            self.assertEqual(orph_spy.call_count, 1)
            self.assertEqual(cohort_spy.call_count, len(works))

            # Exact parity against single-plan read_plan for every plan.
            for view in views:
                single = f.service.read_plan(view.plan_id)
                self.assertEqual(plans.to_jsonable(view), plans.to_jsonable(single))

            # Mutating returned dict from reservation_projections must never mutate shared precomputed_orphans.
            def check_immutability(db: sqlite3.Connection):
                shared = resources.orphan_reservation_projections(db)
                snapshot_before = dict(shared[0])
                proj1, h1 = resources.reservation_projections(db, extra_plans[0].current_metadata.plan_id, precomputed_orphans=shared)
                proj2, h2 = resources.reservation_projections(db, extra_plans[1].current_metadata.plan_id, precomputed_orphans=shared)
                direct1, dh1 = resources.reservation_projections(db, extra_plans[0].current_metadata.plan_id)
                direct2, dh2 = resources.reservation_projections(db, extra_plans[1].current_metadata.plan_id)
                self.assertEqual((proj1, h1), (direct1, dh1))
                self.assertEqual((proj2, h2), (direct2, dh2))
                self.assertEqual(list(proj1.keys()), list(direct1.keys()))
                proj1.clear()
                proj2[-999] = None
                self.assertEqual(shared[0], snapshot_before)

            f.store.read(check_immutability)

            # When all plans are terminal/archived and include_terminal=False, orphan_reservation_projections is never called.
            for p in (owner, *extra_plans):
                pid = p.current_metadata.plan_id
                f.store.write(lambda db, pid=pid: plans._insert_event(
                    db, pid, None, "archive_plan", "owner", f.clock().isoformat(), {"summary": "archived"}
                ))
            with mock.patch.object(resources, "orphan_reservation_projections", wraps=resources.orphan_reservation_projections) as orph_spy:
                self.assertEqual(f.service.list_plans(include_terminal=False), ())
                self.assertEqual(orph_spy.call_count, 0)

    def test_omitted_terminal_plans_preserve_base_parity(self):
        with make_service() as f:
            done_ids = []
            for i in range(10):
                rec = f.create(creation_id=f"done-{i}")
                pid = rec.current_metadata.plan_id
                complete_all_steps(f.store, pid)
                done_ids.append(pid)
            open_ids = [f.create(creation_id=f"open-{i}").current_metadata.plan_id for i in range(3)]
            # Also add a stopped plan whose steps are complete -> must NOT be skipped!
            r_stopped = f.create(creation_id="stopped-complete")
            rev_d = replace(f.service.read_plan(r_stopped.current_metadata.plan_id).draft, stop_reason="paused")
            f.service.execute(f.command(
                "revise_plan", {"draft": rev_d, "reason": "stop", "authorization_change": None, "retire_steps": ()},
                receipt=r_stopped,
            ))
            complete_all_steps(f.store, r_stopped.current_metadata.plan_id)

            views = f.service.list_plans(include_terminal=False)
            self.assertEqual({v.plan_id for v in views}, {*open_ids, r_stopped.current_metadata.plan_id})

            # Oversized (>=4300 bytes) valid history event still succeeds cleanly.
            f.store.write(lambda db: db.execute(
                "UPDATE events SET payload = ? WHERE plan_id = ? AND plan_revision = 1",
                (json.dumps({"summary": "s" * 5000}), done_ids[0]),
            ))
            views_big_ev = f.service.list_plans(include_terminal=False)
            self.assertEqual({v.plan_id for v in views_big_ev}, {*open_ids, r_stopped.current_metadata.plan_id})

        # Fail-closed parity checks on omitted completed plans.
        failure_cases = (
            ("missing_revision", "DELETE FROM events WHERE plan_id = ? AND plan_revision = 1", (), DomainError),
            ("non_object_event", "UPDATE events SET payload = '[]' WHERE plan_id = ? AND plan_revision = 1", (), AttributeError),
            ("malformed_event", "UPDATE events SET payload = '{bad' WHERE plan_id = ? AND plan_revision = 1", (), ValueError),
            ("trailing_nul_event", "UPDATE events SET payload = ? WHERE plan_id = ? AND plan_revision = 1", ('{"summary":"ok"}\x00junk',), ValueError),
            ("int_digit_bomb", "UPDATE events SET payload = ? WHERE plan_id = ? AND plan_revision = 1", ('{"x":' + '9' * 4500 + '}',), ValueError),
            ("missing_draft", "UPDATE plans SET payload = '{}' WHERE plan_id = ?", (), KeyError),
        )
        for label, sql, extra_params, expected_exc in failure_cases:
            with self.subTest(label=label), make_service() as f:
                pid = f.create(creation_id=f"fail-{label}").current_metadata.plan_id
                complete_all_steps(f.store, pid)
                f.store.write(lambda db, q=sql, ep=extra_params, p=pid: db.execute(q, (*ep, p)))
                with self.assertRaises(expected_exc):
                    f.service.read_plan(pid)
                with self.assertRaises(expected_exc):
                    f.service.list_plans(include_terminal=False)

        # Sequential error precedence: earlier open plan exceeding max_bytes fails with limit_exceeded
        # before reaching a later completed plan with missing history.
        with make_service() as f:
            open_rec = f.create(creation_id="first-open")
            done_rec = f.create(creation_id="second-corrupt-done")
            done_pid = done_rec.current_metadata.plan_id
            complete_all_steps(f.store, done_pid)
            f.store.write(lambda db: db.execute("DELETE FROM events WHERE plan_id = ? AND plan_revision = 1", (done_pid,)))
            with self.assertRaises(DomainError) as ctx:
                f.service.list_plans(include_terminal=False, max_bytes=100)
            self.assertEqual(ctx.exception.code, "limit_exceeded")

    def test_terminal_batching_preserves_python_draft_last_key_unicode_utf8_and_int_limit_parity(self):
        # Finding #2: duplicate keys, \uXXXX-escaped keys, invalid UTF-8 TEXT, and 4301-digit integers in draft.
        with make_service() as f:
            base_pid = f.create(creation_id="seed-dup").current_metadata.plan_id
            base_raw = f.store.read(lambda db: db.execute("SELECT payload FROM plans WHERE plan_id=?", (base_pid,)).fetchone()[0])
            base_draft_str = json.dumps(json.loads(base_raw)["draft"], sort_keys=True)
            inner = base_draft_str[1:-1]  # keys inside {"..."}

        non_terminal_payloads = (
            ("dup_stop_reason", f'{{"draft":{{{inner},"stop_reason":null,"stop_reason":"paused"}}}}', "stopped"),
            ("dup_block_reason", f'{{"draft":{{{inner},"block_reason":null,"block_reason":"waiting"}}}}', "blocked"),
            ("dup_draft_key", f'{{"draft":{base_draft_str},"draft":{{{inner},"stop_reason":"paused"}}}}', "stopped"),
            ("dup_roadmap_nonempty",
             '{"draft":{' + inner + ',"roadmap":[],"roadmap":[{"stage_id":"r1","title":"Later","dependencies":["a"],"condition":"if"}]}}',
             "blocked"),
            ("escaped_stop_key", f'{{"draft":{{{inner},"\\u0073top_reason":"paused"}}}}', "stopped"),
        )
        for label, raw_payload, expected_status in non_terminal_payloads:
            with self.subTest(label=label), make_service() as f:
                pid = f.create(creation_id=f"nk-{label}").current_metadata.plan_id
                complete_all_steps(f.store, pid)
                f.store.write(lambda db, raw=raw_payload: db.execute("UPDATE plans SET payload=? WHERE plan_id=?", (raw, pid)))
                views = f.service.list_plans(include_terminal=False)
                self.assertEqual(len(views), 1, f"{label} was silently omitted")
                self.assertEqual(views[0].plan_id, pid)
                self.assertEqual(views[0].status, expected_status)

        # Duplicate roadmap ending in invalid type raises DomainError("invalid").
        with make_service() as f:
            pid = f.create(creation_id="dup-bad-rm").current_metadata.plan_id
            complete_all_steps(f.store, pid)
            raw = f'{{"draft":{{{inner},"roadmap":[],"roadmap":"oops"}}}}'
            f.store.write(lambda db: db.execute("UPDATE plans SET payload=? WHERE plan_id=?", (raw, pid)))
            with self.assertRaises(DomainError) as ctx:
                f.service.list_plans(include_terminal=False)
            self.assertEqual(ctx.exception.code, "invalid")

        # Invalid UTF-8 TEXT in plans.payload raises OperationalError identically to read_plan.
        with make_service() as f:
            pid = f.create(creation_id="bad-utf8-draft").current_metadata.plan_id
            complete_all_steps(f.store, pid)
            f.store.write(lambda db: db.execute("UPDATE plans SET payload = CAST(x'FF' AS TEXT) WHERE plan_id=?", (pid,)))
            with self.assertRaises(sqlite3.OperationalError):
                f.service.read_plan(pid)
            with self.assertRaises(sqlite3.OperationalError):
                f.service.list_plans(include_terminal=False)

        # 4,301-digit integer in plans.payload raises ValueError identically to read_plan.
        with make_service() as f:
            pid = f.create(creation_id="big-int-draft").current_metadata.plan_id
            complete_all_steps(f.store, pid)
            raw = f'{{"draft":{{{inner},"extra_num":' + ("9" * 4301) + "}}"
            f.store.write(lambda db: db.execute("UPDATE plans SET payload=? WHERE plan_id=?", (raw, pid)))
            with self.assertRaises(ValueError):
                f.service.read_plan(pid)
            with self.assertRaises(ValueError):
                f.service.list_plans(include_terminal=False)

    def test_terminal_history_bounded_top100_10k_events_and_failure_parity(self):
        # Finding #5: 1 completed plan with 10,000 retained events must stay strictly bounded to top 100
        # without ROW_NUMBER() or full-history scan (pre- and post-ANALYZE).
        with make_service() as f:
            pid = f.create(creation_id="ten-k-hist").current_metadata.plan_id
            complete_all_steps(f.store, pid)

            def seed_10k(db: sqlite3.Connection):
                ts = "2026-10-06T12:00:00+00:00"
                # Plant corrupt JSON on event revision 50 (OUTSIDE latest 100 of 10,000):
                # proves revisions 1..9900 are never scanned or decoded.
                rows = [
                    (pid, rev, "revise_plan", "owner", ts, "{corrupt-outside-100" if rev == 50 else '{"summary":"ok"}')
                    for rev in range(2, 10001)
                ]
                db.executemany(
                    "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) VALUES(?,?,?,?,?,?)",
                    rows,
                )
                db.execute("UPDATE plans SET revision = 10000 WHERE plan_id = ?", (pid,))

            f.store.write(seed_10k)
            for stage in ("pre-ANALYZE", "post-ANALYZE"):
                if stage == "post-ANALYZE":
                    f.store.write(lambda db: db.execute("ANALYZE"))
                t0 = time.perf_counter()
                views = f.service.list_plans(include_terminal=False)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertEqual(views, ())
                self.assertLess(elapsed_ms, 50.0, f"{stage} 10k-event omitted plan took {elapsed_ms:.2f} ms")

        # Finding #3a: invalid UTF-8 TEXT in current event's payload, kind, or published_at raises OperationalError.
        for col in ("payload", "kind", "published_at"):
            with self.subTest(col=col), make_service() as f:
                pid = f.create(creation_id=f"utf8-ev-{col}").current_metadata.plan_id
                complete_all_steps(f.store, pid)
                f.store.write(lambda db, c=col: db.execute(
                    f"UPDATE events SET {c} = CAST(x'FF' AS TEXT) WHERE plan_id = ? AND plan_revision = 1",
                    (pid,),
                ))
                with self.assertRaises(sqlite3.OperationalError):
                    f.service.read_plan(pid)
                with self.assertRaises(sqlite3.OperationalError):
                    f.service.list_plans(include_terminal=False)

        # Finding #3b: lowered sys.set_int_max_str_digits(640) catches 641-digit event integer identically to base.
        with make_service() as f:
            pid = f.create(creation_id="int-641").current_metadata.plan_id
            complete_all_steps(f.store, pid)
            f.store.write(lambda db: db.execute(
                "UPDATE events SET payload = ? WHERE plan_id = ? AND plan_revision = 1",
                ('{"summary":"ok","n":' + ("9" * 641) + "}", pid),
            ))
            old_limit = sys.get_int_max_str_digits()
            sys.set_int_max_str_digits(640)
            try:
                with self.assertRaises(ValueError):
                    f.service.read_plan(pid)
                with self.assertRaises(ValueError):
                    f.service.list_plans(include_terminal=False)
            finally:
                sys.set_int_max_str_digits(old_limit)

        # Finding #3c: missing revision + malformed step data raises history_incomplete (NOT KeyError).
        with make_service() as f:
            pid = f.create(creation_id="miss-rev-bad-step").current_metadata.plan_id
            complete_all_steps(f.store, pid)
            f.store.write(lambda db: (
                db.execute("UPDATE steps SET payload = '{}' WHERE plan_id = ?", (pid,)),
                db.execute("DELETE FROM events WHERE plan_id = ? AND plan_revision = 1", (pid,)),
            ))
            with self.assertRaises(DomainError) as ctx:
                f.service.list_plans(include_terminal=False)
            self.assertEqual(ctx.exception.code, "history_incomplete")

        # Batch precedence: earlier completed plan missing revision raises history_incomplete BEFORE
        # a subsequent completed plan with invalid UTF-8 in plans.payload is decoded.
        with make_service() as f:
            p0 = f.create(creation_id="batch-prec-0").current_metadata.plan_id
            p1 = f.create(creation_id="batch-prec-1").current_metadata.plan_id
            complete_all_steps(f.store, p0)
            complete_all_steps(f.store, p1)
            f.store.write(lambda db: (
                db.execute("DELETE FROM events WHERE plan_id = ? AND plan_revision = 1", (p0,)),
                db.execute("UPDATE plans SET payload = CAST(x'FF' AS TEXT) WHERE plan_id = ?", (p1,)),
            ))
            with self.assertRaises(DomainError) as ctx:
                f.service.list_plans(include_terminal=False)
            self.assertEqual(ctx.exception.code, "history_incomplete")


class TestLinearResolveStoreHoldParity(unittest.TestCase):
    def test_resolve_store_hold_shares_single_registry_and_scopes_use_id_invalidation(self):
        with TemporaryDirectory() as td:
            d = Path(td)
            with make_service(d) as f:
                p = f.create(steps=(step("a"),), creation_id="owned-p")
                r_owned = f.register(workspace("/synthetic/owned-r", 300), p)
                f.service.execute(f.command(
                    "assign_step", {"step_id": "a", "assignee": "worker-a", "context": context(r_owned)}, receipt=p
                ))
                for i in range(15):
                    f.register(workspace(f"/synthetic/pre-{i}", 310 + i), p)
                backup = d / "backup.sqlite"
                admin.backup_database(f.store, backup)
            admin.restore_database(Config(d), backup, preserve_current=d / "preserved.sqlite")

            with make_service(d) as f:
                owner = f.create(creation_id="inv-owner")
                # Seed two pre-existing running orphans first.
                c_a = workspace("/synthetic/orph-a", 401)
                c_b = workspace("/synthetic/orph-b", 402)
                _run_inventory(
                    f, owner,
                    (
                        HostWork("w-pre-a", "act-a", "running", (), (c_a,), checkpoint().evidence),
                        HostWork("w-pre-b", "act-b", "running", (), (c_b,), checkpoint().evidence),
                    ),
                    complete=False,
                )
                # Look up orphan use_id for w-pre-a and owned use_id on p.
                pre_a_use, pre_a_rid = f.store.read(lambda db: db.execute(
                    "SELECT use_id, resource_id FROM resource_uses WHERE absent_work_id = 'w-pre-a'"
                ).fetchone())
                p_view = f.service.read_plan(p.current_metadata.plan_id)
                p_takeover = f.service.execute(replace(
                    f.command("takeover", {"expected_ownership_version": p_view.metadata.ownership_version, "reason": "own"}),
                    plan_id=p.current_metadata.plan_id,
                    generation=p_view.metadata.generation,
                    expected_revision=p_view.metadata.revision,
                    ownership_version=p_view.metadata.ownership_version,
                ))
                owned_use_id, owned_rid = f.store.read(lambda db: db.execute(
                    "SELECT use_id, resource_id FROM resource_uses WHERE plan_id = ? AND status = 'unresolved'",
                    (p.current_metadata.plan_id,),
                ).fetchone())

                # Batch of 20 stopped works matching existing resources + new claims, plus releasing
                # both an owned use_id and an orphan use_id (followed by w-pre-b unresolved) in ONE call!
                ev = checkpoint().evidence
                batch_works = (
                    *tuple(
                        HostWork(
                            f"w-batch-{i}", f"act-{i}", "stopped", (),
                            (workspace(f"/synthetic/pre-{i}", 310 + i) if i < 15 else workspace(f"/synthetic/new-{i}", 500 + i),),
                            ev,
                        )
                        for i in range(20)
                    ),
                    HostWork("w-pre-a", "act-a", "running", (), (c_a,), ev),
                )
                batch_resolutions = (
                    *tuple(ResourceResolution(None, f"w-batch-{i}", (), "stopped", f"stop {i}") for i in range(20)),
                    ResourceResolution(owned_use_id, None, (owned_rid,), "stopped", "stop owned use"),
                    ResourceResolution(pre_a_use, None, (pre_a_rid,), "stopped", "stop pre-a via use_id"),
                    ResourceResolution(None, "w-pre-b", (), "unresolved", "still running"),
                )
                cmd = f.command(
                    "resolve_store_hold",
                    {
                        "backup_cutoff": f.service.read_service_info().restore_cutoff,
                        "inventory_complete": True,
                        "absent_work_inventory": batch_works,
                        "resource_resolutions": batch_resolutions,
                        "reason": "test inventory",
                    },
                    receipt=p_takeover,
                )
                with mock.patch.object(resources._Registry, "__init__", autospec=True, side_effect=resources._Registry.__init__) as reg_spy:
                    f.service.execute(cmd)
                # Shared incremental _BatchImportState builds _Registry ONCE across all 21 works
                # (plus 2 calls inside reviews.release_resource_use for owned_use_id = 3 total, never 65!).
                self.assertEqual(reg_spy.call_count, 3)
                self.assertFalse(f.service.read_service_info().store_hold)
                # Only w-pre-b remains unresolved.
                remaining = f.store.read(lambda db: db.execute(
                    "SELECT absent_work_id FROM resource_uses WHERE plan_id IS NULL AND status != 'released'"
                ).fetchall())
                self.assertEqual(remaining, [("w-pre-b",)])

                # Scoped invalidation proof: releasing an orphan use_id and then attempting to stop
                # that same already-released resource on the same absent_work_id within ONE call
                # must see the freshly invalidated cohort (empty remaining) and raise invalid.
                pre_b_use, pre_b_rid = f.store.read(lambda db: db.execute(
                    "SELECT use_id, resource_id FROM resource_uses WHERE absent_work_id = 'w-pre-b'"
                ).fetchone())
                with self.assertRaises(DomainError) as stale_ctx:
                    _run_inventory(
                        f, p_takeover, (),
                        (
                            ResourceResolution(pre_b_use, None, (pre_b_rid,), "stopped", "release pre-b"),
                            ResourceResolution(None, "w-pre-b", (pre_b_rid,), "stopped", "stale second stop"),
                        ),
                        complete=False,
                    )
                self.assertEqual(stale_ctx.exception.code, "invalid")
                # Cleanly releasing pre-b by use_id then observing it as unresolved succeeds.
                _run_inventory(
                    f, p_takeover, (),
                    (
                        ResourceResolution(pre_b_use, None, (pre_b_rid,), "stopped", "release pre-b"),
                        ResourceResolution(None, "w-pre-b", (), "unresolved", "observe released pre-b"),
                    ),
                    complete=False,
                )
                self.assertEqual(
                    f.store.read(lambda db: db.execute(
                        "SELECT COUNT(*) FROM resource_uses WHERE plan_id IS NULL AND status != 'released'"
                    ).fetchone()[0]),
                    0,
                )

    def test_resolve_store_hold_preserves_stopped_work_and_claim_collapse_validation_errors(self):
        with TemporaryDirectory() as td:
            f, owner = _restored_fixture(self, Path(td))
            c1 = workspace("/synthetic/err-1", 601)
            c2 = workspace("/synthetic/err-2", 602)
            # Stopped work without whole-work stop resolution fails.
            with self.assertRaises(DomainError) as ctx:
                _run_inventory(f, owner, (HostWork("w-nostop", "a", "stopped", (), (c1,), checkpoint().evidence),), (), complete=False)
            self.assertEqual(ctx.exception.code, "invalid")
            # Stopped work with partial resource_ids fails.
            r1 = f.register(c1, owner)
            r2 = f.register(c2, owner)
            with self.assertRaises(DomainError) as ctx:
                _run_inventory(
                    f, owner,
                    (HostWork("w-partial", "a", "stopped", (r1, r2), (), checkpoint().evidence),),
                    (ResourceResolution(None, "w-partial", (r1,), "stopped", "only one"),),
                    complete=False,
                )
            self.assertEqual(ctx.exception.code, "invalid")
            # Duplicate claims collapsing to same canonical identity fail.
            with self.assertRaises(DomainError) as ctx:
                _run_inventory(
                    f, owner,
                    (HostWork("w-dup", "a", "running", (), (c1, c1), checkpoint().evidence),),
                    (),
                    complete=False,
                )
            self.assertEqual(ctx.exception.code, "invalid")

    def test_orphan_context_scoped_invalidation_is_strictly_linear_across_200_400_800(self):
        # Finding #6: invalidating K preloaded works one by one must visit O(1) declaration entries
        # per call (O(K) total), never scanning remaining _declarations keys (O(K^2)).
        class _CountingDict(dict):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.iter_steps = 0
                self.pops = 0

            def __iter__(self):
                for key in super().__iter__():
                    self.iter_steps += 1
                    yield key

            def pop(self, *args):
                self.pops += 1
                return super().pop(*args)

        for count in (200, 400, 800):
            with self.subTest(count=count), make_service() as f:
                def check(db: sqlite3.Connection, n=count):
                    ctx = resources._OrphanContext(db)
                    work_ids = [f"w-{i}" for i in range(n)]
                    ctx._preloaded_work_ids = set(work_ids)
                    ctx._parents = {wid: (wid,) for wid in work_ids}
                    ctx._uses_by_work = {wid: [] for wid in work_ids}
                    ctx._members_by_work = {wid: [] for wid in work_ids}
                    tracked = _CountingDict({wid: {f"prod-{i}": [("inventory", "a", "running", "{}")]} for i, wid in enumerate(work_ids)})
                    ctx._declarations = tracked
                    for wid in work_ids:
                        ctx.invalidate_work(wid)
                    self.assertEqual(tracked.iter_steps, 0, "invalidate_work scanned _declarations keys")
                    self.assertEqual(tracked.pops, n)
                    self.assertEqual(len(tracked), 0)
                    self.assertEqual(len(ctx._preloaded_work_ids), 0)
                f.store.read(check)


class TestSevenSecondaryIndexesAndHostWorkDeclaredFallback(unittest.TestCase):
    def test_all_seven_secondary_indexes_hit_pre_and_post_analyze(self):
        with TemporaryDirectory() as td:
            f, owner = _restored_fixture(self, Path(td))
            pid = owner.current_metadata.plan_id

            def seed(db: sqlite3.Connection):
                restore_id = db.execute("SELECT restore_id FROM restore_origins LIMIT 1").fetchone()[0]
                epoch, host = db.execute("SELECT epoch, host_id FROM installation WHERE id=1").fetchone()
                ts = "2026-10-06T12:00:00+00:00"
                att_pay = json.dumps({"last_activity": "2026-10-06T11:00:00+00:00", "definition": {"step_id": "a", "definition_version": "v1"}}, sort_keys=True)
                for i in range(100):
                    st = "accepted" if i < 95 else ("stale" if i < 98 else "active")
                    db.execute(
                        "INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (pid, f"att-{i:03d}", "a", "w", st, 1, "v1", ts, None if i >= 95 else ts, att_pay),
                    )
                for i in range(40):
                    db.execute("INSERT INTO holds VALUES(?,?,?,?,?)", (f"h-{i:03d}", pid, "r", 1 if i < 5 else 0, ts))
                for i in range(40):
                    db.execute(
                        "INSERT INTO imports VALUES(?,?,?,?,?,?,?)",
                        (f"imp-{i:03d}", host, f"dir-{i:03d}", f"task-{i:03d}", pid, "0" * 64, ts),
                    )
                for i in range(40):
                    db.execute("INSERT INTO restore_attempt_origins VALUES(?,?,?,?)", (restore_id, pid, f"att-{i:03d}", "{}"))
                att_res = json.dumps({"v": 1, "device": "7", "inode": "777", "case_insensitive": False, "external_identity": None}, sort_keys=True, separators=(",", ":"))
                db.execute("INSERT INTO resources VALUES('res-7',?,'workspace',NULL,?,'/synthetic/r7','active',?)", (host, att_res, ts))
                for i in range(400):
                    wid, uid, prod = f"wid-{i:03d}", f"uid-{i:03d}", f"prod-{i:03d}"
                    db.execute("INSERT INTO absent_host_work VALUES(?,?,?,?,?,?,?,?,?)", (wid, host, "res-7", "workspace", "a", "unresolved", ts, uid, prod))
                    db.execute("INSERT INTO absent_host_work_members VALUES(?,?,?)", (wid, "res-7", "workspace"))
                    db.execute("INSERT INTO resource_uses VALUES(?, 'res-7', NULL, NULL, ?, 'workspace', 'unresolved', ?)", (uid, wid, ts))
                    db.execute("INSERT INTO host_work_declarations VALUES(?, ?, 'inventory', 'a', 'running', '{}', ?)", (prod, wid, ts))
                    ev = json.dumps({"absent_work_id": wid, "actor": "a", "producer_id": prod, "record_digest": "0" * 64}, sort_keys=True)
                    db.execute("INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) VALUES(NULL,NULL,'host_work_declared','local-administrator',?,?)", (ts, ev))

            f.store.write(seed)

            hw_expr = schema.HOST_WORK_DECLARED_PRODUCER_EXPR
            cases = (
                ("recovery_attempts_live", "idx_attempts_live_plan",
                 "SELECT attempt_id FROM attempts WHERE plan_id=? AND state IN ('assigned','active','submitted','stale') AND state != 'stale' ORDER BY rowid", (pid,)),
                ("holds_plan", "idx_holds_plan",
                 "SELECT rowid, hold_id, active, reason FROM holds WHERE plan_id = ? ORDER BY rowid", (pid,)),
                ("holds_active_preserved", "idx_holds_plan_active",
                 "SELECT hold_id, reason FROM holds WHERE plan_id = ? AND active = 1 ORDER BY rowid", (pid,)),
                ("imports_host_task", "idx_imports_host_task",
                 "SELECT import_id, source_directory_id, plan_id FROM imports WHERE host_id = ? AND original_task_id = ?", ("synthetic-host", "task-010")),
                ("restore_attempt_origins_plan_att", "idx_restore_attempt_origins_plan_att",
                 "SELECT restore_id, payload FROM restore_attempt_origins WHERE plan_id=? AND attempt_id=?", (pid, "att-010")),
                ("host_work_declarations_work", "idx_host_work_declarations_work",
                 "SELECT producer_id, absent_work_id FROM host_work_declarations WHERE absent_work_id IN (SELECT value FROM json_each(?))", ('["wid-001","wid-002"]',)),
                ("absent_host_work_anchor", "idx_absent_host_work_anchor",
                 "SELECT 0,1,u.rowid,'reservation' FROM resource_uses u JOIN absent_host_work w ON w.anchor_use_id=u.use_id "
                 "WHERE u.plan_id IS NULL AND EXISTS(SELECT 1 FROM resource_uses remaining WHERE remaining.absent_work_id=w.absent_work_id AND remaining.status!='released')", ()),
                ("events_host_work_declared_producer", "idx_events_host_work_declared_producer",
                 f"SELECT actor, payload FROM events WHERE plan_id IS NULL AND plan_revision IS NULL AND kind='host_work_declared' AND {hw_expr} = ? "
                 f"UNION ALL "
                 f"SELECT actor, payload FROM events WHERE plan_id IS NULL AND plan_revision IS NULL AND kind='host_work_declared' AND {hw_expr} IS NULL", ("prod-010",)),
            )

            for stage in ("pre-ANALYZE", "post-ANALYZE"):
                if stage == "post-ANALYZE":
                    f.store.write(lambda db: db.execute("ANALYZE"))

                def verify(db: sqlite3.Connection, st=stage):
                    for label, expected_idx, sql, params in cases:
                        with self.subTest(stage=st, label=label):
                            eqp = _eqp_text(db, sql, params)
                            self.assertIn(expected_idx, eqp, f"{st} {label} missed {expected_idx}:\n{eqp}")
                            if label == "events_host_work_declared_producer":
                                self.assertEqual(eqp.count(expected_idx), 2, f"{st} both UNION ALL branches must use index:\n{eqp}")

                f.store.read(verify)

    def test_host_work_declared_index_non_ascii_oversized_and_corrupt_events_fail_closed(self):
        # 1. Valid ASCII, non-ASCII UTF-8 actor, and >=4300-byte actor all resolve cleanly via select_orphan_stop.
        with TemporaryDirectory() as td:
            f, owner = _restored_fixture(self, Path(td))
            works = (
                HostWork("w-ascii", "worker-ascii", "running", (), (workspace("/synthetic/hw-a", 801),), checkpoint().evidence),
                HostWork("w-utf8", "worker-José-🚀", "running", (), (workspace("/synthetic/hw-u", 802),), checkpoint().evidence),
                HostWork("w-long", "a" * 4400, "running", (), (workspace("/synthetic/hw-l", 803),), checkpoint().evidence),
            )
            _run_inventory(f, owner, works, complete=True)

            def check_all(db: sqlite3.Connection):
                # Verify ASCII event indexed with non-NULL producer_id, while UTF-8 and >=4300-byte indexed as NULL.
                hw_expr = schema.HOST_WORK_DECLARED_PRODUCER_EXPR
                indexed = {
                    json.loads(raw)["absent_work_id"]: expr_val
                    for raw, expr_val in db.execute(
                        f"SELECT payload, {hw_expr} FROM events "
                        f"WHERE plan_id IS NULL AND plan_revision IS NULL AND kind='host_work_declared'"
                    )
                }
                self.assertIsNotNone(indexed["w-ascii"])
                self.assertIsNone(indexed["w-utf8"])
                self.assertIsNone(indexed["w-long"])

                for wid in ("w-ascii", "w-utf8", "w-long"):
                    uid, rid = db.execute("SELECT use_id, resource_id FROM resource_uses WHERE absent_work_id=?", (wid,)).fetchone()
                    cohort, ids = resources.select_orphan_stop(db, uid, (rid,))
                    self.assertEqual(cohort["parent"][0], wid)
                    self.assertEqual(ids, [uid])

            f.store.read(check_all)

        # 2. Corrupt UNRELATED host_work_declared events MUST fail closed during select_orphan_stop on a clean work.
        corrupt_payloads = (
            ("malformed_json", "{broken"),
            ("dup_producer_key", '{"absent_work_id":"w","actor":"a","producer_id":"x","producer_id":"y","record_digest":"d"}'),
            ("dup_actor_key", '{"absent_work_id":"w","actor":"a","actor":"b","producer_id":"x","record_digest":"d"}'),
            ("dup_extra_key", '{"absent_work_id":"w","actor":"a","dup":1,"dup":2,"producer_id":"x","record_digest":"d"}'),
            ("trailing_nul", '{"absent_work_id":"w","actor":"a","producer_id":"x","record_digest":"d"}\x00junk'),
            ("non_object", "[]"),
            ("escaped_unicode_dup", '{"absent_work_id":"w","actor":"a","producer_id":"x","\\u0070roducer_id":"y","record_digest":"d"}'),
            ("invalid_utf8_blob", b"\xff\xfe"),
        )
        for label, bad_payload in corrupt_payloads:
            with self.subTest(label=label), TemporaryDirectory() as td:
                f, owner = _restored_fixture(self, Path(td))
                _run_inventory(
                    f, owner,
                    (HostWork("w-clean", "actor-clean", "running", (), (workspace("/synthetic/hw-c", 850),), checkpoint().evidence),),
                    complete=True,
                )
                uid, rid = f.store.read(lambda db: db.execute(
                    "SELECT use_id, resource_id FROM resource_uses WHERE absent_work_id='w-clean'"
                ).fetchone())
                f.store.write(lambda db, pay=bad_payload: db.execute(
                    "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                    "VALUES(NULL,NULL,'host_work_declared','local-administrator','2026-10-06T12:00:00+00:00',?)",
                    (pay,),
                ))
                with self.assertRaises((DomainError, UnicodeDecodeError)):
                    f.store.read(lambda db: resources.select_orphan_stop(db, uid, (rid,)))

        # 3. Finding #1: CAST(x'FF' AS TEXT) in an UNRELATED declaration's events.actor (or payload)
        #    must fail closed with OperationalError on release_resource_use both pre- and post-ANALYZE,
        #    leaving the clean orphan unresolved and appending no release event.
        for stage in ("pre-ANALYZE", "post-ANALYZE"):
            for col, expect_error in (
                ("actor", True),
                ("payload", True),
                ("published_at", False),
                ("kind", False),
            ):
                with self.subTest(stage=stage, col=col), TemporaryDirectory() as td:
                    f, owner = _restored_fixture(self, Path(td))
                    _run_inventory(
                        f, owner,
                        (
                            HostWork("w-clean", "actor-clean", "running", (), (workspace("/synthetic/f1-a", 860),), checkpoint().evidence),
                            HostWork("w-other", "actor-other", "running", (), (workspace("/synthetic/f1-b", 861),), checkpoint().evidence),
                        ),
                        complete=True,
                    )
                    clean_uid, clean_rid = f.store.read(lambda db: db.execute(
                        "SELECT use_id, resource_id FROM resource_uses WHERE absent_work_id='w-clean'"
                    ).fetchone())
                    other_seq = f.store.read(lambda db: db.execute(
                        "SELECT sequence FROM events WHERE kind='host_work_declared' "
                        "AND json_extract(payload, '$.absent_work_id') = 'w-other'"
                    ).fetchone()[0])
                    release_cmd = f.command(
                        "release_resource_use",
                        {"use_id": clean_uid, "resource_ids": (clean_rid,), "stopped": True, "reason": "stop clean"},
                        receipt=owner,
                    )
                    f.store.write(lambda db, c=col, seq=other_seq: db.execute(
                        f"UPDATE events SET {c} = CAST(x'FF' AS TEXT) WHERE sequence = ?", (seq,)
                    ))
                    if stage == "post-ANALYZE":
                        f.store.write(lambda db: db.execute("ANALYZE"))

                    if expect_error:
                        with self.assertRaises(sqlite3.OperationalError):
                            f.service.execute(release_cmd)
                        status_after = f.store.read(lambda db: db.execute(
                            "SELECT status FROM resource_uses WHERE use_id=?", (clean_uid,)
                        ).fetchone()[0])
                        self.assertEqual(status_after, "unresolved")
                        rel_events = f.store.read(lambda db: db.execute(
                            "SELECT COUNT(*) FROM events WHERE kind='release_resource_use'"
                        ).fetchone()[0])
                        self.assertEqual(rel_events, 0)
                    else:
                        f.service.execute(release_cmd)
                        status_after = f.store.read(lambda db: db.execute(
                            "SELECT status FROM resource_uses WHERE use_id=?", (clean_uid,)
                        ).fetchone()[0])
                        self.assertEqual(status_after, "released")

    def test_recovery_warnings_and_mark_stale_exclude_stale_and_accepted_attempts(self):
        with make_service() as f:
            p = f.create(steps=(step("a"), step("b"), step("c"), step("d"), step("e")))
            pid = p.current_metadata.plan_id
            a_assigned = f.assign(p, "a").committed["attempt_id"]
            a_active = f.start(p, f.assign(p, "b")).committed["attempt_id"]
            a_sub_rec = f.start(p, f.assign(p, "c"))
            f.submit(p, a_sub_rec, checkpoint())
            a_submitted = a_sub_rec.committed["attempt_id"]
            # Also seed an already-stale attempt and an accepted attempt.
            insert_attempt(f.store, pid, "att-already-stale", "d", "stale")
            insert_attempt(f.store, pid, "att-accepted", "e", "accepted")

            f.clock.advance(1000)
            now = f.clock()
            warnings = f.service._run_read(lambda db: recovery.recovery_warnings(db, pid, now, 900))
            overdue_ids = [item["attempt_id"] for item in warnings["overdue"]]
            self.assertEqual(set(overdue_ids), {a_assigned, a_active, a_submitted})
            self.assertNotIn("att-already-stale", overdue_ids)
            self.assertNotIn("att-accepted", overdue_ids)

            swept = f.service.execute(f.command("sweep_stale", {}, receipt=p)).committed["attempt_ids"]
            self.assertEqual(set(swept), {a_assigned, a_active, a_submitted})

    def test_upgraded_analyzed_store_refreshes_affected_table_stats_and_hits_all_new_indexes(self):
        new_indexes = (
            "idx_plans_tab_cover",
            "idx_restore_attempt_origins_plan_att",
            "idx_absent_host_work_anchor",
            "idx_host_work_declarations_work",
            "idx_holds_plan",
            "idx_events_host_work_declared_producer",
            "idx_imports_host_task",
        )
        with TemporaryDirectory() as td:
            db_path = Path(td) / "planning.sqlite"
            clock = FakeClock()
            # 1. Create a v2 store, simulate pre-Build-32 schema by dropping the 7 new indexes,
            #    seed realistic rows, run ANALYZE (populating sqlite_stat1), then add more rows
            #    (stale stats) before reopening Store to trigger ensure_indexes().
            with Store(db_path, clock, host_id="h1") as store:
                def seed_pre_upgrade(db: sqlite3.Connection):
                    for idx in new_indexes:
                        db.execute(f"DROP INDEX IF EXISTS {idx}")
                    ts = "2026-10-06T12:00:00+00:00"
                    big_pay = json.dumps({"draft": {"objective": "x" * 4000, "stop_reason": None, "block_reason": None, "roadmap": []}})
                    for i in range(60):
                        pid = f"p-{i:03d}"
                        db.execute("INSERT INTO plans VALUES(?,?,1,'planning','t',1,?,?,?)", (pid, f"g-{i}", ts, ts, big_pay))
                        db.execute("INSERT INTO steps VALUES(?,'a','A',?,'v1','{}')", (pid, "complete" if i % 2 == 0 else "pending"))
                        db.execute("INSERT INTO holds VALUES(?,?, 'r', ?, ?)", (f"ha-{i}", pid, 1, ts))
                        db.execute("INSERT INTO holds VALUES(?,?, 'r', ?, ?)", (f"hi-{i}", pid, 0, ts))
                        db.execute("INSERT INTO imports VALUES(?,'h1',?,?,?,'0',?)", (f"imp-{i}", f"d-{i}", f"t-{i}", pid, ts))
                    for j in range(400):
                        st = "accepted" if j < 390 else ("stale" if j < 395 else "active")
                        db.execute("INSERT INTO attempts VALUES('p-000',?,'a','w',?,1,'v1',NULL,NULL,'{}')", (f"att-{j}", st))
                    db.execute("INSERT INTO restore_origins VALUES('r1','ep0','ep1','h1','d','c','{}')")
                    for j in range(300):
                        db.execute("INSERT INTO restore_attempt_origins VALUES('r1','p-000',?,'{}')", (f"att-{j}",))
                    db.execute("INSERT INTO resources VALUES('res-u','h1','workspace',NULL,NULL,'/a','active',?)", (ts,))
                    for j in range(400):
                        wid, uid, prod = f"wu-{j}", f"uu-{j}", f"pu-{j}"
                        db.execute("INSERT INTO absent_host_work VALUES(?,'h1','res-u','workspace','a','unresolved',?,?,?)", (wid, ts, uid, prod))
                        db.execute("INSERT INTO absent_host_work_members VALUES(?,'res-u','workspace')", (wid,))
                        db.execute("INSERT INTO resource_uses VALUES(?,'res-u',NULL,NULL,?,'workspace','unresolved',?)", (uid, wid, ts))
                        db.execute("INSERT INTO host_work_declarations VALUES(?,?,'inventory','a','running','{}',?)", (prod, wid, ts))
                        ev = json.dumps({"absent_work_id": wid, "actor": "a", "producer_id": prod, "record_digest": "0" * 64}, sort_keys=True)
                        db.execute("INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) VALUES(NULL,NULL,'host_work_declared','local-administrator',?,?)", (ts, ev))
                    db.execute("ANALYZE")
                store.write(seed_pre_upgrade)

            # Reopen Store on the pre-analyzed v2 store: ensure_indexes() creates missing indexes
            # AND runs ANALYZE <table> for each affected table.
            with Store(db_path, clock, host_id="h1") as upgraded:
                hw_expr = schema.HOST_WORK_DECLARED_PRODUCER_EXPR
                plan_tabs_sql = f"""
                    WITH last_action AS (
                        SELECT plan_id, MAX(sequence) AS seq FROM events
                        WHERE kind IN ('archive_plan', 'restore_plan') GROUP BY plan_id
                    )
                    SELECT p.rowid, p.plan_id, p.generation, p.ownership_version,
                           {plan_tabs._PAUSED_SQL} AS paused,
                           CASE WHEN e.kind = 'archive_plan' THEN 'archived'
                                WHEN NOT ?
                                     AND {plan_tabs._UNBLOCKED_SQL} = 1
                                     AND EXISTS (SELECT 1 FROM steps s WHERE s.plan_id = p.plan_id)
                                     AND NOT EXISTS (SELECT 1 FROM steps s WHERE s.plan_id = p.plan_id AND s.state NOT IN ('complete', 'retired'))
                                     AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.plan_id = p.plan_id AND a.state IN ({plans._LIVE_SQL}))
                                     AND NOT EXISTS (SELECT 1 FROM holds h WHERE h.plan_id = p.plan_id AND h.active = 1)
                                     AND NOT EXISTS (SELECT 1 FROM resource_uses u WHERE u.plan_id = p.plan_id AND u.status != 'released')
                                THEN 'completed' ELSE 'open' END
                    FROM plans p LEFT JOIN last_action a ON p.plan_id = a.plan_id LEFT JOIN events e ON e.sequence = a.seq
                """
                checks = (
                    ("plan_tabs_cover", "COVERING INDEX idx_plans_tab_cover", plan_tabs_sql, (0,)),
                    ("recovery_live", "idx_attempts_live_plan",
                     "SELECT attempt_id FROM attempts WHERE plan_id=? AND state IN ('assigned','active','submitted','stale') AND state != 'stale' ORDER BY rowid", ("p-000",)),
                    ("holds_plan", "idx_holds_plan",
                     "SELECT rowid, hold_id, active, reason FROM holds WHERE plan_id = ? ORDER BY rowid", ("p-000",)),
                    ("holds_active", "idx_holds_plan_active",
                     "SELECT hold_id, reason FROM holds WHERE plan_id = ? AND active = 1 ORDER BY rowid", ("p-000",)),
                    ("imports_host_task", "idx_imports_host_task",
                     "SELECT import_id, source_directory_id, plan_id FROM imports WHERE host_id = ? AND original_task_id = ?", ("h1", "t-010")),
                    ("restore_att_origins", "idx_restore_attempt_origins_plan_att",
                     "SELECT restore_id, payload FROM restore_attempt_origins WHERE plan_id=? AND attempt_id=?", ("p-000", "att-010")),
                    ("hw_decl_work", "idx_host_work_declarations_work",
                     "SELECT producer_id, absent_work_id FROM host_work_declarations WHERE absent_work_id IN (SELECT value FROM json_each(?))", ('["wu-1","wu-2"]',)),
                    ("absent_anchor", "idx_absent_host_work_anchor",
                     "SELECT 0,1,u.rowid,'reservation' FROM resource_uses u JOIN absent_host_work w ON w.anchor_use_id=u.use_id "
                     "WHERE u.plan_id IS NULL AND EXISTS(SELECT 1 FROM resource_uses remaining WHERE remaining.absent_work_id=w.absent_work_id AND remaining.status!='released')", ()),
                    ("events_hw_decl", "idx_events_host_work_declared_producer",
                     f"SELECT actor, payload FROM events WHERE plan_id IS NULL AND plan_revision IS NULL AND kind='host_work_declared' AND {hw_expr} = ? "
                     f"UNION ALL "
                     f"SELECT actor, payload FROM events WHERE plan_id IS NULL AND plan_revision IS NULL AND kind='host_work_declared' AND {hw_expr} IS NULL", ("pu-10",)),
                )

                def verify(db: sqlite3.Connection):
                    for label, expected_idx, sql, params in checks:
                        with self.subTest(label=label):
                            eqp = _eqp_text(db, sql, params)
                            self.assertIn(expected_idx, eqp, f"{label} missed {expected_idx} on upgraded analyzed DB:\n{eqp}")
                    # Steady-state ensure_indexes executes zero DDL and zero ANALYZE.
                    trace: list[str] = []
                    db.set_trace_callback(trace.append)
                    try:
                        self.assertEqual(schema.ensure_indexes(db), ())
                    finally:
                        db.set_trace_callback(None)
                    self.assertFalse(any("ANALYZE" in s or "CREATE INDEX" in s for s in trace))

                upgraded.read(verify)

        # 2. Non-analyzed v2 store upgrade must NOT create sqlite_stat1.
        with TemporaryDirectory() as td:
            db_path = Path(td) / "planning.sqlite"
            clock = FakeClock()
            with Store(db_path, clock, host_id="h1") as store:
                store.write(lambda db: db.execute("DROP INDEX IF EXISTS idx_holds_plan"))
            with Store(db_path, clock, host_id="h1") as upgraded:
                has_stat1 = upgraded.read(lambda db: db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_stat1'"
                ).fetchone())
                self.assertIsNone(has_stat1)


if __name__ == "__main__":
    unittest.main()
