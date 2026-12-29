"""Comprehensive EQP, fail-closed corruption parity, and performance tests for Build 37."""
from __future__ import annotations

import copy
import json
import random
import shutil
import sqlite3
import sys
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from adaptive_planning import admin, attempts, checkpoints, core, imports, plans, recovery, resources, schema
from adaptive_planning.config import Config
from adaptive_planning.core import prepare_publication
from adaptive_planning.store import Store, admitted_image, inspect_image
from adaptive_planning.types import DocumentRef, DomainError, ExecutionContext, ExecutionContextClaims, ResourceClaim
from tests.service_fixtures import FakeClock, context, legacy_proposal, make_service, step, workspace


def _eqp_lines(db: sqlite3.Connection, sql: str, params=()) -> list[str]:
    return [row[3] for row in db.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]


def _capture(fn):
    try:
        return ("ok", fn())
    except BaseException as exc:
        if isinstance(exc, DomainError):
            return ("DomainError", exc.code, str(exc))
        return (type(exc).__name__,)


def _legacy_snapshot(*, in_progress: bool = True, evidence_steps: int = 0) -> dict:
    p = copy.deepcopy(legacy_proposal())
    if in_progress:
        p["status"] = "running"
        p["steps"][0]["status"] = "in-progress"
    if evidence_steps > 0:
        chunk = "x" * 9000
        ev = [f"ev-{i:02d}-{chunk}" for i in range(50)]
        p["steps"][0]["evidence"] = list(ev)
        for i in range(evidence_steps):
            p["steps"].append({
                "id": f"step-extra-{i}",
                "title": f"Extra {i}",
                "status": "complete",
                "dependsOn": [],
                "check": f"check {i}",
                "evidence": list(ev),
            })
    return prepare_publication(
        p, None,
        timestamp="2026-10-06T00:00:00Z",
        generation="00000000-0000-4000-8000-000000000001",
        expected_revision=0,
        expected_generation=None,
        authorization_note="synthetic legacy authorization",
        max_file_bytes=10 * 1024 * 1024,
        max_history=100,
    )


def _import_plan_helper(f, snap: dict, *, inode: int = 3001, known_contexts: dict | None = None):
    info = f.service.read_service_info()
    return f.service.execute(f.command("import_plan", {
        "host_id": info.host_id,
        "source_directory_id": None,
        "source_directory_claim": replace(workspace(f"/synthetic/imp-{inode}", inode), host_id=info.host_id),
        "original_task_id": snap["taskId"],
        "original_snapshot": snap,
        "provenance": DocumentRef("legacy.json", None, None, "v1", None),
        "writers_stopped": "stopped",
        "known_contexts": {} if known_contexts is None else known_contexts,
    }))


# Reference unindexed baseline functions matching pre-Build-37 full-scan semantics.
def _base_native_caps(connection, plan_id, attempt_id):
    return [
        (row_cap[:8], row_cap[8], row_cap[9])
        for row_cap in connection.execute(
            "SELECT capability_id, epoch, plan_id, role, secret_hash, valid_until, revoked, payload, "
            "CASE WHEN json_valid(payload) THEN json_extract(payload, '$.attempt_id') END, "
            "CASE WHEN json_valid(payload) THEN json_extract(payload, '$.generation') END "
            "FROM capabilities WHERE plan_id=? AND json_valid(payload)",
            (plan_id,),
        )
        if attempt_id in recovery._capability_attempt_ids(row_cap[7], row_cap[8])
    ]


def _base_assign_constructors(connection, plan_id, attempt_id):
    out = []
    for (raw,) in connection.execute(
        "SELECT payload FROM events WHERE plan_id=? AND kind='assign_step'", (plan_id,),
    ):
        ev = attempts._object(raw, "native assignment constructor")
        if ev.get("attempt_id") == attempt_id:
            out.append(ev)
    return out


def _base_resolve_attachments_strict(connection, plan_id, attempt_id):
    out = []
    for (raw,) in connection.execute(
        "SELECT payload FROM events WHERE plan_id=? AND kind='resolve_attempt'", (plan_id,),
    ):
        ev = resources._json_object(raw, "attachment event")
        if ev.get("attempt_id") == attempt_id and ev.get("resolution") == "attach-context":
            out.append(ev)
    return out


def _base_resolve_terminal(connection, plan_id, attempt_id):
    out = []
    for seq, raw in connection.execute(
        "SELECT sequence, payload FROM events WHERE plan_id=? AND kind='resolve_attempt'", (plan_id,),
    ):
        ev = attempts._object(raw, "terminal restore decision")
        if ev.get("attempt_id") == attempt_id and ev.get("resolution") in ("release", "reject", "replace"):
            out.append((seq, ev))
    return out


def _base_bound_holds(connection, plan_id, attempt_id, step_id, state, data, origin, initial, ctx):
    source = data["import_source"]
    stale_source = f"{source['source']}:{attempt_id}:stale"
    stale_expected = {"kind": "stale", "step_id": step_id, "source_id": stale_source, "reason": recovery._STALE_HOLD_REASON}
    holds = connection.execute("SELECT hold_id, reason, active FROM holds WHERE plan_id=?", (plan_id,)).fetchall()
    mine = [row for row in holds if (recovery._hold_json(row[1]) or {}).get("source_id") == stale_source]
    if (len(mine) != 1 or mine[0][0] != source["stale_hold_id"] or recovery._hold_json(mine[0][1]) != stale_expected
            or (mine[0][2] == 1) != (state == "stale") or mine[0][2] not in (0, 1)):
        raise DomainError("invalid", "The stale hold is not this obligation's exact source-owned hold")
    identity_id = data.get("identity_hold_id")
    if initial is not None:
        if identity_id is not None:
            raise DomainError("invalid", "A known-context obligation has no identity hold")
        return source["stale_hold_id"], None
    identity_source = f"{source['source']}:{attempt_id}"
    owned = [row for row in holds if (recovery._hold_json(row[1]) or {}).get("source_id") == identity_source]
    reason = connection.execute("SELECT epoch, kind, details, resolved FROM store_hold_reasons WHERE reason_id=?",
                                (identity_id,)).fetchone() if isinstance(identity_id, str) else None
    identity_expected = {"kind": "identity", "step_id": step_id, "source_id": identity_source, "hold_id": identity_id,
                         "reason": recovery._IDENTITY_HOLD_REASON}
    details = {"plan_id": plan_id, "attempt_id": attempt_id, "step_id": step_id, "source": source["source"]}
    unresolved = ctx is None
    if (reason is None or len(owned) != 1 or owned[0][0] != identity_id or recovery._hold_json(owned[0][1]) != identity_expected
            or reason[0] != origin["request_epoch"] or reason[1] != "identity" or recovery._hold_json(reason[2]) != details
            or reason[3] != (0 if unresolved else 1) or owned[0][2] != (1 if unresolved else 0)):
        raise DomainError("invalid", "The identity reason is not this obligation's exact source-owned reason")
    return source["stale_hold_id"], identity_id


def _base_swept_target(connection, plan, command):
    row, data = recovery._target(connection, plan, command)
    step_obj = next((node for node in plan.steps if node.step_id == row[1]), None)
    epoch = plans._installation_epoch(connection)
    if (step_obj is None or data.get("definition") != step_obj.definition or data.get("epoch") != epoch
            or data.get("generation") != plan.generation or "cancelled_from" in data):
        raise DomainError("unsupported", "This recovery origin has no supported current native ownership")
    caps = _base_native_caps(connection, plan.plan_id, row[0])
    recovery._select_native_grant(caps, epoch, row[0], plan.generation)
    constructors = _base_assign_constructors(connection, plan.plan_id, row[0])
    if (len(constructors) != 1 or any(constructors[0].get(k) != v for k, v in dict(
            step_id=row[1], assignee=row[2], version=1, definition_version=row[5], definition=data["definition"]).items())):
        raise DomainError("unsupported", "Native recovery lacks its exact assignment constructor")
    if row[3] != "stale":
        raise DomainError("stale", "Recovery requires ownership recorded stale by an explicit sweep")
    marker = data.get("stale_source")
    item = recovery.linked_sweep(connection, plan.plan_id, row, data, marker)
    holds = connection.execute("SELECT hold_id, reason FROM holds WHERE plan_id=? AND active=1", (plan.plan_id,)).fetchall()
    expected = {"kind": "stale", "step_id": row[1], "source_id": marker["source_id"],
                "reason": "Recorded inactivity requires an explicit ownership decision"}
    source_holds = [identity for identity, raw in holds
                    if plans._hold_view(identity, raw).source_id == marker["source_id"]]
    exact = next((raw for identity, raw in holds if identity == marker["hold_id"]), None)
    if (data.get("recovery_required") is not True or data.get("prior_state") != item["prior_state"]
            or data.get("last_activity") != item["last_activity"] or data.get("context") != item["context"]
            or source_holds != [marker["hold_id"]] or exact is None or attempts._object(exact, "recovery hold") != expected):
        raise DomainError("invalid", "Stale ownership has no exact retained sweep and hold proof")
    return row, data, step_obj, marker


