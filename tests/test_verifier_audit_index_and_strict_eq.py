"""Parity, fail-closed security, index-usage, and reuse regression tests for Build 21."""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from enum import IntEnum
import json
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from adaptive_planning import admin, plans, recovery, resources, reviews, schema
from adaptive_planning.config import Config
from adaptive_planning.store import Store
from adaptive_planning.types import DomainError, ResourceClaim, Review
from tests.service_fixtures import FakeClock, checkpoint, context, make_service, step, workspace


def _reference_canon_eq(a, b) -> bool:
    try:
        ca = json.dumps(a, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
        cb = json.dumps(b, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
        return ca == cb
    except (ValueError, TypeError, RecursionError):
        return False


def _worker_hb_command(f, receipt, attempt, observed: str, actor: str = "worker-a"):
    cmd = f.command(
        "report_activity",
        {"origin_worker": actor, "relay": None, "observed_activity": observed},
        receipt=receipt,
        attempt=attempt,
        refresh_metadata=False,
    )
    return replace(cmd, actor=actor, expected_revision=None, ownership_version=None, orchestrator_token=None)


class TestVerifierAuditIndexDDLAndQueryPlan(unittest.TestCase):
    def test_index_present_in_ddl_and_used_by_explain_query_plan(self):
        with make_service() as f:
            p = f.create(steps=(step("a", review_required=True),))
            pid = p.current_metadata.plan_id

            def check(db: sqlite3.Connection):
                indexes = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                self.assertIn("idx_events_plan_use_audit", indexes)
                self.assertIn("idx_events_plan_use_audit", dict(schema.NONUNIQUE_INDEX_STATEMENTS))
                sql = resources._use_audit_query()
                eqp = db.execute(f"EXPLAIN QUERY PLAN {sql}", (pid,)).fetchall()
                plan_txt = "\n".join(row[3] for row in eqp)
                self.assertEqual(len(eqp), 1, plan_txt)
                self.assertIn("SEARCH events USING INDEX idx_events_plan_use_audit (plan_id=? AND <expr>=?)", plan_txt)
                self.assertNotIn("SCAN", plan_txt)
                self.assertNotIn("USE TEMP B-TREE", plan_txt)

            f.store.read(check)

    def test_ensure_indexes_upgrades_preexisting_v2_db_even_with_corrupt_and_nontext_events(self):
        with TemporaryDirectory() as td:
            db_path = Path(td) / "planning.sqlite"
            clock = FakeClock()
            with Store(db_path, clock, host_id="h1") as store:
                def seed(db: sqlite3.Connection):
                    for payload in (
                        "{broken-json",
                        '{"a":1,"a":2}',
                        '{"a":1}\x00trailing',
                        b"\xde\xad\xbe\xef",
                        12345,
                        "[]",
                        '{"":' * 2000 + "1" + "}" * 2000,
                    ):
                        db.execute(
                            "INSERT INTO events(plan_id, kind, actor, published_at, payload) "
                            "VALUES(NULL, 'note', 'tester', '2026-01-01T00:00:00Z', ?)",
                            (payload,),
                        )
                    db.execute(
                        "INSERT INTO events(plan_id, kind, actor, published_at, payload) "
                        "VALUES(NULL, 'note', 'tester', '2026-01-01T00:00:00Z', "
                        "CAST(X'7B2278223A22FF227D' AS TEXT))"
                    )
                store.write(seed)

            with closing(sqlite3.connect(db_path)) as raw:
                raw.execute("DROP INDEX IF EXISTS idx_events_plan_use_audit")
                raw.commit()
                before = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                self.assertNotIn("idx_events_plan_use_audit", before)

            with Store(db_path, clock, host_id="h1") as upgraded:
                after = upgraded.read(
                    lambda db: {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                )
                self.assertIn("idx_events_plan_use_audit", after)

    def test_real_report_activity_heartbeats_produce_zero_index_entries(self):
        with make_service() as f:
            p = f.create(steps=(step("a", review_required=True),))
            pid = p.current_metadata.plan_id
            imp_rid = f.register(workspace("/synthetic/hb-sel-imp", 6101), p)
            ver_rid = f.register(workspace("/synthetic/hb-sel-ver", 6102), p)
            a = f.service.execute(f.command(
                "assign_step", {"step_id": "a", "assignee": "worker-a", "context": context(imp_rid)}, receipt=p,
            ))
            att_token = a.private.attempt_token
            a_started = f.start(p, a)
            cur = replace(a_started, private=a.private)
            for i in range(50):
                rec = f.service.execute(_worker_hb_command(f, p, cur, f"heartbeat-{i}"))
                cur = replace(cur, committed={**cur.committed, "version": rec.committed["version"]})
            f.submit(p, cur, checkpoint())
            f.service.execute(f.command(
                "reserve_verification",
                {"step_id": "a", "verifier": "reviewer-1", "context": context(ver_rid),
                 "handoff_from": None, "stopped_reason": None},
                receipt=p,
            ))

            def check(db: sqlite3.Connection):
                total_hb = db.execute(
                    "SELECT COUNT(*) FROM events WHERE plan_id=? AND kind='report_activity'", (pid,)
                ).fetchone()[0]
                self.assertEqual(total_hb, 50)
                indexed_hb = db.execute(
                    f"SELECT COUNT(*) FROM events WHERE plan_id=? AND kind='report_activity' "
                    f"AND ({schema.EVENTS_USE_AUDIT_EXPR}) = 1",
                    (pid,),
                ).fetchone()[0]
                self.assertEqual(indexed_hb, 0)
                indexed_ver = db.execute(
                    f"SELECT COUNT(*) FROM events WHERE plan_id=? AND kind='reserve_verification' "
                    f"AND ({schema.EVENTS_USE_AUDIT_EXPR}) = 1",
                    (pid,),
                ).fetchone()[0]
                self.assertEqual(indexed_ver, 1)

            f.store.read(check)

    def test_unindexed_db_and_old_sqlite_version_fallbacks_preserve_exact_parity(self):
        with make_service() as f:
            p = f.create(steps=(step("a", review_required=True),))
            pid = p.current_metadata.plan_id
            imp_rid = f.register(workspace("/synthetic/fb-imp", 6111), p)
            ver_rid = f.register(workspace("/synthetic/fb-ver", 6112), p)
            a = f.start(p, f.service.execute(f.command(
                "assign_step", {"step_id": "a", "assignee": "worker-a", "context": context(imp_rid)}, receipt=p,
            )))
            aid = a.committed["attempt_id"]
            f.submit(p, a, checkpoint())
            v = f.service.execute(f.command(
                "reserve_verification",
                {"step_id": "a", "verifier": "reviewer-1", "context": context(ver_rid),
                 "handoff_from": None, "stopped_reason": None},
                receipt=p,
            ))
            anchor = v.committed["use_id"]
            expected_ns, expected_owned = f.store.read(lambda db: resources.execution_uses(db, pid, aid))

            # Drop the partial expression index to simulate an unindexed / memory database.
            f.store.write(lambda db: db.execute("DROP INDEX idx_events_plan_use_audit"))
            ns_no_idx, owned_no_idx = f.store.read(lambda db: resources.execution_uses(db, pid, aid))
            self.assertEqual(ns_no_idx, expected_ns)
            self.assertEqual(owned_no_idx, expected_owned)

            # Simulate SQLite < 3.38 falling back to full scan.
            with mock.patch.object(sqlite3, "sqlite_version_info", (3, 37, 2)):
                self.assertEqual(resources._use_audit_query(), resources._USE_AUDIT_FULL_SQL)
                ns_old, owned_old = f.store.read(lambda db: resources.execution_uses(db, pid, aid))
                self.assertEqual(ns_old, expected_ns)
                self.assertEqual(owned_old, expected_owned)

            # Corrupt event still fails closed without the index.
            f.store.write(lambda db: db.execute(
                "UPDATE events SET payload=? WHERE sequence=(SELECT MIN(sequence) FROM events WHERE plan_id=?)",
                ('{"dup":1,"dup":1}', pid),
            ))
            with self.assertRaises(DomainError) as err:
                f.store.read(lambda db: resources.execution_uses(db, pid, aid))
            self.assertEqual(err.exception.code, "invalid")
            self.assertIn(anchor, expected_ns["groups"])


class TestVerifierAuditIndexTrickyJsonParity(unittest.TestCase):
    def _seed_verified_attempt(self):
        f = self.enterContext(make_service())
        p = f.create(steps=(step("a", review_required=True), step("b", review_required=True)))
        pid = p.current_metadata.plan_id
        imp0 = f.register(workspace("/synthetic/tricky-imp-0", 6201), p)
        ver0 = f.register(workspace("/synthetic/tricky-ver-0", 6202), p)
        a0 = f.service.execute(f.command(
            "assign_step", {"step_id": "a", "assignee": "worker-a", "context": context(imp0)}, receipt=p,
        ))
        a0_started = f.start(p, a0)
        cur0 = replace(a0_started, private=a0.private)
        f.service.execute(_worker_hb_command(f, p, cur0, "hb-before-ver"))
        f.submit(p, cur0, checkpoint())
        v0 = f.service.execute(f.command(
            "reserve_verification",
            {"step_id": "a", "verifier": "reviewer-a", "context": context(ver0),
             "handoff_from": None, "stopped_reason": None},
            receipt=p,
        ))
        return f, pid, a0.committed["attempt_id"], v0.committed["use_id"]

    def test_28_tricky_fail_closed_payloads_on_report_activity_all_enter_index_and_fail_closed(self):
        base_f, base_pid, base_aid, base_anchor = self._seed_verified_attempt()
        cases = [
            ("dup_top_diff", '{"a":1,"a":2}'),
            ("dup_top_same", '{"a":1,"a":1}'),
            ("dup_top_separated", '{"a":1,"b":2,"a":1}'),
            ("dup_top_null_first", '{"a":null,"a":1}'),
            ("dup_top_null_second", '{"a":1,"a":null}'),
            ("dup_top_both_null", '{"a":null,"a":null}'),
            ("dup_empty_key", '{"":1,"":1}'),
            ("dup_nested_2_diff", '{"x":{"a":1,"a":2}}'),
            ("dup_nested_3_same", '{"x":{"y":{"a":1,"a":1}}}'),
            ("dup_nested_4_null", '{"x":{"y":{"z":{"a":null,"a":1}}}}'),
            ("dup_escaped_slash_first", '{"a\\/b":1,"a/b":2}'),
            ("dup_escaped_slash_second", '{"a/b":1,"a\\/b":1}'),
            ("dup_escaped_quote", '{"a\\"b":1,"a\\"b":1}'),
            ("dup_obj_then_scalar", '{"a":{"x":1},"a":2}'),
            ("dup_two_objs", '{"a":{"x":1},"a":{"y":2}}'),
            ("dup_inside_array", '{"a":[{"k":1,"k":2}]}'),
            ("dup_on_heartbeat_shape", '{"attempt_id":"x","attempt_id":"x","step_id":"a","version":3}'),
            ("dup_in_activity", '{"attempt_id": "x", "definition_version": "v1", '
             '"observed_activity": {"x":1,"x":2}, "step_id": "a", "version": 3}'),
            ("dup_in_activity_array", '{"attempt_id": "x", "definition_version": "v1", '
             '"observed_activity": [{"x":1,"x":2}], "step_id": "a", "version": 3}'),
            ("escaped_use_id", f'{{"\\u0075se_id":"{base_anchor}"}}'),
            ("cross_kind_literal_use_id", json.dumps({"use_id": base_anchor, "observed_activity": "tampered"})),
            ("trailing_nul", '{"a":1}\x00junk'),
            ("embedded_nul", '{"a":"x\x00y"}'),
            ("unescaped_control_char", '{"a":"x\ny"}'),
            ("broken_json", "{broken"),
            ("trailing_comma", '{"a":1,}'),
            ("single_quotes", "{'a':1}"),
            ("non_object_array", "[1,2,3]"),
            ("non_object_string", '"hello"'),
            ("non_object_int", "123"),
            ("non_object_null", "null"),
            ("non_text_blob_invalid", b"\xde\xad\xbe\xef"),
            ("non_text_int", 42),
            ("non_text_real", 3.14),
            ("int_4301_digits", '{"n":' + "1" * 4301 + "}"),
            # Depth alone is valid JSON and some decoders handle 10,000 levels.
            # The duplicate at the leaf must fail even on those runtimes.
            ("deep_nested_duplicate", '{"":' * 10000 + '{"n":1,"n":2}' + "}" * 10000),
        ]
        self.assertGreaterEqual(len(cases), 30)

        hb_seq = base_f.store.read(lambda db: db.execute(
            "SELECT sequence FROM events WHERE plan_id=? AND kind='report_activity' ORDER BY sequence LIMIT 1",
            (base_pid,),
        ).fetchone()[0])
        orig_payload = base_f.store.read(lambda db: db.execute(
            "SELECT payload FROM events WHERE sequence=?", (hb_seq,),
        ).fetchone()[0])

        for label, payload in cases:
            with self.subTest(case=label):
                base_f.store.write(lambda db, pl=payload: db.execute(
                    "UPDATE events SET payload=? WHERE sequence=?", (pl, hb_seq),
                ))
                idx_flag = base_f.store.read(lambda db: db.execute(
                    f"SELECT ({schema.EVENTS_USE_AUDIT_EXPR}) FROM events WHERE sequence=?", (hb_seq,),
                ).fetchone()[0])
                self.assertEqual(idx_flag, 1, f"{label} MUST enter idx_events_plan_use_audit")
                with self.assertRaises(DomainError, msg=f"{label} MUST fail closed in execution_uses") as err:
                    base_f.store.read(lambda db: resources.execution_uses(db, base_pid, base_aid))
                self.assertEqual(err.exception.code, "invalid")
                with mock.patch.object(resources, "_use_audit_query", return_value=resources._USE_AUDIT_FULL_SQL):
                    with self.assertRaises(DomainError) as full:
                        base_f.store.read(lambda db: resources.execution_uses(db, base_pid, base_aid))
                self.assertEqual(full.exception.code, err.exception.code)
                # reservation_projections must conservatively fall back (actor="") instead of trusting the group.
                projected = base_f.store.read(lambda db: resources.reservation_projections(db, base_pid)[0])
                by_use = {v.use_id: v for v in projected.values()}
                self.assertEqual(by_use[base_anchor].actor, "", f"{label} MUST fail closed in reservation_projections")

        # Restore original clean heartbeat and verify normal proof succeeds again.
        base_f.store.write(lambda db: db.execute("UPDATE events SET payload=? WHERE sequence=?", (orig_payload, hb_seq)))
        ns, _ = base_f.store.read(lambda db: resources.execution_uses(db, base_pid, base_aid))
        self.assertIn(base_anchor, ns["groups"])

        # Also check NULL / non-TEXT storage classes in a NONE-affinity table evaluate predicate to 1 without SQLite error.
        with closing(sqlite3.connect(":memory:")) as mem:
            mem.execute("CREATE TABLE t (kind, actor, published_at, payload)")
            for row in (
                ("report_activity", "worker-a", "2026-01-01T00:00:00Z", None),
                (None, "worker-a", "2026-01-01T00:00:00Z", '{"a":1}'),
                ("report_activity", None, "2026-01-01T00:00:00Z", '{"a":1}'),
                ("report_activity", "worker-a", None, '{"a":1}'),
                (42, "worker-a", "2026-01-01T00:00:00Z", '{"a":1}'),
                ("report_activity", 42, "2026-01-01T00:00:00Z", '{"a":1}'),
                ("report_activity", "worker-a", 3.14, '{"a":1}'),
            ):
                mem.execute("DELETE FROM t")
                mem.execute("INSERT INTO t VALUES (?, ?, ?, ?)", row)
                self.assertEqual(mem.execute(f"SELECT ({schema.EVENTS_USE_AUDIT_EXPR}) FROM t").fetchone()[0], 1)

    def test_safe_false_positives_enter_index_without_breaking_valid_proof(self):
        f, pid, aid, anchor = self._seed_verified_attempt()
        hb_seq = f.store.read(lambda db: db.execute(
            "SELECT sequence FROM events WHERE plan_id=? AND kind='report_activity' ORDER BY sequence LIMIT 1",
            (pid,),
        ).fetchone()[0])
        for label, payload in (
            ("unexpected_shape", '{"future_field":"x"}'),
            ("nested_object", '{"x":{"a":1}}'),
            ("null_value", '{"a":null,"step_id":"a"}'),
            ("nested_null_value", '{"x":{"a":null}}'),
            ("array_value", '{"tags":["ok","clean"]}'),
            ("escaped_unicode_note", '{"note":"\\u0041"}'),
            ("valid_non_ascii_utf8", '{"note":"🧪"}'),
            ("literal_use_id_in_value", '{"note":"checked use_id field"}'),
            ("blob_valid_json_object", b'{"a":1}'),
            ("large_clean_object_4500_bytes", json.dumps({"note": "x" * 4500})),
        ):
            with self.subTest(case=label):
                f.store.write(lambda db, pl=payload: db.execute(
                    "UPDATE events SET payload=? WHERE sequence=?", (pl, hb_seq),
                ))
                idx_flag = f.store.read(lambda db: db.execute(
                    f"SELECT ({schema.EVENTS_USE_AUDIT_EXPR}) FROM events WHERE sequence=?", (hb_seq,),
                ).fetchone()[0])
                self.assertEqual(idx_flag, 1)
                ns, _ = f.store.read(lambda db: resources.execution_uses(db, pid, aid))
                self.assertIn(anchor, ns["groups"])

    def test_custom_int_max_str_digits_forces_full_scan_and_fails_closed(self):
        f, pid, aid, anchor = self._seed_verified_attempt()
        hb_seq = f.store.read(lambda db: db.execute(
            "SELECT sequence FROM events WHERE plan_id=? AND kind='report_activity' ORDER BY sequence LIMIT 1",
            (pid,),
        ).fetchone()[0])
        # A foreign shape always reaches the decoder, including when its
        # integer fits the default limit but exceeds a custom limit.
        payload_700 = '{"n":' + "9" * 700 + "}"
        f.store.write(lambda db: db.execute("UPDATE events SET payload=? WHERE sequence=?", (payload_700, hb_seq)))
        self.assertEqual(
            f.store.read(lambda db: db.execute(
                f"SELECT ({schema.EVENTS_USE_AUDIT_EXPR}) FROM events WHERE sequence=?", (hb_seq,),
            ).fetchone()[0]),
            1,
        )
        # Under default 4300 limit, 700 digits is legal JSON and passes.
        ns, _ = f.store.read(lambda db: resources.execution_uses(db, pid, aid))
        self.assertIn(anchor, ns["groups"])

        old_limit = sys.get_int_max_str_digits()
        try:
            sys.set_int_max_str_digits(640)
            self.assertEqual(resources._use_audit_query(), resources._USE_AUDIT_FULL_SQL)
            with self.assertRaises(DomainError) as err:
                f.store.read(lambda db: resources.execution_uses(db, pid, aid))
            self.assertEqual(err.exception.code, "invalid")

            # Unlimited (0) keeps the indexed query enabled and succeeds.
            sys.set_int_max_str_digits(0)
            self.assertEqual(resources._use_audit_query(), resources._USE_AUDIT_SQL)
            ns_unlim, _ = f.store.read(lambda db: resources.execution_uses(db, pid, aid))
            self.assertIn(anchor, ns_unlim["groups"])
        finally:
            sys.set_int_max_str_digits(old_limit)

    def test_invalid_utf8_text_before_and_after_verifier_events_matches_base_operational_error(self):
        # Invalid UTF-8 stored as SQLite TEXT passes SQLite's json_valid()=1 and PRAGMA integrity_check=ok,
        # yet Python's sqlite3 decoder raises OperationalError when reading the row.
        # Verify exact parity with base full-scan both BEFORE and AFTER verifier-group events.
        with make_service() as f:
            p = f.create(steps=(step("a", review_required=True), step("b", review_required=True)))
            pid = p.current_metadata.plan_id
            imp_a = f.register(workspace("/synthetic/utf8-imp-a", 6251), p)
            ver_a = f.register(workspace("/synthetic/utf8-ver-a", 6252), p)
            imp_b = f.register(workspace("/synthetic/utf8-imp-b", 6253), p)
            ver_b = f.register(workspace("/synthetic/utf8-ver-b", 6254), p)

            # Attempt A + verifier group A
            a0 = f.service.execute(f.command(
                "assign_step", {"step_id": "a", "assignee": "worker-a", "context": context(imp_a)}, receipt=p,
            ))
            a0_cur = replace(f.start(p, a0), private=a0.private)
            f.service.execute(_worker_hb_command(f, p, a0_cur, "hb-before-ver-a"))
            f.submit(p, a0_cur, checkpoint())
            v0 = f.service.execute(f.command(
                "reserve_verification",
                {"step_id": "a", "verifier": "reviewer-a", "context": context(ver_a),
                 "handoff_from": None, "stopped_reason": None},
                receipt=p,
            ))
            aid0, anchor0 = a0.committed["attempt_id"], v0.committed["use_id"]

            # Attempt B + verifier group B (created AFTER verifier group A)
            a1 = f.service.execute(f.command(
                "assign_step", {"step_id": "b", "assignee": "worker-a", "context": context(imp_b)}, receipt=p,
            ))
            a1_cur = replace(f.start(p, a1), private=a1.private)
            f.service.execute(_worker_hb_command(f, p, a1_cur, "hb-between-ver-a-and-b"))
            f.submit(p, a1_cur, checkpoint())
            v1 = f.service.execute(f.command(
                "reserve_verification",
                {"step_id": "b", "verifier": "reviewer-b", "context": context(ver_b),
                 "handoff_from": None, "stopped_reason": None},
                receipt=p,
            ))
            aid1, anchor1 = a1.committed["attempt_id"], v1.committed["use_id"]

            hb_before_a, hb_between = f.store.read(lambda db: [
                row[0] for row in db.execute(
                    "SELECT sequence FROM events WHERE plan_id=? AND kind='report_activity' ORDER BY sequence",
                    (pid,),
                )
            ])

            # 1) Plant invalid UTF-8 AFTER all verifier-group events:
            #    Both indexed scan and base full scan succeed for existing anchors (stop before trailing event),
            #    and both raise sqlite3.OperationalError when scanning past all anchors.
            trailing_seq = f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id, kind, actor, published_at, payload) "
                "VALUES(?, 'report_activity', 'worker-a', '2026-01-01T00:00:00Z', "
                "CAST(X'7B2278223A22FF227D' AS TEXT))",
                (pid,),
            ).lastrowid)
            meta = f.store.read(lambda db: db.execute(
                f"SELECT typeof(payload), json_valid(payload), ({schema.EVENTS_USE_AUDIT_EXPR}) "
                "FROM events WHERE sequence=?",
                (trailing_seq,),
            ).fetchone())
            self.assertEqual(meta, ("text", 1, 1))
            self.assertEqual(f.store.read(lambda db: db.execute("PRAGMA integrity_check").fetchone()[0]), "ok")

            for mode, query_sql in (("indexed", resources._USE_AUDIT_SQL), ("base_full", resources._USE_AUDIT_FULL_SQL)):
                with self.subTest(position="after_all", mode=mode), mock.patch.object(
                    resources, "_use_audit_query", return_value=query_sql
                ):
                    ns0, _ = f.store.read(lambda db: resources.execution_uses(db, pid, aid0))
                    ns1, _ = f.store.read(lambda db: resources.execution_uses(db, pid, aid1))
                    self.assertIn(anchor0, ns0["groups"])
                    self.assertIn(anchor1, ns1["groups"])
                    with self.assertRaises(sqlite3.OperationalError):
                        f.store.read(lambda db: list(resources._first_group_events(db, pid, {"missing-anchor"})))

            f.store.write(lambda db: db.execute("DELETE FROM events WHERE sequence=?", (trailing_seq,)))

            # 2) Plant invalid UTF-8 AFTER verifier A and BEFORE verifier B:
            #    Attempt A succeeds identically, while Attempt B and reservation_projections fail closed with OperationalError.
            orig_between = f.store.read(lambda db: db.execute(
                "SELECT payload FROM events WHERE sequence=?", (hb_between,),
            ).fetchone()[0])
            f.store.write(lambda db: db.execute(
                "UPDATE events SET payload = CAST(X'7B2278223A22FF227D' AS TEXT) WHERE sequence=?",
                (hb_between,),
            ))
            for mode, query_sql in (("indexed", resources._USE_AUDIT_SQL), ("base_full", resources._USE_AUDIT_FULL_SQL)):
                with self.subTest(position="between_a_and_b", mode=mode), mock.patch.object(
                    resources, "_use_audit_query", return_value=query_sql
                ):
                    ns0, _ = f.store.read(lambda db: resources.execution_uses(db, pid, aid0))
                    self.assertIn(anchor0, ns0["groups"])
                    with self.assertRaises(sqlite3.OperationalError):
                        f.store.read(lambda db: resources.execution_uses(db, pid, aid1))
                    with self.assertRaises(sqlite3.OperationalError):
                        f.store.read(lambda db: resources.reservation_projections(db, pid))
            f.store.write(lambda db: db.execute(
                "UPDATE events SET payload=? WHERE sequence=?", (orig_between, hb_between),
            ))

            # 3) Plant invalid UTF-8 BEFORE verifier A:
            #    Both execution_uses(aid0) and reservation_projections fail closed with OperationalError.
            f.store.write(lambda db: db.execute(
                "UPDATE events SET payload = CAST(X'7B2278223A22FF227D' AS TEXT) WHERE sequence=?",
                (hb_before_a,),
            ))
            for mode, query_sql in (("indexed", resources._USE_AUDIT_SQL), ("base_full", resources._USE_AUDIT_FULL_SQL)):
                with self.subTest(position="before_a", mode=mode), mock.patch.object(
                    resources, "_use_audit_query", return_value=query_sql
                ):
                    with self.assertRaises(sqlite3.OperationalError):
                        f.store.read(lambda db: resources.execution_uses(db, pid, aid0))
                    with self.assertRaises(sqlite3.OperationalError):
                        f.store.read(lambda db: resources.reservation_projections(db, pid))

    def test_metadata_columns_invalid_utf8_nul_and_nontext_enter_index_and_fail_closed_on_accept_and_resolve(self):
        # Verify invalid UTF-8, NUL bytes, and non-TEXT values in kind, actor, and published_at
        # on a preceding heartbeat all enter idx_events_plan_use_audit, and invalid UTF-8 fails
        # closed with OperationalError (preserving the attempt) identically to base on accept_step
        # and resolve_attempt.
        with make_service() as f:
            p = f.create(steps=(step("a", review_required=False),))
            pid = p.current_metadata.plan_id
            imp_rid = f.register(workspace("/synthetic/meta-imp", 6261), p)
            ver_rid = f.register(workspace("/synthetic/meta-ver", 6262), p)
            a = f.service.execute(f.command(
                "assign_step", {"step_id": "a", "assignee": "worker-a", "context": context(imp_rid)}, receipt=p,
            ))
            a_cur = replace(f.start(p, a), private=a.private)
            f.service.execute(_worker_hb_command(f, p, a_cur, "hb-meta-target"))
            cp = checkpoint()
            f.submit(p, a_cur, cp)
            v = f.service.execute(f.command(
                "reserve_verification",
                {"step_id": "a", "verifier": "reviewer-a", "context": context(ver_rid),
                 "handoff_from": None, "stopped_reason": None},
                receipt=p,
            ))
            aid, anchor = a.committed["attempt_id"], v.committed["use_id"]
            hb_seq, orig_kind, orig_actor, orig_pub = f.store.read(lambda db: db.execute(
                "SELECT sequence, kind, actor, published_at FROM events "
                "WHERE plan_id=? AND kind='report_activity' ORDER BY sequence LIMIT 1",
                (pid,),
            ).fetchone())

            def restore_hb():
                f.store.write(lambda db: db.execute(
                    "UPDATE events SET kind=?, actor=?, published_at=? WHERE sequence=?",
                    (orig_kind, orig_actor, orig_pub, hb_seq),
                ))

            # 1) NUL bytes and non-TEXT BLOBs (which bypass SQLite TEXT affinity) plus invalid UTF-8 TEXT
            #    in each metadata column MUST enter idx_events_plan_use_audit and match base full-scan behavior.
            for col in ("kind", "actor", "published_at"):
                for label, sql_expr, param in (
                    ("nul_byte", "?", "val\x00tail"),
                    ("ascii_blob", "?", b"ascii-blob"),
                    ("non_utf8_blob", "?", b"\xff\xfe"),
                    ("invalid_utf8_text", "CAST(X'FF' AS TEXT)", None),
                ):
                    with self.subTest(phase="predicate", col=col, kind=label):
                        if param is None:
                            f.store.write(lambda db, c=col, e=sql_expr: db.execute(
                                f"UPDATE events SET {c} = {e} WHERE sequence=?", (hb_seq,),
                            ))
                        else:
                            f.store.write(lambda db, c=col, v_arg=param: db.execute(
                                f"UPDATE events SET {c} = ? WHERE sequence=?", (v_arg, hb_seq),
                            ))
                        idx_flag = f.store.read(lambda db: db.execute(
                            f"SELECT ({schema.EVENTS_USE_AUDIT_EXPR}) FROM events WHERE sequence=?", (hb_seq,),
                        ).fetchone()[0])
                        self.assertEqual(idx_flag, 1, f"{col}={label} MUST enter idx_events_plan_use_audit")
                        if label != "invalid_utf8_text":
                            # Validly decodable NUL/non-TEXT values still return identical proof to base.
                            ns_idx, _ = f.store.read(lambda db: resources.execution_uses(db, pid, aid))
                            with mock.patch.object(resources, "_use_audit_query", return_value=resources._USE_AUDIT_FULL_SQL):
                                ns_full, _ = f.store.read(lambda db: resources.execution_uses(db, pid, aid))
                            self.assertEqual(ns_idx, ns_full)
                        restore_hb()

            # 2) Invalid UTF-8 in kind, actor, or published_at fails closed with OperationalError on accept_step
            #    and preserves the submitted attempt identically to base full scan.
            accept_cmd = f.command("accept_step", {
                "step_id": "a", "artifact": cp.artifact,
                "stopped_resource_ids": (), "stopped_reason": None,
            }, receipt=p, attempt=a)
            for col in ("kind", "actor", "published_at"):
                f.store.write(lambda db, c=col: db.execute(
                    f"UPDATE events SET {c} = CAST(X'FF' AS TEXT) WHERE sequence=?", (hb_seq,),
                ))
                for mode, query_sql in (("indexed", resources._USE_AUDIT_SQL), ("base_full", resources._USE_AUDIT_FULL_SQL)):
                    with self.subTest(op="accept_step", col=col, mode=mode), mock.patch.object(
                        resources, "_use_audit_query", return_value=query_sql
                    ):
                        with self.assertRaises(sqlite3.OperationalError):
                            f.service.execute(replace(accept_cmd, key=f"acc-{col}-{mode}"))
                        state = f.store.read(lambda db: db.execute(
                            "SELECT state FROM attempts WHERE plan_id=? AND attempt_id=?", (pid, aid),
                        ).fetchone()[0])
                        self.assertEqual(state, "submitted")
                restore_hb()

            # 3) Sweep stale + release verifier, then verify invalid UTF-8 in kind, actor, or published_at
            #    fails closed with OperationalError on resolve_attempt and preserves the stale attempt.
            f.service.execute(f.command("release_resource_use", {
                "use_id": anchor, "resource_ids": (ver_rid,), "stopped": True, "reason": "done verifying",
            }, receipt=p))
            f.clock.advance(901)
            f.service.execute(f.command("sweep_stale", {}, receipt=p))
            resolve_cmd = f.command("resolve_attempt", {
                "resolution": "release", "reason": "release stale attempt",
                "next_step_state": "pending", "stopped_resource_ids": (imp_rid,),
                "replacement_assignee": None, "replacement_context": None, "attached_context": None,
            }, receipt=p, attempt=a)
            for col in ("kind", "actor", "published_at"):
                f.store.write(lambda db, c=col: db.execute(
                    f"UPDATE events SET {c} = CAST(X'FF' AS TEXT) WHERE sequence=?", (hb_seq,),
                ))
                for mode, query_sql in (("indexed", resources._USE_AUDIT_SQL), ("base_full", resources._USE_AUDIT_FULL_SQL)):
                    with self.subTest(op="resolve_attempt", col=col, mode=mode), mock.patch.object(
                        resources, "_use_audit_query", return_value=query_sql
                    ):
                        with self.assertRaises(sqlite3.OperationalError):
                            f.service.execute(replace(resolve_cmd, key=f"res-{col}-{mode}"))
                        state = f.store.read(lambda db: db.execute(
                            "SELECT state FROM attempts WHERE plan_id=? AND attempt_id=?", (pid, aid),
                        ).fetchone()[0])
                        self.assertEqual(state, "stale")
                restore_hb()

    def test_50k_normal_ascii_heartbeats_produce_zero_index_entries_and_exact_eqp(self):
        with closing(sqlite3.connect(":memory:")) as con:
            schema.initialize_schema(con)
            con.execute(
                "INSERT INTO plans(plan_id,generation,revision,status,title,ownership_version,created_at,updated_at,payload) "
                "VALUES('p1','g1',1,'active','t',1,'ts','ts','{}')"
            )
            rows = [
                (
                    "p1",
                    i + 1,
                    "report_activity",
                    "worker-a",
                    "worker-a",
                    None,
                    "2026-01-01T00:00:00+00:00",
                    json.dumps({
                        "attempt_id": "00000000-0000-0000-0000-000000000001",
                        "definition_version": "v1",
                        "observed_activity": f"heartbeat-{i}",
                        "step_id": "s0",
                        "version": i + 2,
                    }, sort_keys=True, ensure_ascii=False),
                )
                for i in range(50_000)
            ]
            con.executemany(
                "INSERT INTO events(plan_id,plan_revision,kind,actor,origin_worker,relay,published_at,payload) "
                "VALUES(?,?,?,?,?,?,?,?)",
                rows,
            )
            total = con.execute("SELECT COUNT(*) FROM events WHERE plan_id='p1'").fetchone()[0]
            indexed = con.execute(
                f"SELECT COUNT(*) FROM events WHERE plan_id='p1' AND ({schema.EVENTS_USE_AUDIT_EXPR}) = 1"
            ).fetchone()[0]
            self.assertEqual(total, 50_000)
            self.assertEqual(indexed, 0)
            eqp = con.execute(f"EXPLAIN QUERY PLAN {resources._use_audit_query()}", ("p1",)).fetchall()
            plan_txt = "\n".join(row[3] for row in eqp)
            self.assertEqual(len(eqp), 1, plan_txt)
            self.assertIn("SEARCH events USING INDEX idx_events_plan_use_audit (plan_id=? AND <expr>=?)", plan_txt)
            self.assertNotIn("SCAN", plan_txt)
            self.assertNotIn("USE TEMP B-TREE", plan_txt)


