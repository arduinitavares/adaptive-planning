"""Parity, fail-closed, and query-plan tests for Wave-4 Build 29.

Covers:
- Covering partial expression index `idx_events_plan_history` and `plans._history_for()` / `_latest_change_summary()`
- Lean `plans._commit_projection()` conservative byte bounds and lazy `legacy_snapshot`
- Indexed 2-branch UNION `plans._duplicate_candidates()` (`idx_plans_dup_obj` + `idx_plans_dup_fallback`)
- Fast `plans._publication()` using `core._validate_published_snapshot_no_wire` + validated clone
"""
from __future__ import annotations

import copy
import dataclasses
import json
import re
import sqlite3
import sys
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest import mock

from adaptive_planning import core, plans, schema
from adaptive_planning.types import Authorization, CommandEnvelope, DomainError, FrozenDict, PlanDraft
from tests.service_fixtures import context, make_service, step, workspace
from tests.test_core_and_plans_fast_paths import _v1_snapshot, _v2_snapshot
from tests.test_service_plans import set_step_state


def _eqp_lines(db: sqlite3.Connection, sql: str, params=()) -> list[str]:
    return [row[3] for row in db.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]


def _assert_no_full_table_scan(tc: unittest.TestCase, lines: list[str], table: str) -> None:
    full_scan_re = re.compile(rf"\bSCAN\s+{re.escape(table)}\b(?!\s+USING\s+(?:COVERING\s+)?INDEX\b)")
    joined = "\n".join(lines)
    for line in lines:
        tc.assertIsNone(full_scan_re.search(line), f"Unexpected full table scan on {table}:\n{joined}")
        tc.assertNotIn("USE TEMP B-TREE", line, f"Unexpected temp B-tree:\n{joined}")


