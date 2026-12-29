"""Regression, parity, corruption, and EQP tests for Build 30 checkpoint/invalidation/hold indexes."""
from __future__ import annotations

import json
import random
import sqlite3
import sys
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from adaptive_planning import attempts, checkpoints, plans, reviews, schema
from adaptive_planning.store import Store
from adaptive_planning.types import DomainError, Evidence, Review
from tests.service_fixtures import FakeClock, checkpoint as make_cp, make_service, step as make_step


def _eqp_lines(db: sqlite3.Connection, sql: str, params=()) -> list[str]:
    return [row[3] for row in db.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]


def _ref_invalid_path(definitions, target, producer):
    """Exact pre-Build-30 recursive reference implementation of _invalid_path."""
    visiting, memo = set(), {}

    def visit(sid):
        if sid == producer:
            return {producer}
        if sid in visiting:
            raise DomainError("invalid", "The retained dependency proof contains a cycle")
        if sid in memo:
            return memo[sid]
        visiting.add(sid)
        found = set()
        definition = definitions.get(sid)
        if definition is not None:
            deps = definition.get("dependencies") if isinstance(definition, dict) else None
            if not isinstance(deps, (list, tuple)) or any(not attempts._nonblank(dep) for dep in deps):
                raise DomainError("invalid", "The retained dependency proof is malformed")
            for dependency in deps:
                found.update(visit(dependency))
        visiting.remove(sid)
        memo[sid] = found | {sid} if found else set()
        return memo[sid]

    return visit(target)


def _base_checkpoint_sequences(connection, plan_id, attempt_id):
    sequences = {row[0] for row in connection.execute(
        "SELECT sequence FROM checkpoints WHERE plan_id=? AND attempt_id=?", (plan_id, attempt_id))}
    for sequence, raw in connection.execute(
            "SELECT sequence,payload FROM events WHERE plan_id=? AND kind='record_checkpoint' ORDER BY sequence",
            (plan_id,)):
        data = attempts._object(raw, "checkpoint publication")
        if data.get("attempt_id") == attempt_id:
            sequences.add(sequence)
    return sorted(sequences)


def _base_source_holds(connection, plan_id, kind, source_id, step_id=...):
    result = []
    for hold_id, raw in connection.execute(
            "SELECT hold_id,reason FROM holds WHERE plan_id=? AND active=1 ORDER BY rowid", (plan_id,)):
        hold = plans._hold_view(hold_id, raw)
        if hold.kind == kind and hold.source_id == source_id and (step_id is ... or hold.step_id == step_id):
            result.append(hold_id)
    return result


def _base_linked_invalidation(connection, plan, identity):
    matched = []
    for sequence, revision, raw in connection.execute(
            "SELECT sequence,plan_revision,payload FROM events WHERE plan_id=? AND kind='invalidate_result' ORDER BY sequence",
            (plan.plan_id,)):
        data = attempts._object(raw, "invalidation history")
        if data.get("invalidation_id") == identity:
            matched.append((sequence, revision, data))
    if len(matched) != 1:
        raise DomainError("invalid", "The invalidation has no unique same-plan audit record")
    sequence, revision, data = matched[0]
    producer = data.get("producer_step_id", data.get("step_id"))
    version, affected = data.get("result_version"), data.get("affected_steps")
    if (not attempts._nonblank(producer) or not attempts._nonblank(version)
            or not isinstance(affected, list) or producer not in affected
            or any(not attempts._nonblank(sid) for sid in affected) or len(set(affected)) != len(affected)):
        raise DomainError("invalid", "The invalidation has malformed producer or affected scope")
    artifact, attempt_id, definition, _ = attempts._accepted_history(connection, plan, producer, version)
    if not attempts._audit_links(data, step_id=producer, attempt_id=attempt_id, result_version=version,
                                 artifact=artifact, definition=definition):
        raise DomainError("invalid", "The invalidation contradicts its exact accepted historical output")
    return sequence, revision, data


def _capture(fn):
    try:
        return ("ok", fn())
    except BaseException as exc:
        if isinstance(exc, DomainError):
            return ("DomainError", exc.code, str(exc))
        return (type(exc).__name__,)