class TestStrictJsonEqParity(unittest.TestCase):
    def test_exhaustive_strict_json_eq_matches_canon_bytes(self):
        class MyIntEnum(IntEnum):
            ONE = 1

        class MyStr(str):
            pass

        class MyFloat(float):
            pass

        class MyDict(dict):
            pass

        class MyList(list):
            pass

        class EvilStrKey:
            def __hash__(self):
                return hash("k")

            def __eq__(self, other):
                return other == "k"

        nan_val = float("nan")
        inf_val = float("inf")
        ninf_val = float("-inf")
        surr_str = "bad-\ud800-text"
        surr_dict = {"reason": surr_str}
        surr_key_dict = {surr_str: 1}
        nan_dict = {"v": nan_val}
        obj = object()
        big_int = 10**4301

        cyc_list: list = []
        cyc_list.append(cyc_list)
        cyc_dict: dict = {}
        cyc_dict["self"] = cyc_dict

        shared_sub = {"x": [1, 2], "y": "ok"}
        dag_a = {"left": shared_sub, "right": shared_sub}
        dag_b = {"right": {"y": "ok", "x": (1, 2)}, "left": {"x": [1, 2], "y": "ok"}}

        deep_250_a: dict = {"leaf": 1}
        deep_250_b: dict = {"leaf": 1}
        deep_250_c: dict = {"leaf": True}
        for _ in range(250):
            deep_250_a = {"n": deep_250_a}
            deep_250_b = {"n": deep_250_b}
            deep_250_c = {"n": deep_250_c}

        deep_10000: dict = {"leaf": 1}
        for _ in range(10000):
            deep_10000 = {"n": deep_10000}

        cases = [
            # Booleans, ints, floats, None strict type separation
            ("true_vs_1", True, 1, False),
            ("false_vs_0", False, 0, False),
            ("true_vs_true", True, True, True),
            ("false_vs_false", False, False, True),
            ("true_vs_false", True, False, False),
            ("none_vs_none", None, None, True),
            ("none_vs_false", None, False, False),
            ("none_vs_0", None, 0, False),
            ("none_vs_empty_str", None, "", False),
            ("int_vs_float", 1, 1.0, False),
            ("zero_int_vs_float", 0, 0.0, False),
            ("neg_zero_vs_pos_zero", -0.0, 0.0, False),
            ("pos_zero_vs_neg_zero", 0.0, -0.0, False),
            ("neg_zero_vs_neg_zero", -0.0, -0.0, True),
            ("pos_zero_vs_pos_zero", 0.0, 0.0, True),
            ("float_equal", 1.5, 1.5, True),
            ("float_diff", 1.5, 1.6, False),
            ("nested_neg_zero", {"v": [-0.0]}, {"v": [0.0]}, False),
            # Non-finite floats (including same object identity!)
            ("nan_same_obj", nan_val, nan_val, False),
            ("nan_diff_obj", float("nan"), float("nan"), False),
            ("inf_same_obj", inf_val, inf_val, False),
            ("ninf_same_obj", ninf_val, ninf_val, False),
            ("nan_dict_same_obj", nan_dict, nan_dict, False),
            # Surrogates and Unicode (including same object identity!)
            ("surr_str_same_obj", surr_str, surr_str, False),
            ("surr_str_copy", "bad-\ud800-text", "bad-" + "\ud800" + "-text", False),
            ("surr_dict_same_obj", surr_dict, surr_dict, False),
            ("surr_key_same_obj", surr_key_dict, surr_key_dict, False),
            ("unicode_emoji_eq", "🧪計画-ok", "🧪計画-ok", True),
            ("unicode_emoji_diff", "🧪計画-a", "🧪計画-b", False),
            # Dict key ordering, list vs tuple
            ("dict_key_order", {"a": 1, "b": 2}, {"b": 2, "a": 1}, True),
            ("dict_nested_order", {"x": {"b": [1, 2], "a": True}}, {"x": {"a": True, "b": (1, 2)}}, True),
            ("dict_empty", {}, {}, True),
            ("dict_len_mismatch", {"a": 1}, {"a": 1, "b": 2}, False),
            ("dict_key_mismatch", {"a": 1}, {"b": 1}, False),
            ("list_vs_tuple", [1, "a", None], (1, "a", None), True),
            ("list_vs_tuple_nested", [{"k": (1, [False])}], ({"k": [1, (False,)]},), True),
            ("list_len_mismatch", [1, 2], [1, 2, 3], False),
            ("list_vs_dict", [], {}, False),
            # Non-string dict keys
            ("int_key_vs_str_key", {1: "a"}, {"1": "a"}, True),
            ("str_key_vs_int_key", {"1": "a"}, {1: "a"}, True),
            ("none_key_vs_null_key", {None: "a"}, {"null": "a"}, True),
            ("bool_key_vs_true_key", {True: "a"}, {"true": "a"}, True),
            ("float_key_vs_str_key", {1.0: "a"}, {"1.0": "a"}, True),
            ("neg_zero_key_vs_str", {-0.0: "a"}, {"-0.0": "a"}, True),
            ("mixed_int_str_keys", {1: "a", "1": "b"}, {1: "a", "1": "b"}, False),
            ("nan_dict_key", {nan_val: "a"}, {nan_val: "a"}, False),
            ("obj_dict_key", {obj: 1}, {obj: 1}, False),
            ("evil_eq_key_rhs", {"k": 1}, {EvilStrKey(): 1}, False),
            ("evil_eq_key_lhs", {EvilStrKey(): 1}, {"k": 1}, False),
            # Subclasses & unsupported types
            ("int_enum_vs_int", MyIntEnum.ONE, 1, True),
            ("my_str_vs_str", MyStr("hi"), "hi", True),
            ("my_float_vs_float", MyFloat(2.5), 2.5, True),
            ("my_dict_vs_dict", MyDict({"a": 1}), {"a": 1}, True),
            ("my_list_vs_list", MyList([1, 2]), [1, 2], True),
            ("object_same", obj, obj, False),
            ("bytes_same", b"abc", b"abc", False),
            ("set_same", {1, 2}, {1, 2}, False),
            # Int digit limit
            ("int_4301_same", big_int, big_int, False),
            ("int_4301_nested", {"n": big_int}, {"n": big_int}, False),
            # Cycles vs DAGs vs deep nesting
            ("cyclic_list", cyc_list, cyc_list, False),
            ("cyclic_dict", cyc_dict, cyc_dict, False),
            ("shared_dag", dag_a, dag_b, True),
            ("deep_250_eq", deep_250_a, deep_250_b, True),
            ("deep_250_type_diff", deep_250_a, deep_250_c, False),
        ]

        for label, left, right, expected in cases:
            with self.subTest(case=label):
                ref = _reference_canon_eq(left, right)
                actual = resources._strict_json_eq(left, right)
                self.assertEqual(ref, expected, f"Reference mismatch on {label}")
                self.assertEqual(actual, ref, f"_strict_json_eq mismatch vs _canon on {label}")

        # The encoder's nesting limit varies across supported Python runtimes.
        self.assertEqual(
            resources._strict_json_eq(deep_10000, deep_10000),
            _reference_canon_eq(deep_10000, deep_10000),
        )

        # Lowered int_max_str_digits parity on 700-digit int
        big_700 = 10**700
        old_limit = sys.get_int_max_str_digits()
        try:
            sys.set_int_max_str_digits(640)
            self.assertFalse(_reference_canon_eq(big_700, big_700))
            self.assertFalse(resources._strict_json_eq(big_700, big_700))
        finally:
            sys.set_int_max_str_digits(old_limit)

    def test_group_proof_rejects_type_and_signed_zero_mismatches(self):
        with make_service() as f:
            p = f.create(steps=(step("a", review_required=True),))
            pid = p.current_metadata.plan_id
            imp_rid = f.register(workspace("/synthetic/gp-eq-imp", 6301), p)
            ver_rid = f.register(workspace("/synthetic/gp-eq-ver", 6302), p)
            a = f.start(p, f.service.execute(f.command(
                "assign_step", {"step_id": "a", "assignee": "worker-a", "context": context(imp_rid)}, receipt=p,
            )))
            aid = a.committed["attempt_id"]
            f.submit(p, a, checkpoint())
            v = f.service.execute(f.command(
                "reserve_verification",
                {"step_id": "a", "verifier": "reviewer-1", "context": context(ver_rid),
                 "handoff_from": None, "stopped_reason": None},
                receipt=p,
            ))
            anchor = v.committed["use_id"]
            seq, orig_raw = f.store.read(lambda db: db.execute(
                "SELECT sequence, payload FROM events WHERE plan_id=? AND kind='reserve_verification'", (pid,),
            ).fetchone())

            # Mutate fields in ways that pass Python `==` yet differ in canonical JSON bytes:
            # 1) optional link float vs int (e.g. 5.0 vs 5)
            # 2) required verification_group float vs int (passes Python `!=` check before links_match!)
            # 3) transition bool True vs int 1 on ownership_version (passes Python `1 == True`!)
            # 4) unpaired UTF-16 surrogate in verification transition reason (same string object!)
            def mutate_optional_float(ev):
                ev["checkpoint_sequence"] = float(ev["cycle"]["checkpoint_sequence"])

            def mutate_group_float(ev):
                ev["verification_group"]["cycle"]["checkpoint_sequence"] = float(ev["cycle"]["checkpoint_sequence"])

            def mutate_transition_bool(ev):
                for tr in ev["execution_transitions"]:
                    if tr.get("role") == "verification":
                        tr["ownership_version"] = True

            def mutate_transition_surrogate(ev):
                for tr in ev["execution_transitions"]:
                    if tr.get("role") == "verification":
                        tr["reason"] = "bad-\ud800-reason"

            for label, mutator in (
                ("optional_float_vs_int", mutate_optional_float),
                ("group_float_vs_int", mutate_group_float),
                ("transition_bool_vs_int", mutate_transition_bool),
                ("transition_surrogate", mutate_transition_surrogate),
            ):
                with self.subTest(case=label):
                    ev = json.loads(orig_raw)
                    mutator(ev)
                    f.store.write(lambda db, payload=json.dumps(ev, ensure_ascii=True): db.execute(
                        "UPDATE events SET payload=? WHERE sequence=?", (payload, seq),
                    ))
                    with self.assertRaises(DomainError) as err:
                        f.store.read(lambda db: resources.execution_uses(db, pid, aid))
                    self.assertEqual(err.exception.code, "invalid")

            # Restore and verify clean proof passes.
            f.store.write(lambda db: db.execute("UPDATE events SET payload=? WHERE sequence=?", (orig_raw, seq)))
            ns, _ = f.store.read(lambda db: resources.execution_uses(db, pid, aid))
            self.assertIn(anchor, ns["groups"])