class TestPlanHistoryCoveringIndexAndParity(unittest.TestCase):
    def setUp(self) -> None:
        self.con = sqlite3.connect(":memory:")
        self.con.execute("PRAGMA foreign_keys = ON")
        schema.initialize_schema(self.con)
        self.ts = "2026-10-06T12:00:00+00:00"
        self.con.execute(
            "INSERT INTO installation "
            "(id, epoch, schema_version, host_id, authority_kind, dashboard_url, store_hold, restore_cutoff, created_at) "
            "VALUES (1, 'ep-1', 2, 'host-1', 'authority', 'http://127.0.0.1:8790', 0, NULL, ?)",
            (self.ts,),
        )

    def tearDown(self) -> None:
        self.con.close()

    def _seed_plan(self, pid: str, revision: int = 1) -> plans._Plan:
        gen = str(uuid.uuid4())
        self.con.execute(
            "INSERT INTO plans "
            "(plan_id, generation, revision, status, title, ownership_version, created_at, updated_at, payload) "
            "VALUES (?, ?, ?, 'planning', 'Hist', 1, ?, ?, '{}')",
            (pid, gen, revision, self.ts, self.ts),
        )
        return plans._Plan(pid, gen, revision, 1, self.ts, self.ts, {}, [])

    def test_covering_index_eqp_and_zero_table_reads_pre_and_post_analyze(self) -> None:
        # Seed multiple plans with both revisioned and non-revisioned events.
        for p_idx in range(5):
            pid = f"eqp-plan-{p_idx}"
            self._seed_plan(pid, revision=105)
            for rev in range(1, 106):
                self.con.execute(
                    "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
                    "VALUES (?, ?, 'revise_plan', 'orch', ?, ?)",
                    (pid, rev, self.ts, json.dumps({"summary": f"rev {rev}", "pad": "x" * 2048})),
                )
            for _ in range(25):
                self.con.execute(
                    "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
                    "VALUES (?, NULL, 'takeover', 'orch', ?, '{\"summary\":\"takeover\"}')",
                    (pid, self.ts),
                )
        self.con.commit()

        for phase in ("pre_analyze", "post_analyze"):
            if phase == "post_analyze":
                self.con.execute("ANALYZE")
            with self.subTest(phase=phase):
                for label, sql, params in (
                    ("history_for", plans._HISTORY_COVERING_SQL, ("eqp-plan-0", 105)),
                    ("latest_summary", plans._LATEST_SUMMARY_COVERING_SQL, ("eqp-plan-0", 105)),
                ):
                    lines = _eqp_lines(self.con, sql, params)
                    joined = "\n".join(lines)
                    self.assertIn("USING COVERING INDEX idx_events_plan_history", joined, f"{label}:\n{joined}")
                    _assert_no_full_table_scan(self, lines, "events")

                # Confirm zero table-cursor Column opcodes in SQLite bytecode (no overflow page reads).
                opcodes = self.con.execute(f"EXPLAIN {plans._HISTORY_COVERING_SQL}", ("eqp-plan-0", 105)).fetchall()
                table_col_reads = [op for op in opcodes if op[1] == "Column" and op[2] == 0]
                self.assertEqual(table_col_reads, [], f"Unexpected table reads: {table_col_reads}")

        # Clean 100-revision history must issue zero per-row payload fallback queries.
        traced: list[str] = []
        self.con.set_trace_callback(traced.append)
        try:
            got = plans._history_for(self.con, "eqp-plan-0", 105)
        finally:
            self.con.set_trace_callback(None)
        self.assertEqual(len(got), 100)
        self.assertEqual(len(traced), 1, f"Expected 1 covering query, got {traced}")
        self.assertEqual(got, plans._history_streaming_fallback(self.con, "eqp-plan-0", 105))

    def test_selective_per_row_fallback_fetches_only_flagged_rows(self) -> None:
        pid = "selective-fb"
        self._seed_plan(pid, revision=100)
        for rev in range(1, 101):
            if rev == 25:
                payload = '{"summary":"café 🚀","authorization_note":"über"}'
            elif rev == 75:
                payload = '{"summary":"first","summary":"winner-75"}'
            else:
                payload = json.dumps({"summary": f"clean-{rev}", "blob": "a" * 5000})
            self.con.execute(
                "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
                "VALUES (?, ?, 'revise_plan', 'orch', ?, ?)",
                (pid, rev, self.ts, payload),
            )
        self.con.commit()

        traced: list[str] = []
        self.con.set_trace_callback(traced.append)
        try:
            got = plans._history_for(self.con, pid, 100)
        finally:
            self.con.set_trace_callback(None)

        expected = plans._history_streaming_fallback(self.con, pid, 100)
        self.assertEqual(got, expected)
        self.assertEqual(got[24]["summary"], "café 🚀")
        self.assertEqual(got[24]["authorizationNote"], "über")
        self.assertEqual(got[74]["summary"], "winner-75")
        fallback_queries = [q for q in traced if q.startswith("SELECT payload FROM events WHERE sequence")]
        self.assertEqual(len(fallback_queries), 2, f"Expected exactly 2 fallback lookups, got {fallback_queries}")

    def test_exhaustive_differential_parity_including_invalid_utf8_escapes_and_int_limits(self) -> None:
        cases: list[tuple[str, object, bool]] = [
            # (name, payload_or_bytes, cast_as_text)
            ("clean_both", '{"summary":"rev 1","authorization_note":"auth 1"}', False),
            ("clean_escapes", r'{"summary":"line1\nline2\t\"q\"\\s\/end","authorization_note":"a\rb\fc\bd"}', False),
            ("clean_nulls", '{"summary":null,"authorization_note":null}', False),
            ("clean_empty", '{"summary":"","authorization_note":""}', False),
            ("clean_missing", '{"other":"val"}', False),
            ("non_string_summary_bool", '{"summary":true,"authorization_note":false}', False),
            ("non_string_summary_int", '{"summary":42,"authorization_note":0}', False),
            ("non_string_summary_list", '{"summary":[1,2],"authorization_note":["a"]}', False),
            ("non_string_summary_dict", '{"summary":{"a":1},"authorization_note":{"b":2}}', False),
            ("dup_summary", '{"summary":"first","summary":"second"}', False),
            ("dup_summary_null_last", '{"summary":"first","summary":null}', False),
            ("dup_summary_escaped", r'{"summary":"first","\u0073ummary":"second"}', False),
            ("dup_auth", '{"summary":"ok","authorization_note":"a","authorization_note":"b"}', False),
            ("dup_auth_escaped", r'{"summary":"ok","authorization_note":"a","\u0061uthorization_note":"b"}', False),
            ("nested_summary", '{"summary":"top","evidence":[{"summary":"nested"}]}', False),
            ("unicode_utf8", '{"summary":"日本語 🚀 café","authorization_note":"naïve"}', False),
            ("raw_nul_trailing", '{"summary":"ok"}\x00junk', False),
            ("raw_nul_mid", '{"summary":"a\x00b"}', False),
            ("escaped_nul", r'{"summary":"a\u0000b","authorization_note":"c\u0000d"}', False),
            ("lone_surrogate", r'{"summary":"\ud800","authorization_note":"\udfff"}', False),
            ("raw_control_nl", '{\n  "summary": "pretty"\n}', False),
            ("raw_del_0x7f", '{"summary":"a\x7fb"}', False),
            ("utf8_bom", '\ufeff{"summary":"ok"}', False),
            ("blob_payload", b'{"summary":"from_bytes"}', False),
            ("malformed_json", '{bad', False),
            ("non_object_array", '[]', False),
            ("non_object_null", 'null', False),
            ("nan_value", '{"summary":"ok","x":NaN}', False),
            ("invalid_utf8_ff_in_summary", b'{"summary":"\xff"}', True),
            ("invalid_utf8_80_in_extra", b'{"summary":"ok","x":"\x80"}', True),
            ("invalid_utf8_overlong", b'{"summary":"ok","x":"\xc0\xaf"}', True),
            ("int_4301_digits", '{"summary":"ok","big":' + ("9" * 4301) + '}', False),
            ("int_4300_digits", '{"summary":"ok","big":' + ("9" * 4300) + '}', False),
        ]

        for idx, (name, raw, cast_as_text) in enumerate(cases):
            with self.subTest(case=name):
                pid = f"parity-{idx}"
                plan = self._seed_plan(pid, revision=1)
                if cast_as_text:
                    self.con.execute(
                        "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
                        "VALUES (?, 1, 'revise_plan', 'orch', ?, CAST(? AS TEXT))",
                        (pid, self.ts, raw),
                    )
                else:
                    self.con.execute(
                        "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
                        "VALUES (?, 1, 'revise_plan', 'orch', ?, ?)",
                        (pid, self.ts, raw),
                    )

                try:
                    ref = ("OK", plans._history_streaming_fallback(self.con, pid, 1))
                except Exception as exc:
                    ref = ("EXC", type(exc).__name__)
                try:
                    got = ("OK", plans._history_for(self.con, pid, 1))
                except Exception as exc:
                    got = ("EXC", type(exc).__name__)
                self.assertEqual(got, ref)

                # Also verify _latest_change_summary parity on the same event.
                try:
                    ref_sum = ("OK", ref[1][-1]["summary"]) if ref[0] == "OK" else ref
                except Exception as exc:
                    ref_sum = ("EXC", type(exc).__name__)
                try:
                    got_sum = ("OK", plans._latest_change_summary(self.con, plan))
                except Exception as exc:
                    got_sum = ("EXC", type(exc).__name__)
                self.assertEqual(got_sum, ref_sum)

    def test_chronological_error_precedence_and_history_incomplete(self) -> None:
        # 1. Missing current revision raises history_incomplete before decoding malformed older rows.
        pid_missing = "chron-missing"
        self._seed_plan(pid_missing, revision=2)
        self.con.execute(
            "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
            "VALUES (?, 1, 'create_plan', 'orch', ?, '{bad')",
            (pid_missing, self.ts),
        )
        with self.assertRaises(DomainError) as ctx:
            plans._history_for(self.con, pid_missing, 2)
        self.assertEqual(ctx.exception.code, "history_incomplete")

        # 2. When rev 1 raises JSONDecodeError and rev 2 raises AttributeError, rev 1 wins (chronological order).
        pid_order = "chron-order"
        self._seed_plan(pid_order, revision=2)
        self.con.execute(
            "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
            "VALUES (?, 1, 'create_plan', 'orch', ?, '{bad')",
            (pid_order, self.ts),
        )
        self.con.execute(
            "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
            "VALUES (?, 2, 'revise_plan', 'orch', ?, '[]')",
            (pid_order, self.ts),
        )
        with self.assertRaises(json.JSONDecodeError):
            plans._history_streaming_fallback(self.con, pid_order, 2)
        with self.assertRaises(json.JSONDecodeError):
            plans._history_for(self.con, pid_order, 2)

        # 3. Invalid UTF-8 in published_at or kind must NOT mask missing-revision history_incomplete.
        for col in ("published_at", "kind"):
            with self.subTest(missing_rev_bad_col=col):
                pid_utf8_miss = f"chron-utf8-miss-{col}"
                self._seed_plan(pid_utf8_miss, revision=2)
                if col == "published_at":
                    self.con.execute(
                        "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
                        "VALUES (?, 1, 'create_plan', 'orch', CAST(? AS TEXT), '{\"summary\":\"ok\"}')",
                        (pid_utf8_miss, b"2026-10-06\xff"),
                    )
                else:
                    self.con.execute(
                        "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
                        "VALUES (?, 1, CAST(? AS TEXT), 'orch', ?, '{\"summary\":\"ok\"}')",
                        (pid_utf8_miss, b"create_\xff", self.ts),
                    )
                with self.assertRaises(DomainError) as ref_ctx:
                    plans._history_streaming_fallback(self.con, pid_utf8_miss, 2)
                with self.assertRaises(DomainError) as got_ctx:
                    plans._history_for(self.con, pid_utf8_miss, 2)
                self.assertEqual(ref_ctx.exception.code, "history_incomplete")
                self.assertEqual(got_ctx.exception.code, "history_incomplete")

        # 4. Later invalid UTF-8 in published_at or kind (rev 2) must NOT mask earlier malformed JSON (rev 1).
        for col in ("published_at", "kind"):
            with self.subTest(later_bad_col=col):
                pid_utf8_later = f"chron-utf8-later-{col}"
                self._seed_plan(pid_utf8_later, revision=2)
                self.con.execute(
                    "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
                    "VALUES (?, 1, 'create_plan', 'orch', ?, '{bad')",
                    (pid_utf8_later, self.ts),
                )
                if col == "published_at":
                    self.con.execute(
                        "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
                        "VALUES (?, 2, 'revise_plan', 'orch', CAST(? AS TEXT), '{\"summary\":\"ok\"}')",
                        (pid_utf8_later, b"2026-10-06\xff"),
                    )
                else:
                    self.con.execute(
                        "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
                        "VALUES (?, 2, CAST(? AS TEXT), 'orch', ?, '{\"summary\":\"ok\"}')",
                        (pid_utf8_later, b"revise_\xff", self.ts),
                    )
                with self.assertRaises(json.JSONDecodeError):
                    plans._history_streaming_fallback(self.con, pid_utf8_later, 2)
                with self.assertRaises(json.JSONDecodeError):
                    plans._history_for(self.con, pid_utf8_later, 2)

        # 5. Earlier invalid UTF-8 in published_at (rev 1) with clean rev 2 raises OperationalError on both.
        pid_utf8_early = "chron-utf8-early"
        self._seed_plan(pid_utf8_early, revision=2)
        self.con.execute(
            "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
            "VALUES (?, 1, 'create_plan', 'orch', CAST(? AS TEXT), '{\"summary\":\"ok\"}')",
            (pid_utf8_early, b"2026-10-06\xff"),
        )
        self.con.execute(
            "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
            "VALUES (?, 2, 'revise_plan', 'orch', ?, '{\"summary\":\"ok\"}')",
            (pid_utf8_early, self.ts),
        )
        with self.assertRaises(sqlite3.OperationalError):
            plans._history_streaming_fallback(self.con, pid_utf8_early, 2)
        with self.assertRaises(sqlite3.OperationalError):
            plans._history_for(self.con, pid_utf8_early, 2)

    def test_dynamic_int_max_str_digits_runtime_fallback(self) -> None:
        orig = sys.get_int_max_str_digits()
        try:
            pid_641 = "dyn-641"
            self._seed_plan(pid_641, revision=1)
            self.con.execute(
                "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
                "VALUES (?, 1, 'revise_plan', 'orch', ?, ?)",
                (pid_641, self.ts, '{"summary":"ok","n":' + ("8" * 641) + "}"),
            )
            # Default 4300 succeeds via covering index.
            sys.set_int_max_str_digits(4300)
            self.assertEqual(plans._history_for(self.con, pid_641, 1)[0]["summary"], "ok")

            # Lowered to 640 falls back at runtime and raises ValueError identically to Python json.loads.
            sys.set_int_max_str_digits(640)
            with self.assertRaises(ValueError):
                plans._history_for(self.con, pid_641, 1)

            # Unlimited (0) succeeds even for 4301 digits.
            pid_4301 = "dyn-4301"
            self._seed_plan(pid_4301, revision=1)
            self.con.execute(
                "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
                "VALUES (?, 1, 'revise_plan', 'orch', ?, ?)",
                (pid_4301, self.ts, '{"summary":"ok","n":' + ("8" * 4301) + "}"),
            )
            sys.set_int_max_str_digits(0)
            self.assertEqual(plans._history_for(self.con, pid_4301, 1)[0]["summary"], "ok")
        finally:
            sys.set_int_max_str_digits(orig)

    def test_latest_change_summary_authorizer_and_dynamic_int_limit_fallback(self) -> None:
        orig = sys.get_int_max_str_digits()
        try:
            pid = "sum-fallback"
            plan = self._seed_plan(pid, revision=1)
            self.con.execute(
                "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
                "VALUES (?, 1, 'revise_plan', 'orch', ?, ?)",
                (pid, self.ts, '{"summary":"ok-sum","n":' + ("7" * 641) + "}"),
            )
            # Authorizer denying json* functions falls back cleanly.
            def deny_json(action, arg1, arg2, database, trigger):
                if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower().startswith("json"):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            self.con.set_authorizer(deny_json)
            try:
                self.assertEqual(plans._latest_change_summary(self.con, plan), "ok-sum")
            finally:
                self.con.set_authorizer(None)

            # Lowered int_max_str_digits forces Python decode and raises ValueError.
            sys.set_int_max_str_digits(640)
            with self.assertRaises(ValueError):
                plans._latest_change_summary(self.con, plan)
        finally:
            sys.set_int_max_str_digits(orig)