class TestQueryPlansPreAndPostAnalyze(unittest.TestCase):
    def test_all_targeted_queries_use_indexes_pre_and_post_analyze(self):
        with make_service() as f:
            steps = tuple(make_step(f"s{i}") for i in range(60))
            p = f.create(steps=steps)
            pid = p.current_metadata.plan_id

            def seed(db: sqlite3.Connection):
                ts = f.clock().isoformat()
                plan = plans._load_plan(db, pid)
                aff_defs = {s.step_id: s.definition for s in plan.steps}
                # Seed heartbeats, checkpoints, large (>4300B) invalidations, and active holds.
                db.executemany(
                    "INSERT INTO events(plan_id,plan_revision,kind,actor,origin_worker,relay,published_at,payload) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    [(pid, None, "report_activity", "w", "w", None, ts, '{"attempt_id":"x"}') for _ in range(2000)]
                    + [(pid, i + 2, "record_checkpoint", "w", "w", None, ts,
                        json.dumps({"attempt_id": f"att-{i % 20}", "checkpoint_id": str(i)}))
                       for i in range(200)]
                    + [(pid, i + 500, "invalidate_result", "owner", None, None, ts,
                        json.dumps({"invalidation_id": f"inv-{i}", "affected_definitions": aff_defs}))
                       for i in range(100)],
                )
                db.executemany(
                    "INSERT INTO holds(hold_id,plan_id,reason,active,created_at) VALUES(?,?,?,?,?)",
                    [(f"h-{i}", pid,
                      json.dumps({"kind": "invalidation", "source_id": f"inv-{i % 100}", "step_id": f"s{i % 10}", "reason": "bad"}),
                      1, ts)
                     for i in range(400)],
                )

            f.store.write(seed)

            def verify_eqp(db: sqlite3.Connection, phase: str):
                # Large (>4300B) invalidate_result events must stay indexed (not dumped into IS NULL).
                big_len = db.execute(
                    "SELECT length(CAST(payload AS BLOB)) FROM events WHERE plan_id=? AND kind='invalidate_result' LIMIT 1",
                    (pid,),
                ).fetchone()[0]
                self.assertGreater(big_len, schema.SAFE_JSON_BYTE_LIMIT)
                null_invs = db.execute(
                    f"SELECT COUNT(*) FROM events WHERE plan_id=? AND kind='invalidate_result' "
                    f"AND ({schema.EVENTS_INVALIDATION_ID_EXPR}) IS NULL",
                    (pid,),
                ).fetchone()[0]
                self.assertEqual(null_invs, 0)

                cases = (
                    (
                        "checkpoint_sequences",
                        "idx_events_checkpoint_attempt",
                        "SELECT sequence,payload FROM events "
                        f"WHERE plan_id=? AND kind='record_checkpoint' AND ({schema.EVENTS_CHECKPOINT_ATTEMPT_EXPR})=? "
                        "UNION ALL "
                        "SELECT sequence,payload FROM events "
                        f"WHERE plan_id=? AND kind='record_checkpoint' AND ({schema.EVENTS_CHECKPOINT_ATTEMPT_EXPR}) IS NULL "
                        "ORDER BY sequence",
                        (pid, "att-1", pid),
                    ),
                    (
                        "previous_artifact",
                        "idx_events_checkpoint_attempt",
                        "SELECT sequence,actor,origin_worker,relay,published_at,payload FROM events "
                        f"WHERE plan_id=? AND kind='record_checkpoint' AND ({schema.EVENTS_CHECKPOINT_ATTEMPT_EXPR})=? "
                        "UNION ALL "
                        "SELECT sequence,actor,origin_worker,relay,published_at,payload FROM events "
                        f"WHERE plan_id=? AND kind='record_checkpoint' AND ({schema.EVENTS_CHECKPOINT_ATTEMPT_EXPR}) IS NULL "
                        "ORDER BY sequence DESC",
                        (pid, "att-1", pid),
                    ),
                    (
                        "linked_invalidation",
                        "idx_events_plan_invalidation_id",
                        "SELECT sequence,plan_revision,payload FROM events "
                        f"WHERE plan_id=? AND kind='invalidate_result' AND ({schema.EVENTS_INVALIDATION_ID_EXPR})=? "
                        "UNION ALL "
                        "SELECT sequence,plan_revision,payload FROM events "
                        f"WHERE plan_id=? AND kind='invalidate_result' AND ({schema.EVENTS_INVALIDATION_ID_EXPR}) IS NULL "
                        "ORDER BY sequence",
                        (pid, "inv-5", pid),
                    ),
                    (
                        "source_holds",
                        "idx_holds_plan_active_source",
                        "SELECT rowid,hold_id,reason FROM holds "
                        f"WHERE plan_id=? AND active=1 AND ({schema.HOLDS_SOURCE_ID_EXPR})=? "
                        "UNION ALL "
                        "SELECT rowid,hold_id,reason FROM holds "
                        f"WHERE plan_id=? AND active=1 AND ({schema.HOLDS_SOURCE_ID_EXPR}) IS NULL "
                        "ORDER BY rowid",
                        (pid, "inv-5", pid),
                    ),
                    (
                        "replanned",
                        "idx_events_plan_kind_seq",
                        "SELECT sequence,kind,plan_revision,payload FROM events "
                        "WHERE plan_id=? AND kind='revise_plan' AND sequence>? "
                        "UNION ALL "
                        "SELECT sequence,kind,plan_revision,payload FROM events "
                        "WHERE plan_id=? AND kind='resolve_reassessment' AND sequence>? "
                        "ORDER BY sequence",
                        (pid, 1, pid, 1),
                    ),
                    (
                        "exact_reopen",
                        "idx_events_plan_kind_seq",
                        "SELECT sequence,kind,payload FROM events "
                        "WHERE plan_id=? AND kind='reopen_attempt' AND sequence>? "
                        "UNION ALL "
                        "SELECT sequence,kind,payload FROM events "
                        "WHERE plan_id=? AND kind='record_checkpoint' AND sequence>? "
                        "UNION ALL "
                        "SELECT sequence,kind,payload FROM events "
                        "WHERE plan_id=? AND kind='recovery_checkpoint' AND sequence>? "
                        "ORDER BY sequence",
                        (pid, 1, pid, 1, pid, 1),
                    ),
                )
                for label, expected_idx, sql, params in cases:
                    with self.subTest(phase=phase, label=label):
                        lines = _eqp_lines(db, sql, params)
                        text = "\n".join(lines)
                        self.assertIn("MERGE (UNION ALL)", text)
                        self.assertNotIn("SCAN ", text)
                        if label == "linked_invalidation":
                            # SQLite 3.40.1 can sort the single exact match after
                            # ANALYZE. The unbounded fallback must stay ordered.
                            self.assertEqual(len(db.execute(sql, params).fetchall()), 1)
                            self.assertNotIn("TEMP B-TREE", text.split("RIGHT", 1)[-1])
                        else:
                            self.assertNotIn("TEMP B-TREE", text)
                        search_lines = [ln for ln in lines if "SEARCH " in ln]
                        self.assertGreaterEqual(len(search_lines), 2)
                        for ln in search_lines:
                            self.assertIn(expected_idx, ln, f"{label} ({phase}):\n{text}")
                            if label == "linked_invalidation":
                                self.assertIn("plan_id=? AND <expr>=?", ln)

                # Existing index choices remain intact.
                holds_active_plan = "\n".join(_eqp_lines(
                    db, "SELECT hold_id, reason FROM holds WHERE plan_id = ? AND active = 1 ORDER BY rowid", (pid,),
                ))
                self.assertIn("idx_holds_plan_active (", holds_active_plan)
                inv_count_plan = "\n".join(_eqp_lines(
                    db, "SELECT COUNT(*) FROM events WHERE plan_id = ? AND kind = 'invalidate_result'", (pid,),
                ))
                self.assertIn("idx_events_plan_kind_seq", inv_count_plan)

            f.store.read(lambda db: verify_eqp(db, "pre-analyze"))
            f.store.write(lambda db: db.execute("ANALYZE"))
            f.store.read(lambda db: verify_eqp(db, "post-analyze"))

    def test_ensure_indexes_builds_expression_indexes_over_hostile_rows(self):
        new_indexes = (
            "idx_events_checkpoint_attempt",
            "idx_events_plan_invalidation_id",
            "idx_holds_plan_active_source",
        )
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "planning.sqlite"
            clock = FakeClock()
            with Store(db_path, clock, host_id="h1") as store:
                with closing(sqlite3.connect(db_path)) as raw:
                    for name in new_indexes:
                        raw.execute(f"DROP INDEX IF EXISTS {name}")
                    raw.execute(
                        "INSERT INTO plans(plan_id,generation,revision,status,title,ownership_version,created_at,updated_at,payload) "
                        "VALUES('p1','g1',1,'planning','t',1,'ts','ts','{}')"
                    )
                    # Insert hostile rows before rebuilding indexes.
                    raw.execute(
                        "INSERT INTO events(plan_id,plan_revision,kind,actor,origin_worker,relay,published_at,payload) "
                        "VALUES('p1','bad-rev','record_checkpoint',CAST(X'FF' AS TEXT),123,X'00','ts','{malformed')"
                    )
                    raw.execute(
                        "INSERT INTO events(plan_id,plan_revision,kind,actor,origin_worker,relay,published_at,payload) "
                        "VALUES('p1',CAST(X'FF' AS TEXT),'invalidate_result','a',NULL,NULL,'ts','{malformed')"
                    )
                    raw.execute(
                        "INSERT INTO holds(hold_id,plan_id,reason,active,created_at) "
                        "VALUES(CAST(X'FF' AS TEXT),'p1','{malformed',1,'ts')"
                    )
                    raw.execute(
                        "INSERT INTO holds(hold_id,plan_id,reason,active,created_at) "
                        "VALUES('h-blob','p1',X'00FF',1,'ts')"
                    )
                    raw.commit()
                    raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            with Store(db_path, clock, host_id="h1") as upgraded:
                existing = upgraded.read(
                    lambda db: {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                )
                for name in new_indexes:
                    self.assertIn(name, existing)


class TestCheckpointIndexesParityAndLazyOrder(unittest.TestCase):
    def _seed_plan_with_checkpoint(self, f):
        p = f.create(steps=(make_step("a"), make_step("b")))
        pid = p.current_metadata.plan_id
        a = f.assign(p, "a")
        act = f.start(p, a)
        cp = make_cp(artifact_version="v1")
        sub = f.submit(p, act, cp)
        return p, pid, act.committed["attempt_id"], int(sub.committed["checkpoint_id"]), cp

    def test_checkpoint_sequences_fail_closed_and_edge_cases(self):
        with make_service() as f:
            _, pid, aid, cp_seq, _ = self._seed_plan_with_checkpoint(f)

            # 1. Duplicate "attempt_id" key where Python (last key) matches aid, SQLite (first key) sees "other".
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,origin_worker,relay,published_at,payload) "
                "VALUES(?,'record_checkpoint','w','w',NULL,'ts',?)",
                (pid, f'{{"attempt_id":"other","attempt_id":"{aid}"}}'),
            ))
            # 2. Duplicate "attempt_id" key where SQLite sees aid, Python sees "other" (must NOT match!).
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,origin_worker,relay,published_at,payload) "
                "VALUES(?,'record_checkpoint','w','w',NULL,'ts',?)",
                (pid, f'{{"attempt_id":"{aid}","attempt_id":"other"}}'),
            ))
            # 3. Escaped \u0061ttempt_id key matching aid.
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,origin_worker,relay,published_at,payload) "
                "VALUES(?,'record_checkpoint','w','w',NULL,'ts',?)",
                (pid, f'{{"\\u0061ttempt_id":"{aid}"}}'),
            ))
            # 4. Non-ASCII payload matching aid.
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,origin_worker,relay,published_at,payload) "
                "VALUES(?,'record_checkpoint','w','w',NULL,'ts',?)",
                (pid, json.dumps({"attempt_id": aid, "note": "café"}, ensure_ascii=False)),
            ))
            # 5. Numeric-looking attempt_id "01" must not match "1".
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,origin_worker,relay,published_at,payload) "
                "VALUES(?,'record_checkpoint','w','w',NULL,'ts',?)",
                (pid, '{"attempt_id":"01"}'),
            ))
            # 6. Invalid UTF-8 ONLY in actor/origin_worker/relay/published_at (valid payload) must STILL match base
            #    (_checkpoint_sequences does not select those columns, so base succeeds!).
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,origin_worker,relay,published_at,payload) "
                "VALUES(?,'record_checkpoint',CAST(X'FF' AS TEXT),CAST(X'FF' AS TEXT),CAST(X'FF' AS TEXT),CAST(X'FF' AS TEXT),?)",
                (pid, '{"attempt_id":"other-utf8-meta"}'),
            ))

            for probe in (aid, "1", "01", "café", "\ud800", "a\x00b", None, 123):
                with self.subTest(probe=probe):
                    actual = f.store.read(lambda db, k=probe: _capture(lambda: reviews._checkpoint_sequences(db, pid, k)))
                    expected = f.store.read(lambda db, k=probe: _capture(lambda: _base_checkpoint_sequences(db, pid, k)))
                    self.assertEqual(actual, expected)
            self.assertEqual(len(f.store.read(lambda db: reviews._checkpoint_sequences(db, pid, aid))), 4)
            self.assertIn(cp_seq, f.store.read(lambda db: reviews._checkpoint_sequences(db, pid, aid)))

        # Corrupt / malformed / oversized-int / invalid-UTF-8 payloads must all fail identically to base.
        hostile_payloads = [
            ("malformed_json", "{broken"),
            ("non_object", "[1,2,3]"),
            ("trailing_nul", '{"attempt_id":"other"}\x00junk'),
            ("bigint_4301", '{"attempt_id":"other","n":' + ("1" * 4301) + "}"),
        ]
        for label, raw_payload in hostile_payloads:
            with self.subTest(hostile=label), make_service() as f:
                _, pid, aid, _, _ = self._seed_plan_with_checkpoint(f)
                f.store.write(lambda db, p=raw_payload: db.execute(
                    "INSERT INTO events(plan_id,kind,actor,origin_worker,relay,published_at,payload) "
                    "VALUES(?,'record_checkpoint','w','w',NULL,'ts',?)",
                    (pid, p),
                ))
                actual = f.store.read(lambda db: _capture(lambda: reviews._checkpoint_sequences(db, pid, aid)))
                expected = f.store.read(lambda db: _capture(lambda: _base_checkpoint_sequences(db, pid, aid)))
                self.assertEqual(actual, expected)
                self.assertEqual(actual[0], "DomainError")

        with make_service() as f:
            _, pid, aid, _, _ = self._seed_plan_with_checkpoint(f)
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,origin_worker,relay,published_at,payload) "
                "VALUES(?,'record_checkpoint','w','w',NULL,'ts',CAST(X'FF' AS TEXT))",
                (pid,),
            ))
            actual = f.store.read(lambda db: _capture(lambda: reviews._checkpoint_sequences(db, pid, aid)))
            expected = f.store.read(lambda db: _capture(lambda: _base_checkpoint_sequences(db, pid, aid)))
            self.assertEqual(actual, expected)
            self.assertEqual(actual, ("OperationalError",))

    def test_checkpoint_sequences_respects_lowered_int_max_str_digits(self):
        with make_service() as f:
            _, pid, aid, _, _ = self._seed_plan_with_checkpoint(f)
            # 700-digit integer fits well below 4300 bytes, so SQL index accepts it,
            # but runtime int_max_str_digits=640 must trigger full-scan fallback and fail identically.
            payload_700 = '{"attempt_id":"other","n":' + ("1" * 700) + "}"
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,origin_worker,relay,published_at,payload) "
                "VALUES(?,'record_checkpoint','w','w',NULL,'ts',?)",
                (pid, payload_700),
            ))
            orig = sys.get_int_max_str_digits()
            try:
                sys.set_int_max_str_digits(640)
                actual = f.store.read(lambda db: _capture(lambda: reviews._checkpoint_sequences(db, pid, aid)))
                expected = f.store.read(lambda db: _capture(lambda: _base_checkpoint_sequences(db, pid, aid)))
                self.assertEqual(actual, expected)
                self.assertEqual(actual[0], "DomainError")
            finally:
                sys.set_int_max_str_digits(orig)

    def test_previous_artifact_lazy_stopping_parity_for_corrupt_before_vs_after(self):
        # Corrupt/invalid-UTF-8 row OLDER than this attempt's stopping artifact must NOT fail (lazy stop),
        # while a corrupt/invalid-UTF-8 row NEWER than the stopping artifact MUST fail identically to base.
        utf8_columns = ("actor", "origin_worker", "relay", "published_at", "payload")
        for col in utf8_columns:
            with self.subTest(position="older_ignored", col=col), make_service() as f:
                p = f.create(steps=(make_step("a"), make_step("b")))
                pid = p.current_metadata.plan_id
                # Reserve a lower sequence before submitting a's checkpoint, then corrupt it afterwards.
                older_seq = f.store.write(lambda db: db.execute(
                    "INSERT INTO events(plan_id,kind,actor,origin_worker,relay,published_at,payload) "
                    "VALUES(?,'report_activity','w','w',NULL,'ts','{}')",
                    (pid,),
                ).lastrowid)
                a = f.assign(p, "a")
                act = f.start(p, a)
                cp = make_cp(artifact_version="v1")
                sub = f.submit(p, act, cp)
                aid = act.committed["attempt_id"]
                vals = {
                    "actor": "'w'",
                    "origin_worker": "'w'",
                    "relay": "NULL",
                    "published_at": "'ts'",
                    "payload": "'{\"attempt_id\":\"other\"}'",
                }
                vals[col] = "CAST(X'FF' AS TEXT)"
                f.store.write(lambda db, v=vals, s=older_seq: db.execute(
                    f"UPDATE events SET kind='record_checkpoint', actor={v['actor']}, "
                    f"origin_worker={v['origin_worker']}, relay={v['relay']}, "
                    f"published_at={v['published_at']}, payload={v['payload']} WHERE sequence=?",
                    (s,),
                ))

                res = f.store.read(lambda db: checkpoints._previous_artifact(db, pid, aid))
                self.assertIsNotNone(res)
                self.assertEqual(res[0], int(sub.committed["checkpoint_id"]))
                self.assertTrue(res[2])

            with self.subTest(position="newer_fails", col=col), make_service() as f:
                p, pid, aid, _, _ = self._seed_plan_with_checkpoint(f)
                vals = {
                    "actor": "'w'",
                    "origin_worker": "'w'",
                    "relay": "NULL",
                    "published_at": "'ts'",
                    "payload": "'{\"attempt_id\":\"other\"}'",
                }
                vals[col] = "CAST(X'FF' AS TEXT)"
                # Insert corrupt row AFTER submitting a's checkpoint (higher sequence).
                f.store.write(lambda db, v=vals: db.execute(
                    f"INSERT INTO events(plan_id,kind,actor,origin_worker,relay,published_at,payload) "
                    f"VALUES(?,'record_checkpoint',{v['actor']},{v['origin_worker']},{v['relay']},{v['published_at']},{v['payload']})",
                    (pid,),
                ))
                with self.assertRaises(sqlite3.OperationalError):
                    f.store.read(lambda db: checkpoints._previous_artifact(db, pid, aid))

        # Malformed JSON & 4301-digit int older than stopping artifact vs newer than stopping artifact.
        for label, bad_raw in (
            ("malformed_json", "{broken"),
            ("bigint_4301", '{"attempt_id":"other","n":' + ("1" * 4301) + "}"),
        ):
            with self.subTest(position="older_ignored", kind=label), make_service() as f:
                p = f.create(steps=(make_step("a"),))
                pid = p.current_metadata.plan_id
                older_seq = f.store.write(lambda db: db.execute(
                    "INSERT INTO events(plan_id,kind,actor,origin_worker,relay,published_at,payload) "
                    "VALUES(?,'report_activity','w','w',NULL,'ts','{}')",
                    (pid,),
                ).lastrowid)
                a = f.assign(p, "a")
                act = f.start(p, a)
                sub = f.submit(p, act, make_cp(artifact_version="v1"))
                f.store.write(lambda db, raw=bad_raw, s=older_seq: db.execute(
                    "UPDATE events SET kind='record_checkpoint', payload=? WHERE sequence=?",
                    (raw, s),
                ))
                res = f.store.read(lambda db: checkpoints._previous_artifact(db, pid, act.committed["attempt_id"]))
                self.assertEqual(res[0], int(sub.committed["checkpoint_id"]))

            with self.subTest(position="newer_fails", kind=label), make_service() as f:
                p, pid, aid, _, _ = self._seed_plan_with_checkpoint(f)
                f.store.write(lambda db, raw=bad_raw: db.execute(
                    "INSERT INTO events(plan_id,kind,actor,origin_worker,relay,published_at,payload) "
                    "VALUES(?,'record_checkpoint','w','w',NULL,'ts',?)",
                    (pid, raw),
                ))
                with self.assertRaises(DomainError) as ctx:
                    f.store.read(lambda db: checkpoints._previous_artifact(db, pid, aid))
                self.assertEqual(ctx.exception.code, "invalid")

        # Duplicate attempt_id key pointing to this attempt at a newer sequence breaks coherence cleanly.
        with make_service() as f:
            p, pid, aid, _, _ = self._seed_plan_with_checkpoint(f)
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,origin_worker,relay,published_at,payload) "
                "VALUES(?,'record_checkpoint','w','w',NULL,'ts',?)",
                (pid, f'{{"attempt_id":"other","attempt_id":"{aid}"}}'),
            ))
            with self.assertRaises(DomainError) as ctx:
                f.store.read(lambda db: checkpoints._previous_artifact(db, pid, aid))
            self.assertEqual(ctx.exception.code, "invalid")