class TestRegistryAndExecutionUsesReuse(unittest.TestCase):
    def _assert_registry_parity(self, db: sqlite3.Connection, updated: resources._Registry):
        fresh = resources._Registry(db)
        self.assertEqual(updated.rows, fresh.rows)
        self.assertEqual(updated.redirects, fresh.redirects)
        self.assertEqual(updated.attestations, fresh.attestations)
        self.assertEqual(updated.roots, fresh.roots)
        self.assertEqual(
            {k: set(v) for k, v in updated.groups.items()},
            {k: set(v) for k, v in fresh.groups.items()},
        )
        self.assertEqual(
            {k: set(v) for k, v in updated._aliases_by_rid.items()},
            {k: set(v) for k, v in fresh._aliases_by_rid.items()},
        )

    def test_register_claim_and_reconcile_resources_construct_registry_once_with_exact_parity(self):
        with make_service() as f:
            p = f.create(steps=(step("a"),))
            repo1 = replace(workspace("/synthetic/reuse-repo-1", 6401), kind="repository", device=None, inode=None)
            repo2 = replace(workspace("/synthetic/reuse-repo-2", 6402), kind="repository", device=None, inode=None)

            # 1. register_claim builds _Registry ONCE (new insert + existing alias attach)
            with plans.service_context("http://127.0.0.1:8790", f.clock):
                with mock.patch.object(resources, "_Registry", wraps=resources._Registry) as reg_spy:
                    r1 = f.store.write(lambda db: resources.register_claim(db, repo1))
                    self.assertEqual(reg_spy.call_count, 1)
                with mock.patch.object(resources, "_Registry", wraps=resources._Registry) as reg_spy:
                    r2 = f.store.write(lambda db: resources.register_claim(db, repo2))
                    self.assertEqual(reg_spy.call_count, 1)
                # Register dependent workspaces under r1 and r2
                ws1 = f.store.write(lambda db: resources.register_claim(
                    db, workspace("/synthetic/reuse-repo-1/w1", 6403, repository_id=r1)))
                ws2 = f.store.write(lambda db: resources.register_claim(
                    db, workspace("/synthetic/reuse-repo-2/w2", 6404, repository_id=r2)))
                # Idempotent re-register of existing resource also builds _Registry ONCE
                with mock.patch.object(resources, "_Registry", wraps=resources._Registry) as reg_spy:
                    same = f.store.write(lambda db: resources.register_claim(
                        db, workspace("/synthetic/reuse-repo-1/w1-alias", 6403, repository_id=r1)))
                    self.assertEqual(same, ws1)
                    self.assertEqual(reg_spy.call_count, 1)

            # 2. reconcile_resources merges r1 & r2 (with dependent workspaces!) using _Registry ONCE
            canon_repo = replace(workspace("/synthetic/reuse-repo-canon", 6401), kind="repository")
            cmd = f.command("reconcile_resources", {
                "resource_ids": (r1, r2),
                "canonical_claim": canon_repo,
                "reason": "reconcile two repos with workspaces",
            }, receipt=p)
            # Capture the registry instance built inside reconcile_resources and compare against a fresh one.
            seen_regs: list[resources._Registry] = []
            real_reg = resources._Registry
            def capture_reg(db):
                inst = real_reg(db)
                seen_regs.append(inst)
                return inst

            with mock.patch.object(resources, "_Registry", side_effect=capture_reg):
                rec = f.service.execute(cmd)
            self.assertEqual(len(seen_regs), 1)
            survivor = rec.committed["resource_id"]
            f.store.read(lambda db: self._assert_registry_parity(db, seen_regs[0]))
            # Dependent workspaces both resolve their parent to the surviving repository.
            f.store.read(lambda db: self.assertEqual(
                (resources._Registry(db).parent(ws1), resources._Registry(db).parent(ws2)),
                (survivor, survivor),
            ))

    def test_accept_step_reuses_execution_uses_from_selected_review(self):
        with make_service() as f:
            p = f.create(steps=(step("a", review_required=True),))
            imp_rid = f.register(workspace("/synthetic/acc-reuse-imp", 6501), p)
            ver_rid = f.register(workspace("/synthetic/acc-reuse-ver", 6502), p)
            a = f.start(p, f.service.execute(f.command(
                "assign_step", {"step_id": "a", "assignee": "worker-a", "context": context(imp_rid)}, receipt=p,
            )))
            cp = checkpoint()
            f.submit(p, a, cp)
            v = f.service.execute(f.command(
                "reserve_verification",
                {"step_id": "a", "verifier": "reviewer-1", "context": context(ver_rid),
                 "handoff_from": None, "stopped_reason": None},
                receipt=p,
            ))
            anchor = v.committed["use_id"]
            f.service.execute(f.command(
                "record_review",
                {"step_id": "a", "review": Review(
                    reviewer="reviewer-1", artifact=cp.artifact, verdict="passed",
                    findings=(), evidence=cp.evidence, verification_use_id=anchor,
                )},
                receipt=p,
            ))
            cmd = f.command("accept_step", {
                "step_id": "a", "artifact": cp.artifact,
                "stopped_resource_ids": (imp_rid,), "stopped_reason": "implementation stopped",
            }, receipt=p, attempt=a)
            with (
                mock.patch.object(resources, "_execution_uses", wraps=resources._execution_uses) as eu_spy,
                mock.patch.object(resources, "_Registry", wraps=resources._Registry) as reg_spy,
            ):
                f.service.execute(cmd)
            self.assertEqual(eu_spy.call_count, 1)
            self.assertEqual(reg_spy.call_count, 1)

    def test_resolve_attempt_reuses_execution_uses_and_registry_across_proof_and_original_stops(self):
        with make_service() as f:
            p = f.create(steps=(step("a", review_required=True),))
            imp_rid = f.register(workspace("/synthetic/res-reuse-imp", 6601), p)
            ver_rid = f.register(workspace("/synthetic/res-reuse-ver", 6602), p)
            a = f.start(p, f.service.execute(f.command(
                "assign_step", {"step_id": "a", "assignee": "worker-a", "context": context(imp_rid)}, receipt=p,
            )))
            f.submit(p, a, checkpoint())
            v = f.service.execute(f.command(
                "reserve_verification",
                {"step_id": "a", "verifier": "reviewer-1", "context": context(ver_rid),
                 "handoff_from": None, "stopped_reason": None},
                receipt=p,
            ))
            anchor = v.committed["use_id"]
            f.service.execute(f.command(
                "release_resource_use",
                {"use_id": anchor, "resource_ids": (ver_rid,), "stopped": True, "reason": "done verifying"},
                receipt=p,
            ))
            f.clock.advance(901)
            f.service.execute(f.command("sweep_stale", {}, receipt=p))

            cmd = f.command("resolve_attempt", {
                "resolution": "release", "reason": "stop and release stale attempt",
                "next_step_state": "pending", "stopped_resource_ids": (imp_rid,),
                "replacement_assignee": None, "replacement_context": None, "attached_context": None,
            }, receipt=p, attempt=a)
            # In _resolve_logical: swept_target proves execution_uses + _Registry once, _original_stops reuses BOTH,
            # and then release_resource_use runs OUTSIDE the reuse scope (one fresh post-scope execution_uses).
            # Before Build 21, _execution_uses ran 3 times (swept_target + _original_stops + release_resource_use);
            # now it runs 2 times (swept_target + release_resource_use), saving the redundant _original_stops pass!
            with mock.patch.object(resources, "_execution_uses", wraps=resources._execution_uses) as eu_spy:
                f.service.execute(cmd)
            self.assertEqual(eu_spy.call_count, 2)

    def test_resolve_attempt_restored_native_reuses_execution_uses_and_registry(self):
        with TemporaryDirectory() as td:
            directory = Path(td)
            with make_service(directory) as f:
                p = f.create(steps=(step("a"),))
                pid = p.current_metadata.plan_id
                imp_rid = f.register(workspace("/synthetic/rest-reuse-imp", 6701), p)
                f.start(p, f.service.execute(f.command(
                    "assign_step", {"step_id": "a", "assignee": "worker-a", "context": context(imp_rid)}, receipt=p,
                )))
                bkp = directory / "src.sqlite"
                admin.backup_database(f.store, bkp)
            admin.restore_database(Config(directory), bkp, preserve_current=directory / "pres.sqlite")
            with make_service(directory) as f:
                state = f.service.read_plan(pid)
                owner = f.service.execute(replace(
                    f.command("takeover", {"expected_ownership_version": state.metadata.ownership_version, "reason": "own"}),
                    plan_id=pid, generation=state.metadata.generation,
                    expected_revision=state.metadata.revision, ownership_version=state.metadata.ownership_version,
                ))
                att = state.coordination.attempts[0]
                cmd = replace(
                    f.command("resolve_attempt", {
                        "resolution": "release", "reason": "stop restored writer",
                        "next_step_state": "pending", "stopped_resource_ids": (imp_rid,),
                        "replacement_assignee": None, "replacement_context": None, "attached_context": None,
                    }, receipt=owner),
                    attempt_id=att.attempt_id, attempt_version=att.version, definition_version=att.definition_version,
                )
                with mock.patch.object(resources, "_execution_uses", wraps=resources._execution_uses) as eu_spy:
                    f.service.execute(cmd)
                # Once in _restored_proof_inner (reused by _original_stops!), once in release_resource_use,
                # once in cancel_attempt's post-release restored_proof (since release_targets invalidated the proof).
                self.assertEqual(eu_spy.call_count, 3)


if __name__ == "__main__":
    unittest.main()