class TestLeanCommitProjection(unittest.TestCase):
    def test_ordinary_mutation_skips_canonical_snapshot_and_builds_legacy_snapshot_lazily(self) -> None:
        with make_service() as f:
            p = f.create(steps=(step("a"), step("b")))
            pid = p.current_metadata.plan_id
            base_view = f.service.read_plan(pid)

            next_draft = dataclasses.replace(base_view.draft, facts=("lean-fact",))
            cmd = f.command(
                "revise_plan",
                {
                    "draft": next_draft,
                    "reason": "lean commit test",
                    "authorization_change": None,
                    "retire_steps": (),
                },
                receipt=p,
            )
            with (
                mock.patch.object(plans, "_build_snapshot", wraps=plans._build_snapshot) as snap_spy,
                mock.patch.object(plans, "_plan_view", wraps=plans._plan_view) as pv_spy,
                mock.patch.object(plans, "validate_service_graph", wraps=plans.validate_service_graph) as val_spy,
            ):
                rec = f.service.execute(cmd)
            self.assertEqual(rec.current_metadata.revision, 2)
            # Ordinary plan well below MAX_FILE_BYTES / MAX_PAGE_BYTES skips full snapshot & PlanView build.
            self.assertEqual(snap_spy.call_count, 0)
            self.assertEqual(pv_spy.call_count, 0)
            # Graph validation still runs unconditionally.
            self.assertEqual(val_spy.call_count, 1)

            # Accessing .legacy_snapshot on _CommittedProjection computes the exact snapshot lazily without DB calls.
            def check_lazy(db: sqlite3.Connection):
                committed = plans._commit_projection(db, pid, None)
                self.assertIsNone(committed._snapshot_cache)
                traced: list[str] = []
                db.set_trace_callback(traced.append)
                try:
                    lazy_snap = committed.legacy_snapshot
                finally:
                    db.set_trace_callback(None)
                self.assertEqual(traced, [])
                self.assertIs(committed.legacy_snapshot, lazy_snap)
                return lazy_snap

            with plans.service_context("http://127.0.0.1:8790", f.clock):
                lazy_snap = f.store.write(check_lazy)
            self.assertEqual(lazy_snap, f.service.read_plan(pid).legacy_snapshot)

    def test_near_limit_and_non_string_history_trigger_exact_fallback(self) -> None:
        with make_service() as f:
            p = f.create(steps=(step("a"), step("b")))
            pid = p.current_metadata.plan_id
            view = f.service.read_plan(pid)
            snap_size = len(plans.canonical_bytes(view.legacy_snapshot))
            view_size = len(plans.canonical_bytes(view))

            # Patching MAX_FILE_BYTES below snapshot size triggers exact canonical_bytes check and rejects.
            with mock.patch.object(plans, "MAX_FILE_BYTES", snap_size - 1):
                with self.assertRaises(DomainError) as ctx:
                    f.service.execute(
                        f.command(
                            "revise_plan",
                            {
                                "draft": dataclasses.replace(view.draft, facts=("x",)),
                                "reason": "file limit",
                                "authorization_change": None,
                                "retire_steps": (),
                            },
                            receipt=p,
                        )
                    )
                self.assertEqual(ctx.exception.code, "limit_exceeded")

            # Patching MAX_PAGE_BYTES between snap_size and view_size triggers exact _plan_view check and rejects.
            with mock.patch.object(plans, "MAX_PAGE_BYTES", view_size - 1):
                with self.assertRaises(DomainError) as ctx:
                    f.service.execute(
                        f.command(
                            "revise_plan",
                            {
                                "draft": dataclasses.replace(view.draft, facts=("x",)),
                                "reason": "page limit",
                                "authorization_change": None,
                                "retire_steps": (),
                            },
                            receipt=p,
                        )
                    )
                self.assertEqual(ctx.exception.code, "limit_exceeded")

            # Non-string history summary forces fallback to full _build_snapshot + canonical_bytes.
            f.store.write(lambda db: db.execute(
                "UPDATE events SET payload = '{\"summary\":123}' WHERE plan_id = ? AND plan_revision = 1",
                (pid,),
            ))
            with mock.patch.object(plans, "_build_snapshot", wraps=plans._build_snapshot) as snap_spy:
                with plans.service_context("http://127.0.0.1:8790", f.clock):
                    with self.assertRaises(DomainError) as ctx:
                        f.store.write(lambda db: plans._commit_projection(db, pid, None))
                self.assertEqual(ctx.exception.code, "invalid")
                self.assertEqual(snap_spy.call_count, 1)

    def test_string_baseline_expansion_and_lone_surrogate_step_title_fail_closed_like_base(self) -> None:
        # 1. Stored 2,621,250-char string authorization.baseline expands into >10 MiB snapshot on start_step
        #    and must roll back with DomainError("limit_exceeded") identically to base.
        with make_service() as f:
            p = f.create(steps=(step("a"), step("b")))
            pid = p.current_metadata.plan_id
            ws = f.register(workspace("/synthetic/b29/ws-base", 9101), p)
            a_rec = f.service.execute(
                f.command("assign_step", {"step_id": "a", "assignee": "worker-a", "context": context(ws)}, receipt=p)
            )

            def corrupt_baseline(db: sqlite3.Connection) -> None:
                raw = json.loads(db.execute("SELECT payload FROM plans WHERE plan_id = ?", (pid,)).fetchone()[0])
                raw["draft"]["authorization"]["baseline"] = "x" * 2_621_250
                db.execute("UPDATE plans SET payload = ? WHERE plan_id = ?", (json.dumps(raw), pid))

            f.store.write(corrupt_baseline)
            meta = a_rec.current_metadata
            start_cmd = CommandEnvelope(
                kind="start_step",
                epoch=meta.epoch,
                key="b29-str-baseline-start",
                actor="worker-a",
                plan_id=pid,
                generation=meta.generation,
                expected_revision=None,
                ownership_version=None,
                orchestrator_token=None,
                attempt_id=a_rec.committed["attempt_id"],
                attempt_token=a_rec.private.attempt_token,
                attempt_version=a_rec.committed["version"],
                definition_version=a_rec.committed["definition_version"],
                payload=FrozenDict({"origin_worker": "worker-a", "relay": None, "observed_activity": "started"}),
            )
            with self.assertRaises(DomainError) as ctx:
                f.service.execute(start_cmd)
            self.assertEqual(ctx.exception.code, "limit_exceeded")
            # Transaction must have rolled back cleanly (step remains pending, revision unchanged).
            step_state = f.store.read(
                lambda db: db.execute("SELECT state FROM steps WHERE plan_id=? AND step_id='a'", (pid,)).fetchone()[0]
            )
            self.assertEqual(step_state, "pending")

        # 2. Stored lone surrogate in step title must fail UTF-8 canonical serialization identically to base.
        with make_service() as f:
            p = f.create(steps=(step("a"),))
            pid = p.current_metadata.plan_id

            def inject_surrogate(db: sqlite3.Connection) -> None:
                raw = json.loads(
                    db.execute("SELECT payload FROM steps WHERE plan_id=? AND step_id='a'", (pid,)).fetchone()[0]
                )
                raw["definition"]["title"] = "bad\ud800title"
                db.execute(
                    "UPDATE steps SET payload = ? WHERE plan_id=? AND step_id='a'",
                    (json.dumps(raw, ensure_ascii=True), pid),
                )

            f.store.write(inject_surrogate)
            with plans.service_context("http://127.0.0.1:8790", f.clock):
                with self.assertRaises(UnicodeEncodeError):
                    f.store.write(lambda db: plans._commit_projection(db, pid, None))


