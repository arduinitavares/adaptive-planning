"""Focused parity, fail-closed JSON/evidence, and covering-index tests for Build 27."""
from __future__ import annotations

import dataclasses
import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from adaptive_planning import plan_tabs, plans, schema
from adaptive_planning.store import Store
from adaptive_planning.types import Authorization
from tests.service_fixtures import FakeClock, draft, make_service, step
from tests.test_service_plans import insert_attempt, insert_hold, insert_store_hold, set_step_state


def _eqp_lines(db: sqlite3.Connection, sql: str, params=()) -> list[str]:
    return [row[3] for row in db.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]


def _set_raw_step_payload(store: Store, plan_id: str, step_id: str, raw_payload: str, state: str | None = None) -> None:
    def run(db: sqlite3.Connection) -> None:
        if state is None:
            db.execute("UPDATE steps SET payload = ? WHERE plan_id = ? AND step_id = ?", (raw_payload, plan_id, step_id))
        else:
            db.execute(
                "UPDATE steps SET state = ?, payload = ? WHERE plan_id = ? AND step_id = ?",
                (state, raw_payload, plan_id, step_id),
            )
    store.write(run)


def _set_authorization(store: Store, plan_id: str, auth: Authorization) -> None:
    def run(db: sqlite3.Connection) -> None:
        row = db.execute("SELECT payload FROM plans WHERE plan_id = ?", (plan_id,)).fetchone()
        payload = json.loads(row[0])
        payload["draft"]["authorization"] = plans.to_jsonable(auth)
        db.execute("UPDATE plans SET payload = ? WHERE plan_id = ?", (json.dumps(payload), plan_id))
    store.write(run)


def _step_json(
    step_id: str, deps: list[str] | tuple[str, ...] = (), evidence: list | tuple = (), *, ensure_ascii: bool = False,
) -> str:
    defn = plans.to_jsonable(step(step_id, tuple(deps)))
    return json.dumps({"ordinal": 0, "definition": defn, "evidence": list(evidence)}, sort_keys=True, ensure_ascii=ensure_ascii)


def _canonical_status(f, plan_id: str) -> str:
    return f.service._run_read(
        lambda db: plans._derive_status(
            (plan := plans._load_plan(db, plan_id)),
            plans._status_facts(db, plan),
        )
    )