class TestInvalidationAndHoldIndexesParity(unittest.TestCase):
    def _seed_invalidation(self, f):
        p = f.create(steps=(make_step("a"), make_step("b", ("a",))))
        pid = p.current_metadata.plan_id
        a = f.assign(p, "a")
        act = f.start(p, a)
        cp = make_cp()
        f.submit(p, act, cp)
        acc = f.accept(p, act, cp)
        rv = acc.committed["result_version"]
        inv = f.service.execute(f.command("invalidate_result", {
            "step_id": "a", "result_version": rv, "reason": "bad output", "evidence": cp.evidence,
        }, receipt=p)).committed["invalidation_id"]
        return p, pid, inv, rv, cp

    def test_linked_invalidation_fail_closed_corruption_and_edge_cases(self):
        with make_service() as f:
            _, pid, inv, _, _ = self._seed_invalidation(f)
            # Check clean lookup + non-str / surrogate / non-ASCII parity.
            for probe in (inv, "missing", "café", "\ud800", "a\x00b", None, 42):
                with self.subTest(probe=probe):
                    actual = f.store.read(lambda db, k=probe: _capture(
                        lambda: checkpoints._linked_invalidation(db, plans._load_plan(db, pid), k)))
                    expected = f.store.read(lambda db, k=probe: _capture(
                        lambda: _base_linked_invalidation(db, plans._load_plan(db, pid), k)))
                    self.assertEqual(actual, expected)

        # Duplicate invalidation_id via duplicate JSON key (SQLite sees "other", Python sees inv -> ambiguous!).
        with make_service() as f:
            _, pid, inv, _, _ = self._seed_invalidation(f)
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                "VALUES(?,99,'invalidate_result','owner','ts',?)",
                (pid, f'{{"invalidation_id":"other","invalidation_id":"{inv}"}}'),
            ))
            actual = f.store.read(lambda db: _capture(
                lambda: checkpoints._linked_invalidation(db, plans._load_plan(db, pid), inv)))
            expected = f.store.read(lambda db: _capture(
                lambda: _base_linked_invalidation(db, plans._load_plan(db, pid), inv)))
            self.assertEqual(actual, expected)
            self.assertEqual(actual[0], "DomainError")

        # Duplicate invalidation_id via \u escape.
        with make_service() as f:
            _, pid, inv, _, _ = self._seed_invalidation(f)
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                "VALUES(?,99,'invalidate_result','owner','ts',?)",
                (pid, f'{{"\\u0069nvalidation_id":"{inv}"}}'),
            ))
            actual = f.store.read(lambda db: _capture(
                lambda: checkpoints._linked_invalidation(db, plans._load_plan(db, pid), inv)))
            expected = f.store.read(lambda db: _capture(
                lambda: _base_linked_invalidation(db, plans._load_plan(db, pid), inv)))
            self.assertEqual(actual, expected)
            self.assertEqual(actual[0], "DomainError")

        # Invalid UTF-8 in payload OR plan_revision of an unrelated invalidate_result row -> OperationalError!
        for label, sql in (
            ("utf8_payload", "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                             "VALUES(?,99,'invalidate_result','owner','ts',CAST(X'FF' AS TEXT))"),
            ("utf8_plan_revision", "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                                   "VALUES(?,CAST(X'FF' AS TEXT),'invalidate_result','owner','ts','{\"invalidation_id\":\"other\"}')"),
        ):
            with self.subTest(utf8=label), make_service() as f:
                _, pid, inv, _, _ = self._seed_invalidation(f)
                f.store.write(lambda db, q=sql: db.execute(q, (pid,)))
                actual = f.store.read(lambda db: _capture(
                    lambda: checkpoints._linked_invalidation(db, plans._load_plan(db, pid), inv)))
                expected = f.store.read(lambda db: _capture(
                    lambda: _base_linked_invalidation(db, plans._load_plan(db, pid), inv)))
                self.assertEqual(actual, expected)
                self.assertEqual(actual, ("OperationalError",))

        # 4301-digit integer & lowered int_max_str_digits fallback.
        with make_service() as f:
            _, pid, inv, _, _ = self._seed_invalidation(f)
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                "VALUES(?,99,'invalidate_result','owner','ts',?)",
                (pid, '{"invalidation_id":"other","n":' + ("1" * 4301) + "}"),
            ))
            actual = f.store.read(lambda db: _capture(
                lambda: checkpoints._linked_invalidation(db, plans._load_plan(db, pid), inv)))
            expected = f.store.read(lambda db: _capture(
                lambda: _base_linked_invalidation(db, plans._load_plan(db, pid), inv)))
            self.assertEqual(actual, expected)
            self.assertEqual(actual[0], "DomainError")

        with make_service() as f:
            _, pid, inv, _, _ = self._seed_invalidation(f)
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                "VALUES(?,99,'invalidate_result','owner','ts',?)",
                (pid, '{"invalidation_id":"other","n":' + ("1" * 700) + "}"),
            ))
            orig = sys.get_int_max_str_digits()
            try:
                sys.set_int_max_str_digits(640)
                actual = f.store.read(lambda db: _capture(
                    lambda: checkpoints._linked_invalidation(db, plans._load_plan(db, pid), inv)))
                expected = f.store.read(lambda db: _capture(
                    lambda: _base_linked_invalidation(db, plans._load_plan(db, pid), inv)))
                self.assertEqual(actual, expected)
                self.assertEqual(actual[0], "DomainError")
            finally:
                sys.set_int_max_str_digits(orig)

    def test_source_holds_parity_across_anomalies_and_rowid_order(self):
        with make_service() as f:
            p = f.create(steps=(make_step("a"), make_step("b")))
            pid = p.current_metadata.plan_id

            def seed_holds(db: sqlite3.Connection):
                rows = [
                    # Normal indexed hold for src-1 (rowid 1)
                    ("h-norm-1", pid, json.dumps({"kind": "invalidation", "source_id": "src-1", "step_id": "a", "reason": "r"}), 1, "ts"),
                    # Duplicate source_id key: SQLite sees "other", Python sees "src-1" (rowid 2)
                    ("h-dup-src", pid, '{"kind":"invalidation","source_id":"other","source_id":"src-1","step_id":"a"}', 1, "ts"),
                    # Escaped \u0073ource_id key matching "src-1" (rowid 3)
                    ("h-esc-src", pid, '{"kind":"invalidation","\\u0073ource_id":"src-1","step_id":"a"}', 1, "ts"),
                    # Non-ASCII reason matching "src-1" (rowid 4)
                    ("h-utf8", pid, json.dumps({"kind": "invalidation", "source_id": "src-1", "step_id": "a", "reason": "café"}, ensure_ascii=False), 1, "ts"),
                    # NaN JSON accepted by Python json.loads, rejected by SQLite json_valid (rowid 5)
                    ("h-nan", pid, '{"kind":"invalidation","source_id":"src-1","step_id":"a","n":NaN}', 1, "ts"),
                    # Normal indexed hold for src-1 AFTER anomalous holds to verify rowid merge order (rowid 6)
                    ("h-norm-2", pid, json.dumps({"kind": "invalidation", "source_id": "src-1", "step_id": "a", "reason": "r2"}), 1, "ts"),
                    # Whitespace-only source_id falls back to hold_id="src-ws" in _hold_view!
                    ("src-ws", pid, '{"kind":"invalidation","source_id":" \\t\\n\\r\\f ","step_id":"a"}', 1, "ts"),
                    # Whitespace-only kind falls back to kind="identity", source_id=hold_id="src-ws-kind"
                    ("src-ws-kind", pid, '{"kind":"\\t","source_id":"src-1","step_id":"a"}', 1, "ts"),
                    # Plain-text identity hold -> kind="identity", source_id=hold_id="plain-id"
                    ("plain-id", pid, "plain text hold", 1, "ts"),
                    # 4301-digit integer -> _hold_view catches ValueError -> kind="identity", source_id=hold_id="big-int-hold"
                    ("big-int-hold", pid, '{"kind":"invalidation","source_id":"src-1","n":' + ("1" * 4301) + "}", 1, "ts"),
                    # Non-ASCII source_id
                    ("h-nonascii-src", pid, json.dumps({"kind": "invalidation", "source_id": "src-café", "step_id": "a"}, ensure_ascii=False), 1, "ts"),
                    # Inactive hold must be ignored
                    ("h-inactive", pid, json.dumps({"kind": "invalidation", "source_id": "src-1", "step_id": "a"}), 0, "ts"),
                ]
                db.executemany("INSERT INTO holds(hold_id,plan_id,reason,active,created_at) VALUES(?,?,?,?,?)", rows)

            f.store.write(seed_holds)

            probes = (
                ("invalidation", "src-1", "a"),
                ("invalidation", "src-1", ...),
                ("invalidation", "src-ws", "a"),
                ("identity", "src-ws-kind", None),
                ("identity", "plain-id", None),
                ("identity", "big-int-hold", None),
                ("invalidation", "src-café", "a"),
                ("invalidation", "\ud800", ...),
                ("invalidation", "a\x00b", ...),
                ("invalidation", None, ...),
                ("invalidation", 123, ...),
            )
            for kind, src, sid in probes:
                with self.subTest(kind=kind, src=src, sid=sid):
                    actual = f.store.read(lambda db, k=kind, s=src, st=sid: checkpoints._source_holds(db, pid, k, s, st))
                    expected = f.store.read(lambda db, k=kind, s=src, st=sid: _base_source_holds(db, pid, k, s, st))
                    self.assertEqual(actual, expected)

            # Confirm exact rowid merge order for src-1!
            ordered = f.store.read(lambda db: checkpoints._source_holds(db, pid, "invalidation", "src-1", "a"))
            self.assertEqual(ordered, ["h-norm-1", "h-dup-src", "h-esc-src", "h-utf8", "h-nan", "h-norm-2"])

        # Invalid UTF-8 in hold_id OR reason on an unrelated active hold raises OperationalError identically to base.
        for label, sql in (
            ("utf8_reason", "INSERT INTO holds(hold_id,plan_id,reason,active,created_at) VALUES('h-bad',?,CAST(X'FF' AS TEXT),1,'ts')"),
            ("utf8_hold_id", "INSERT INTO holds(hold_id,plan_id,reason,active,created_at) VALUES(CAST(X'FF' AS TEXT),?,'{\"kind\":\"invalidation\",\"source_id\":\"other\"}',1,'ts')"),
        ):
            with self.subTest(utf8=label), make_service() as f:
                p = f.create(steps=(make_step("a"),))
                pid = p.current_metadata.plan_id
                f.store.write(lambda db, q=sql: db.execute(q, (pid,)))
                actual = f.store.read(lambda db: _capture(lambda: checkpoints._source_holds(db, pid, "invalidation", "src-1")))
                expected = f.store.read(lambda db: _capture(lambda: _base_source_holds(db, pid, "invalidation", "src-1")))
                self.assertEqual(actual, expected)
                self.assertEqual(actual, ("OperationalError",))

        # Lowered runtime int_max_str_digits=640 with 700-digit int in holds.reason falls back cleanly.
        with make_service() as f:
            p = f.create(steps=(make_step("a"),))
            pid = p.current_metadata.plan_id
            f.store.write(lambda db: db.execute(
                "INSERT INTO holds(hold_id,plan_id,reason,active,created_at) VALUES('h-700',?,?,1,'ts')",
                (pid, '{"kind":"invalidation","source_id":"src-1","n":' + ("1" * 700) + "}"),
            ))
            orig = sys.get_int_max_str_digits()
            try:
                sys.set_int_max_str_digits(640)
                self.assertEqual(
                    f.store.read(lambda db: checkpoints._source_holds(db, pid, "invalidation", "src-1")),
                    f.store.read(lambda db: _base_source_holds(db, pid, "invalidation", "src-1")),
                )
                self.assertEqual(
                    f.store.read(lambda db: checkpoints._source_holds(db, pid, "identity", "h-700")),
                    ["h-700"],
                )
            finally:
                sys.set_int_max_str_digits(orig)

    def test_add_and_clear_holds_batch_and_empty_inputs(self):
        with make_service() as f:
            p = f.create(steps=(make_step("a"), make_step("b"), make_step("c")))
            pid = p.current_metadata.plan_id

            def run(db: sqlite3.Connection):
                checkpoints._add_holds(db, pid, "invalidation", "src-empty", (), "none", "ts")
                checkpoints._clear_holds(db, ())
                checkpoints._add_holds(db, pid, "invalidation", "src-batch", ("a", "b", "c"), "reason", "ts")
                ids = checkpoints._source_holds(db, pid, "invalidation", "src-batch")
                self.assertEqual(len(ids), 3)
                checkpoints._clear_holds(db, ids[:2])
                remaining = checkpoints._source_holds(db, pid, "invalidation", "src-batch")
                self.assertEqual(remaining, [ids[2]])

            f.store.write(run)

    def test_replanned_and_exact_reopen_union_all_with_interleaved_heartbeats(self):
        with make_service() as f:
            p = f.create(steps=(make_step("s0"), make_step("s1", ("s0",)), make_step("s2")))
            pid = p.current_metadata.plan_id
            a0 = f.assign(p, "s0")
            act0 = f.start(p, a0)
            cp0 = make_cp()
            f.submit(p, act0, cp0)
            acc0 = f.accept(p, act0, cp0)
            rv0 = acc0.committed["result_version"]
            inv_id = f.service.execute(f.command("invalidate_result", {
                "step_id": "s0", "result_version": rv0, "reason": "bad", "evidence": cp0.evidence,
            }, receipt=p)).committed["invalidation_id"]

            # Seed heartbeats between invalidation and revise_plan.
            f.store.write(lambda db: db.executemany(
                "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'report_activity','w','ts','{}')",
                [(pid,) for _ in range(500)],
            ))
            cur_draft = f.service.read_plan(pid).draft
            new_steps = tuple(make_step("s1") if s.step_id == "s1" else s for s in cur_draft.steps)
            f.service.execute(f.command("revise_plan", {
                "draft": replace(cur_draft, steps=new_steps),
                "reason": "drop dep", "authorization_change": None, "retire_steps": (),
            }, receipt=p))
            ev_ok = (Evidence(summary="ok", artifact=None, workspace_id=None, check="route",
                              result="passed", limitations=(), blockers=()),)
            res = f.service.execute(f.command("resolve_invalidation", {
                "invalidation_id": inv_id, "affected_step_id": "s1", "disposition": "replanned",
                "corrective_step_id": None, "corrected_result_version": None,
                "evidence": ev_ok, "reason": "removed invalid dep",
            }, receipt=p))
            self.assertEqual(res.committed["disposition"], "replanned")

            # Verify _exact_reopen handles interleaved heartbeats + intervening checkpoint rejection.
            a2 = f.assign(p, "s2")
            act2 = f.start(p, a2)
            cp2 = make_cp(artifact_version="v1")
            sub2 = f.submit(p, act2, cp2)
            cp2_seq = int(sub2.committed["checkpoint_id"])
            f.service.execute(f.command("reopen_attempt", {"reason": "fix"}, receipt=p, attempt=sub2))
            f.store.write(lambda db: db.executemany(
                "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'report_activity','w','ts','{}')",
                [(pid,) for _ in range(500)],
            ))
            def check_reopen(db: sqlite3.Connection) -> bool:
                plan = plans._load_plan(db, pid)
                row = attempts._attempt_row(db, pid, act2.committed["attempt_id"])
                data = attempts._object(row[7], "attempt")
                step = next(s for s in plan.steps if s.step_id == "s2")
                return checkpoints._exact_reopen(db, pid, cp2_seq, (row, data, step))

            self.assertTrue(f.store.read(check_reopen))
            # Insert an intervening recovery_checkpoint for s2 -> _exact_reopen returns False cleanly.
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'recovery_checkpoint','w','ts',?)",
                (pid, json.dumps({"attempt_id": act2.committed["attempt_id"], "step_id": "s2"})),
            ))
            self.assertFalse(f.store.read(check_reopen))