class TestDuplicateCandidatesIndexedUnion(unittest.TestCase):
    _BASE_ASCII_WS_SQL = "char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32)"
    _BASE_OBJ_SQL = "json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.draft.objective')"
    _BASE_REFS_SQL = "json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.draft.workspace_refs')"
    _BASE_TRIM_SQL = f"trim({_BASE_OBJ_SQL}, {_BASE_ASCII_WS_SQL})"
    _BASE_ESC_NUL = "instr(replace(payload, char(92) || char(92), ''), char(92) || 'u0000') > 0"

    @classmethod
    def _reference_duplicate_candidates(cls, db: sqlite3.Connection, draft: PlanDraft) -> list[str]:
        """Exact base 0f303910 _duplicate_candidates implementation for differential verification."""
        objective = draft.objective.strip()
        refs = set(draft.workspace_refs)
        found = []
        rows = db.execute(
            f"SELECT plan_id, {cls._BASE_OBJ_SQL}, {cls._BASE_REFS_SQL}, "
            f"       (NOT json_valid(payload) OR instr(payload, char(0)) > 0 OR {cls._BASE_ESC_NUL}) "
            f"FROM plans "
            f"WHERE NOT json_valid(payload) "
            f"   OR instr(payload, char(0)) > 0 "
            f"   OR {cls._BASE_ESC_NUL} "
            f"   OR instr({cls._BASE_OBJ_SQL}, char(0)) > 0 "
            f"   OR {cls._BASE_TRIM_SQL} = ?1 "
            f"   OR (instr({cls._BASE_OBJ_SQL}, ?1) > 0 "
            f"       AND (unicode(substr({cls._BASE_TRIM_SQL}, 1, 1)) > 127 "
            f"            OR unicode(substr({cls._BASE_TRIM_SQL}, -1, 1)) > 127)) "
            f"ORDER BY created_at, rowid",
            (objective,),
        ).fetchall()
        for plan_id, raw_objective, raw_refs, needs_full_decode in rows:
            if (needs_full_decode or not isinstance(raw_objective, str) or not isinstance(raw_refs, str)
                    or "\x00" in raw_objective):
                plan = plans._load_plan(db, plan_id)
                raw_objective = plan.draft_json["objective"]
                existing = set(plan.draft_json["workspace_refs"])
            else:
                if raw_objective.strip() != objective:
                    continue
                existing = set(json.loads(raw_refs))
                plan = None
            if raw_objective.strip() != objective:
                continue
            if not (existing & refs or (not existing and not refs)):
                continue
            if plan is None:
                plan = plans._load_plan(db, plan_id)
            if plans._derive_status(plan, plans._status_facts(db, plan)) != "complete":
                found.append(plan_id)
        return found

    def _draft(self, objective: str, workspace_refs: tuple[str, ...] = ("ws-1",)) -> PlanDraft:
        return PlanDraft(
            objective=objective,
            acceptance_criteria=("ok",),
            constraints=(),
            facts=(),
            assumptions=(),
            next_check="check",
            authorization=Authorization("complete-task", "", 0, "go", (), None),
            steps=(step("a"),),
            documents=(),
            workspace_refs=workspace_refs,
        )

    def test_isspace_sql_matches_every_python_unicode_whitespace_codepoint(self) -> None:
        py_ws = [cp for cp in range(0x110000) if chr(cp).isspace()]
        sql_ws = [int(x) for x in re.findall(r"\d+", schema._PYTHON_ISSPACE_SQL)]
        self.assertEqual(sql_ws, py_ws)
        self.assertEqual(len([cp for cp in py_ws if cp > 127]), 19)

    def test_eqp_merge_union_zero_scan_zero_temp_btree_and_cjk_not_in_fallback(self) -> None:
        with make_service() as f:
            ts = f.clock().isoformat()

            def seed(db: sqlite3.Connection) -> None:
                for i in range(400):
                    pid = f"p-{i:04d}"
                    obj = f"日本語プラン 🚀 {i}" if i < 120 else f"Seeded objective {i}"
                    payload = json.dumps(
                        {
                            "draft": {
                                "objective": obj,
                                "workspace_refs": ["ws-1"],
                                "facts": ["x" * 1024],
                                "authorization": {
                                    "mode": "complete-task", "interval": "i", "since_revision": 1,
                                    "note": "n", "baseline": [], "claimed": None,
                                },
                                "acceptance_criteria": ["ok"], "constraints": [], "assumptions": [],
                                "next_check": "c", "documents": [], "horizon": 10,
                                "stop_reason": None, "block_reason": None, "workflow": None,
                            }
                        },
                        sort_keys=True,
                        ensure_ascii=False,
                    )
                    db.execute(
                        "INSERT INTO plans (plan_id, generation, revision, status, title, ownership_version, created_at, updated_at, payload) "
                        "VALUES (?, ?, 1, 'planning', ?, 1, ?, ?, ?)",
                        (pid, str(uuid.uuid4()), obj, ts, ts, payload),
                    )

            f.store.write(seed)

            def verify(db: sqlite3.Connection) -> None:
                # Zero of the 400 plans (including 120 CJK/emoji titles) enter the fallback partial index!
                fb_count = db.execute(f"SELECT COUNT(*) FROM plans WHERE {schema.PLAN_DUP_FALLBACK_EXPR}").fetchone()[0]
                self.assertEqual(fb_count, 0)

                for phase in ("pre_analyze", "post_analyze"):
                    if phase == "post_analyze":
                        db.execute("ANALYZE")
                    with self.subTest(phase=phase):
                        lines = _eqp_lines(db, plans._DUP_CANDIDATES_SQL, ("Seeded objective 42",))
                        joined = "\n".join(lines)
                        self.assertIn("MERGE (UNION)", joined, joined)
                        self.assertIn("idx_plans_dup_obj", joined, joined)
                        self.assertIn("idx_plans_dup_fallback", joined, joined)
                        _assert_no_full_table_scan(self, lines, "plans")

            f.store.write(verify)

    def test_all_19_non_ascii_whitespace_codepoints_indexed_and_matched(self) -> None:
        non_ascii_ws = [cp for cp in range(128, 0x110000) if chr(cp).isspace()]
        self.assertEqual(len(non_ascii_ws), 19)

        with make_service() as f:
            expected_ids: list[str] = []
            for idx, cp in enumerate(non_ascii_ws):
                ch = chr(cp)
                rec = f.service.execute(f.command("create_plan", {
                    "creation_id": f"ws-{idx}",
                    "draft": self._draft(f"{ch}Ship target{ch}"),
                    "new_plan_intent": f"distinct-{idx}",
                }))
                expected_ids.append(rec.current_metadata.plan_id)

            # None of the 19 non-ASCII whitespace plans should need the fallback index.
            fb_count = f.store.read(
                lambda db: db.execute(f"SELECT COUNT(*) FROM plans WHERE {schema.PLAN_DUP_FALLBACK_EXPR}").fetchone()[0]
            )
            self.assertEqual(fb_count, 0)

            probe = self._draft("Ship target")
            got = f.store.read(lambda db: plans._duplicate_candidates(db, probe))
            ref = f.store.read(lambda db: self._reference_duplicate_candidates(db, probe))
            self.assertEqual(got, expected_ids)
            self.assertEqual(got, ref)

    def test_ordering_tiebreak_dedup_duplicate_keys_and_edge_payloads(self) -> None:
        with make_service() as f:
            # Share identical created_at across Branch 1 and Branch 2 plans to test (created_at, rowid) order & dedup.
            p1 = f.service.execute(f.command("create_plan", {
                "creation_id": "ord-1", "draft": self._draft("Target Alpha"), "new_plan_intent": "i1",
            })).current_metadata.plan_id
            # Has \x1c (\u001c in JSON), so it matches BOTH idx_plans_dup_obj AND idx_plans_dup_fallback -> must dedup!
            p2 = f.service.execute(f.command("create_plan", {
                "creation_id": "ord-2", "draft": self._draft("Target Alpha\x1c"), "new_plan_intent": "i2",
            })).current_metadata.plan_id
            p3 = f.service.execute(f.command("create_plan", {
                "creation_id": "ord-3", "draft": self._draft("\u00a0Target Alpha\u3000"), "new_plan_intent": "i3",
            })).current_metadata.plan_id
            p_done = f.service.execute(f.command("create_plan", {
                "creation_id": "ord-done", "draft": self._draft("Target Alpha"), "new_plan_intent": "i4",
            })).current_metadata.plan_id
            set_step_state(f.store, p_done, "a", "complete", ("verified",))

            # Force identical created_at across all rows to exercise rowid tie-break.
            f.store.write(lambda db: db.execute("UPDATE plans SET created_at = '2026-10-06T12:00:00+00:00'"))

            probe = self._draft("Target Alpha")
            got = f.store.read(lambda db: plans._duplicate_candidates(db, probe))
            ref = f.store.read(lambda db: self._reference_duplicate_candidates(db, probe))
            self.assertEqual(got, [p1, p2, p3])
            self.assertEqual(got, ref)

            # Duplicate "objective", "draft", and "workspace_refs" keys must preserve exact base 865a6e28
            # SQLite json_extract first-key semantics.
            p_dup_obj_last = f.service.execute(f.command("create_plan", {
                "creation_id": "dup-obj-last", "draft": self._draft("Placeholder"), "new_plan_intent": "i5",
            })).current_metadata.plan_id
            p_dup_obj_first = f.service.execute(f.command("create_plan", {
                "creation_id": "dup-obj-first", "draft": self._draft("Target Alpha"), "new_plan_intent": "i6",
            })).current_metadata.plan_id
            p_dup_draft_last = f.service.execute(f.command("create_plan", {
                "creation_id": "dup-draft-last", "draft": self._draft("Placeholder 2"), "new_plan_intent": "i7",
            })).current_metadata.plan_id
            p_dup_draft_first = f.service.execute(f.command("create_plan", {
                "creation_id": "dup-draft-first", "draft": self._draft("Target Alpha"), "new_plan_intent": "i8",
            })).current_metadata.plan_id
            p_dup_refs_disjoint_first = f.service.execute(f.command("create_plan", {
                "creation_id": "dup-refs-disj", "draft": self._draft("Target Alpha", ("ws-other",)), "new_plan_intent": "i9",
            })).current_metadata.plan_id
            p_dup_refs_match_first = f.service.execute(f.command("create_plan", {
                "creation_id": "dup-refs-match", "draft": self._draft("Target Alpha", ("ws-1",)), "new_plan_intent": "i10",
            })).current_metadata.plan_id

            def inject_dups(db: sqlite3.Connection) -> None:
                # 1. objective: first=Other, last=Target Alpha -> base does NOT match.
                raw_last = db.execute("SELECT payload FROM plans WHERE plan_id = ?", (p_dup_obj_last,)).fetchone()[0]
                raw_last = raw_last.replace('"objective": "Placeholder"', '"objective":"Other","objective":"Target Alpha"')
                raw_last = raw_last.replace('"objective":"Placeholder"', '"objective":"Other","objective":"Target Alpha"')
                db.execute("UPDATE plans SET payload = ? WHERE plan_id = ?", (raw_last, p_dup_obj_last))

                # 2. objective: first=Target Alpha, last=Other -> base MATCHES.
                raw_first = db.execute("SELECT payload FROM plans WHERE plan_id = ?", (p_dup_obj_first,)).fetchone()[0]
                raw_first = raw_first.replace('"objective": "Target Alpha"', '"objective":"Target Alpha","objective":"Other"')
                raw_first = raw_first.replace('"objective":"Target Alpha"', '"objective":"Target Alpha","objective":"Other"')
                db.execute("UPDATE plans SET payload = ? WHERE plan_id = ?", (raw_first, p_dup_obj_first))

                # 3. draft: first=Placeholder 2, last=Target Alpha -> base does NOT match.
                raw_dl = db.execute("SELECT payload FROM plans WHERE plan_id = ?", (p_dup_draft_last,)).fetchone()[0]
                target_dl = raw_dl.replace("Placeholder 2", "Target Alpha")
                combined_dl = '{"draft":' + json.dumps(json.loads(raw_dl)["draft"]) + ',"draft":' + json.dumps(json.loads(target_dl)["draft"]) + '}'
                db.execute("UPDATE plans SET payload = ? WHERE plan_id = ?", (combined_dl, p_dup_draft_last))

                # 4. draft: first=Target Alpha, last=Other -> base MATCHES.
                raw_df = db.execute("SELECT payload FROM plans WHERE plan_id = ?", (p_dup_draft_first,)).fetchone()[0]
                other_df = raw_df.replace("Target Alpha", "Other Draft")
                combined_df = '{"draft":' + json.dumps(json.loads(raw_df)["draft"]) + ',"draft":' + json.dumps(json.loads(other_df)["draft"]) + '}'
                db.execute("UPDATE plans SET payload = ? WHERE plan_id = ?", (combined_df, p_dup_draft_first))

                # 5. workspace_refs: first=["ws-other"], last=["ws-1"] -> base filters out (disjoint).
                raw_rd = db.execute("SELECT payload FROM plans WHERE plan_id = ?", (p_dup_refs_disjoint_first,)).fetchone()[0]
                raw_rd = raw_rd.replace('"workspace_refs": ["ws-other"]', '"workspace_refs":["ws-other"],"workspace_refs":["ws-1"]')
                raw_rd = raw_rd.replace('"workspace_refs":["ws-other"]', '"workspace_refs":["ws-other"],"workspace_refs":["ws-1"]')
                db.execute("UPDATE plans SET payload = ? WHERE plan_id = ?", (raw_rd, p_dup_refs_disjoint_first))

                # 6. workspace_refs: first=["ws-1"], last=["ws-other"] -> base MATCHES.
                raw_rm = db.execute("SELECT payload FROM plans WHERE plan_id = ?", (p_dup_refs_match_first,)).fetchone()[0]
                raw_rm = raw_rm.replace('"workspace_refs": ["ws-1"]', '"workspace_refs":["ws-1"],"workspace_refs":["ws-other"]')
                raw_rm = raw_rm.replace('"workspace_refs":["ws-1"]', '"workspace_refs":["ws-1"],"workspace_refs":["ws-other"]')
                db.execute("UPDATE plans SET payload = ? WHERE plan_id = ?", (raw_rm, p_dup_refs_match_first))

            f.store.write(inject_dups)
            ref_after_dups = f.store.read(lambda db: self._reference_duplicate_candidates(db, probe))
            got_after_dups = f.store.read(lambda db: plans._duplicate_candidates(db, probe))
            self.assertEqual(got_after_dups, ref_after_dups)
            self.assertEqual(got_after_dups, [p1, p2, p3, p_dup_obj_first, p_dup_draft_first, p_dup_refs_match_first])

    def test_workflow_with_objective_key_stays_out_of_fallback_index(self) -> None:
        with make_service() as f:
            for idx in range(25):
                d = dataclasses.replace(
                    self._draft(f"Workflow plan {idx}"),
                    workflow={"objective": "track", "draft": "active"},
                )
                f.service.execute(f.command("create_plan", {
                    "creation_id": f"wf-{idx}", "draft": d, "new_plan_intent": f"wf-{idx}",
                }))

            def verify(db: sqlite3.Connection) -> None:
                fb_count = db.execute(f"SELECT COUNT(*) FROM plans WHERE {schema.PLAN_DUP_FALLBACK_EXPR}").fetchone()[0]
                self.assertEqual(fb_count, 0)

                traced: list[str] = []
                db.set_trace_callback(traced.append)
                try:
                    res = plans._duplicate_candidates(db, self._draft("Unrelated objective"))
                finally:
                    db.set_trace_callback(None)
                self.assertEqual(res, [])
                # Only the single indexed UNION query runs; zero per-row lookups.
                self.assertEqual(len(traced), 1, f"Expected 1 query, got {len(traced)}: {traced}")

            f.store.read(verify)

    def test_invalid_utf8_and_oversized_int_parity_with_base(self) -> None:
        # 1. Invalid UTF-8 in an UNRELATED plan OR a MATCHING-OBJECTIVE DISJOINT-WORKSPACE plan must return []
        #    identically to base; invalid UTF-8 in a MATCHING-OBJECTIVE OVERLAPPING-WORKSPACE plan raises OperationalError.
        with make_service() as f:
            p_other = f.service.execute(f.command("create_plan", {
                "creation_id": "bad-utf8-other", "draft": self._draft("Unrelated"), "new_plan_intent": "u1",
            })).current_metadata.plan_id
            raw_other = f.store.read(lambda db: db.execute("SELECT payload FROM plans WHERE plan_id=?", (p_other,)).fetchone()[0])
            bad_bytes = raw_other.replace("Unrelated", "UnrelatedX").encode("utf-8").replace(b"UnrelatedX", b"Unrelated\xff")
            f.store.write(lambda db: db.execute("UPDATE plans SET payload = CAST(? AS TEXT) WHERE plan_id = ?", (bad_bytes, p_other)))

            p_disjoint = f.service.execute(f.command("create_plan", {
                "creation_id": "bad-utf8-disjoint",
                "draft": dataclasses.replace(self._draft("Clean Target", ("ws-other",)), facts=("DISJ_MARK",)),
                "new_plan_intent": "u2",
            })).current_metadata.plan_id
            raw_disj = f.store.read(lambda db: db.execute("SELECT payload FROM plans WHERE plan_id=?", (p_disjoint,)).fetchone()[0])
            bad_disj = raw_disj.encode("utf-8").replace(b"DISJ_MARK", b"DISJ\xffMARK")
            f.store.write(lambda db: db.execute("UPDATE plans SET payload = CAST(? AS TEXT) WHERE plan_id = ?", (bad_disj, p_disjoint)))

            probe = self._draft("Clean Target", ("ws-1",))
            self.assertEqual(f.store.read(lambda db: self._reference_duplicate_candidates(db, probe)), [])
            self.assertEqual(f.store.read(lambda db: plans._duplicate_candidates(db, probe)), [])

            # Overlapping workspace with invalid UTF-8 in facts raises OperationalError on both base and indexed.
            p_match = f.service.execute(f.command("create_plan", {
                "creation_id": "bad-utf8-match",
                "draft": dataclasses.replace(self._draft("Clean Target", ("ws-1",)), facts=("MARKER",)),
                "new_plan_intent": "u3",
            })).current_metadata.plan_id
            raw_match = f.store.read(lambda db: db.execute("SELECT payload FROM plans WHERE plan_id=?", (p_match,)).fetchone()[0])
            bad_match = raw_match.encode("utf-8").replace(b"MARKER", b"MARK\xffR")
            f.store.write(lambda db: db.execute("UPDATE plans SET payload = CAST(? AS TEXT) WHERE plan_id = ?", (bad_match, p_match)))

            with self.assertRaises(sqlite3.OperationalError):
                f.store.read(lambda db: self._reference_duplicate_candidates(db, probe))
            with self.assertRaises(sqlite3.OperationalError):
                f.store.read(lambda db: plans._duplicate_candidates(db, probe))

        # 2. 4301-digit integer in an UNRELATED plan OR MATCHING-OBJECTIVE DISJOINT-WORKSPACE plan returns [];
        #    in a MATCHING-OBJECTIVE OVERLAPPING-WORKSPACE plan raises ValueError on both.
        with make_service() as f:
            p_big_other = f.service.execute(f.command("create_plan", {
                "creation_id": "big-other", "draft": self._draft("Other Big"), "new_plan_intent": "b1",
            })).current_metadata.plan_id
            raw_bo = f.store.read(lambda db: db.execute("SELECT payload FROM plans WHERE plan_id=?", (p_big_other,)).fetchone()[0])
            f.store.write(lambda db: db.execute(
                "UPDATE plans SET payload = ? WHERE plan_id = ?",
                (raw_bo[:-1] + ',"big":' + ("9" * 4301) + "}", p_big_other),
            ))

            p_big_disj = f.service.execute(f.command("create_plan", {
                "creation_id": "big-disj", "draft": self._draft("Target Big", ("ws-other",)), "new_plan_intent": "b2",
            })).current_metadata.plan_id
            raw_bd = f.store.read(lambda db: db.execute("SELECT payload FROM plans WHERE plan_id=?", (p_big_disj,)).fetchone()[0])
            f.store.write(lambda db: db.execute(
                "UPDATE plans SET payload = ? WHERE plan_id = ?",
                (raw_bd[:-1] + ',"big":' + ("9" * 4301) + "}", p_big_disj),
            ))

            probe = self._draft("Target Big", ("ws-1",))
            self.assertEqual(f.store.read(lambda db: self._reference_duplicate_candidates(db, probe)), [])
            self.assertEqual(f.store.read(lambda db: plans._duplicate_candidates(db, probe)), [])

            p_big_match = f.service.execute(f.command("create_plan", {
                "creation_id": "big-match", "draft": self._draft("Target Big", ("ws-1",)), "new_plan_intent": "b3",
            })).current_metadata.plan_id
            raw_bm = f.store.read(lambda db: db.execute("SELECT payload FROM plans WHERE plan_id=?", (p_big_match,)).fetchone()[0])
            f.store.write(lambda db: db.execute(
                "UPDATE plans SET payload = ? WHERE plan_id = ?",
                (raw_bm[:-1] + ',"big":' + ("9" * 4301) + "}", p_big_match),
            ))
            with self.assertRaises(ValueError):
                f.store.read(lambda db: self._reference_duplicate_candidates(db, probe))
            with self.assertRaises(ValueError):
                f.store.read(lambda db: plans._duplicate_candidates(db, probe))

    def test_escaped_keys_blob_raw_nul_malformed_and_cjk_matching(self) -> None:
        with make_service() as f:
            p_cjk = f.service.execute(f.command("create_plan", {
                "creation_id": "cjk-1", "draft": self._draft("日本語プラン 🚀"), "new_plan_intent": "cjk",
            })).current_metadata.plan_id
            p_esc_key = f.service.execute(f.command("create_plan", {
                "creation_id": "esc-k", "draft": self._draft("EscTarget"), "new_plan_intent": "ek",
            })).current_metadata.plan_id
            p_blob = f.service.execute(f.command("create_plan", {
                "creation_id": "blob-p", "draft": self._draft("BlobTarget"), "new_plan_intent": "bp",
            })).current_metadata.plan_id

            def mutate(db: sqlite3.Connection) -> None:
                raw_e = db.execute("SELECT payload FROM plans WHERE plan_id = ?", (p_esc_key,)).fetchone()[0]
                raw_e = raw_e.replace('"objective"', r'"\u006fbjective"')
                db.execute("UPDATE plans SET payload = ? WHERE plan_id = ?", (raw_e, p_esc_key))

                raw_b = db.execute("SELECT payload FROM plans WHERE plan_id = ?", (p_blob,)).fetchone()[0]
                db.execute("UPDATE plans SET payload = ? WHERE plan_id = ?", (raw_b.encode("utf-8"), p_blob))

            f.store.write(mutate)
            self.assertEqual(f.store.read(lambda db: plans._duplicate_candidates(db, self._draft("日本語プラン 🚀"))), [p_cjk])
            self.assertEqual(f.store.read(lambda db: plans._duplicate_candidates(db, self._draft("EscTarget"))), [p_esc_key])
            self.assertEqual(f.store.read(lambda db: plans._duplicate_candidates(db, self._draft("BlobTarget"))), [p_blob])

            # Malformed JSON or trailing raw NUL in plans.payload raises JSONDecodeError on both base and indexed.
            for label, bad_payload in (("malformed", "{bad-json"), ("raw_nul_trailing", '{"draft":{}}\x00junk')):
                with self.subTest(label=label):
                    f.store.write(lambda db, val=bad_payload: db.execute(
                        "UPDATE plans SET payload = ? WHERE plan_id = ?", (val, p_blob)
                    ))
                    probe = self._draft("Anything")
                    with self.assertRaises(json.JSONDecodeError):
                        f.store.read(lambda db: self._reference_duplicate_candidates(db, probe))
                    with self.assertRaises(json.JSONDecodeError):
                        f.store.read(lambda db: plans._duplicate_candidates(db, probe))

    def test_ensure_indexes_upgrades_with_malformed_plan_and_event_payloads(self) -> None:
        con = sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        schema.initialize_schema(con)
        ts = "2026-10-06T12:00:00+00:00"
        con.execute(
            "INSERT INTO plans (plan_id, generation, revision, status, title, ownership_version, created_at, updated_at, payload) "
            "VALUES ('bad-p', 'g-1', 1, 'planning', 'bad', 1, ?, ?, '{malformed-plan')",
            (ts, ts),
        )
        con.execute(
            "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
            "VALUES ('bad-p', 1, 'create_plan', 'orch', ?, '{malformed-event')",
            (ts,),
        )
        for idx_name in ("idx_plans_dup_obj", "idx_plans_dup_fallback", "idx_events_plan_history"):
            con.execute(f"DROP INDEX {idx_name}")
        created = schema.ensure_indexes(con)
        self.assertEqual(set(created), {"idx_plans_dup_obj", "idx_plans_dup_fallback", "idx_events_plan_history"})
        # Non-analyzed DB must not have sqlite_stat1 created.
        has_stat1 = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_stat1'"
        ).fetchone()
        self.assertIsNone(has_stat1)

    def test_ensure_indexes_preserves_query_plans_on_upgraded_analyzed_base_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "analyzed-base.sqlite"
            ts = "2026-10-06T12:00:00+00:00"
            new_indexes = ("idx_plans_dup_obj", "idx_plans_dup_fallback", "idx_events_plan_history")

            # Build an analyzed base DB (865a6e28 schema without the 3 new indexes) with 20 plans + 1 revision each.
            with closing(sqlite3.connect(db_path, isolation_level=None)) as con:
                schema.initialize_schema(con)
                for idx_name in new_indexes:
                    con.execute(f"DROP INDEX {idx_name}")
                con.execute(
                    "INSERT INTO installation VALUES (1, 'ep-1', 2, 'host-1', 'authority', 'http://127.0.0.1:8790', 0, NULL, ?)",
                    (ts,),
                )
                for i in range(20):
                    pid = f"p-{i:02d}"
                    payload = json.dumps({"draft": {"objective": f"Obj {i}", "workspace_refs": ["ws-1"]}})
                    con.execute(
                        "INSERT INTO plans VALUES (?, ?, 1, 'planning', ?, 1, ?, ?, ?)",
                        (pid, f"g-{i:02d}", f"Obj {i}", ts, ts, payload),
                    )
                    con.execute(
                        "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
                        "VALUES (?, 1, 'create_plan', 'orch', ?, ?)",
                        (pid, ts, json.dumps({"summary": "Plan created"})),
                    )
                con.execute("ANALYZE")

                created = schema.ensure_indexes(con)
                self.assertEqual(set(created), set(new_indexes))

                def assert_all_plans_optimal(conn: sqlite3.Connection) -> None:
                    hist_lines = _eqp_lines(conn, plans._HISTORY_COVERING_SQL, ("p-00", 1))
                    self.assertIn("USING COVERING INDEX idx_events_plan_history", "\n".join(hist_lines))
                    _assert_no_full_table_scan(self, hist_lines, "events")

                    sum_lines = _eqp_lines(conn, plans._LATEST_SUMMARY_COVERING_SQL, ("p-00", 1))
                    self.assertIn("USING COVERING INDEX idx_events_plan_history", "\n".join(sum_lines))
                    _assert_no_full_table_scan(self, sum_lines, "events")

                    dup_lines = _eqp_lines(conn, plans._DUP_CANDIDATES_SQL, ("Obj 0",))
                    dup_joined = "\n".join(dup_lines)
                    self.assertIn("MERGE (UNION)", dup_joined)
                    self.assertIn("idx_plans_dup_obj", dup_joined)
                    self.assertIn("idx_plans_dup_fallback", dup_joined)
                    _assert_no_full_table_scan(self, dup_lines, "plans")

                    # Existing rowid pagination must NOT regress to scanning an unrelated index + temp B-tree sort.
                    rowid_lines = _eqp_lines(conn, "SELECT rowid, plan_id FROM plans ORDER BY rowid DESC LIMIT 26")
                    for line in rowid_lines:
                        self.assertNotIn("USE TEMP B-TREE", line, f"Rowid pagination temp sort:\n{rowid_lines}")
                        self.assertNotIn("sqlite_autoindex_plans", line, f"Rowid pagination wrong index:\n{rowid_lines}")

                assert_all_plans_optimal(con)

            # Verify optimal plans persist across close + reopen, and second ensure_indexes() runs zero DDL/ANALYZE.
            with closing(sqlite3.connect(db_path, isolation_level=None)) as reopened:
                assert_all_plans_optimal(reopened)
                # SQLite may omit the stats row entirely when the partial index is empty.
                reopened.execute("DELETE FROM sqlite_stat1 WHERE idx = 'idx_plans_dup_fallback'")
                ddl_log: list[str] = []
                reopened.set_trace_callback(ddl_log.append)
                try:
                    second = schema.ensure_indexes(reopened)
                    self.assertEqual(schema.ensure_indexes(reopened), ())
                finally:
                    reopened.set_trace_callback(None)
                self.assertEqual(second, ())
                self.assertFalse(
                    any("CREATE INDEX" in sql or sql.startswith("ANALYZE") for sql in ddl_log),
                    f"Unexpected DDL/ANALYZE on already-analyzed store: {ddl_log}",
                )

                # A populated partial index really does need its missing stats restored.
                reopened.execute("UPDATE plans SET payload = '{bad' WHERE plan_id = 'p-01'")
                self.assertEqual(schema.ensure_indexes(reopened), ())
                self.assertEqual(reopened.execute(
                    "SELECT CAST(stat AS INTEGER) FROM sqlite_stat1 WHERE idx='idx_plans_dup_fallback'"
                ).fetchone(), (1,))

                # Also verify healing when an already-upgraded analyzed DB is missing sqlite_stat1 rows for the 3 indexes.
                reopened.execute("DELETE FROM sqlite_stat1 WHERE idx IN (?, ?, ?)", new_indexes)
                healed = schema.ensure_indexes(reopened)
                self.assertEqual(healed, ())
                assert_all_plans_optimal(reopened)

    def test_ensure_indexes_refreshes_table_stats_after_stale_analyzed_growth(self) -> None:
        # Reproduce Astra's exact growth skew: analyze at 10 plans, grow by 990 more plans (1,000 total),
        # then upgrade via ensure_indexes() and verify consistent table-level stats across 2 reopens.
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "stale-growth-analyzed.sqlite"
            ts = "2026-10-06T12:00:00+00:00"
            new_indexes = ("idx_plans_dup_obj", "idx_plans_dup_fallback", "idx_events_plan_history")
            pagination_queries = (
                ("first_page", "SELECT rowid, plan_id FROM plans ORDER BY rowid DESC LIMIT 26", ()),
                ("after_page", "SELECT rowid, plan_id FROM plans WHERE rowid < ? ORDER BY rowid DESC LIMIT 26", (500,)),
                ("before_page", "SELECT rowid, plan_id FROM plans WHERE rowid > ? ORDER BY rowid LIMIT 26", (500,)),
            )

            def insert_batch(conn: sqlite3.Connection, start: int, end: int) -> None:
                plan_rows = []
                event_rows = []
                for i in range(start, end):
                    pid = f"p-{i:04d}"
                    obj = f"Growth objective {i:04d}"
                    payload = json.dumps({"draft": {"objective": obj, "workspace_refs": ["ws-1"]}})
                    plan_rows.append((pid, f"g-{i:04d}", 1, "planning", obj, 1, ts, ts, payload))
                    event_rows.append((pid, 1, "create_plan", "orch", ts, json.dumps({"summary": "Plan created"})))
                conn.executemany(
                    "INSERT INTO plans VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", plan_rows
                )
                conn.executemany(
                    "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
                    "VALUES (?, ?, ?, ?, ?, ?)", event_rows
                )

            def assert_optimal_plans(conn: sqlite3.Connection) -> None:
                for label, sql, params in pagination_queries:
                    lines = _eqp_lines(conn, sql, params)
                    for line in lines:
                        self.assertNotIn("USE TEMP B-TREE", line, f"{label} temp sort:\n{lines}")
                        self.assertNotIn("sqlite_autoindex_plans", line, f"{label} wrong index:\n{lines}")
                        self.assertNotIn("idx_plans_dup", line, f"{label} wrong index:\n{lines}")

                dup_lines = _eqp_lines(conn, plans._DUP_CANDIDATES_SQL, ("Growth objective 0500",))
                dup_joined = "\n".join(dup_lines)
                self.assertIn("MERGE (UNION)", dup_joined)
                self.assertIn("idx_plans_dup_obj", dup_joined)
                self.assertIn("idx_plans_dup_fallback", dup_joined)
                _assert_no_full_table_scan(self, dup_lines, "plans")

                for label, sql in (
                    ("history_for", plans._HISTORY_COVERING_SQL),
                    ("latest_summary", plans._LATEST_SUMMARY_COVERING_SQL),
                ):
                    lines = _eqp_lines(conn, sql, ("p-0500", 1))
                    self.assertIn("USING COVERING INDEX idx_events_plan_history", "\n".join(lines), f"{label}:\n{lines}")
                    _assert_no_full_table_scan(self, lines, "events")

            with closing(sqlite3.connect(db_path, isolation_level=None)) as con:
                schema.initialize_schema(con)
                for idx_name in new_indexes:
                    con.execute(f"DROP INDEX {idx_name}")
                con.execute(
                    "INSERT INTO installation VALUES (1, 'ep-1', 2, 'host-1', 'authority', 'http://127.0.0.1:8790', 0, NULL, ?)",
                    (ts,),
                )
                insert_batch(con, 0, 10)
                con.execute("ANALYZE")
                insert_batch(con, 10, 1000)

                created = schema.ensure_indexes(con)
                self.assertEqual(set(created), set(new_indexes))
                # Table-level ANALYZE must refresh old indexes too (all plans/events stats reflect 1,000 rows).
                stat_rows = dict(
                    con.execute(
                        "SELECT idx, CAST(stat AS INTEGER) FROM sqlite_stat1 "
                        "WHERE tbl IN ('plans', 'events') AND idx IS NOT NULL"
                    ).fetchall()
                )
                self.assertEqual(stat_rows["idx_events_plan"], 1000)
                self.assertEqual(stat_rows["idx_events_plan_history"], 1000)
                self.assertEqual(stat_rows["idx_plans_dup_obj"], 1000)
                self.assertEqual(stat_rows.get("idx_plans_dup_fallback", 0), 0)
                assert_optimal_plans(con)

            # Verify optimal plans persist across 2 close/reopen cycles with zero steady-state DDL/ANALYZE.
            for reopen_idx in range(2):
                with self.subTest(reopen=reopen_idx + 1), closing(sqlite3.connect(db_path, isolation_level=None)) as conn:
                    assert_optimal_plans(conn)
                    ddl_log: list[str] = []
                    conn.set_trace_callback(ddl_log.append)
                    try:
                        again = schema.ensure_indexes(conn)
                    finally:
                        conn.set_trace_callback(None)
                    self.assertEqual(again, ())
                    self.assertFalse(
                        any("CREATE INDEX" in sql or sql.startswith("ANALYZE") for sql in ddl_log),
                        f"Unexpected DDL/ANALYZE on reopen #{reopen_idx + 1}: {ddl_log}",
                    )