class TestPlanIndexCoveringIndexAndShortCircuit(unittest.TestCase):
    def test_covering_index_eqp_and_ensure_indexes_upgrade(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "planning.sqlite"
            clock = FakeClock()
            with Store(db_path, clock, host_id="h1") as store:
                with plans.service_context("http://127.0.0.1:8790", clock):
                    def seed(db: sqlite3.Connection) -> None:
                        now = clock().isoformat()
                        auth = {
                            "mode": "complete-task", "interval": "i1", "since_revision": 1,
                            "note": "ok", "baseline": [], "claimed": None,
                        }
                        draft_obj = {
                            "objective": "EQP test", "assumptions": [], "facts": [], "workspace_refs": [],
                            "authorization": auth, "stop_reason": None, "block_reason": None,
                        }
                        db.execute(
                            "INSERT INTO plans(plan_id,generation,revision,status,title,ownership_version,created_at,updated_at,payload) "
                            "VALUES('p1','g1',1,'running','EQP',1,?,?,?)",
                            (now, now, json.dumps({"draft": draft_obj})),
                        )
                        db.execute(
                            "INSERT INTO steps(plan_id,step_id,title,state,definition_version,payload) VALUES('p1','a','a','complete','v1',?)",
                            (_step_json("a", (), ["ok"]),),
                        )
                        db.execute(
                            "INSERT INTO steps(plan_id,step_id,title,state,definition_version,payload) VALUES('p1','b','b','pending','v1',?)",
                            (_step_json("b", ("a",), ()),),
                        )
                    store.write(seed)

                    def verify_eqp(db: sqlite3.Connection) -> None:
                        group_plan = "\n".join(_eqp_lines(
                            db,
                            "SELECT plan_id, state, COUNT(*) FROM steps WHERE plan_id IN (?, ?) GROUP BY plan_id, state",
                            ("p1", "p2"),
                        ))
                        self.assertIn("SEARCH steps USING COVERING INDEX idx_steps_plan_state (plan_id=?)", group_plan)

                        sql_log: list[str] = []
                        db.set_trace_callback(sql_log.append)
                        try:
                            plans._plan_summaries(db, ["p1"])
                        finally:
                            db.set_trace_callback(None)
                        cand_sql = next(q for q in sql_log if "candidates(" in q)
                        cand_plan = "\n".join(_eqp_lines(db, cand_sql))
                        self.assertIn("MATERIALIZE candidates", cand_plan)
                        self.assertIn("SEARCH s USING INDEX idx_steps_plan_state (plan_id=? AND state=?)", cand_plan)
                        self.assertEqual(cand_plan.count("SEARCH s USING INDEX idx_steps_plan_state"), 1)

                    store.read(verify_eqp)

            # Drop idx_steps_plan_state to simulate a pre-Build-27 v2 store and verify idempotent backfill.
            with closing(sqlite3.connect(db_path, isolation_level=None)) as raw:
                raw.execute("DROP INDEX IF EXISTS idx_steps_plan_state")
                existing_before = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                self.assertNotIn("idx_steps_plan_state", existing_before)
                created = schema.ensure_indexes(raw)
                self.assertEqual(created, ("idx_steps_plan_state",))
                self.assertEqual(schema.ensure_indexes(raw), ())

    def test_short_circuit_avoids_deserializing_all_steps_on_large_ready_plan(self):
        with make_service() as f:
            steps_def = tuple(
                step(f"s{i:03d}", () if i == 0 else (f"s{i - 1:03d}",))
                for i in range(120)
            )
            rec = f.create(creation_id="sc-large", steps=steps_def)
            pid = rec.current_metadata.plan_id

            def mark_half_complete(db: sqlite3.Connection) -> None:
                for i in range(60):
                    sid = f"s{i:03d}"
                    p = json.loads(db.execute("SELECT payload FROM steps WHERE plan_id=? AND step_id=?", (pid, sid)).fetchone()[0])
                    p["evidence"] = ["verified"]
                    db.execute("UPDATE steps SET state='complete', payload=? WHERE plan_id=? AND step_id=?",
                               (json.dumps(p), pid, sid))

            f.store.write(mark_half_complete)

            with mock.patch.object(plans.json, "loads", wraps=json.loads) as loads_spy:
                summary = f.service._run_read(lambda db: plans._plan_summary(db, pid))
            self.assertEqual(summary["status"], "running")
            # 1 plan payload + 1 candidate pending step + 1 completed prerequisite = 3 json.loads calls (not 121!).
            self.assertLessEqual(loads_spy.call_count, 4, f"Expected O(1) json.loads calls, got {loads_spy.call_count}")
            self.assertEqual(f.service.read_plan(pid).status, "running")


class TestPlanIndexShortCircuitParity(unittest.TestCase):
    def _assert_full_parity(
        self, f, plan_ids: list[str], expected_statuses: dict[str, str] | None = None, *, check_read_plan: bool = True,
    ) -> None:
        canonical = {
            pid: (f.service.read_plan(pid).status if check_read_plan else _canonical_status(f, pid))
            for pid in plan_ids
        }
        if expected_statuses is not None:
            self.assertEqual(canonical, expected_statuses)

        # Single-plan _plan_summary parity
        single = {pid: f.service._run_read(lambda db, p=pid: plans._plan_summary(db, p))["status"] for pid in plan_ids}
        self.assertEqual(single, canonical)

        # Batched _plan_summaries parity
        batched = {
            item["plan_id"]: item["status"]
            for item in f.service._run_read(lambda db: plans._plan_summaries(db, plan_ids))
        }
        self.assertEqual(batched, canonical)

        # read_plan_index & plan_tabs.read_tab parity
        index_statuses = {
            item["plan_id"]: item["status"]
            for item in f.service.read_plan_index(limit=100)["plans"]
            if item["plan_id"] in canonical
        }
        self.assertEqual(index_statuses, canonical)

        open_tab = f.service._run_read(lambda db: plan_tabs.read_tab(db, "open", None, None, 100))
        done_tab = f.service._run_read(lambda db: plan_tabs.read_tab(db, "completed", None, None, 100))
        tab_statuses = {
            item["plan_id"]: item["status"]
            for item in open_tab["plans"] + done_tab["plans"]
            if item["plan_id"] in canonical
        }
        self.assertEqual(tab_statuses, canonical)

    def test_ready_blocked_prereqs_evidence_whitespace_and_unicode_parity(self):
        with make_service() as f:
            expected: dict[str, str] = {}

            def new_plan(cid: str, steps_tuple) -> str:
                d = dataclasses.replace(draft(steps=steps_tuple), objective=f"Parity {cid}")
                rec = f.service.execute(f.command("create_plan", {
                    "creation_id": cid, "draft": d, "new_plan_intent": f"intent {cid}",
                }))
                return rec.current_metadata.plan_id

            # 1. Ready pending step with 0 dependencies (after another step completed)
            p_zero_dep = new_plan("zero-dep", (step("a"), step("b")))
            set_step_state(f.store, p_zero_dep, "a", "complete", ())
            expected[p_zero_dep] = "running"

            # 2. Ready pending step after earlier blocked pending steps (in idx_steps_plan_state step_id order)
            p_late_ready = new_plan(
                "late-ready",
                (step("a1"), step("a2"), step("b", ("a1",)), step("c", ("b",)), step("d", ("a2",))),
            )
            set_step_state(f.store, p_late_ready, "a1", "complete", ())
            set_step_state(f.store, p_late_ready, "a2", "complete", ("ok",))
            expected[p_late_ready] = "running"

            # 3. Blocked by incomplete prerequisite (pending, in-progress, blocked, retired, missing)
            for prereq_state in ("pending", "in-progress", "blocked", "retired"):
                pid = new_plan(f"prereq-{prereq_state}", (step("done"), step("a"), step("b", ("a",))))
                set_step_state(f.store, pid, "done", "complete", ("ok",))
                set_step_state(f.store, pid, "a", prereq_state, ("ok",))
                if prereq_state == "pending":
                    _set_raw_step_payload(f.store, pid, "a", _step_json("a", ("b",), ()))
                expected[pid] = "blocked"

            p_missing_dep = new_plan("missing-dep", (step("a"), step("b", ("a",))))
            set_step_state(f.store, p_missing_dep, "a", "complete", ("ok",))
            _set_raw_step_payload(f.store, p_missing_dep, "b", _step_json("b", ("ghost",), ()))
            expected[p_missing_dep] = "blocked"

            # 4. Blocked by blank / ASCII & Unicode whitespace-only prerequisite evidence (raw UTF-8 AND JSON-escaped!)
            blank_cases = (
                ("empty-list", []),
                ("empty-str", [""]),
                ("spaces", ["   "]),
                ("tabs-newlines", ["\t\n\r"]),
                ("ascii-sep", ["\x1c\x1d\x1e\x1f"]),
                ("nbsp-raw", ["\u00a0"]),
                ("emspace-raw", ["\u2003\u3000\x85"]),
                ("mixed-ascii-blank", ["verified", "   "]),
                ("mixed-nbsp-blank", ["verified", "\u00a0\u2003"]),
            )
            for label, ev in blank_cases:
                pid = new_plan(f"blank-{label}", (step("a"), step("b", ("a",))))
                _set_raw_step_payload(f.store, pid, "a", _step_json("a", (), ev), state="complete")
                expected[pid] = "blocked"

            # Escaped Unicode whitespace (ensure_ascii=True)
            for label, ev in (("nbsp-esc", ["\u00a0"]), ("emspace-esc", ["\u2003"])):
                pid = new_plan(f"blank-{label}", (step("a"), step("b", ("a",))))
                _set_raw_step_payload(f.store, pid, "a", _step_json("a", (), ev, ensure_ascii=True), state="complete")
                expected[pid] = "blocked"

            # Blank Unicode whitespace on first pending step, valid step on second pending step -> MUST fall back and find ready!
            p_nbsp_then_ready = new_plan("nbsp-then-ready", (step("a1"), step("a2"), step("b1", ("a1",)), step("b2", ("a2",))))
            _set_raw_step_payload(f.store, p_nbsp_then_ready, "a1", _step_json("a1", (), ["\u00a0"]), state="complete")
            _set_raw_step_payload(f.store, p_nbsp_then_ready, "a2", _step_json("a2", (), ["ok"]), state="complete")
            expected[p_nbsp_then_ready] = "running"

            # 5. Blocked by non-string evidence and omitted evidence key
            for label, ev in (
                ("int", [123]),
                ("null", [None]),
                ("bool", [True]),
                ("obj", [{}]),
                ("arr", [[]]),
                ("mixed-int", ["ok", 42]),
                ("mixed-null", ["ok", None]),
            ):
                pid = new_plan(f"non-str-{label}", (step("a"), step("b", ("a",))))
                _set_raw_step_payload(f.store, pid, "a", _step_json("a", (), ev), state="complete")
                expected[pid] = "blocked"

            p_omitted_ev = new_plan("omitted-ev", (step("a"), step("b", ("a",))))
            raw_omitted = json.dumps({"ordinal": 0, "definition": plans.to_jsonable(step("a", ()))})
            _set_raw_step_payload(f.store, p_omitted_ev, "a", raw_omitted, state="complete")
            expected[p_omitted_ev] = "blocked"

            # 6. Valid non-ASCII Unicode evidence (raw UTF-8 AND JSON-escaped!)
            for label, ev, ensure_ascii in (
                ("cjk-raw", ["完了"], False),
                ("cjk-esc", ["完了"], True),
                ("cjk-padded", ["\u00a0完了\u2003"], False),
                ("check-sym", ["✓"], False),
            ):
                pid = new_plan(f"unicode-ok-{label}", (step("a"), step("b", ("a",))))
                _set_raw_step_payload(f.store, pid, "a", _step_json("a", (), ev, ensure_ascii=ensure_ascii), state="complete")
                expected[pid] = "running"

            # 7. Valid Python NaN in step payload (SQLite json_valid=0 -> Python json.loads succeeds)
            p_nan = new_plan("nan-payload", (step("a"), step("b", ("a",))))
            set_step_state(f.store, p_nan, "a", "complete", ("ok",))
            raw_nan = _step_json("b", ("a",), ())[:-1] + ',"metric":NaN}'
            _set_raw_step_payload(f.store, p_nan, "b", raw_nan)
            expected[p_nan] = "running"

            # All valid-schema cases match read_plan; non-string evidence / NaN cases match canonical _status_facts/_derive_status.
            self._assert_full_parity(f, list(expected), expected, check_read_plan=False)
            self.assertEqual(f.service.read_plan(p_zero_dep).status, "running")
            self.assertEqual(f.service.read_plan(p_late_ready).status, "running")
            self.assertEqual(f.service.read_plan(p_nbsp_then_ready).status, "running")

    def test_live_attempts_holds_and_authorization_scopes_parity(self):
        with make_service() as f:
            expected: dict[str, str] = {}

            def new_plan(cid: str, steps_tuple, mode: str = "complete-task") -> str:
                d = dataclasses.replace(draft(mode=mode, steps=steps_tuple), objective=f"Scope {cid}")
                rec = f.service.execute(f.command("create_plan", {
                    "creation_id": cid, "draft": d, "new_plan_intent": f"scope {cid}",
                }))
                return rec.current_metadata.plan_id

            # Live attempts on pending step
            for att_state, exp in (("assigned", "running"), ("active", "running"), ("submitted", "running"), ("stale", "blocked")):
                pid = new_plan(f"live-{att_state}", (step("a"), step("b", ("a",))))
                set_step_state(f.store, pid, "a", "complete", ("ok",))
                insert_attempt(f.store, pid, f"att-{att_state}", "b", att_state)
                expected[pid] = exp

            # Step-level holds: on pending step (blocked), on prereq step (blocked), on unrelated step (running)
            p_hold_self = new_plan("hold-self", (step("a"), step("b", ("a",))))
            set_step_state(f.store, p_hold_self, "a", "complete", ("ok",))
            insert_hold(f.store, p_hold_self, "h-self", "b")
            expected[p_hold_self] = "blocked"

            p_hold_prereq = new_plan("hold-prereq", (step("a"), step("b", ("a",))))
            set_step_state(f.store, p_hold_prereq, "a", "complete", ("ok",))
            insert_hold(f.store, p_hold_prereq, "h-prereq", "a")
            expected[p_hold_prereq] = "blocked"

            p_hold_other = new_plan("hold-other", (step("a"), step("b", ("a",)), step("c", ("a",))))
            set_step_state(f.store, p_hold_other, "a", "complete", ("ok",))
            insert_hold(f.store, p_hold_other, "h-other", "b")
            expected[p_hold_other] = "running"

            # Plan-wide holds (global hold + orphan step hold)
            p_global = new_plan("hold-global", (step("a"), step("b", ("a",))))
            set_step_state(f.store, p_global, "a", "complete", ("ok",))
            insert_hold(f.store, p_global, "h-global", None)
            expected[p_global] = "blocked"

            p_orphan_hold = new_plan("hold-orphan", (step("a"), step("b", ("a",))))
            set_step_state(f.store, p_orphan_hold, "a", "complete", ("ok",))
            insert_hold(f.store, p_orphan_hold, "h-orphan", "missing-step")
            expected[p_orphan_hold] = "blocked"

            # Authorization scopes: plan-only, baseline-restricted complete-task, first-step (single-step)
            p_plan_only = new_plan("auth-plan-only", (step("a"), step("b", ("a",))), mode="plan-only")
            set_step_state(f.store, p_plan_only, "a", "complete", ("ok",))
            expected[p_plan_only] = "blocked"

            p_base_blocks = new_plan("auth-base-blocks", (step("a"), step("b", ("a",))))
            set_step_state(f.store, p_base_blocks, "a", "complete", ("ok",))
            _set_authorization(f.store, p_base_blocks, Authorization("complete-task", "i1", 1, "note", ("a", "b"), None))
            expected[p_base_blocks] = "blocked"

            p_base_allows = new_plan("auth-base-allows", (step("a"), step("b", ("a",))))
            set_step_state(f.store, p_base_allows, "a", "complete", ("ok",))
            _set_authorization(f.store, p_base_allows, Authorization("complete-task", "i1", 1, "note", ("a",), None))
            expected[p_base_allows] = "running"

            p_single_unclaimed = new_plan("auth-first-unclaimed", (step("a"), step("b", ("a",))), mode="first-step")
            set_step_state(f.store, p_single_unclaimed, "a", "complete", ("ok",))
            _set_authorization(f.store, p_single_unclaimed, Authorization("first-step", "i1", 1, "note", ("a",), None))
            expected[p_single_unclaimed] = "running"

            p_single_claimed_match = new_plan("auth-first-match", (step("a"), step("b", ("a",))), mode="first-step")
            set_step_state(f.store, p_single_claimed_match, "a", "complete", ("ok",))
            _set_authorization(f.store, p_single_claimed_match, Authorization("first-step", "i1", 1, "note", ("a",), "b"))
            expected[p_single_claimed_match] = "running"

            p_single_claimed_other = new_plan("auth-first-other", (step("a"), step("b", ("a",)), step("c", ("b",))), mode="first-step")
            set_step_state(f.store, p_single_claimed_other, "a", "complete", ("ok",))
            _set_authorization(f.store, p_single_claimed_other, Authorization("first-step", "i1", 1, "note", ("a",), "c"))
            expected[p_single_claimed_other] = "blocked"

            self._assert_full_parity(f, list(expected), expected)

            # Store hold overrides all open non-stopped plans to blocked identically
            insert_store_hold(f.store, f.epoch)
            self._assert_full_parity(f, list(expected), {pid: "blocked" for pid in expected})

    def test_duplicate_keys_escaped_keys_and_escaped_nul_parity(self):
        with make_service() as f:
            expected: dict[str, str] = {}

            def new_plan(cid: str, steps_tuple) -> str:
                d = dataclasses.replace(draft(steps=steps_tuple), objective=f"Dup {cid}")
                rec = f.service.execute(f.command("create_plan", {
                    "creation_id": cid, "draft": d, "new_plan_intent": f"dup {cid}",
                }))
                return rec.current_metadata.plan_id

            def_a_ready = json.dumps(plans.to_jsonable(step("b", ("a",))), sort_keys=True)
            def_b_blocked = json.dumps(plans.to_jsonable(step("b", ("missing",))), sort_keys=True)
            base_a_def = json.dumps(plans.to_jsonable(step("a", ())), sort_keys=True)

            # 1. Duplicate top-level "definition": SQLite sees 1st, Python sees last (both directions!)
            p_def_first_blocked = new_plan("dup-def-blocked-then-ready", (step("a"), step("b", ("a",))))
            set_step_state(f.store, p_def_first_blocked, "a", "complete", ("ok",))
            _set_raw_step_payload(f.store, p_def_first_blocked, "b", f'{{"definition":{def_b_blocked},"definition":{def_a_ready},"evidence":[]}}')
            expected[p_def_first_blocked] = "running"

            p_def_first_ready = new_plan("dup-def-ready-then-blocked", (step("a"), step("b", ("a",))))
            set_step_state(f.store, p_def_first_ready, "a", "complete", ("ok",))
            _set_raw_step_payload(f.store, p_def_first_ready, "b", f'{{"definition":{def_a_ready},"definition":{def_b_blocked},"evidence":[]}}')
            expected[p_def_first_ready] = "blocked"

            # 2. Escaped duplicate top-level "\u0064efinition"
            p_def_esc = new_plan("dup-def-escaped", (step("a"), step("b", ("a",))))
            set_step_state(f.store, p_def_esc, "a", "complete", ("ok",))
            _set_raw_step_payload(f.store, p_def_esc, "b", f'{{"definition":{def_b_blocked},"\\u0064efinition":{def_a_ready},"evidence":[]}}')
            expected[p_def_esc] = "running"

            # 3. Duplicate nested "dependencies" (both directions!)
            def_b_base = plans.to_jsonable(step("b", ()))
            def_b_inner = ",".join(
                f"{json.dumps(k)}:{json.dumps(v)}" for k, v in def_b_base.items() if k != "dependencies"
            )
            p_deps_blocked_then_ready = new_plan("dup-deps-br", (step("a"), step("b", ("a",))))
            set_step_state(f.store, p_deps_blocked_then_ready, "a", "complete", ("ok",))
            _set_raw_step_payload(
                f.store, p_deps_blocked_then_ready, "b",
                f'{{"definition":{{{def_b_inner},"dependencies":["missing"],"dependencies":["a"]}},"evidence":[]}}',
            )
            expected[p_deps_blocked_then_ready] = "running"

            p_deps_ready_then_blocked = new_plan("dup-deps-rb", (step("a"), step("b", ("a",))))
            set_step_state(f.store, p_deps_ready_then_blocked, "a", "complete", ("ok",))
            _set_raw_step_payload(
                f.store, p_deps_ready_then_blocked, "b",
                f'{{"definition":{{{def_b_inner},"dependencies":["a"],"dependencies":["missing"]}},"evidence":[]}}',
            )
            expected[p_deps_ready_then_blocked] = "blocked"

            # 4. Duplicate "evidence" on completed prerequisite (both directions + escaped key!)
            p_ev_blank_then_ok = new_plan("dup-ev-bo", (step("a"), step("b", ("a",))))
            _set_raw_step_payload(f.store, p_ev_blank_then_ok, "a", f'{{"definition":{base_a_def},"evidence":[],"evidence":["ok"]}}', state="complete")
            expected[p_ev_blank_then_ok] = "running"

            p_ev_ok_then_blank = new_plan("dup-ev-ob", (step("a"), step("b", ("a",))))
            _set_raw_step_payload(f.store, p_ev_ok_then_blank, "a", f'{{"definition":{base_a_def},"evidence":["ok"],"evidence":[""]}}', state="complete")
            expected[p_ev_ok_then_blank] = "blocked"

            p_ev_esc = new_plan("dup-ev-esc", (step("a"), step("b", ("a",))))
            _set_raw_step_payload(f.store, p_ev_esc, "a", f'{{"definition":{base_a_def},"evidence":[],"\\u0065vidence":["ok"]}}', state="complete")
            expected[p_ev_esc] = "running"

            # 5. Escaped NUL inside dependency name ("a\u0000b" must NOT truncate to "a" and match completed step "a"!)
            p_esc_nul_dep = new_plan("esc-nul-dep", (step("a"), step("b", ("a",))))
            set_step_state(f.store, p_esc_nul_dep, "a", "complete", ("ok",))
            _set_raw_step_payload(
                f.store, p_esc_nul_dep, "b",
                f'{{"definition":{{{def_b_inner},"dependencies":["a\\u0000b"]}},"evidence":[]}}',
            )
            expected[p_esc_nul_dep] = "blocked"

            # 6. Escaped NUL inside valid evidence ("ok\u0000" is truthy in Python .strip())
            p_esc_nul_ev = new_plan("esc-nul-ev", (step("a"), step("b", ("a",))))
            _set_raw_step_payload(f.store, p_esc_nul_ev, "a", f'{{"definition":{base_a_def},"evidence":["ok\\u0000"]}}', state="complete")
            expected[p_esc_nul_ev] = "running"

            # 7. Non-array dependencies / evidence (string iterable parity + non-str int dep parity)
            p_str_dep = new_plan("str-dep", (step("a"), step("b", ("a",))))
            set_step_state(f.store, p_str_dep, "a", "complete", ("ok",))
            _set_raw_step_payload(
                f.store, p_str_dep, "b",
                f'{{"definition":{{{def_b_inner},"dependencies":"a"}},"evidence":[]}}',
            )
            expected[p_str_dep] = "running"

            p_int_dep = new_plan("int-dep", (step("a"), step("b", ("a",))))
            set_step_state(f.store, p_int_dep, "a", "complete", ("ok",))
            _set_raw_step_payload(
                f.store, p_int_dep, "b",
                f'{{"definition":{{{def_b_inner},"dependencies":[123]}},"evidence":[]}}',
            )
            expected[p_int_dep] = "blocked"

            self._assert_full_parity(f, list(expected), expected, check_read_plan=False)
            for valid_pid in (
                p_def_first_blocked, p_def_first_ready, p_def_esc,
                p_deps_blocked_then_ready, p_deps_ready_then_blocked,
                p_ev_blank_then_ok, p_ev_ok_then_blank, p_ev_esc,
                p_esc_nul_dep, p_esc_nul_ev,
            ):
                self.assertEqual(f.service.read_plan(valid_pid).status, expected[valid_pid])

    def test_malformed_json_trailing_nul_and_int_max_str_digits_fail_closed(self):
        big_int_payload = '{"definition":{"dependencies":["missing"]},"evidence":[],"big":' + ("9" * 5000) + "}"
        bad_cases = (
            ("malformed-json", "{broken-json", json.JSONDecodeError),
            ("trailing-nul", _step_json("b", ("missing",), ()) + "\x00junk", json.JSONDecodeError),
            ("non-object-array", "[]", TypeError),
            ("non-object-null", "null", TypeError),
            ("missing-definition", "{}", KeyError),
            ("missing-dependencies", '{"definition":{}}', KeyError),
            ("null-evidence", '{"definition":{"dependencies":["missing"]},"evidence":null}', TypeError),
            ("dup-def-null", '{"definition":{"dependencies":["missing"]},"definition":null}', TypeError),
            ("int-max-str-digits", big_int_payload, ValueError),
            ("unhashable-dep", '{"definition":{"dependencies":[[]]},"evidence":[]}', TypeError),
        )

        # 1. Corrupt pending step fails closed uniformly across _plan_summary and _plan_summaries.
        for label, bad_payload, exc_type in bad_cases:
            with self.subTest(target="pending", case=label), make_service() as f:
                pid = f.create(creation_id=f"bad-pend-{label}", steps=(step("a"), step("b", ("a",)))).current_metadata.plan_id
                set_step_state(f.store, pid, "a", "complete", ("ok",))
                _set_raw_step_payload(f.store, pid, "b", bad_payload)
                with self.assertRaises(exc_type):
                    f.service._run_read(lambda db, p=pid: plans._plan_summary(db, p))
                with self.assertRaises(exc_type):
                    f.service._run_read(lambda db, p=pid: plans._plan_summaries(db, [p]))

        # 2. Corrupt completed prerequisite fails closed — EVEN when a second prerequisite has empty evidence!
        prereq_cases = (
            ("malformed-json", "{broken-json", json.JSONDecodeError),
            ("trailing-nul", _step_json("a1", (), ()) + "\x00junk", json.JSONDecodeError),
            ("non-object-array", "[]", TypeError),
            ("missing-definition", '{"evidence":[]}', KeyError),
            ("null-evidence", '{"definition":{"dependencies":[]},"evidence":null}', TypeError),
            ("dup-ev-null", '{"definition":{"dependencies":[]},"evidence":[],"evidence":null}', TypeError),
            ("int-max-str-digits", big_int_payload, ValueError),
        )
        for label, bad_payload, exc_type in prereq_cases:
            with self.subTest(target="prereq_with_empty_sibling", case=label), make_service() as f:
                pid = f.create(
                    creation_id=f"bad-pre-{label}",
                    steps=(step("a1"), step("a2"), step("b", ("a1", "a2"))),
                ).current_metadata.plan_id
                _set_raw_step_payload(f.store, pid, "a1", bad_payload, state="complete")
                set_step_state(f.store, pid, "a2", "complete", ())
                with self.assertRaises(exc_type):
                    f.service._run_read(lambda db, p=pid: plans._plan_summary(db, p))
                with self.assertRaises(exc_type):
                    f.service._run_read(lambda db, p=pid: plans._plan_summaries(db, [p]))


if __name__ == "__main__":
    unittest.main()