class TestReviewCycleCaching(unittest.TestCase):
    def test_validate_review_cycle_caches_accepted_invalidation_without_leaking(self):
        with make_service() as f:
            p = f.create(steps=(make_step("a"), make_step("b", ("a",))))
            pid = p.current_metadata.plan_id
            a = f.assign(p, "a")
            act = f.start(p, a)
            cp = make_cp()
            f.submit(p, act, cp)
            acc = f.accept(p, act, cp)
            rv = acc.committed["result_version"]
            f.service.execute(f.command("invalidate_result", {
                "step_id": "a", "result_version": rv, "reason": "inv 1", "evidence": cp.evidence,
            }, receipt=p))
            target1 = f.store.read(lambda db: reviews._resolve_review_target(db, plans._load_plan(db, pid), "a"))
            f.service.execute(f.command("invalidate_result", {
                "step_id": "a", "result_version": rv, "reason": "inv 2", "evidence": cp.evidence,
            }, receipt=p))
            target2 = f.store.read(lambda db: reviews._resolve_review_target(db, plans._load_plan(db, pid), "a"))

            source = {
                "plan_id": pid,
                "step_id": "a",
                "attempt_id": target2.row[0],
                "definition_version": target2.row[5],
                "definition": target2.step.definition,
            }
            art_json = plans.to_jsonable(target2.artifact)
            before_seq = target2.cycle["boundary"] + 100

            def verify(db: sqlite3.Connection):
                submissions = {}
                with (
                    mock.patch.object(plans, "_load_plan", wraps=plans._load_plan) as load_spy,
                    mock.patch.object(attempts, "_accepted_history", wraps=attempts._accepted_history) as hist_spy,
                    mock.patch.object(reviews, "_accepted_cycle", wraps=reviews._accepted_cycle) as cycle_spy,
                ):
                    for _ in range(20):
                        reviews._validate_review_cycle(db, source, target2.cycle, art_json, before_seq, submissions)
                    self.assertEqual(load_spy.call_count, 1)
                    self.assertEqual(hist_spy.call_count, 1)
                    self.assertEqual(cycle_spy.call_count, 1)

                    # Different boundary reuses cached plan & accepted_history while recomputing _accepted_cycle once.
                    reviews._validate_review_cycle(db, source, target1.cycle, art_json, before_seq, submissions)
                    self.assertEqual(load_spy.call_count, 1)
                    self.assertEqual(hist_spy.call_count, 1)
                    self.assertEqual(cycle_spy.call_count, 2)

                    # Tampered cycle against cached entry still fails closed.
                    tampered = {**target2.cycle, "invalidations": target1.cycle["invalidations"]}
                    with self.assertRaises(DomainError) as ctx:
                        reviews._validate_review_cycle(db, source, tampered, art_json, before_seq, submissions)
                    self.assertEqual(ctx.exception.code, "invalid")

                    # Unhashable or non-str result_version must not raise TypeError or collide in cache.
                    for bad_rv, exc_type in (
                        ([], sqlite3.ProgrammingError),
                        ({}, sqlite3.ProgrammingError),
                        (None, DomainError),
                        (True, DomainError),
                        (1, DomainError),
                    ):
                        bad_cycle = {**target2.cycle, "result_version": bad_rv}
                        with self.assertRaises(exc_type):
                            reviews._validate_review_cycle(db, source, bad_cycle, art_json, before_seq, submissions)

                # Fresh submissions dict does not share cached state across calls.
                fresh: dict = {}
                with mock.patch.object(plans, "_load_plan", wraps=plans._load_plan) as fresh_load:
                    reviews._validate_review_cycle(db, source, target2.cycle, art_json, before_seq, fresh)
                    self.assertEqual(fresh_load.call_count, 1)

            f.store.read(verify)