class TestFastPublication(unittest.TestCase):
    @staticmethod
    def _reference_publication(snapshot: dict) -> dict | None:
        try:
            _, wire = core.validate_published_snapshot(snapshot, max_file_bytes=core.MAX_FILE_BYTES)
        except core.PlanValidationError:
            return None
        return json.loads(wire)

    def test_fast_path_avoids_wire_roundtrip_and_preserves_deep_copy_isolation(self) -> None:
        snap = _v2_snapshot(num_steps=20, evidence_count=2, evidence_len=64)
        snap["steps"][0]["status"] = "retired"
        snap["steps"][0]["retiredReason"] = "no longer needed"
        snap["steps"][1]["summary"] = "optional summary"
        snap["steps"][1]["details"] = None
        snap["nextStepId"] = "s1"
        snap["objective"] = "日本語 🚀 objective with\nnewline and \"quotes\""

        with mock.patch.object(
            core, "_serialize_published_snapshot",
            side_effect=AssertionError("fast _publication must not serialize wire bytes on clean v2 snapshot"),
        ):
            pub = plans._publication(snap)

        self.assertIsNotNone(pub)
        self.assertEqual(pub, self._reference_publication(snap))
        self.assertIsNot(pub, snap)
        self.assertIsNot(pub["scope"], snap["scope"])
        self.assertIsNot(pub["scope"]["baseline"], snap["scope"]["baseline"])
        self.assertIsNot(pub["steps"], snap["steps"])
        self.assertIsNot(pub["steps"][1], snap["steps"][1])
        self.assertIsNot(pub["steps"][1]["dependsOn"], snap["steps"][1]["dependsOn"])
        self.assertIsNot(pub["steps"][1]["evidence"], snap["steps"][1]["evidence"])
        self.assertIsNot(pub["history"], snap["history"])
        self.assertIsNot(pub["history"][0], snap["history"][0])

        # Mutating returned publication must never mutate original snapshot.
        orig = copy.deepcopy(snap)
        pub["objective"] = "mutated"
        pub["scope"]["baseline"].append("s0")
        pub["steps"][1]["evidence"].append("mutated-ev")
        pub["history"][0]["summary"] = "mutated-summary"
        self.assertEqual(snap, orig)

    def test_parity_across_invalid_v1_surrogates_extras_and_size_boundaries(self) -> None:
        # 1. Valid v1 snapshot falls back cleanly.
        v1 = _v1_snapshot(num_steps=2)
        self.assertEqual(plans._publication(v1), self._reference_publication(v1))

        # 2. Invalid snapshot (stopped with in-progress step) -> None.
        bad_stopped = _v2_snapshot(num_steps=2, status="stopped")
        bad_stopped["steps"][0]["status"] = "in-progress"
        self.assertIsNone(plans._publication(bad_stopped))
        self.assertIsNone(self._reference_publication(bad_stopped))

        # 3. Lone surrogate -> None.
        surr = _v2_snapshot(num_steps=1)
        surr["objective"] = "bad\ud800surrogate"
        self.assertIsNone(plans._publication(surr))
        self.assertIsNone(self._reference_publication(surr))

        # 4. Extra unknown key containing tuple -> falls back and normalizes tuple to list identically.
        extra_tuple = _v2_snapshot(num_steps=1)
        extra_tuple["steps"][0]["customMeta"] = (1, 2, 3)
        self.assertEqual(plans._publication(extra_tuple), self._reference_publication(extra_tuple))
        self.assertEqual(plans._publication(extra_tuple)["steps"][0]["customMeta"], [1, 2, 3])

        # 5. Extra unknown key containing NaN -> None.
        extra_nan = _v2_snapshot(num_steps=1)
        extra_nan["steps"][0]["customMeta"] = float("nan")
        self.assertIsNone(plans._publication(extra_nan))
        self.assertIsNone(self._reference_publication(extra_nan))

        # 6. Exact MAX_FILE_BYTES boundary (exact succeeds, exact - 1 returns None).
        bounded = _v2_snapshot(num_steps=5, evidence_count=1, evidence_len=40)
        exact_len = len(core._serialize_published_snapshot(bounded, max_file_bytes=core.MAX_FILE_BYTES))
        with mock.patch.object(core, "MAX_FILE_BYTES", exact_len):
            self.assertEqual(plans._publication(bounded), self._reference_publication(bounded))
        with mock.patch.object(core, "MAX_FILE_BYTES", exact_len - 1):
            self.assertIsNone(plans._publication(bounded))
            self.assertIsNone(self._reference_publication(bounded))

        # 7. Subclass of str triggers fallback and normalizes to exact plain str.
        class CustomStr(str):
            pass

        sub_snap = _v2_snapshot(num_steps=1)
        sub_snap["objective"] = CustomStr("subclass objective")
        pub_sub = plans._publication(sub_snap)
        self.assertEqual(pub_sub, self._reference_publication(sub_snap))
        self.assertIs(type(pub_sub["objective"]), str)


if __name__ == "__main__":
    unittest.main()