class TestIndexEQPAndEnsureIndexesAnalyze(unittest.TestCase):
    NEW_INDEXES = (
        "idx_events_assign_attempt",
        "idx_events_resolve_attempt",
        "idx_holds_plan_source",
        "idx_capabilities_plan_attempt",
    )

    def test_pr72_indexes_not_duplicated(self):
        names = {name for name, _ in schema.NONUNIQUE_INDEX_STATEMENTS}
        self.assertNotIn("idx_restore_attempt_origins_plan_att", names)
        self.assertNotIn("idx_imports_host_task", names)
        with closing(sqlite3.connect(":memory:")) as db:
            schema.initialize_schema(db)
            existing = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertNotIn("idx_restore_attempt_origins_plan_att", existing)
            self.assertNotIn("idx_imports_host_task", existing)
            for name in self.NEW_INDEXES:
                self.assertIn(name, existing)

    def _assert_all_eqps(self, db: sqlite3.Connection, pid: str, epoch: str, phase: str) -> None:
        # Clean rows must not spill into IS NULL sentinel buckets.
        self.assertEqual(db.execute(
            f"SELECT COUNT(*) FROM events WHERE plan_id=? AND kind='assign_step' "
            f"AND ({schema.EVENTS_ASSIGN_ATTEMPT_EXPR}) IS NULL", (pid,),
        ).fetchone()[0], 0, phase)
        self.assertEqual(db.execute(
            f"SELECT COUNT(*) FROM events WHERE plan_id=? AND kind='resolve_attempt' "
            f"AND ({schema.EVENTS_RESOLVE_ATTEMPT_EXPR}) IS NULL", (pid,),
        ).fetchone()[0], 0, phase)
        self.assertEqual(db.execute(
            f"SELECT COUNT(*) FROM holds WHERE plan_id=? AND ({schema.HOLDS_SOURCE_ID_EXPR}) IS NULL", (pid,),
        ).fetchone()[0], 0, phase)
        self.assertEqual(db.execute(
            f"SELECT COUNT(*) FROM capabilities WHERE plan_id=? AND ({schema.CAPS_ATTEMPT_ID_EXPR}) IS NULL", (pid,),
        ).fetchone()[0], 0, phase)

        ordered_union_cases = (
            (
                "assign_step_single",
                "idx_events_assign_attempt",
                "SELECT sequence, payload FROM events "
                f"WHERE plan_id=? AND kind='assign_step' AND ({schema.EVENTS_ASSIGN_ATTEMPT_EXPR})=? "
                "UNION ALL "
                "SELECT sequence, payload FROM events "
                f"WHERE plan_id=? AND kind='assign_step' AND ({schema.EVENTS_ASSIGN_ATTEMPT_EXPR}) IS NULL "
                "ORDER BY sequence",
                (pid, "att-1", pid),
            ),
            (
                "resolve_attempt_single",
                "idx_events_resolve_attempt",
                "SELECT sequence, payload FROM events "
                f"WHERE plan_id=? AND kind='resolve_attempt' AND ({schema.EVENTS_RESOLVE_ATTEMPT_EXPR})=? "
                "UNION ALL "
                "SELECT sequence, payload FROM events "
                f"WHERE plan_id=? AND kind='resolve_attempt' AND ({schema.EVENTS_RESOLVE_ATTEMPT_EXPR}) IS NULL "
                "ORDER BY sequence",
                (pid, "att-1", pid),
            ),
            (
                "swept_target_active_holds",
                "idx_holds_plan_active_source",
                "SELECT rowid, hold_id, reason FROM holds "
                f"WHERE plan_id=? AND active=1 AND ({schema.HOLDS_SOURCE_ID_EXPR})=? "
                "UNION ALL "
                "SELECT rowid, hold_id, reason FROM holds "
                f"WHERE plan_id=? AND active=1 AND ({schema.HOLDS_SOURCE_ID_EXPR}) IS NULL "
                "ORDER BY rowid",
                (pid, "src-1", pid),
            ),
        )
        for label, expected_idx, sql, params in ordered_union_cases:
            with self.subTest(phase=phase, label=label):
                lines = _eqp_lines(db, sql, params)
                text = "\n".join(lines)
                self.assertIn("MERGE (UNION ALL)", text)
                self.assertNotIn("SCAN ", text)
                self.assertNotIn("TEMP B-TREE", text)
                searches = [ln for ln in lines if "SEARCH " in ln]
                self.assertEqual(len(searches), 2)
                for ln in searches:
                    self.assertIn(expected_idx, ln)

        unordered_union_cases = (
            (
                "bound_holds_plan_source",
                ("idx_holds_plan_source", "idx_holds_plan_source", "idx_holds_plan_source"),
                "SELECT hold_id, reason, active FROM holds "
                f"WHERE plan_id=? AND ({schema.HOLDS_SOURCE_ID_EXPR})=? "
                "UNION ALL "
                "SELECT hold_id, reason, active FROM holds "
                f"WHERE plan_id=? AND ({schema.HOLDS_SOURCE_ID_EXPR})=? "
                "UNION ALL "
                "SELECT hold_id, reason, active FROM holds "
                f"WHERE plan_id=? AND ({schema.HOLDS_SOURCE_ID_EXPR}) IS NULL",
                (pid, "src-1:stale", pid, "src-1", pid),
            ),
            (
                "imported_proof_caps",
                ("idx_capabilities_plan_attempt", "idx_capabilities_plan_attempt"),
                "SELECT payload, json_extract(payload, '$.attempt_id') FROM capabilities "
                f"WHERE plan_id=? AND ({schema.CAPS_ATTEMPT_ID_EXPR})=? "
                "UNION ALL "
                "SELECT payload, CASE WHEN json_valid(payload) THEN json_extract(payload, '$.attempt_id') END "
                "FROM capabilities "
                f"WHERE plan_id=? AND ({schema.CAPS_ATTEMPT_ID_EXPR}) IS NULL AND json_valid(payload)",
                (pid, "att-1", pid),
            ),
            (
                "native_origin_caps",
                ("idx_capabilities_active_attempt", "idx_capabilities_plan_attempt"),
                "SELECT capability_id, epoch, plan_id, role, secret_hash, valid_until, revoked, payload, "
                "json_extract(payload, '$.attempt_id'), json_extract(payload, '$.generation') "
                "FROM capabilities "
                "WHERE epoch=? AND plan_id=? AND role='attempt' AND revoked=0 AND valid_until IS NULL "
                "AND json_valid(payload) AND json_extract(payload, '$.attempt_id')=? "
                f"AND ({schema.CAPS_ATTEMPT_ID_EXPR}) IS NOT NULL "
                "UNION ALL "
                "SELECT capability_id, epoch, plan_id, role, secret_hash, valid_until, revoked, payload, "
                "CASE WHEN json_valid(payload) THEN json_extract(payload, '$.attempt_id') END, "
                "CASE WHEN json_valid(payload) THEN json_extract(payload, '$.generation') END "
                "FROM capabilities "
                f"WHERE plan_id=? AND ({schema.CAPS_ATTEMPT_ID_EXPR}) IS NULL AND json_valid(payload)",
                (epoch, pid, "att-1", pid),
            ),
        )
        for label, expected_idxs, sql, params in unordered_union_cases:
            with self.subTest(phase=phase, label=label):
                lines = _eqp_lines(db, sql, params)
                text = "\n".join(lines)
                self.assertNotIn("SCAN ", text)
                self.assertNotIn("TEMP B-TREE", text)
                searches = [ln for ln in lines if "SEARCH " in ln]
                self.assertEqual(len(searches), len(expected_idxs))
                for ln, exp in zip(searches, expected_idxs):
                    self.assertIn(exp, ln, f"{label} ({phase}):\n{text}")

        # _restore_stage batch queries + UPDATE capabilities WHERE revoked = 0
        restore_batch_cases = (
            (
                "restore_stage_holds_single_plan",
                ("sqlite_autoindex_holds_1", "idx_holds_plan_source", "idx_holds_plan_source"),
                "SELECT h.rowid, h.hold_id, h.plan_id, h.reason, h.active "
                "FROM (SELECT value AS k_hid FROM json_each(?)) kh "
                "CROSS JOIN holds h WHERE h.hold_id = kh.k_hid AND h.plan_id = ? "
                "UNION ALL "
                "SELECT h.rowid, h.hold_id, h.plan_id, h.reason, h.active "
                "FROM (SELECT value AS k_sid FROM json_each(?)) s "
                f"CROSS JOIN holds h WHERE h.plan_id = ? AND ({schema.HOLDS_SOURCE_ID_EXPR}) = s.k_sid "
                "UNION ALL "
                "SELECT rowid, hold_id, plan_id, reason, active FROM holds "
                f"WHERE plan_id = ? AND ({schema.HOLDS_SOURCE_ID_EXPR}) IS NULL",
                ('["h-1"]', pid, '["src-1"]', pid, pid),
            ),
            (
                "restore_stage_holds_multi_plan",
                ("sqlite_autoindex_holds_1", "idx_holds_plan_source", "idx_holds_plan_source"),
                "SELECT h.rowid, h.hold_id, h.plan_id, h.reason, h.active "
                "FROM (SELECT value AS k_hid FROM json_each(?)) kh "
                "CROSS JOIN holds h WHERE h.hold_id = kh.k_hid "
                "AND h.plan_id IN (SELECT value FROM json_each(?)) "
                "UNION ALL "
                "SELECT h.rowid, h.hold_id, h.plan_id, h.reason, h.active "
                "FROM (SELECT json_extract(value, '$[0]') AS k_pid, json_extract(value, '$[1]') AS k_sid "
                "      FROM json_each(?)) s "
                f"CROSS JOIN holds h WHERE h.plan_id = s.k_pid AND ({schema.HOLDS_SOURCE_ID_EXPR}) = s.k_sid "
                "UNION ALL "
                "SELECT h.rowid, h.hold_id, h.plan_id, h.reason, h.active "
                "FROM (SELECT value AS k_pid FROM json_each(?)) lp "
                f"CROSS JOIN holds h WHERE h.plan_id = lp.k_pid AND ({schema.HOLDS_SOURCE_ID_EXPR}) IS NULL",
                ('["h-1"]', json.dumps([pid, "other-plan"]), json.dumps([[pid, "src-1"]]), json.dumps([pid, "other-plan"])),
            ),
            (
                "restore_stage_caps",
                ("idx_capabilities_plan_attempt", "idx_capabilities_plan_attempt"),
                "SELECT c.capability_id, c.epoch, c.plan_id, c.role, c.secret_hash, c.valid_until, "
                "c.revoked, c.payload, 1, json_extract(c.payload, '$.attempt_id'), json_extract(c.payload, '$.generation') "
                "FROM (SELECT json_extract(value, '$[0]') AS k_pid, json_extract(value, '$[1]') AS k_aid "
                "      FROM json_each(?)) la "
                f"CROSS JOIN capabilities c WHERE c.plan_id = la.k_pid AND ({schema.CAPS_ATTEMPT_ID_EXPR}) = la.k_aid "
                "UNION ALL "
                "SELECT c.capability_id, c.epoch, c.plan_id, c.role, c.secret_hash, c.valid_until, "
                "c.revoked, c.payload, json_valid(c.payload), "
                "CASE WHEN json_valid(c.payload) THEN json_extract(c.payload, '$.attempt_id') END, "
                "CASE WHEN json_valid(c.payload) THEN json_extract(c.payload, '$.generation') END "
                "FROM (SELECT value AS k_pid FROM json_each(?)) lp "
                f"CROSS JOIN capabilities c WHERE c.plan_id = lp.k_pid AND ({schema.CAPS_ATTEMPT_ID_EXPR}) IS NULL",
                (json.dumps([[pid, "att-1"]]), json.dumps([pid])),
            ),
            (
                "restore_stage_assign",
                ("idx_events_assign_attempt", "idx_events_assign_attempt"),
                "SELECT e.payload FROM (SELECT value AS k_aid FROM json_each(?)) la "
                "CROSS JOIN events e WHERE e.plan_id = ? AND e.kind = 'assign_step' "
                f"AND ({schema.EVENTS_ASSIGN_ATTEMPT_EXPR}) = la.k_aid "
                "UNION ALL "
                "SELECT e.payload FROM events e WHERE e.plan_id = ? AND e.kind = 'assign_step' "
                f"AND ({schema.EVENTS_ASSIGN_ATTEMPT_EXPR}) IS NULL",
                ('["att-1"]', pid, pid),
            ),
            (
                "restore_stage_resolve",
                ("idx_events_resolve_attempt", "idx_events_resolve_attempt"),
                "SELECT e.sequence, e.payload FROM (SELECT value AS k_aid FROM json_each(?)) la "
                "CROSS JOIN events e WHERE e.plan_id = ? AND e.kind = 'resolve_attempt' "
                f"AND ({schema.EVENTS_RESOLVE_ATTEMPT_EXPR}) = la.k_aid "
                "UNION ALL "
                "SELECT e.sequence, e.payload FROM events e WHERE e.plan_id = ? AND e.kind = 'resolve_attempt' "
                f"AND ({schema.EVENTS_RESOLVE_ATTEMPT_EXPR}) IS NULL",
                ('["att-1"]', pid, pid),
            ),
        )
        for label, expected_idxs, sql, params in restore_batch_cases:
            with self.subTest(phase=phase, label=label):
                lines = _eqp_lines(db, sql, params)
                text = "\n".join(lines)
                self.assertNotIn("TEMP B-TREE", text)
                # Only virtual table json_each may SCAN; zero table SCANs on holds/capabilities/events.
                self.assertFalse(any(
                    ln.startswith("SCAN ") and "json_each" not in ln for ln in lines
                ), f"{label} ({phase}):\n{text}")
                searches = [ln for ln in lines if "SEARCH " in ln]
                self.assertEqual(len(searches), len(expected_idxs))
                for ln, exp in zip(searches, expected_idxs):
                    self.assertIn(exp, ln, f"{label} ({phase}):\n{text}")

        # Existing indexes must not be displaced.
        existing_cases = (
            ("holds_active", "idx_holds_plan_active (",
             "SELECT hold_id, reason FROM holds WHERE plan_id = ? AND active = 1 ORDER BY rowid", (pid,)),
            ("events_kind_seq", "idx_events_plan_kind_seq",
             "SELECT COUNT(*) FROM events WHERE plan_id = ? AND kind = 'assign_step'", (pid,)),
            ("events_bad_json", "idx_events_plan_bad_json",
             f"SELECT sequence, payload FROM events WHERE plan_id = ? AND {schema.EVENTS_BAD_JSON_EXPR} = 1 ORDER BY sequence",
             (pid,)),
            ("caps_lookup", "idx_capabilities_lookup",
             "SELECT revoked, valid_until FROM capabilities WHERE plan_id = ? AND role = 'orchestrator' "
             "AND secret_hash = ? AND epoch = ?", (pid, "0" * 64, epoch)),
            ("caps_revoke_active", "idx_capabilities_active_orch",
             "UPDATE capabilities SET revoked = 1 WHERE revoked = 0", ()),
        )
        for label, expected_idx, sql, params in existing_cases:
            with self.subTest(phase=phase, existing=label):
                text = "\n".join(_eqp_lines(db, sql, params))
                self.assertIn(expected_idx, text, f"{label} ({phase}):\n{text}")

    def test_eqp_pre_analyze_post_analyze_and_upgraded_analyzed_with_growth(self):
        with make_service() as f:
            p = f.create(steps=(step("a"), step("b")))
            pid = p.current_metadata.plan_id
            epoch = f.epoch
            gen = p.current_metadata.generation
            ts = f.clock().isoformat()

            def seed(db: sqlite3.Connection, start: int, count: int):
                db.executemany(
                    "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,?,?,?,?)",
                    [(pid, "assign_step", "owner", ts, json.dumps({"attempt_id": f"att-{i}", "step_id": "a"}))
                     for i in range(start, start + count)]
                    + [(pid, "resolve_attempt", "owner", ts, json.dumps({
                        "attempt_id": f"att-{i}", "step_id": "a", "version": 2, "definition_version": "v1",
                        "resolution": "replace", "before_version": 1, "reason": "r", "next_step_state": "pending",
                        "released_use_ids": [], "old_token_fenced": True, "old_attempt_id": f"att-{i}",
                        "old_version": 2, "replacement": {"attempt_id": f"new-{i}", "version": 1, "definition_version": "v1"},
                        "assignment_event_id": "9", "stale_source": {"restore_id": "r1", "hold_id": f"h-{i}"},
                        "context": None,
                    }, sort_keys=True)) for i in range(start, start + count)],
                )
                db.executemany(
                    "INSERT INTO holds(hold_id,plan_id,reason,active,created_at) VALUES(?,?,?,?,?)",
                    [(f"h-{i}", pid, json.dumps({"kind": "stale", "step_id": "a", "source_id": f"src-{i}", "reason": "r"}),
                      1 if i < 5 else 0, ts) for i in range(start, start + count)],
                )
                db.executemany(
                    "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                    "VALUES(?,?,?,'attempt',?,NULL,?,?)",
                    [(f"c-{i}", epoch, pid, f"{i:064x}", 0 if i < 5 else 1,
                      json.dumps({"attempt_id": f"att-{i}", "generation": gen}))
                     for i in range(start, start + count)],
                )

            f.store.write(lambda db: seed(db, 0, 500))
            f.store.read(lambda db: self._assert_all_eqps(db, pid, epoch, "pre-analyze"))
            f.store.write(lambda db: db.execute("ANALYZE"))
            f.store.read(lambda db: self._assert_all_eqps(db, pid, epoch, "post-analyze"))

        # Upgraded analyzed store (missing the 4 indexes + old EVENTS_BAD_JSON_EXPR) followed by 5x table growth.
        for pre_seed_events in (True, False):
            with self.subTest(pre_seed_events=pre_seed_events), TemporaryDirectory() as tmp:
                db_path = Path(tmp) / "planning.sqlite"
                clock = FakeClock()
                with make_service(Path(tmp), clock=clock) as f:
                    p = f.create(steps=(step("a"),))
                    pid = p.current_metadata.plan_id
                    epoch = f.epoch
                    gen = p.current_metadata.generation
                    ts = clock().isoformat()
                    if pre_seed_events:
                        f.store.write(lambda db: (
                            db.executemany(
                                "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,?,?,?,?)",
                                [(pid, "assign_step", "owner", ts, json.dumps({"attempt_id": f"att-{i}"})) for i in range(50)]
                                + [(pid, "resolve_attempt", "owner", ts, json.dumps({"attempt_id": f"att-{i}", "resolution": "release"})) for i in range(50)],
                            ),
                            db.executemany(
                                "INSERT INTO holds(hold_id,plan_id,reason,active,created_at) VALUES(?,?,?,?,?)",
                                [(f"h-{i}", pid, json.dumps({"kind": "stale", "source_id": f"src-{i}"}), 1 if i < 2 else 0, ts) for i in range(50)],
                            ),
                            db.executemany(
                                "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                                "VALUES(?,?,?,'attempt',?,NULL,?,?)",
                                [(f"c-{i}", epoch, pid, f"{i:064x}", 0 if i < 2 else 1, json.dumps({"attempt_id": f"att-{i}", "generation": gen})) for i in range(50)],
                            ),
                        ))
                    else:
                        # Zero assign_step / resolve_attempt / holds before ANALYZE + upgrade,
                        # with realistic orchestrator/revoked capability rows (>1 row so SQLite does not
                        # treat capabilities as a 1-row table and skip all indexes including idx_capabilities_lookup).
                        f.store.write(lambda db: db.executemany(
                            "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                            "VALUES(?,?,?,'orchestrator',?,NULL,1,?)",
                            [(f"orch-{i}", epoch, pid, f"{i + 50000:064x}", json.dumps({"actor": "owner"})) for i in range(50)],
                        ))

                # Downgrade indexes to pre-Build-37 state and ANALYZE.
                old_bad_json = (
                    "CASE WHEN typeof(payload) != 'text' OR NOT json_valid(payload) "
                    "OR json_type(payload) != 'object' "
                    "OR instr(CAST(payload AS BLOB), X'00') > 0 "
                    "OR payload GLOB '*[^ -~]*' "
                    "OR length(CAST(payload AS BLOB)) >= 4300 THEN 1 ELSE 0 END"
                )
                with closing(sqlite3.connect(db_path)) as raw:
                    for name in (*self.NEW_INDEXES, "idx_events_plan_bad_json"):
                        raw.execute(f"DROP INDEX IF EXISTS {name}")
                    raw.execute(
                        f"CREATE INDEX idx_events_plan_bad_json ON events (plan_id, {old_bad_json}, sequence) "
                        f"WHERE {old_bad_json} = 1"
                    )
                    raw.execute("ANALYZE")
                    raw.commit()
                    raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")

                # Reopen triggers ensure_indexes() which adds the 4 indexes, refreshes bad_json, and analyzes non-empty tables.
                with Store(db_path, clock, host_id="synthetic-host") as upgraded:
                    # Grow tables 10x WITHOUT re-running ANALYZE!
                    def grow(db: sqlite3.Connection):
                        db.executemany(
                            "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,?,?,?,?)",
                            [(pid, "assign_step", "owner", ts, json.dumps({"attempt_id": f"att-{i}"})) for i in range(50, 1050)]
                            + [(pid, "resolve_attempt", "owner", ts, json.dumps({"attempt_id": f"att-{i}", "resolution": "release"})) for i in range(50, 1050)],
                        )
                        db.executemany(
                            "INSERT INTO holds(hold_id,plan_id,reason,active,created_at) VALUES(?,?,?,?,?)",
                            [(f"h-{i}", pid, json.dumps({"kind": "stale", "source_id": f"src-{i}"}), 0, ts) for i in range(50, 1050)],
                        )
                        db.executemany(
                            "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                            "VALUES(?,?,?,'attempt',?,NULL,1,?)",
                            [(f"c-{i}", epoch, pid, f"{i:064x}", json.dumps({"attempt_id": f"att-{i}", "generation": gen})) for i in range(50, 1050)],
                        )

                    upgraded.write(grow)
                    upgraded.read(lambda db: self._assert_all_eqps(db, pid, epoch, f"upgraded-growth-{pre_seed_events}"))

    def test_ensure_indexes_analyze_gating_and_zero_steady_state_writes(self):
        with TemporaryDirectory() as tmp:
            # 1) Non-analyzed store: ensure_indexes must NOT create sqlite_stat1 or run ANALYZE.
            p_no_stat = Path(tmp) / "no_stat.sqlite"
            with closing(sqlite3.connect(p_no_stat, isolation_level=None)) as db:
                schema.initialize_schema(db)
                db.execute("INSERT INTO plans VALUES('p1','g1',1,'planning','t',1,'ts','ts','{}')")
                db.execute("INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES('p1','assign_step','o','ts','{\"attempt_id\":\"a1\"}')")
                for name in self.NEW_INDEXES:
                    db.execute(f"DROP INDEX {name}")
                sql_log: list[str] = []
                db.set_trace_callback(sql_log.append)
                created = schema.ensure_indexes(db)
                db.set_trace_callback(None)
                self.assertEqual(set(created), set(self.NEW_INDEXES))
                self.assertFalse(any("ANALYZE" in s.upper() for s in sql_log))
                self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_stat1'").fetchone())

            # 2) Analyzed store with EMPTY affected tables: zero ANALYZE statements on empty tables.
            p_empty_stat = Path(tmp) / "empty_stat.sqlite"
            with closing(sqlite3.connect(p_empty_stat, isolation_level=None)) as db:
                schema.initialize_schema(db)
                db.execute("INSERT INTO plans VALUES('p1','g1',1,'planning','t',1,'ts','ts','{}')")
                db.execute("ANALYZE")
                for name in self.NEW_INDEXES:
                    db.execute(f"DROP INDEX {name}")
                sql_log = []
                db.set_trace_callback(sql_log.append)
                created = schema.ensure_indexes(db)
                db.set_trace_callback(None)
                self.assertEqual(set(created), set(self.NEW_INDEXES))
                self.assertFalse(any("ANALYZE" in s.upper() for s in sql_log), sql_log)

            # 3) Analyzed store with POPULATED affected tables: deduplicated table-level ANALYZE (1 per table).
            p_pop_stat = Path(tmp) / "pop_stat.sqlite"
            with closing(sqlite3.connect(p_pop_stat, isolation_level=None)) as db, \
                    closing(sqlite3.connect(p_pop_stat, isolation_level=None)) as watcher:
                schema.initialize_schema(db)
                db.execute("INSERT INTO plans VALUES('p1','g1',1,'planning','t',1,'ts','ts','{}')")
                db.execute("INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES('p1','assign_step','o','ts','{\"attempt_id\":\"a1\"}')")
                db.execute("INSERT INTO holds VALUES('h1','p1','{\"kind\":\"stale\",\"source_id\":\"s1\"}',1,'ts')")
                db.execute("INSERT INTO capabilities VALUES('c1','ep1','p1','attempt','0000000000000000000000000000000000000000000000000000000000000000',NULL,0,'{\"attempt_id\":\"a1\"}')")
                db.execute("ANALYZE")
                for name in self.NEW_INDEXES:
                    db.execute(f"DROP INDEX {name}")
                sql_log = []
                db.set_trace_callback(sql_log.append)
                created = schema.ensure_indexes(db)
                db.set_trace_callback(None)
                self.assertEqual(set(created), set(self.NEW_INDEXES))
                analyze_calls = [s for s in sql_log if s.strip().upper().startswith("ANALYZE")]
                # 2 events indexes -> 1 deduplicated ANALYZE "events", plus 1 holds, 1 capabilities.
                self.assertEqual(analyze_calls, ['ANALYZE "capabilities"', 'ANALYZE "events"', 'ANALYZE "holds"'])

                # Steady-state reopen on BOTH populated and empty analyzed DBs: zero DDL, zero ANALYZE, zero data_version bump!
                dv_before = watcher.execute("PRAGMA data_version").fetchone()[0]
                sql_log = []
                db.set_trace_callback(sql_log.append)
                self.assertEqual(schema.ensure_indexes(db), ())
                db.set_trace_callback(None)
                dv_after = watcher.execute("PRAGMA data_version").fetchone()[0]
                self.assertEqual(dv_before, dv_after)
                self.assertFalse(any(k in s.upper() for s in sql_log for k in ("CREATE", "DROP", "ANALYZE")))

            # Steady-state reopen on empty analyzed DB also does zero data_version increment.
            with closing(sqlite3.connect(p_empty_stat, isolation_level=None)) as db, \
                    closing(sqlite3.connect(p_empty_stat, isolation_level=None)) as watcher:
                dv_before = watcher.execute("PRAGMA data_version").fetchone()[0]
                self.assertEqual(schema.ensure_indexes(db), ())
                dv_after = watcher.execute("PRAGMA data_version").fetchone()[0]
                self.assertEqual(dv_before, dv_after)

    def test_ensure_indexes_and_dml_safe_over_hostile_rows(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "planning.sqlite"
            clock = FakeClock()
            with Store(db_path, clock, host_id="h1") as store:
                with closing(sqlite3.connect(db_path)) as raw:
                    for name in self.NEW_INDEXES:
                        raw.execute(f"DROP INDEX IF EXISTS {name}")
                    raw.execute("INSERT INTO plans VALUES('p1','g1',1,'planning','t',1,'ts','ts','{}')")
                    # Hostile events (assign_step & resolve_attempt)
                    for kind in ("assign_step", "resolve_attempt"):
                        for bad in ("{broken", '{"attempt_id":"a","definition":"{broken"}',
                                    '{"attempt_id":"a","definition":{"document":"{broken"}}',
                                    '{"attempt_id":"a","attempt_id":"b"}', '{"attempt_id":"a","n":' + "9" * 4301 + "}",
                                    '{"attempt_id":"a"}\x00junk', b"\xff\x00", 123):
                            raw.execute(
                                "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES('p1',?,'o','ts',?)",
                                (kind, bad),
                            )
                        raw.execute(
                            "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES('p1',?,'o','ts',CAST(X'FF' AS TEXT))",
                            (kind,),
                        )
                    # Hostile holds (including non-integer active & invalid UTF-8 in all cols)
                    raw.execute("INSERT INTO holds VALUES(CAST(X'FF' AS TEXT),'p1','{bad',1,'ts')")
                    raw.execute("INSERT INTO holds VALUES('h-bad-act','p1','{\"kind\":\"stale\",\"source_id\":\"s1\"}',CAST(X'FF' AS TEXT),'ts')")
                    raw.execute("INSERT INTO holds VALUES('h-blob','p1',X'00FF',1,'ts')")
                    # Hostile capabilities (invalid UTF-8 across columns, bad JSON, duplicate keys)
                    raw.execute("INSERT INTO capabilities VALUES(CAST(X'FF' AS TEXT),'ep','p1','attempt','h',NULL,0,'{}')")
                    raw.execute("INSERT INTO capabilities VALUES('c-bad-rev','ep','p1','attempt','h',NULL,CAST(X'FF' AS TEXT),'{\"attempt_id\":\"a1\"}')")
                    raw.execute("INSERT INTO capabilities VALUES('c-bad-pay','ep','p1','attempt','h',NULL,0,'{broken')")
                    raw.execute("INSERT INTO capabilities VALUES('c-utf8-json','ep','p1','attempt','h',NULL,0,CAST(X'7B2261223A22FF227D' AS TEXT))")
                    raw.commit()
                    raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            with Store(db_path, clock, host_id="h1") as upgraded:
                def check_dml(db: sqlite3.Connection):
                    existing = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                    for name in self.NEW_INDEXES:
                        self.assertIn(name, existing)
                    db.execute("UPDATE events SET payload = '{still-bad' WHERE kind = 'resolve_attempt' AND payload = '{broken'")
                    db.execute("DELETE FROM holds WHERE hold_id = 'h-blob'")
                    db.execute("DELETE FROM capabilities WHERE capability_id = 'c-bad-pay'")
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

                upgraded.write(check_dml)


class TestImportedProofFailFastGuard(unittest.TestCase):
    def test_native_attempt_on_multi_mb_imported_plan_skips_origin_link(self):
        with make_service() as f:
            snap = _legacy_snapshot(in_progress=True, evidence_steps=6)
            imp = _import_plan_helper(f, snap, inode=4001)
            pid = imp.current_metadata.plan_id
            step2 = f.service.read_plan(pid).draft.steps[1].step_id
            f.store.write(lambda db: db.execute(
                "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,started_at,payload) "
                "VALUES(?,'native-att',?,'worker-1','active',1,'v1','2026-10-06T00:00:01Z',?)",
                (pid, step2, json.dumps({"epoch": f.epoch, "generation": imp.current_metadata.generation})),
            ))
            with mock.patch.object(recovery, "origin_link", wraps=recovery.origin_link) as spy:
                with self.assertRaises(DomainError) as err:
                    f.store.read(lambda db: recovery._imported_proof(db, pid, "native-att"))
                self.assertEqual(err.exception.code, "invalid")
                self.assertEqual(str(err.exception), "The attempt is not an unresolved imported obligation")
                self.assertFalse(f.store.read(lambda db: recovery.is_imported_attempt(db, pid, "native-att")))
                self.assertEqual(spy.call_count, 0)

    def test_malformed_imported_attempt_shape_error_parity(self):
        with make_service() as f:
            snap = _legacy_snapshot(in_progress=True)
            imp = _import_plan_helper(f, snap, inode=4002)
            pid = imp.current_metadata.plan_id
            aid = f.service.read_plan(pid).coordination.attempts[0].attempt_id
            orig_row = f.store.read(lambda db: db.execute(
                "SELECT step_id, assignee, state, started_at, payload FROM attempts WHERE plan_id=? AND attempt_id=?",
                (pid, aid),
            ).fetchone())
            step_id, assignee, state, started_at, raw = orig_row
            base_data = json.loads(raw)

            bad_shapes = [
                ("wrong_assignee", "worker-x", state, started_at, dict(base_data), 0),
                ("wrong_state_active", assignee, "active", started_at, dict(base_data), 0),
                ("wrong_state_assigned", assignee, "assigned", started_at, dict(base_data), 0),
                ("started_at_col", assignee, state, "2026-10-06T00:00:01Z", dict(base_data), 0),
                ("started_at_json", assignee, state, started_at, {**base_data, "started_at": "2026-10-06T00:00:01Z"}, 0),
                ("recovery_req_false", assignee, state, started_at, {**base_data, "recovery_required": False}, 0),
                ("prior_state_bad", assignee, state, started_at, {**base_data, "prior_state": "assigned"}, 0),
                ("has_stale_source", assignee, state, started_at, {**base_data, "stale_source": {}}, 0),
                ("missing_import_source", assignee, state, started_at, {k: v for k, v in base_data.items() if k != "import_source"}, 0),
                ("import_source_extra_key", assignee, state, started_at, {**base_data, "import_source": {**base_data["import_source"], "x": 1}}, 0),
                ("import_source_wrong_step", assignee, state, started_at, {**base_data, "import_source": {**base_data["import_source"], "step_id": "other"}}, 0),
                ("import_source_bad_hold_id", assignee, state, started_at, {**base_data, "import_source": {**base_data["import_source"], "stale_hold_id": 123}}, 0),
                ("import_source_bad_prefix", assignee, state, started_at, {**base_data, "import_source": {**base_data["import_source"], "source": "wrong:id"}}, 0),
                ("import_source_wrong_import_id", assignee, state, started_at,
                 {**base_data, "import_source": {**base_data["import_source"], "import_id": "other-imp", "source": "import:other-imp"}}, 1),
            ]
            for label, a_asg, a_st, a_start, a_data, expected_origin_calls in bad_shapes:
                with self.subTest(label=label):
                    f.store.write(lambda db, x=(a_asg, a_st, a_start, json.dumps(a_data)): db.execute(
                        "UPDATE attempts SET assignee=?, state=?, started_at=?, payload=? WHERE plan_id=? AND attempt_id=?",
                        (*x, pid, aid),
                    ))
                    with mock.patch.object(recovery, "origin_link", wraps=recovery.origin_link) as spy:
                        with self.assertRaises(DomainError) as err:
                            f.store.read(lambda db: recovery._imported_proof(db, pid, aid))
                        self.assertEqual(err.exception.code, "invalid")
                        self.assertEqual(str(err.exception), "The attempt is not an unresolved imported obligation")
                        self.assertEqual(spy.call_count, expected_origin_calls)
            # Restore and confirm positive proof still succeeds.
            f.store.write(lambda db: db.execute(
                "UPDATE attempts SET assignee=?, state=?, started_at=?, payload=? WHERE plan_id=? AND attempt_id=?",
                (assignee, state, started_at, raw, pid, aid),
            ))
            self.assertTrue(f.store.read(lambda db: recovery.is_imported_attempt(db, pid, aid)))


class TestEventsBadJsonExprShortCircuit(unittest.TestCase):
    def test_boolean_equivalence_fuzzing_against_original_expr(self):
        old_expr = (
            "CASE WHEN typeof(payload) != 'text' OR NOT json_valid(payload) "
            "OR json_type(payload) != 'object' "
            "OR instr(CAST(payload AS BLOB), X'00') > 0 "
            "OR payload GLOB '*[^ -~]*' "
            f"OR length(CAST(payload AS BLOB)) >= {schema.EVENTS_BAD_JSON_BYTE_LIMIT} THEN 1 ELSE 0 END"
        )
        rng = random.Random(37)
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, payload)")
            values = [
                None, 0, 1, -42, 3.14, b"", b"{}", b"\x00", b"\xff\xfe",
                "", "{}", "[]", "null", "true", "false", "123", '"str"', "{bad",
                '{"a":1}', '{"a":"café"}', '{"a":"\t"}', '{"a":"\n"}', '{"a":"\r"}',
                '{"a":"\x1f"}', '{"a":"\x7f"}', '{"a":"\x00"}', '{}\x00junk',
                '{"k":"' + "a" * 4291 + '"}',  # 4299 bytes
                '{"k":"' + "a" * 4292 + '"}',  # 4300 bytes
                '{"k":"' + "a" * 4293 + '"}',  # 4301 bytes
                '{"k":"' + "a" * 10000 + '"}',
                "{bad" + "x" * 6000,
                "[" + "1," * 2500 + "1]",
                '{"a":' * 1100 + "1" + "}" * 1100,
            ]
            # 150 randomized payloads across ASCII, control, non-ASCII, NUL, boundary sizes, broken JSON
            for _ in range(150):
                kind = rng.randrange(6)
                if kind == 0:
                    n = rng.choice([0, 1, 50, 4290, 4291, 4292, 4293, 4500])
                    values.append('{"k":"' + ("x" * n) + '"}')
                elif kind == 1:
                    ch = chr(rng.choice([0, 1, 9, 10, 13, 31, 32, 126, 127, 128, 0xE9, 0x2603]))
                    values.append('{"k":"' + ch + '"}')
                elif kind == 2:
                    values.append(rng.choice(["[1,2]", "42", '"hi"', "null", "{bad", '{"a":NaN}']))
                elif kind == 3:
                    values.append(rng.choice([None, rng.randint(-100, 100), rng.random(), rng.randbytes(16)]))
                elif kind == 4:
                    values.append('{"a":1}\x00' + ("y" * rng.randint(0, 5000)))
                else:
                    values.append('{"a":' + ("9" * rng.choice([10, 4290, 4301])) + "}")
            for val in values:
                db.execute("INSERT INTO t(payload) VALUES(?)", (val,))
            for hex_s in ("FF", "80", "C0AF", "7B7D00", "7B7D0061", "7B2261223A22FF227D"):
                db.execute(f"INSERT INTO t(payload) VALUES(CAST(X'{hex_s}' AS TEXT))")
            rows = db.execute(f"SELECT id, ({old_expr}), ({schema.EVENTS_BAD_JSON_EXPR}) FROM t").fetchall()
            self.assertGreaterEqual(len(rows), 180)
            mismatches = [r for r in rows if r[1] != r[2]]
            self.assertEqual(mismatches, [])

    def test_five_mb_event_is_indexed_without_parsing_json(self):
        # Count parser calls in the real partial index. A wall-clock threshold
        # also measured unrelated disk latency and contention on shared runners.
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE events(plan_id TEXT, sequence INTEGER PRIMARY KEY, payload TEXT)")
            parsed = []
            def valid(payload):
                parsed.append(len(payload))
                return 1

            db.create_function("json_valid", 1, valid, deterministic=True)
            db.execute(dict(schema.NONUNIQUE_INDEX_STATEMENTS)["idx_events_plan_bad_json"])
            db.execute("INSERT INTO events VALUES('p', 1, '{}')")
            self.assertEqual(parsed, [2])  # Confirm SQLite uses the probe.
            parsed.clear()
            large = json.dumps({"summary": "large", "chunks": ["x" * 1024] * 5000})
            db.execute("INSERT INTO events VALUES('p', 2, ?)", (large,))
            self.assertEqual(parsed, [])
            rows = db.execute(
                "SELECT sequence FROM events INDEXED BY idx_events_plan_bad_json "
                f"WHERE plan_id='p' AND {schema.EVENTS_BAD_JSON_EXPR} = 1"
            ).fetchall()
            self.assertEqual(rows, [(2,)])