class TestIterativeInvalidPath(unittest.TestCase):
    def test_differential_parity_against_recursive_reference(self):
        rng = random.Random(20261229)
        for trial in range(120):
            n = rng.randint(2, 25)
            nodes = [f"s{i}" for i in range(n)]
            defs = {}
            for i, sid in enumerate(nodes):
                # Mostly DAG edges, occasional missing node reference, occasional tuple deps.
                cand = [nodes[j] for j in range(i) if rng.random() < 0.35]
                if rng.random() < 0.1:
                    cand.append("missing-node")
                if rng.random() < 0.15:
                    cand = tuple(cand)
                if rng.random() < 0.9:
                    defs[sid] = {"dependencies": cand}
            target = rng.choice(nodes)
            producer = rng.choice(nodes)
            with self.subTest(trial=trial):
                self.assertEqual(
                    _capture(lambda: checkpoints._invalid_path(defs, target, producer)),
                    _capture(lambda: _ref_invalid_path(defs, target, producer)),
                )

    def test_cycles_malformed_and_error_precedence_match_reference(self):
        cases = [
            # target == producer short-circuits even when producer definition is malformed!
            ("target_eq_producer_malformed", {"p": "not-a-dict"}, "p", "p"),
            ("target_missing", {}, "t", "p"),
            ("target_none_def", {"t": None}, "t", "p"),
            ("target_malformed_non_dict", {"t": 123}, "t", "p"),
            ("target_malformed_deps_str", {"t": {"dependencies": "p"}}, "t", "p"),
            ("target_malformed_blank_dep", {"t": {"dependencies": ["p", "   "]}}, "t", "p"),
            ("target_malformed_unhashable_dep", {"t": {"dependencies": [{}]}}, "t", "p"),
            ("self_loop", {"t": {"dependencies": ["t"]}}, "t", "p"),
            ("cycle_unrelated_to_producer", {"t": {"dependencies": ["a"]}, "a": {"dependencies": ["b"]}, "b": {"dependencies": ["a"]}}, "t", "p"),
            ("cycle_after_producer_branch", {"t": {"dependencies": ["p", "a"]}, "a": {"dependencies": ["t"]}}, "t", "p"),
            ("malformed_after_producer_branch", {"t": {"dependencies": ["p", "bad"]}, "bad": {"dependencies": [None]}}, "t", "p"),
            ("precedence_cycle_then_malformed", {"t": {"dependencies": ["c", "bad"]}, "c": {"dependencies": ["t"]}, "bad": {"dependencies": [""]}}, "t", "p"),
            ("precedence_malformed_then_cycle", {"t": {"dependencies": ["bad", "c"]}, "c": {"dependencies": ["t"]}, "bad": {"dependencies": [""]}}, "t", "p"),
            ("diamond_with_dead_branch", {
                "t": {"dependencies": ["a", "b", "dead"]},
                "a": {"dependencies": ["c"]},
                "b": {"dependencies": ["c"]},
                "c": {"dependencies": ["p"]},
                "dead": {"dependencies": ["dead2"]},
                "dead2": {"dependencies": []},
            }, "t", "p"),
        ]
        for label, defs, target, producer in cases:
            with self.subTest(label=label):
                actual = _capture(lambda: checkpoints._invalid_path(defs, target, producer))
                expected = _capture(lambda: _ref_invalid_path(defs, target, producer))
                self.assertEqual(actual, expected)

    def test_deep_chain_and_dense_dag_without_recursion_error(self):
        n_chain = 1500
        chain_defs = {f"s{i}": {"dependencies": [f"s{i - 1}"] if i > 0 else []} for i in range(n_chain)}
        res = checkpoints._invalid_path(chain_defs, f"s{n_chain - 1}", "s0")
        self.assertEqual(len(res), n_chain)
        self.assertEqual(res, {f"s{i}" for i in range(n_chain)})

        n_dense = 200
        dense_defs = {f"s{i}": {"dependencies": [f"s{j}" for j in range(i)]} for i in range(n_dense)}
        dense_res = checkpoints._invalid_path(dense_defs, f"s{n_dense - 1}", "s0")
        self.assertEqual(dense_res, {f"s{i}" for i in range(n_dense)})


if __name__ == "__main__":
    unittest.main()