class TestRecoveryAndRestoreDifferentialParity(unittest.TestCase):
    def _seed_swept_native(self, f):
        p = f.create(steps=(step("a"), step("b")))
        pid = p.current_metadata.plan_id
        a = f.assign(p, "a")
        act = f.start(p, a)
        aid = act.committed["attempt_id"]
        f.clock.advance(1200)
        f.service.execute(f.command("sweep_stale", {}, receipt=p))
        stale_ver = f.store.read(lambda db: db.execute(
            "SELECT version FROM attempts WHERE plan_id=? AND attempt_id=?", (pid, aid)
        ).fetchone()[0])
        cmd = replace(
            f.command("resolve_attempt", {
                "resolution": "confirm-owner", "reason": "alive", "next_step_state": "pending",
                "stopped_resource_ids": (), "replacement_assignee": None,
                "replacement_context": None, "attached_context": None,
            }, receipt=p, attempt=act),
            attempt_version=stale_ver,
        )
        return p, pid, aid, cmd

    def test_native_origin_and_swept_target_corruption_and_edge_parity(self):
        # 1) Invalid UTF-8 across ALL selected columns of capabilities, events(assign_step), and holds(active).
        cap_cols = ("capability_id", "epoch", "plan_id", "role", "secret_hash", "valid_until", "revoked", "payload")
        for col in cap_cols:
            with self.subTest(cap_utf8=col), make_service() as f:
                p, pid, aid, cmd = self._seed_swept_native(f)
                vals = {
                    "capability_id": "'c-bad'",
                    "epoch": f"'{f.epoch}'",
                    "plan_id": f"'{pid}'",
                    "role": "'attempt'",
                    "secret_hash": "'" + "b" * 64 + "'",
                    "valid_until": "NULL",
                    "revoked": "1",
                    "payload": "'{\"attempt_id\":\"other\"}'",
                }
                if col == "payload":
                    vals[col] = "CAST(X'7B2261223A22FF227D' AS TEXT)"
                elif col == "plan_id":
                    # plan_id must still match pid via WHERE plan_id=? so skip invalid UTF-8 on plan_id mismatch
                    continue
                else:
                    vals[col] = "CAST(X'FF' AS TEXT)"
                f.store.write(lambda db, v=vals: db.execute(
                    f"INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                    f"VALUES({v['capability_id']},{v['epoch']},{v['plan_id']},{v['role']},{v['secret_hash']},"
                    f"{v['valid_until']},{v['revoked']},{v['payload']})"
                ))
                actual = f.store.read(lambda db: _capture(lambda: recovery.swept_target(db, plans._load_plan(db, pid), cmd)))
                expected = f.store.read(lambda db: _capture(lambda: _base_swept_target(db, plans._load_plan(db, pid), cmd)))
                self.assertEqual(actual, expected)
                self.assertEqual(actual, ("OperationalError",))

        # 2) Duplicate attempt_id key (both orders), \u escape, 4301-digit int, malformed JSON, UTF-8 on assign_step & capabilities & holds.
        hostile_cap_payloads = (
            ("dup_target_last", lambda aid, gen: f'{{"attempt_id":"other","attempt_id":"{aid}","generation":"{gen}"}}'),
            ("dup_target_first", lambda aid, gen: f'{{"attempt_id":"{aid}","attempt_id":"other","generation":"{gen}"}}'),
            ("escaped_key", lambda aid, gen: f'{{"\\u0061ttempt_id":"{aid}","generation":"{gen}"}}'),
            ("dup_unrelated_key_on_target", lambda aid, gen: f'{{"attempt_id":"{aid}","generation":"{gen}","x":1,"x":2}}'),
            ("non_ascii_target", lambda aid, gen: json.dumps({"attempt_id": aid, "generation": gen, "note": "café"}, ensure_ascii=False)),
        )
        for label, mk in hostile_cap_payloads:
            with self.subTest(cap_hostile=label), make_service() as f:
                p, pid, aid, cmd = self._seed_swept_native(f)
                raw = mk(aid, p.current_metadata.generation)
                f.store.write(lambda db, r=raw: db.execute(
                    "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                    "VALUES('c-hostile',?,?,'attempt',?,NULL,0,?)",
                    (f.epoch, pid, "c" * 64, r),
                ))
                actual = f.store.read(lambda db: _capture(lambda: recovery.swept_target(db, plans._load_plan(db, pid), cmd)))
                expected = f.store.read(lambda db: _capture(lambda: _base_swept_target(db, plans._load_plan(db, pid), cmd)))
                self.assertEqual(actual, expected)
                self.assertEqual(actual[0], "DomainError")

        hostile_assign_payloads = (
            ("dup_target", lambda aid: f'{{"attempt_id":"other","attempt_id":"{aid}"}}'),
            ("escaped_key", lambda aid: f'{{"\\u0061ttempt_id":"{aid}"}}'),
            ("malformed", lambda aid: "{broken"),
            ("trailing_nul", lambda aid: '{"attempt_id":"other"}\x00junk'),
            ("bigint_4301", lambda aid: '{"attempt_id":"other","n":' + "9" * 4301 + "}"),
        )
        for label, mk in hostile_assign_payloads:
            with self.subTest(assign_hostile=label), make_service() as f:
                p, pid, aid, cmd = self._seed_swept_native(f)
                f.store.write(lambda db, r=mk(aid): db.execute(
                    "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'assign_step','owner','ts',?)",
                    (pid, r),
                ))
                actual = f.store.read(lambda db: _capture(lambda: recovery.swept_target(db, plans._load_plan(db, pid), cmd)))
                expected = f.store.read(lambda db: _capture(lambda: _base_swept_target(db, plans._load_plan(db, pid), cmd)))
                self.assertEqual(actual, expected)
                self.assertEqual(actual[0], "DomainError")

        # Invalid UTF-8 in assign_step payload
        with make_service() as f:
            p, pid, aid, cmd = self._seed_swept_native(f)
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'assign_step','owner','ts',CAST(X'FF' AS TEXT))",
                (pid,),
            ))
            actual = f.store.read(lambda db: _capture(lambda: recovery.swept_target(db, plans._load_plan(db, pid), cmd)))
            expected = f.store.read(lambda db: _capture(lambda: _base_swept_target(db, plans._load_plan(db, pid), cmd)))
            self.assertEqual(actual, expected)
            self.assertEqual(actual, ("OperationalError",))

        # Lowered sys.set_int_max_str_digits(640) on assign_step & active holds in swept_target
        with make_service() as f:
            p, pid, aid, cmd = self._seed_swept_native(f)
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'assign_step','owner','ts',?)",
                (pid, '{"attempt_id":"other","n":' + "9" * 700 + "}"),
            ))
            orig = sys.get_int_max_str_digits()
            try:
                sys.set_int_max_str_digits(640)
                actual = f.store.read(lambda db: _capture(lambda: recovery.swept_target(db, plans._load_plan(db, pid), cmd)))
                expected = f.store.read(lambda db: _capture(lambda: _base_swept_target(db, plans._load_plan(db, pid), cmd)))
                self.assertEqual(actual, expected)
                self.assertEqual(actual[0], "DomainError")
            finally:
                sys.set_int_max_str_digits(orig)

        # Non-str / non-ASCII / NUL / surrogate probes on helper iterators
        with make_service() as f:
            p, pid, aid, _ = self._seed_swept_native(f)
            for probe in (aid, "missing", "café", "\ud800", "a\x00b", None, 42):
                with self.subTest(probe=probe):
                    self.assertEqual(
                        f.store.read(lambda db, k=probe: [attempts._object(r, "a") for _, r in recovery._iter_assign_step_events(db, pid, k) if attempts._object(r, "a").get("attempt_id") == k]),
                        f.store.read(lambda db, k=probe: _base_assign_constructors(db, pid, k)),
                    )
                    self.assertEqual(
                        f.store.read(lambda db, k=probe: [
                            (rc[:8], rc[8], rc[9])
                            for rc in recovery._iter_native_attempt_caps(db, pid, f.epoch, k)
                            if k in recovery._capability_attempt_ids(rc[7], rc[8])
                        ]),
                        f.store.read(lambda db, k=probe: _base_native_caps(db, pid, k)),
                    )

    def test_imported_proof_and_bound_holds_corruption_parity(self):
        # 1) Invalid UTF-8 across ALL selected columns of holds (hold_id, reason, active) on an UNRELATED inactive hold!
        for col, sql in (
            ("hold_id", "INSERT INTO holds VALUES(CAST(X'FF' AS TEXT),?,'{\"kind\":\"stale\",\"source_id\":\"other\"}',0,'ts')"),
            ("reason", "INSERT INTO holds VALUES('h-u',?,CAST(X'FF' AS TEXT),0,'ts')"),
            ("active", "INSERT INTO holds VALUES('h-a',?,'{\"kind\":\"stale\",\"source_id\":\"other\"}',CAST(X'FF' AS TEXT),'ts')"),
        ):
            with self.subTest(holds_utf8=col), make_service() as f:
                imp = _import_plan_helper(f, _legacy_snapshot(in_progress=True), inode=5001)
                pid = imp.current_metadata.plan_id
                aid = f.service.read_plan(pid).coordination.attempts[0].attempt_id
                f.store.write(lambda db, q=sql: db.execute(q, (pid,)))
                def run_pair(db: sqlite3.Connection):
                    origin = recovery.origin_link(db, pid)
                    row = attempts._attempt_row(db, pid, aid)
                    data = resources._json_object(row[7], "imported attempt")
                    initial = origin["initial_contexts"][row[1]]
                    return (
                        _capture(lambda: recovery._bound_holds(db, pid, aid, row[1], row[3], data, origin, initial, data.get("context"))),
                        _capture(lambda: _base_bound_holds(db, pid, aid, row[1], row[3], data, origin, initial, data.get("context"))),
                    )
                actual, expected = f.store.read(run_pair)
                self.assertEqual(actual, expected)
                self.assertEqual(actual, ("OperationalError",))

        # 2) Duplicate source_id, \u escape, non-ASCII, and lowered int_max_str_digits on holds in _bound_holds
        for label, mk_reason in (
            ("dup_source_id", lambda src: f'{{"kind":"stale","source_id":"other","source_id":"{src}"}}'),
            ("escaped_source_id", lambda src: f'{{"kind":"stale","\\u0073ource_id":"{src}"}}'),
            ("missing_kind_same_source", lambda src: f'{{"source_id":"{src}"}}'),
            ("non_ascii_same_source", lambda src: json.dumps({"kind": "stale", "source_id": src, "note": "café"}, ensure_ascii=False)),
        ):
            with self.subTest(holds_hostile=label), make_service() as f:
                imp = _import_plan_helper(f, _legacy_snapshot(in_progress=True), inode=5002)
                pid = imp.current_metadata.plan_id
                aid = f.service.read_plan(pid).coordination.attempts[0].attempt_id
                row = f.store.read(lambda db: attempts._attempt_row(db, pid, aid))
                data = json.loads(row[7])
                stale_src = f"{data['import_source']['source']}:{aid}:stale"
                f.store.write(lambda db, r=mk_reason(stale_src): db.execute(
                    "INSERT INTO holds VALUES('h-dup-test',?,?,1,'ts')", (pid, r),
                ))
                def run_pair(db: sqlite3.Connection):
                    origin = recovery.origin_link(db, pid)
                    r = attempts._attempt_row(db, pid, aid)
                    d = resources._json_object(r[7], "imported attempt")
                    init = origin["initial_contexts"][r[1]]
                    return (
                        _capture(lambda: recovery._bound_holds(db, pid, aid, r[1], r[3], d, origin, init, d.get("context"))),
                        _capture(lambda: _base_bound_holds(db, pid, aid, r[1], r[3], d, origin, init, d.get("context"))),
                    )
                actual, expected = f.store.read(run_pair)
                self.assertEqual(actual, expected)
                self.assertEqual(actual[0], "DomainError")

        # 3) Strict resources._json_object duplicate-key parity on resolve_attempt (top-level AND nested!)
        resolve_hostiles = (
            ("dup_top_aid", lambda aid: f'{{"attempt_id":"other","attempt_id":"{aid}","resolution":"attach-context"}}'),
            ("dup_top_reason_unrelated", lambda aid: '{"attempt_id":"other","resolution":"release","reason":"a","reason":"b"}'),
            ("dup_top_unknown_unrelated", lambda aid: '{"attempt_id":"other","resolution":"release","foo":1,"foo":2}'),
            ("dup_nested_definition", lambda aid: '{"attempt_id":"other","resolution":"release","definition":{"step_id":"a","step_id":"a"}}'),
            ("dup_nested_document", lambda aid: '{"attempt_id":"other","resolution":"release","definition":{"document":{"path":"p","path":"q"}}}'),
            ("dup_nested_context", lambda aid: '{"attempt_id":"other","resolution":"release","context":{"kind":"read-only","kind":"read-only"}}'),
            ("dup_nested_replacement", lambda aid: '{"attempt_id":"other","resolution":"replace","replacement":{"attempt_id":"x","attempt_id":"y"}}'),
            ("dup_in_array_obj", lambda aid: '{"attempt_id":"other","resolution":"release","released_use_ids":[{"a":1,"a":2}]}'),
            ("dup_in_scalar_obj", lambda aid: '{"attempt_id":"other","resolution":"release","reason":{"a":1,"a":2}}'),
            ("escaped_key", lambda aid: f'{{"\\u0061ttempt_id":"{aid}","resolution":"attach-context"}}'),
            ("malformed_json", lambda aid: "{broken"),
            ("trailing_nul", lambda aid: '{"attempt_id":"other"}\x00junk'),
            ("bigint_4301", lambda aid: '{"attempt_id":"other","n":' + "9" * 4301 + "}"),
        )
        for label, mk in resolve_hostiles:
            with self.subTest(resolve_hostile=label), make_service() as f:
                imp = _import_plan_helper(f, _legacy_snapshot(in_progress=True), inode=5003)
                pid = imp.current_metadata.plan_id
                aid = f.service.read_plan(pid).coordination.attempts[0].attempt_id
                f.store.write(lambda db, r=mk(aid): db.execute(
                    "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'resolve_attempt','owner','ts',?)",
                    (pid, r),
                ))
                actual = f.store.read(lambda db: _capture(lambda: recovery._imported_proof(db, pid, aid)))
                expected = f.store.read(lambda db: _capture(lambda: _base_resolve_attachments_strict(db, pid, aid)))
                if expected[0] == "DomainError":
                    self.assertEqual(actual, expected)
                else:
                    # Attachment event valid JSON with matching aid -> _imported_proof rejects due to unexpected attachment.
                    self.assertEqual(actual[0], "DomainError")
                    self.assertEqual(actual[1], "invalid")

        # 4) Lowered sys.set_int_max_str_digits(640) on resolve_attempt, holds, and capabilities in _imported_proof
        with make_service() as f:
            imp = _import_plan_helper(f, _legacy_snapshot(in_progress=True), inode=5004)
            pid = imp.current_metadata.plan_id
            aid = f.service.read_plan(pid).coordination.attempts[0].attempt_id
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'resolve_attempt','owner','ts',?)",
                (pid, '{"attempt_id":"other","resolution":"release","n":' + "9" * 700 + "}"),
            ))
            orig = sys.get_int_max_str_digits()
            try:
                sys.set_int_max_str_digits(640)
                actual = f.store.read(lambda db: _capture(lambda: recovery._imported_proof(db, pid, aid)))
                expected = f.store.read(lambda db: _capture(lambda: _base_resolve_attachments_strict(db, pid, aid)))
                self.assertEqual(actual, expected)
                self.assertEqual(actual[0], "DomainError")
            finally:
                sys.set_int_max_str_digits(orig)

        # 5) Invalid UTF-8 in resolve_attempt payload -> OperationalError!
        with make_service() as f:
            imp = _import_plan_helper(f, _legacy_snapshot(in_progress=True), inode=5005)
            pid = imp.current_metadata.plan_id
            aid = f.service.read_plan(pid).coordination.attempts[0].attempt_id
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'resolve_attempt','owner','ts',CAST(X'FF' AS TEXT))",
                (pid,),
            ))
            actual = f.store.read(lambda db: _capture(lambda: recovery._imported_proof(db, pid, aid)))
            self.assertEqual(actual, ("OperationalError",))

    def test_second_restore_of_a_single_native_attempt_preserves_stale_lineage(self):
        with TemporaryDirectory() as td:
            directory = Path(td)
            with make_service(directory) as f:
                plan = f.create()
                f.start(plan, f.assign(plan))
                pid = plan.current_metadata.plan_id
                admin.backup_database(f.store, directory / "first.sqlite")
            cfg = Config(directory)
            admin.restore_database(cfg, directory / "first.sqlite", preserve_current=directory / "old.sqlite")
            with make_service(directory) as f:
                first, = f.service.read_plan(pid).coordination.attempts
                self.assertEqual(first.state, "stale")
                prior, = f.store.read(lambda db: db.execute("SELECT restore_id FROM restore_attempt_origins").fetchone())
                admin.backup_database(f.store, directory / "second.sqlite")
            admin.restore_database(cfg, directory / "second.sqlite", preserve_current=directory / "old2.sqlite")
            with make_service(directory) as f:
                second, = f.service.read_plan(pid).coordination.attempts
                self.assertEqual((second.attempt_id, second.state), (first.attempt_id, "stale"))
                record, = f.store.read(lambda db: db.execute(
                    "SELECT payload FROM restore_attempt_origins WHERE attempt_id=? AND restore_id<>?",
                    (first.attempt_id, prior),
                ).fetchall())
                self.assertEqual(json.loads(record[0])["prior_restore_id"], prior)

    def test_restored_proof_and_restore_record_resolve_attempt_parity(self):
        with TemporaryDirectory() as td:
            directory = Path(td)
            with make_service(directory) as f:
                # Seed an imported plan with unknown context, restore it, attach context, restore again, then release.
                imp = _import_plan_helper(f, _legacy_snapshot(in_progress=True), inode=6001)
                pid = imp.current_metadata.plan_id
                aid = f.service.read_plan(pid).coordination.attempts[0].attempt_id
                bkp1 = directory / "bkp1.sqlite"
                admin.backup_database(f.store, bkp1)
            cfg = Config(directory)
            admin.restore_database(cfg, bkp1, preserve_current=directory / "pres1.sqlite")

            # Attach context on restored imported attempt, then restore a 2nd time (exercises _restore_record attach lineage!).
            with make_service(directory) as f:
                plan_meta = f.service.read_plan(pid).metadata
                take_cmd = f.command("takeover", {
                    "expected_ownership_version": plan_meta.ownership_version, "reason": "owner",
                }, receipt=imp)
                take = f.service.execute(replace(
                    take_cmd, epoch=f.epoch, generation=plan_meta.generation,
                    expected_revision=plan_meta.revision, ownership_version=plan_meta.ownership_version,
                ))
                info = f.service.read_service_info()
                f.service.execute(f.command("resolve_store_hold", {
                    "backup_cutoff": info.restore_cutoff, "inventory_complete": True,
                    "absent_work_inventory": (), "resource_resolutions": (), "reason": "clear",
                }, receipt=take))
                ws_claim = replace(workspace("/synthetic/attached-ws", 6002), host_id=info.host_id)
                att_row = f.store.read(lambda db: attempts._attempt_row(db, pid, aid))
                attach_cmd = f.command("resolve_attempt", {
                    "resolution": "attach-context", "reason": "attach", "next_step_state": "pending",
                    "stopped_resource_ids": (), "replacement_assignee": None, "replacement_context": None,
                    "attached_context": ExecutionContextClaims(
                        kind="non-repository", repository_claim=None, workspace_claim=ws_claim,
                        repository_exclusive=False, external_claims=(), writes=False, checked_base=None,
                    ),
                }, receipt=take)
                f.service.execute(replace(
                    attach_cmd, attempt_id=aid, attempt_version=att_row[4], definition_version=att_row[5],
                ))
                bkp2 = directory / "bkp2.sqlite"
                admin.backup_database(f.store, bkp2)
            admin.restore_database(cfg, bkp2, preserve_current=directory / "pres2.sqlite")

            # Now release the restored attempt (exercises _restored_proof_inner terminal resolve_attempt scan!).
            with make_service(directory) as f:
                plan_meta2 = f.service.read_plan(pid).metadata
                take2_cmd = f.command("takeover", {
                    "expected_ownership_version": plan_meta2.ownership_version, "reason": "owner2",
                }, receipt=imp)
                take2 = f.service.execute(replace(
                    take2_cmd, epoch=f.epoch, generation=plan_meta2.generation,
                    expected_revision=plan_meta2.revision, ownership_version=plan_meta2.ownership_version,
                ))
                info2 = f.service.read_service_info()
                f.service.execute(f.command("resolve_store_hold", {
                    "backup_cutoff": info2.restore_cutoff, "inventory_complete": True,
                    "absent_work_inventory": (), "resource_resolutions": (), "reason": "clear2",
                }, receipt=take2))
                att_row = f.store.read(lambda db: attempts._attempt_row(db, pid, aid))
                rel_cmd = f.command("resolve_attempt", {
                    "resolution": "release", "reason": "done", "next_step_state": "pending",
                    "stopped_resource_ids": (), "replacement_assignee": None, "replacement_context": None,
                    "attached_context": None,
                }, receipt=take2)
                f.service.execute(replace(
                    rel_cmd, attempt_id=aid, attempt_version=att_row[4], definition_version=att_row[5],
                ))

                # Verify standalone _restored_proof_inner passes on terminal chained imported restore!
                _, _, _, _, kind, _ = f.store.read(lambda db: recovery._restored_proof_inner(db, pid, aid))
                self.assertEqual(kind, "imported")

                # Inject nested duplicate key in unrelated resolve_attempt -> _imported_proof inside _restored_proof_inner rejects!
                f.store.write(lambda db: db.execute(
                    "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'resolve_attempt','owner','ts',?)",
                    (pid, '{"attempt_id":"other","resolution":"release","definition":{"step_id":"a","step_id":"a"}}'),
                ))
                with self.assertRaises(DomainError) as err:
                    f.store.read(lambda db: recovery._restored_proof_inner(db, pid, aid))
                self.assertEqual(err.exception.code, "invalid")

    def test_restore_stage_pragmas_restored_and_corruption_parity(self):
        with TemporaryDirectory() as td:
            directory = Path(td)
            with make_service(directory) as f:
                p = f.create(steps=(step("a"), step("b")))
                pid = p.current_metadata.plan_id
                a = f.assign(p, "a")
                f.start(p, a)
                # Also create an already-revoked capability to verify WHERE revoked=0 leaves revoked=1 intact
                f.store.write(lambda db: db.execute(
                    "INSERT INTO capabilities VALUES('already-rev',?,?,'attempt',?,NULL,1,?)",
                    (f.epoch, pid, "d" * 64, json.dumps({"attempt_id": "old-term", "generation": p.current_metadata.generation})),
                ))
                bkp = directory / "bkp.sqlite"
                admin.backup_database(f.store, bkp)

            meta = inspect_image(directory / "planning.sqlite")
            with admitted_image(bkp, versions=(1, 2), authority_kind="backup", host_id=meta["host_id"]) as (clone, src_meta, src_digest, src_binding):
                # 1) Normal _restore_stage: restores journal_mode=delete and synchronous=FULL (2), revokes all active caps.
                stage_ok = directory / "stage-ok.sqlite"
                with closing(sqlite3.connect(clone)) as db:
                    admin._copy(db, stage_ok, retain_cutoff=True, verify=False)

                pragmas_seen: list[str] = []
                real_connect = admin.sqlite3.connect

                def traced_connect(*args, **kwargs):
                    conn = real_connect(*args, **kwargs)
                    conn.set_trace_callback(lambda s: pragmas_seen.append(s) if "PRAGMA" in s.upper() else None)
                    return conn

                with mock.patch.object(admin.sqlite3, "connect", side_effect=traced_connect):
                    admin._restore_stage(stage_ok, src_meta, src_digest, src_binding)

                journal_changes = [s.split("=")[-1].strip().lower() for s in pragmas_seen
                                   if "journal_mode" in s.lower() and "=" in s]
                self.assertTrue(journal_changes)
                self.assertEqual(set(journal_changes), {"delete"})
                # Honor the host's memory budget for both sorting and page caching.
                for pragma in ("temp_store", "cache_size"):
                    self.assertFalse(any(pragma in s.lower() and "=" in s for s in pragmas_seen))
                self.assertFalse(any("synchronous = OFF" in s for s in pragmas_seen))
                self.assertTrue(any("synchronous = FULL" in s for s in pragmas_seen[-4:]), pragmas_seen)
                for suffix in ("-wal", "-shm", "-journal"):
                    self.assertFalse(Path(str(stage_ok) + suffix).exists())
                with closing(sqlite3.connect(stage_ok)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM capabilities WHERE revoked = 0").fetchone()[0], 0)
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

                # 2) Corrupt rows in holds/capabilities/assign_step/resolve_attempt fail closed AND still restore pragmas!
                corruption_cases = (
                    ("holds_utf8_active", "INSERT INTO holds VALUES('h-u',?,'{\"kind\":\"stale\",\"source_id\":\"x\"}',CAST(X'FF' AS TEXT),'ts')", sqlite3.OperationalError),
                    ("caps_utf8_secret", f"INSERT INTO capabilities VALUES('c-u','{src_meta['epoch']}',?,'attempt',CAST(X'FF' AS TEXT),NULL,1,'{{\"attempt_id\":\"old\"}}')", sqlite3.OperationalError),
                    ("assign_malformed", "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'assign_step','o','ts','{broken')", DomainError),
                    ("assign_bigint_4301", "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'assign_step','o','ts','{\"attempt_id\":\"old\",\"n\":" + "9" * 4301 + "}')", DomainError),
                )
                for label, bad_sql, expected_exc in corruption_cases:
                    with self.subTest(corrupt=label):
                        stage_bad = directory / f"stage-{label}.sqlite"
                        with closing(sqlite3.connect(clone)) as db:
                            admin._copy(db, stage_bad, retain_cutoff=True, verify=False)
                        with closing(sqlite3.connect(stage_bad)) as db, db:
                            db.execute(bad_sql, (pid,))
                        pragmas_seen.clear()
                        with mock.patch.object(admin.sqlite3, "connect", side_effect=traced_connect):
                            with self.assertRaises(expected_exc):
                                admin._restore_stage(stage_bad, src_meta, src_digest, src_binding)
                        self.assertTrue(any("journal_mode = DELETE" in s for s in pragmas_seen[-4:]), pragmas_seen)
                        self.assertTrue(any("synchronous = FULL" in s for s in pragmas_seen[-4:]), pragmas_seen)

                # 3) Lowered sys.set_int_max_str_digits(640) inside _restore_stage catches 700-digit int in assign_step!
                stage_640 = directory / "stage-640.sqlite"
                with closing(sqlite3.connect(clone)) as db:
                    admin._copy(db, stage_640, retain_cutoff=True, verify=False)
                with closing(sqlite3.connect(stage_640)) as db, db:
                    db.execute(
                        "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'assign_step','o','ts',?)",
                        (pid, '{"attempt_id":"old","n":' + "9" * 700 + "}"),
                    )
                orig = sys.get_int_max_str_digits()
                try:
                    sys.set_int_max_str_digits(640)
                    with self.assertRaises(DomainError) as err:
                        admin._restore_stage(stage_640, src_meta, src_digest, src_binding)
                    self.assertEqual(err.exception.code, "invalid")
                finally:
                    sys.set_int_max_str_digits(orig)

    def test_restore_stage_multi_plan_and_imported_resolve_attempt_corruption_parity(self):
        with TemporaryDirectory() as td:
            directory = Path(td)
            with make_service(directory) as f:
                p_nat = f.create(steps=(step("a"),))
                a_nat = f.assign(p_nat, "a")
                f.start(p_nat, a_nat)
                p_imp = _import_plan_helper(f, _legacy_snapshot(in_progress=True), inode=6101)
                imp_pid = p_imp.current_metadata.plan_id
                bkp = directory / "multi-bkp.sqlite"
                admin.backup_database(f.store, bkp)

            meta = inspect_image(directory / "planning.sqlite")
            with admitted_image(bkp, versions=(1, 2), authority_kind="backup", host_id=meta["host_id"]) as (clone, src_meta, src_digest, src_binding):
                # Clean multi-plan restore (exercises multi-plan holds/caps/events batch queries) succeeds.
                stage_ok = directory / "stage-multi-ok.sqlite"
                with closing(sqlite3.connect(clone)) as db:
                    admin._copy(db, stage_ok, retain_cutoff=True, verify=False)
                admin._restore_stage(stage_ok, src_meta, src_digest, src_binding)
                with closing(sqlite3.connect(stage_ok)) as db:
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

                # Nested duplicate key in unrelated resolve_attempt on imported plan fails closed inside _restore_stage!
                stage_dup = directory / "stage-multi-dup.sqlite"
                with closing(sqlite3.connect(clone)) as db:
                    admin._copy(db, stage_dup, retain_cutoff=True, verify=False)
                with closing(sqlite3.connect(stage_dup)) as db, db:
                    db.execute(
                        "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'resolve_attempt','owner','ts',?)",
                        (imp_pid, '{"attempt_id":"other","resolution":"release","definition":{"step_id":"a","step_id":"a"}}'),
                    )
                with self.assertRaises(DomainError) as err:
                    admin._restore_stage(stage_dup, src_meta, src_digest, src_binding)
                self.assertEqual(err.exception.code, "invalid")

    def test_restore_preload_accepts_virtual_alias_but_rejects_real_table_scans(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE holds(hold_id TEXT PRIMARY KEY, reason TEXT)")
            sql = "SELECT h.reason FROM json_each(?) AS kh CROSS JOIN holds h WHERE h.hold_id = kh.value"
            self.assertFalse(admin._preload_uses_table_scan(db, sql, ('["needed"]',)))
            scan = sql.replace("h.hold_id =", "h.reason =")
            self.assertTrue(admin._preload_uses_table_scan(db, scan, ('["needed"]',)))

    def test_restore_stage_base_v2_backup_installs_indexes_and_avoids_quadratic_scans(self):
        new_indexes = TestIndexEQPAndEnsureIndexesAnalyze.NEW_INDEXES
        n_live = 60
        with TemporaryDirectory() as td:
            directory = Path(td)
            with make_service(directory) as f:
                p = f.create(steps=tuple(step(f"s{i}") for i in range(n_live + 1)))
                pid = p.current_metadata.plan_id
                ws_id = f.register(workspace("/synthetic/base-v2-ws", 9101), p)
                live_aids = []
                for i in range(n_live):
                    a = f.service.execute(f.command("assign_step", {
                        "step_id": f"s{i}", "assignee": f"w-{i}", "context": context(ws_id, writes=False),
                    }, receipt=p))
                    live_aids.append(a.committed["attempt_id"])
                ts = f.clock().isoformat()
                f.store.write(lambda db: (
                    db.executemany(
                        "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'assign_step','owner',?,?)",
                        [(pid, ts, json.dumps({"attempt_id": f"hist-{i}", "step_id": f"s{n_live}", "assignee": "w", "version": 1}))
                         for i in range(220)],
                    ),
                    db.executemany(
                        "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'resolve_attempt','owner',?,?)",
                        [(pid, ts, json.dumps({
                            "attempt_id": f"hist-{i}", "step_id": f"s{n_live}", "version": 2,
                            "definition_version": "v1", "resolution": "release", "before_version": 1,
                            "reason": "done", "next_step_state": "pending", "old_token_fenced": True,
                            "released_use_ids": [], "stale_source": {}, "context": None,
                        })) for i in range(220)],
                    ),
                    db.executemany(
                        "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                        "VALUES(?,?,?,'attempt',?,NULL,1,?)",
                        [(f"hcap-{i}", f.epoch, pid, f"{i:064x}",
                          json.dumps({"attempt_id": f"hist-{i}", "generation": p.current_metadata.generation}))
                         for i in range(220)],
                    ),
                    db.executemany(
                        "INSERT INTO holds(hold_id,plan_id,reason,active,created_at) VALUES(?,?,?,?,?)",
                        [(f"hhold-{i}", pid, json.dumps({
                            "kind": "stale", "step_id": f"s{n_live}", "source_id": f"hsrc-{i}", "reason": "r",
                        }), 0, ts) for i in range(220)],
                    ),
                ))
                bkp = directory / "base-v2-bkp.sqlite"
                admin.backup_database(f.store, bkp)

            # Simulate a backup created by shipped main (missing the 4 new expression indexes).
            with closing(sqlite3.connect(bkp)) as raw:
                for idx in new_indexes:
                    raw.execute(f"DROP INDEX IF EXISTS {idx}")
                raw.commit()
                raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            meta = inspect_image(directory / "planning.sqlite")
            with admitted_image(bkp, versions=(1, 2), authority_kind="backup", host_id=meta["host_id"]) as (clone, src_meta, src_digest, src_binding):
                stage_auto = directory / "stage-auto.sqlite"
                stage_fallback = directory / "stage-fallback.sqlite"
                for st in (stage_auto, stage_fallback):
                    with closing(sqlite3.connect(clone)) as db:
                        admin._copy(db, st, retain_cutoff=True, verify=False)

                real_connect = admin.sqlite3.connect
                quadratic_scans: list[tuple[str, list[str]]] = []

                class _ScanWatcherConn:
                    def __init__(self, inner):
                        self._inner = inner

                    def execute(self, sql, params=()):
                        if "CROSS JOIN" in sql and not sql.lstrip().upper().startswith("EXPLAIN"):
                            eqp = [r[3] for r in self._inner.execute(f"EXPLAIN QUERY PLAN {sql}", params)]
                            if any("SCAN " in d and "json_each" not in d for d in eqp):
                                quadratic_scans.append((sql[:120], eqp))
                        return self._inner.execute(sql, params)

                    def close(self):
                        return self._inner.close()

                    def __getattr__(self, name):
                        return getattr(self._inner, name)

                # 1) Normal _restore_stage installs missing indexes before preloads -> zero quadratic CROSS JOIN scans.
                with mock.patch.object(admin.sqlite3, "connect", side_effect=lambda *a, **kw: _ScanWatcherConn(real_connect(*a, **kw))):
                    admin._restore_stage(stage_auto, src_meta, src_digest, src_binding)
                self.assertEqual(quadratic_scans, [])

                with closing(sqlite3.connect(stage_auto)) as db:
                    present = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                    for idx in new_indexes:
                        self.assertIn(idx, present)
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                    self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM capabilities WHERE revoked = 0").fetchone()[0], 0)
                    for aid in (live_aids[0], live_aids[n_live // 2], live_aids[-1]):
                        _, _, _, _, kind = recovery.restored_proof(db, pid, aid)
                        self.assertEqual(kind, "native")

                # 2) Even if ensure_indexes were absent/skipped, single-pass fallback prevents quadratic scans and matches output.
                with mock.patch.object(schema, "ensure_indexes", return_value=()), \
                        mock.patch.object(admin.sqlite3, "connect", side_effect=lambda *a, **kw: _ScanWatcherConn(real_connect(*a, **kw))):
                    admin._restore_stage(stage_fallback, src_meta, src_digest, src_binding)
                self.assertEqual(quadratic_scans, [])

                with closing(sqlite3.connect(stage_auto)) as db_a, closing(sqlite3.connect(stage_fallback)) as db_f:
                    q_state = "SELECT plan_id, attempt_id, step_id, state, version FROM attempts ORDER BY attempt_id"
                    self.assertEqual(db_a.execute(q_state).fetchall(), db_f.execute(q_state).fetchall())
                    self.assertEqual(
                        db_a.execute("SELECT COUNT(*) FROM restore_attempt_origins").fetchone()[0],
                        db_f.execute("SELECT COUNT(*) FROM restore_attempt_origins").fetchone()[0],
                    )

    def test_restore_stage_stale_stat1_after_1plan_growth_falls_back_without_quadratic_scan(self):
        new_indexes = TestIndexEQPAndEnsureIndexesAnalyze.NEW_INDEXES
        n_assigns = 75
        with TemporaryDirectory() as td:
            directory = Path(td)
            clock = FakeClock()
            with make_service(directory, clock=clock) as f:
                p = f.create(steps=tuple(step(f"s{i}") for i in range(n_assigns)))
                pid = p.current_metadata.plan_id
                # Analyze 1-plan store (capabilities has 1 orchestrator row) BEFORE upgrade.
                f.store.write(lambda db: (
                    *[db.execute(f"DROP INDEX IF EXISTS {idx}") for idx in new_indexes],
                    db.execute("ANALYZE"),
                ))

            # Reopen -> ensure_indexes upgrades and analyzes 1-row capabilities -> then grow by 75 assignments without ANALYZE.
            with make_service(directory, clock=clock) as f:
                ws_id = f.register(workspace("/synthetic/stale-stat1-ws", 9201), p)
                aids = []
                for i in range(n_assigns):
                    a = f.service.execute(f.command("assign_step", {
                        "step_id": f"s{i}", "assignee": f"w-{i}", "context": context(ws_id, writes=False),
                    }, receipt=p))
                    aids.append(a.committed["attempt_id"])
                bkp = directory / "stale-stat1-bkp.sqlite"
                admin.backup_database(f.store, bkp)

            meta = inspect_image(directory / "planning.sqlite")
            with admitted_image(bkp, versions=(1, 2), authority_kind="backup", host_id=meta["host_id"]) as (clone, src_meta, src_digest, src_binding):
                stage_stale = directory / "stage-stale.sqlite"
                stage_fresh = directory / "stage-fresh.sqlite"
                for st in (stage_stale, stage_fresh):
                    with closing(sqlite3.connect(clone)) as db:
                        admin._copy(db, st, retain_cutoff=True, verify=False)
                with closing(sqlite3.connect(stage_fresh)) as db, db:
                    db.execute("ANALYZE")

                # Confirm the stale-stat1 DB genuinely causes SQLite to plan SCAN c on the indexed CROSS JOIN caps preload.
                with closing(sqlite3.connect(stage_stale)) as db:
                    cand_caps_sql = (
                        "SELECT c.capability_id "
                        "FROM (SELECT json_extract(value, '$[0]') AS k_pid, json_extract(value, '$[1]') AS k_aid "
                        "      FROM json_each(?)) la "
                        "CROSS JOIN capabilities c "
                        f"WHERE c.plan_id = la.k_pid AND ({schema.CAPS_ATTEMPT_ID_EXPR}) = la.k_aid "
                        "UNION ALL "
                        "SELECT c.capability_id "
                        "FROM (SELECT value AS k_pid FROM json_each(?)) lp "
                        "CROSS JOIN capabilities c "
                        f"WHERE c.plan_id = lp.k_pid AND ({schema.CAPS_ATTEMPT_ID_EXPR}) IS NULL"
                    )
                    self.assertTrue(admin._preload_uses_table_scan(
                        db, cand_caps_sql, (json.dumps([[pid, aids[0]]]), json.dumps([pid])),
                    ))

                real_connect = admin.sqlite3.connect
                quadratic_scans: list[tuple[str, list[str]]] = []
                executed_caps_sqls: list[str] = []

                class _StaleWatcherConn:
                    def __init__(self, inner):
                        self._inner = inner

                    def execute(self, sql, params=()):
                        if not sql.lstrip().upper().startswith("EXPLAIN"):
                            if "FROM capabilities" in sql or "CROSS JOIN capabilities" in sql:
                                executed_caps_sqls.append(sql)
                            if "CROSS JOIN" in sql:
                                eqp = [r[3] for r in self._inner.execute(f"EXPLAIN QUERY PLAN {sql}", params)]
                                if any("SCAN " in d and "json_each" not in d for d in eqp):
                                    quadratic_scans.append((sql[:120], eqp))
                        return self._inner.execute(sql, params)

                    def close(self):
                        return self._inner.close()

                    def __getattr__(self, name):
                        return getattr(self._inner, name)

                with mock.patch.object(admin.sqlite3, "connect", side_effect=lambda *a, **kw: _StaleWatcherConn(real_connect(*a, **kw))):
                    admin._restore_stage(stage_stale, src_meta, src_digest, src_binding)
                self.assertEqual(quadratic_scans, [])
                # Capabilities preload fell back to the single-pass scan (no CROSS JOIN capabilities executed).
                self.assertTrue(any("FROM capabilities" in s for s in executed_caps_sqls), executed_caps_sqls)
                self.assertFalse(any("CROSS JOIN capabilities" in s for s in executed_caps_sqls), executed_caps_sqls)

                admin._restore_stage(stage_fresh, src_meta, src_digest, src_binding)
                with closing(sqlite3.connect(stage_stale)) as db_s, closing(sqlite3.connect(stage_fresh)) as db_f:
                    q_state = "SELECT plan_id, attempt_id, step_id, state, version FROM attempts ORDER BY attempt_id"
                    self.assertEqual(db_s.execute(q_state).fetchall(), db_f.execute(q_state).fetchall())
                    self.assertEqual(db_s.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                    for aid in (aids[0], aids[n_assigns // 2], aids[-1]):
                        _, _, _, _, kind = recovery.restored_proof(db_s, pid, aid)
                        self.assertEqual(kind, "native")


class TestImportsBatchAndNoWireParity(unittest.TestCase):
    def test_resolve_context_claims_shares_one_registry_and_matches_sequential_parity(self):
        with make_service() as f:
            host = f.service.read_service_info().host_id
            claims = ExecutionContextClaims(
                kind="repository",
                repository_claim=replace(workspace("/synthetic/b37-repo", 7001), kind="repository", host_id=host),
                workspace_claim=replace(workspace("/synthetic/b37-ws", 7002), host_id=host),
                repository_exclusive=False,
                external_claims=tuple(
                    ResourceClaim(kind="external", host_id=host, canonical_path=None,
                                  device=None, inode=None, case_insensitive=False,
                                  external_identity=f"ext-{i}", repository_id=None)
                    for i in range(6)
                ),
                writes=True,
                checked_base="main",
            )
            with plans.service_context("", f.clock):
                with mock.patch.object(resources, "_Registry", wraps=resources._Registry) as reg_spy:
                    ctx1 = f.store.write(lambda db: imports.resolve_context_claims(db, claims))
                # Shared local _BatchImportState constructs _Registry ONCE across all 8 claims + canonical_context!
                self.assertEqual(reg_spy.call_count, 1)
                self.assertIsNotNone(ctx1.repository_id)
                self.assertIsNotNone(ctx1.workspace_id)
                self.assertEqual(len(ctx1.external_ids), 6)

                # Re-resolving the same claims is idempotent and returns identical canonical IDs with 1 _Registry.
                with mock.patch.object(resources, "_Registry", wraps=resources._Registry) as reg_spy:
                    ctx2 = f.store.write(lambda db: imports.resolve_context_claims(db, claims))
                self.assertEqual(reg_spy.call_count, 1)
                self.assertEqual(ctx2, ctx1)

                # Empty read-only ExecutionContextClaims does not create a local batch (only canonical_context runs).
                empty_claims = ExecutionContextClaims(
                    kind="read-only", repository_claim=None, workspace_claim=None,
                    repository_exclusive=False, external_claims=(), writes=False, checked_base=None,
                )
                with mock.patch.object(imports, "_BatchImportState", wraps=imports._BatchImportState) as batch_spy:
                    ro = f.store.write(lambda db: imports.resolve_context_claims(db, empty_claims))
                self.assertEqual(batch_spy.call_count, 0)
                self.assertEqual(ro.kind, "read-only")

                # Invalid claim kind fails BEFORE building _Registry.
                bad_repo = ExecutionContextClaims(
                    kind="repository",
                    repository_claim=replace(workspace("/synthetic/bad-kind", 7003), host_id=host),
                    workspace_claim=None, repository_exclusive=False, external_claims=(), writes=False, checked_base=None,
                )
                with mock.patch.object(resources, "_Registry", wraps=resources._Registry) as reg_spy:
                    with self.assertRaises(DomainError) as err:
                        f.store.write(lambda db: imports.resolve_context_claims(db, bad_repo))
                self.assertEqual(err.exception.code, "invalid")
                self.assertEqual(reg_spy.call_count, 0)

                # Duplicate/conflicting claims in the same call fail closed identically.
                conflict_claims = ExecutionContextClaims(
                    kind="repository",
                    repository_claim=replace(workspace("/synthetic/same-path", 7010), kind="repository", host_id=host),
                    workspace_claim=replace(workspace("/synthetic/same-path", 7011), host_id=host),
                    repository_exclusive=False, external_claims=(), writes=True, checked_base="main",
                )
                with self.assertRaises(DomainError) as err:
                    f.store.write(lambda db: imports.resolve_context_claims(db, conflict_claims))
                self.assertEqual(err.exception.code, "resource_conflict")

    def test_import_plan_uses_no_wire_validator_with_exact_error_parity(self):
        with make_service() as f:
            snap = _legacy_snapshot(in_progress=True)
            with mock.patch.object(core, "_validate_published_snapshot_no_wire", wraps=core._validate_published_snapshot_no_wire) as no_wire_spy, \
                    mock.patch.object(imports, "validate_published_snapshot", wraps=imports.validate_published_snapshot) as wire_spy:
                rec = _import_plan_helper(f, snap, inode=8001)
            self.assertEqual(no_wire_spy.call_count, 1)
            self.assertEqual(wire_spy.call_count, 0)
            self.assertIsNotNone(rec.private)

            # 1) Exceeding core.MAX_FILE_BYTES -> DomainError("invalid", "Invalid legacy snapshot: Serialized snapshot exceeds maximum allowed size")
            snap_big = _legacy_snapshot(in_progress=False)
            snap_big["taskId"] = "task-big-core"
            exact_size = len(json.dumps(snap_big, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8"))
            with mock.patch.object(core, "MAX_FILE_BYTES", exact_size - 1):
                with self.assertRaises(DomainError) as err:
                    _import_plan_helper(f, snap_big, inode=8002)
            self.assertEqual(err.exception.code, "invalid")
            self.assertEqual(str(err.exception), "Invalid legacy snapshot: Serialized snapshot exceeds maximum allowed size")

            # 2) Exceeding plans.MAX_FILE_BYTES (below core.MAX_FILE_BYTES) -> DomainError("limit_exceeded", ...)
            snap_big_plans = _legacy_snapshot(in_progress=False)
            snap_big_plans["taskId"] = "task-big-plans"
            with mock.patch.object(plans, "MAX_FILE_BYTES", exact_size - 1):
                with self.assertRaises(DomainError) as err:
                    _import_plan_helper(f, snap_big_plans, inode=8003)
            self.assertEqual(err.exception.code, "limit_exceeded")

            # 3) Lone surrogate -> DomainError("invalid", "Invalid legacy snapshot: Snapshot cannot be serialized as valid UTF-8 JSON")
            snap_surr = copy.deepcopy(_legacy_snapshot(in_progress=False))
            snap_surr["taskId"] = "task-surr"
            snap_surr["objective"] = "bad \ud800 surrogate"
            with self.assertRaises(DomainError) as err:
                _import_plan_helper(f, snap_surr, inode=8004)
            self.assertEqual(err.exception.code, "invalid")
            self.assertEqual(str(err.exception), "Invalid legacy snapshot: Snapshot cannot be serialized as valid UTF-8 JSON")

            # 4) End-to-end _attach_context with multi-claim ExecutionContextClaims
            pid = rec.current_metadata.plan_id
            aid = f.service.read_plan(pid).coordination.attempts[0].attempt_id
            att_row = f.store.read(lambda db: attempts._attempt_row(db, pid, aid))
            host = f.service.read_service_info().host_id
            multi_attach = ExecutionContextClaims(
                kind="repository",
                repository_claim=replace(workspace("/synthetic/attach-repo", 8101), kind="repository", host_id=host),
                workspace_claim=replace(workspace("/synthetic/attach-ws", 8102), host_id=host),
                repository_exclusive=False,
                external_claims=tuple(
                    ResourceClaim(kind="external", host_id=host, canonical_path=None,
                                  device=None, inode=None, case_insensitive=False,
                                  external_identity=f"attach-ext-{i}", repository_id=None)
                    for i in range(4)
                ),
                writes=True,
                checked_base="main",
            )
            attach_cmd = f.command("resolve_attempt", {
                "resolution": "attach-context", "reason": "attach multi", "next_step_state": "pending",
                "stopped_resource_ids": (), "replacement_assignee": None, "replacement_context": None,
                "attached_context": multi_attach,
            }, receipt=rec)
            res = f.service.execute(replace(
                attach_cmd, attempt_id=aid, attempt_version=att_row[4], definition_version=att_row[5],
            ))
            self.assertEqual(res.committed["resolution"], "attach-context")
            self.assertTrue(f.store.read(lambda db: recovery.is_imported_attempt(db, pid, aid)))


if __name__ == "__main__":
    unittest.main()
