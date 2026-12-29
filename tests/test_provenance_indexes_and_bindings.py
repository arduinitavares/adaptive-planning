"""Focused parity, fail-closed, and query-budget tests for Build 20 provenance indexes and batched bindings."""
from __future__ import annotations

import dataclasses
import json
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from adaptive_planning import attempts, checkpoints, plans, resources, reviews, schema
from adaptive_planning import store as store_mod
from adaptive_planning.store import Store
from adaptive_planning.types import (
    ArtifactRef,
    Availability,
    DomainError,
    Evidence,
    Review,
)
from tests.service_fixtures import (
    FakeClock,
    checkpoint,
    context,
    make_service,
    seed_accepted_result,
    step,
    workspace,
)


def _eqp_lines(db: sqlite3.Connection, sql: str, params=()) -> list[str]:
    return [row[3] for row in db.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]


def _reference_validate_single(connection, plan, definition, execution, binding: Availability) -> None:
    """Reference sequential oracle matching pre-Build-20 _validate_binding."""
    if (not all(attempts._nonblank(v) for v in (binding.prerequisite, binding.result_version, binding.checked_base))
            or binding.prerequisite not in definition["dependencies"]
            or binding.checked_base != execution.checked_base):
        raise DomainError("invalid", "Availability must name a dependency at this consumer's exact final base")
    accepted = attempts._accepted_output(connection, plan, binding.prerequisite, binding.result_version)
    evidence = binding.evidence
    if not attempts._nonblank(evidence.summary) or not attempts._nonblank(evidence.check) or evidence.blockers:
        raise DomainError("invalid", "Availability requires meaningful successful evidence without unresolved blockers")
    if evidence.workspace_id is not None:
        if (execution.workspace_id is None
                or resources.resolve_resource_id(connection, evidence.workspace_id)
                != resources.resolve_resource_id(connection, execution.workspace_id)):
            raise DomainError("invalid", "Availability evidence refers to an unrelated consumer workspace")
    supplied = attempts._artifact(evidence.artifact)
    if binding.method in ("ancestor", "merge", "cherry-pick"):
        valid = accepted.kind == "code" and supplied == accepted and evidence.result == "passed"
    elif binding.method == "equivalent":
        valid = (supplied.kind == accepted.kind and attempts._nonblank(supplied.digest)
                 and binding.artifact_digest == supplied.digest and evidence.result == "passed")
    elif binding.method == "observation":
        valid = accepted.kind != "code" and supplied == accepted and evidence.result in ("passed", "observation")
    else:
        valid = False
    if not valid:
        raise DomainError("invalid", "Availability method does not attest the exact accepted output at the final base")


def _capture_outcome(fn):
    try:
        fn()
    except DomainError as exc:
        return ("error", exc.code, str(exc))
    return ("ok", None, None)


class TestAdditiveIndexesAndEQP(unittest.TestCase):
    NEW_INDEXES = (
        "idx_events_plan_bad_json",
        "idx_events_plan_review_ref",
        "idx_capabilities_active_attempt",
    )

    def test_new_indexes_registered_and_used_by_query_plans(self):
        nonunique_names = {name for name, _ in schema.NONUNIQUE_INDEX_STATEMENTS}
        for name in self.NEW_INDEXES:
            self.assertIn(name, nonunique_names)

        with make_service() as f:
            p = f.create(steps=(step("a", review_required=True),))
            pid = p.current_metadata.plan_id
            epoch = f.store.installation_epoch()
            gen = p.current_metadata.generation

            def check(db: sqlite3.Connection):
                existing = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                for name in self.NEW_INDEXES:
                    self.assertIn(name, existing)

                def assert_indexed_search(plan_lines: list[str], expected_index: str) -> None:
                    self.assertTrue(
                        any("SEARCH " in line and expected_index in line for line in plan_lines),
                        f"Expected SEARCH using {expected_index}, got: {plan_lines}",
                    )
                    self.assertFalse(any("SCAN " in line for line in plan_lines), f"Unexpected SCAN: {plan_lines}")
                    self.assertFalse(
                        any("USE TEMP B-TREE" in line for line in plan_lines),
                        f"Unexpected TEMP B-TREE: {plan_lines}",
                    )

                bad_plan = _eqp_lines(
                    db,
                    f"SELECT sequence, payload FROM events WHERE plan_id=? AND {schema.EVENTS_BAD_JSON_EXPR} = 1 ORDER BY sequence",
                    (pid,),
                )
                assert_indexed_search(bad_plan, "idx_events_plan_bad_json")

                ref_plan = _eqp_lines(
                    db,
                    f"SELECT sequence, payload FROM events WHERE plan_id=? AND {schema.EVENTS_REVIEW_REF_EXPR} = 1 ORDER BY sequence",
                    (pid,),
                )
                assert_indexed_search(ref_plan, "idx_events_plan_review_ref")

                union_plan = _eqp_lines(
                    db,
                    f"SELECT sequence, payload FROM events WHERE plan_id=? AND {schema.EVENTS_BAD_JSON_EXPR} = 1 "
                    f"UNION ALL "
                    f"SELECT sequence, payload FROM events WHERE plan_id=? AND {schema.EVENTS_REVIEW_REF_EXPR} = 1 "
                    f"ORDER BY sequence",
                    (pid, pid),
                )
                self.assertTrue(any("MERGE (UNION ALL)" in line for line in union_plan), union_plan)
                assert_indexed_search(union_plan, "idx_events_plan_bad_json")
                assert_indexed_search(union_plan, "idx_events_plan_review_ref")

                cap_plan = _eqp_lines(
                    db,
                    "SELECT COUNT(*) FROM capabilities WHERE epoch=? AND plan_id=? AND role='attempt' AND revoked=0 "
                    "AND valid_until IS NULL AND json_valid(payload) AND json_extract(payload,'$.attempt_id')=? "
                    "AND json_extract(payload,'$.generation')=?",
                    (epoch, pid, "att-1", gen),
                )
                assert_indexed_search(cap_plan, "idx_capabilities_active_attempt")

            f.store.read(check)

    def test_ensure_indexes_upgrades_dirty_v2_store_and_handles_dml_on_corrupt_rows(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "planning.sqlite"
            clock = FakeClock()
            with Store(db_path, clock, host_id="h1") as store:
                def seed_dirty(db: sqlite3.Connection):
                    db.execute(
                        "INSERT INTO plans(plan_id,generation,revision,status,title,ownership_version,created_at,updated_at,payload) "
                        "VALUES('p1','g1',1,'planning','t',1,'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z','{}')"
                    )
                    for idx, bad in enumerate(("{broken", b"\x80\xff\x00", 123, "{}\x00junk", '{"x":' + "9" * 4301 + "}")):
                        db.execute(
                            "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES('p1','note','a','2026-01-01T00:00:00Z',?)",
                            (bad,),
                        )
                        db.execute(
                            "INSERT INTO capabilities(capability_id,epoch,plan_id,role,revoked,valid_until,payload) "
                            "VALUES(?, (SELECT epoch FROM installation WHERE id=1), 'p1', 'attempt', 0, NULL, ?)",
                            (f"cap-dirty-{idx}", bad),
                        )

                store.write(seed_dirty)

            with closing(sqlite3.connect(db_path)) as raw:
                for name in self.NEW_INDEXES:
                    raw.execute(f"DROP INDEX IF EXISTS {name}")
                raw.commit()
                raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            with Store(db_path, clock, host_id="h1") as upgraded:
                def verify(db: sqlite3.Connection):
                    existing = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                    for name in self.NEW_INDEXES:
                        self.assertIn(name, existing)
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                    self.assertEqual(schema.ensure_indexes(db), ())
                    # Updating and deleting corrupt rows must remain safe under the expression indexes.
                    db.execute("UPDATE events SET payload = '{still-broken' WHERE plan_id = 'p1' AND sequence = 1")
                    db.execute("DELETE FROM capabilities WHERE capability_id = 'cap-dirty-0'")
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

                upgraded.write(verify)


class TestReviewProvenanceFailClosedParity(unittest.TestCase):
    def _seed_submitted_with_review(self, f, *, extra_steps=()):
        p = f.create(steps=(step("a", review_required=True), *extra_steps))
        pid = p.current_metadata.plan_id
        a = f.assign(p, "a")
        active = f.start(p, a)
        cp = checkpoint()
        f.submit(p, active, cp)
        rev = f.service.execute(f.command("record_review", {"step_id": "a", "review": Review(
            "reviewer-1", cp.artifact, "passed", (), cp.evidence, None,
        )}, receipt=p))
        return p, pid, active, cp, rev.committed["review_id"]

    def _seed_invalidated_and_revalidated_base(self, f):
        p = f.create(steps=(step("a", review_required=True), step("b", ("a",))))
        pid = p.current_metadata.plan_id
        res = seed_accepted_result(
            f, pid, "a", ArtifactRef("observation", "obs-a", "v1", None, "Accepted observation"),
        )
        ev = (Evidence("inv", res.artifact, None, "check-a", "passed", (), ()),)
        inv = f.service.execute(f.command("invalidate_result", {
            "step_id": "a", "result_version": res.result_version, "reason": "re-verify", "evidence": ev,
        }, receipt=p)).committed["invalidation_id"]
        inv_seq = f.store.read(lambda db: db.execute(
            "SELECT MAX(sequence) FROM events WHERE plan_id=? AND kind='invalidate_result'", (pid,)
        ).fetchone()[0])
        return p, pid, res, ev, inv, inv_seq

    def test_selected_review_and_invalidation_review_corrupt_payloads_before_and_after(self):
        bad_payloads = (
            ("malformed_json", "{broken-json"),
            ("non_object_array", "[1,2]"),
            ("non_object_int", "123"),
            ("non_object_null", "null"),
            ("non_text_int", 42),
            ("non_text_float", 3.14),
            ("non_text_bad_blob", b"\xff\xfe"),
            ("trailing_nul", "{}\x00junk"),
            ("embedded_nul", '{"a":"\x00","b":1}'),
            ("huge_int_4301", '{"n":' + "9" * 4301 + "}"),
        )
        for position in ("before", "after"):
            for label, bad_payload in bad_payloads:
                with self.subTest(position=position, label=label), make_service() as f:
                    p = f.create(steps=(step("a", review_required=True),))
                    pid = p.current_metadata.plan_id
                    a = f.assign(p, "a")
                    active = f.start(p, a)
                    cp = checkpoint()
                    f.submit(p, active, cp)
                    if position == "before":
                        f.store.write(lambda db, raw=bad_payload: db.execute(
                            "INSERT INTO events(plan_id,kind,actor,published_at,payload) "
                            "VALUES(?,'report_activity','worker-a','2026-01-01T00:00:00Z',?)",
                            (pid, raw),
                        ))
                    f.service.execute(f.command("record_review", {"step_id": "a", "review": Review(
                        "reviewer-1", cp.artifact, "passed", (), cp.evidence, None,
                    )}, receipt=p))
                    if position == "after":
                        f.store.write(lambda db, raw=bad_payload: db.execute(
                            "INSERT INTO events(plan_id,kind,actor,published_at,payload) "
                            "VALUES(?,'report_activity','worker-a','2026-01-01T00:00:00Z',?)",
                            (pid, raw),
                        ))
                    # _selected_review MUST fail closed whether the corrupt event precedes or follows record_review.
                    self.assertFalse(f.store.read(lambda db: reviews.review_satisfied(
                        db, pid, "a", active.committed["attempt_id"], "v1", cp.artifact)))
                    with self.assertRaises(DomainError) as ctx:
                        f.accept(p, active, cp)
                    self.assertEqual(ctx.exception.code, "invalid")

                    # invalidation_review_satisfied ignores unrelated corrupt events (matching main's try/except).
                    self.assertTrue(f.store.read(lambda db: checkpoints.invalidation_review_satisfied(
                        db, pid, "a", active.committed["attempt_id"], "v1", cp.artifact, None)))

    def test_valid_blob_escaped_unicode_duplicate_key_and_cross_kind_mentions(self):
        cases = (
            ("duplicate_key", lambda rid: f'{{"review_id":"other","review_id":"{rid}"}}'),
            ("unicode_escaped_key_r", lambda rid: f'{{"\\u0072eview_id":"{rid}"}}'),
            ("unicode_escaped_key_d", lambda rid: f'{{"review_i\\u0064":"{rid}"}}'),
            ("cross_kind_plain", lambda rid: json.dumps({"review_id": rid, "note": "premature"})),
            ("valid_utf8_blob", lambda rid: json.dumps({"review_id": rid, "note": "premature"}).encode("utf-8")),
        )
        for label, build_premature in cases:
            with self.subTest(label=label):
                # 1) Submission review (_selected_review / accept_step): premature mention blocks later valid record_review.
                with make_service() as f:
                    p = f.create(steps=(step("a", review_required=True),))
                    pid = p.current_metadata.plan_id
                    a = f.assign(p, "a")
                    active = f.start(p, a)
                    cp = checkpoint()
                    f.submit(p, active, cp)
                    rid = f"rev-sub-{label}"

                    def seed_sub(db: sqlite3.Connection):
                        plan = plans._load_plan(db, pid)
                        target = reviews._resolve_review_target(db, plan, "a")
                        db.execute(
                            "INSERT INTO reviews(review_id,plan_id,attempt_id,step_id,reviewer,verdict,findings,evidence,artifact,created_at) "
                            "VALUES(?,?,?,?,?,'passed','[]',?,?,?)",
                            (rid, pid, active.committed["attempt_id"], "a", "reviewer-1",
                             json.dumps(plans.to_jsonable(cp.evidence)),
                             json.dumps(plans.to_jsonable(cp.artifact)), f.clock().isoformat()),
                        )
                        db.execute(
                            "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'generic_note','owner',?,?)",
                            (pid, f.clock().isoformat(), build_premature(rid)),
                        )
                        plans._insert_event(
                            db, pid, None, "record_review", "owner", f.clock().isoformat(),
                            {**reviews._links(target), "review_id": rid, "reviewer": "reviewer-1",
                             "verification_use_id": None, "verdict": "passed"},
                        )

                    f.store.write(seed_sub)
                    self.assertFalse(f.store.read(lambda db: reviews.review_satisfied(
                        db, pid, "a", active.committed["attempt_id"], "v1", cp.artifact)))

                # 2) Post-invalidation review (invalidation_review_satisfied AND batched _validate_bindings):
                with make_service() as f:
                    p, pid, res, ev, inv, inv_seq = self._seed_invalidated_and_revalidated_base(f)
                    rid = f"rev-inv-{label}"
                    # Insert premature mention BEFORE inv_seq (actually even right after inv_seq with bad/missing links
                    # or before inv_seq; put before inv_seq so first-seen sequence <= inv_seq!)
                    def seed_inv(db: sqlite3.Connection):
                        plan = plans._load_plan(db, pid)
                        target = reviews._resolve_review_target(db, plan, "a")
                        db.execute(
                            "INSERT INTO reviews(review_id,plan_id,attempt_id,step_id,reviewer,verdict,findings,evidence,artifact,created_at) "
                            "VALUES(?,?,?,?,?,'passed','[]',?,?,?)",
                            (rid, pid, res.attempt_id, "a", "reviewer-2",
                             json.dumps(plans.to_jsonable(ev)),
                             json.dumps(plans.to_jsonable(res.artifact)), f.clock().isoformat()),
                        )
                        # Insert premature mention BEFORE the valid record_review with contradictory attempt_id
                        # (for duplicate_key/unicode/blob without attempt_id, put sequence < inv_seq by invalidating after?
                        # Here we simply add a second invalidation AFTER the premature mention!)
                        db.execute(
                            "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'generic_note','owner',?,?)",
                            (pid, f.clock().isoformat(), build_premature(rid)),
                        )

                    f.store.write(seed_inv)
                    inv2 = f.service.execute(f.command("invalidate_result", {
                        "step_id": "a", "result_version": res.result_version, "reason": "second inv", "evidence": ev,
                    }, receipt=p)).committed["invalidation_id"]
                    inv2_seq = f.store.read(lambda db: db.execute(
                        "SELECT MAX(sequence) FROM events WHERE plan_id=? AND kind='invalidate_result'", (pid,)
                    ).fetchone()[0])

                    def seed_late_record_review(db: sqlite3.Connection):
                        plan = plans._load_plan(db, pid)
                        target = reviews._resolve_review_target(db, plan, "a")
                        plans._insert_event(
                            db, pid, None, "record_review", "owner", f.clock().isoformat(),
                            {**reviews._links(target), "review_id": rid, "reviewer": "reviewer-2",
                             "verification_use_id": None, "verdict": "passed"},
                        )

                    f.store.write(seed_late_record_review)
                    self.assertFalse(f.store.read(lambda db: checkpoints.invalidation_review_satisfied(
                        db, pid, "a", res.attempt_id, "v1", res.artifact, inv2_seq)))

                    # Even if resolve_invalidation events are forged, batched _validate_bindings must fail closed (held)!
                    def seed_resolutions_and_check(db: sqlite3.Connection):
                        plan = plans._load_plan(db, pid)
                        for iid in (inv, inv2):
                            plans._insert_event(db, pid, None, "resolve_invalidation", "owner", f.clock().isoformat(), {
                                "invalidation_id": iid, "affected_step_id": "a", "disposition": "revalidated",
                                "corrected_result_version": res.result_version, "evidence": plans.to_jsonable(ev),
                            })
                        b_step = next(s for s in plan.steps if s.step_id == "b")
                        binding = Availability("a", res.result_version, "observation", "base-1", None, ev[0])
                        exec_ctx = dataclasses.replace(context(None, writes=False), checked_base="base-1")
                        batched = _capture_outcome(lambda: attempts._validate_bindings(db, plan, b_step.definition, exec_ctx, (binding,)))
                        ref = _capture_outcome(lambda: _reference_validate_single(db, plan, b_step.definition, exec_ctx, binding))
                        self.assertEqual(batched, ref)
                        self.assertEqual(batched[0], "error")
                        self.assertEqual(batched[1], "held")

                    f.store.write(seed_resolutions_and_check)

    def test_unicode_escaped_and_large_over_4300b_valid_review_events_are_accepted(self):
        with make_service() as f:
            p = f.create(steps=(step("a", review_required=True),))
            pid = p.current_metadata.plan_id
            a = f.assign(p, "a")
            active = f.start(p, a)
            cp = checkpoint()
            f.submit(p, active, cp)
            rid = "rev-escaped-large"

            def seed_escaped_large(db: sqlite3.Connection):
                plan = plans._load_plan(db, pid)
                target = reviews._resolve_review_target(db, plan, "a")
                db.execute(
                    "INSERT INTO reviews(review_id,plan_id,attempt_id,step_id,reviewer,verdict,findings,evidence,artifact,created_at) "
                    "VALUES(?,?,?,?,?,'passed','[]',?,?,?)",
                    (rid, pid, active.committed["attempt_id"], "a", "reviewer-1",
                     json.dumps(plans.to_jsonable(cp.evidence)),
                     json.dumps(plans.to_jsonable(cp.artifact)), f.clock().isoformat()),
                )
                payload_dict = {
                    **reviews._links(target),
                    "reviewer": "reviewer-1",
                    "verification_use_id": None,
                    "verdict": "passed",
                    "padding": "p" * 5000,  # >= 4300 bytes -> matches BOTH bad_json and review_ref!
                }
                raw = json.dumps(payload_dict, sort_keys=True)
                # Inject \u-escaped review_id key so literal 'review_id' is absent from the JSON text.
                raw = '{"\\u0072eview_id":"' + rid + '",' + raw[1:]
                self.assertNotIn("review_id", raw)
                self.assertGreaterEqual(len(raw.encode("utf-8")), schema.EVENTS_BAD_JSON_BYTE_LIMIT)
                db.execute(
                    "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'record_review','owner',?,?)",
                    (pid, f.clock().isoformat(), raw),
                )

            f.store.write(seed_escaped_large)
            self.assertTrue(f.store.read(lambda db: reviews.review_satisfied(
                db, pid, "a", active.committed["attempt_id"], "v1", cp.artifact)))
            self.assertTrue(f.store.read(lambda db: checkpoints.invalidation_review_satisfied(
                db, pid, "a", active.committed["attempt_id"], "v1", cp.artifact, None)))

    def test_int_max_str_digits_parity_default_lowered_and_unlimited(self):
        old_limit = sys.get_int_max_str_digits()
        try:
            # 1) Default 4300: 4301-digit integer fails closed in _selected_review; 4300-digit integer passes.
            sys.set_int_max_str_digits(4300)
            with make_service() as f:
                _, pid, active, cp, _ = self._seed_submitted_with_review(f)
                f.store.write(lambda db: db.execute(
                    "INSERT INTO events(plan_id,kind,actor,published_at,payload) "
                    "VALUES(?,'report_activity','worker-a','2026-01-01T00:00:00Z',?)",
                    (pid, '{"n":' + "9" * 4300 + "}"),
                ))
                self.assertTrue(f.store.read(lambda db: reviews.review_satisfied(
                    db, pid, "a", active.committed["attempt_id"], "v1", cp.artifact)))
                f.store.write(lambda db: db.execute(
                    "INSERT INTO events(plan_id,kind,actor,published_at,payload) "
                    "VALUES(?,'report_activity','worker-a','2026-01-01T00:00:00Z',?)",
                    (pid, '{"n":' + "9" * 4301 + "}"),
                ))
                self.assertFalse(f.store.read(lambda db: reviews.review_satisfied(
                    db, pid, "a", active.committed["attempt_id"], "v1", cp.artifact)))

                # Under unlimited (0), the exact same 4301-digit integer parses cleanly in Python -> succeeds!
                sys.set_int_max_str_digits(0)
                self.assertTrue(f.store.read(lambda db: reviews.review_satisfied(
                    db, pid, "a", active.committed["attempt_id"], "v1", cp.artifact)))

            # 2) Lowered 640: a 650-digit integer inside a < 4300B payload triggers full-scan fallback & fails closed!
            sys.set_int_max_str_digits(640)
            with make_service() as f:
                _, pid, active, cp, _ = self._seed_submitted_with_review(f)
                small_big_int = '{"n":' + "9" * 650 + "}"
                self.assertLess(len(small_big_int), schema.EVENTS_BAD_JSON_BYTE_LIMIT)
                f.store.write(lambda db: db.execute(
                    "INSERT INTO events(plan_id,kind,actor,published_at,payload) "
                    "VALUES(?,'report_activity','worker-a','2026-01-01T00:00:00Z',?)",
                    (pid, small_big_int),
                ))
                self.assertFalse(f.store.read(lambda db: reviews.review_satisfied(
                    db, pid, "a", active.committed["attempt_id"], "v1", cp.artifact)))

                # Also verify invalidation_review_satisfied rejects a 650-digit-int review event under limit=640.
            with make_service() as f2:
                p2, pid2, res2, ev2, _, inv_seq2 = self._seed_invalidated_and_revalidated_base(f2)
                rid = "rev-650-digits"

                def seed_650_review(db: sqlite3.Connection):
                    plan = plans._load_plan(db, pid2)
                    target = reviews._resolve_review_target(db, plan, "a")
                    db.execute(
                        "INSERT INTO reviews(review_id,plan_id,attempt_id,step_id,reviewer,verdict,findings,evidence,artifact,created_at) "
                        "VALUES(?,?,?,?,?,'passed','[]',?,?,?)",
                        (rid, pid2, res2.attempt_id, "a", "reviewer-2",
                         json.dumps(plans.to_jsonable(ev2)),
                         json.dumps(plans.to_jsonable(res2.artifact)), f2.clock().isoformat()),
                    )
                    base_raw = json.dumps({
                        **reviews._links(target), "review_id": rid, "reviewer": "reviewer-2",
                        "verification_use_id": None, "verdict": "passed",
                    }, sort_keys=True)
                    raw_with_650 = '{"big":' + "9" * 650 + "," + base_raw[1:]
                    self.assertLess(len(raw_with_650), schema.EVENTS_BAD_JSON_BYTE_LIMIT)
                    db.execute(
                        "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'record_review','owner',?,?)",
                        (pid2, f2.clock().isoformat(), raw_with_650),
                    )

                f2.store.write(seed_650_review)
                self.assertFalse(f2.store.read(lambda db: checkpoints.invalidation_review_satisfied(
                    db, pid2, "a", res2.attempt_id, "v1", res2.artifact, inv_seq2)))
                sys.set_int_max_str_digits(0)
                self.assertTrue(f2.store.read(lambda db: checkpoints.invalidation_review_satisfied(
                    db, pid2, "a", res2.attempt_id, "v1", res2.artifact, inv_seq2)))
        finally:
            sys.set_int_max_str_digits(old_limit)

    def test_unindexed_in_memory_table_compatibility(self):
        cp = checkpoint()
        art = cp.artifact
        defn = {"step_id": "a", "definition_version": "v1"}
        with closing(sqlite3.connect(":memory:")) as db:
            # Bare tables with ZERO secondary indexes!
            db.execute(
                "CREATE TABLE attempts(plan_id TEXT, attempt_id TEXT, step_id TEXT, assignee TEXT, "
                "state TEXT, version INTEGER, definition_version TEXT, started_at TEXT, payload TEXT)"
            )
            db.execute(
                "CREATE TABLE reviews(review_id TEXT, plan_id TEXT, step_id TEXT, attempt_id TEXT, "
                "reviewer TEXT, verdict TEXT, artifact TEXT, evidence TEXT)"
            )
            db.execute("CREATE TABLE events(sequence INTEGER PRIMARY KEY, plan_id TEXT, kind TEXT, payload TEXT)")
            db.execute(
                "INSERT INTO attempts VALUES('p1','att1','a','worker-a','accepted',2,'v1','ts',?)",
                (json.dumps({"definition": defn, "result_version": "rv1"}),),
            )
            db.execute(
                "INSERT INTO reviews VALUES('rev1','p1','a','att1','reviewer-1','passed',?,?)",
                (json.dumps(plans.to_jsonable(art)), json.dumps(plans.to_jsonable(cp.evidence))),
            )
            # Mix normal events, corrupt events, and the review event.
            db.execute("INSERT INTO events VALUES(1,'p1','report_activity','{\"ok\":true}')")
            db.execute("INSERT INTO events VALUES(2,'p1','report_activity','{bad-json')")
            db.execute(
                "INSERT INTO events VALUES(5,'p1','record_review',?)",
                (json.dumps({"review_id": "rev1", "step_id": "a", "attempt_id": "att1",
                             "result_version": "rv1", "definition_version": "v1",
                             "definition": defn, "artifact": plans.to_jsonable(art)}),),
            )
            db.execute("INSERT INTO events VALUES(7,'p1','report_activity','[1,2]')")

            yielded = list(attempts._iter_review_provenance_events(db, "p1"))
            self.assertEqual([seq for seq, _ in yielded], [2, 5, 7])
            self.assertTrue(checkpoints.invalidation_review_satisfied(db, "p1", "a", "att1", "v1", art, 3))
            self.assertFalse(checkpoints.invalidation_review_satisfied(db, "p1", "a", "att1", "v1", art, 5))

    def test_corrupt_utf8_stored_as_text_before_and_after_review_fails_closed(self):
        # Regression for Round 1 High finding: CAST(X'7B2278223A22FF227D' AS TEXT) passes
        # SQLite json_valid=1 and integrity_check=ok, so idx_events_plan_bad_json must still
        # include it via GLOB '*[^ -~]*' and fail closed identically to base.
        for position in ("before", "after"):
            with self.subTest(position=position), make_service() as f:
                p = f.create(steps=(step("a", review_required=True),))
                pid = p.current_metadata.plan_id
                a = f.assign(p, "a")
                active = f.start(p, a)
                cp = checkpoint()
                f.submit(p, active, cp)
                if position == "before":
                    f.store.write(lambda db: db.execute(
                        "INSERT INTO events(plan_id,kind,actor,published_at,payload) "
                        "VALUES(?,'report_activity','worker-a','2026-01-01T00:00:00Z',CAST(X'7B2278223A22FF227D' AS TEXT))",
                        (pid,),
                    ))
                f.service.execute(f.command("record_review", {"step_id": "a", "review": Review(
                    "reviewer-1", cp.artifact, "passed", (), cp.evidence, None,
                )}, receipt=p))
                if position == "after":
                    f.store.write(lambda db: db.execute(
                        "INSERT INTO events(plan_id,kind,actor,published_at,payload) "
                        "VALUES(?,'report_activity','worker-a','2026-01-01T00:00:00Z',CAST(X'7B2278223A22FF227D' AS TEXT))",
                        (pid,),
                    ))
                self.assertEqual(f.store.read(lambda db: db.execute("PRAGMA integrity_check").fetchall()), [("ok",)])
                with self.assertRaises(sqlite3.OperationalError):
                    f.store.read(lambda db: reviews._selected_review(
                        db, reviews._resolve_review_target(db, plans._load_plan(db, pid), "a")
                    ))
                with self.assertRaises(sqlite3.OperationalError):
                    f.accept(p, active, cp)
                # Step must remain in-progress (acceptance was never committed).
                state = f.store.read(lambda db: db.execute(
                    "SELECT state FROM steps WHERE plan_id=? AND step_id='a'", (pid,)
                ).fetchone()[0])
                self.assertEqual(state, "in-progress")

    def test_corrupt_utf8_after_valid_post_invalidation_review_binds_lazily(self):
        # Regression for Round 1 Medium finding #2: UNION ALL MERGE must NOT prefetch/decode
        # a later corrupt UTF-8 TEXT event once the earlier valid post-invalidation review
        # satisfies _ensure_review_provenance.
        with make_service() as f:
            p, pid, res, ev, inv, _ = self._seed_invalidated_and_revalidated_base(f)
            f.service.execute(f.command("record_review", {
                "step_id": "a",
                "review": Review("reviewer-2", res.artifact, "passed", (), ev, None),
            }, receipt=p))
            f.service.execute(f.command("resolve_invalidation", {
                "invalidation_id": inv, "affected_step_id": "a", "disposition": "revalidated",
                "corrective_step_id": None, "corrected_result_version": res.result_version,
                "evidence": ev, "reason": "revalidated",
            }, receipt=p))
            f.store.write(lambda db: db.execute(
                "UPDATE holds SET active=0 WHERE plan_id=? AND json_extract(reason, '$.step_id')='b'", (pid,)
            ))
            consumer_assign = f.assign(p, "b")
            # Append unrelated corrupt UTF-8 TEXT event AFTER the valid post-invalidation review and resolution.
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,published_at,payload) "
                "VALUES(?,'report_activity','worker-x','2026-01-01T00:00:00Z',CAST(X'FF' AS TEXT))",
                (pid,),
            ))
            binding = Availability("a", res.result_version, "observation", "final-base", None, ev[0])
            # Direct parity check against sequential oracle AND full E2E bind_availability + start_step!
            def verify_parity(db: sqlite3.Connection):
                plan = plans._load_plan(db, pid)
                b_step = next(s for s in plan.steps if s.step_id == "b")
                exec_ctx = dataclasses.replace(context(None, writes=False), checked_base="final-base")
                _reference_validate_single(db, plan, b_step.definition, exec_ctx, binding)
                attempts._validate_bindings(db, plan, b_step.definition, exec_ctx, (binding,))

            f.store.read(verify_parity)
            bound = f.service.execute(f.command("bind_availability", {
                "bindings": (binding,), "checked_base": "final-base",
            }, receipt=p, attempt=consumer_assign))
            start_cmd = dataclasses.replace(
                f.command("start_step", {
                    "origin_worker": "worker-a", "relay": None, "observed_activity": "started lazily",
                }, receipt=p, attempt=consumer_assign),
                actor="worker-a",
                expected_revision=None,
                ownership_version=None,
                attempt_version=bound.committed["version"],
            )
            started = f.service.execute(start_cmd)
            self.assertEqual(started.committed["step_id"], "b")


class TestBatchedBindingsParityAndQueryBudget(unittest.TestCase):
    def test_batched_50_prereqs_10_revalidated_query_budget_and_e2e_execution(self):
        prereq_ids = tuple(f"p{i:02d}" for i in range(50))
        with make_service() as f:
            p = f.create(steps=tuple(step(sid, review_required=True) for sid in prereq_ids)
                         + (step("consumer", dependencies=prereq_ids),))
            pid = p.current_metadata.plan_id
            seeded = {}
            for i, sid in enumerate(prereq_ids):
                art = ArtifactRef("observation", f"art-{sid}", f"v1-{i}", None, f"Output {sid}")
                seeded[sid] = seed_accepted_result(f, pid, sid, art)

            inv_ids = {}
            for sid in prereq_ids[:10]:
                res = seeded[sid]
                ev = (Evidence("inv", res.artifact, None, f"check-{sid}", "passed", (), ()),)
                inv_ids[sid] = f.service.execute(f.command("invalidate_result", {
                    "step_id": sid, "result_version": res.result_version, "reason": "recheck", "evidence": ev,
                }, receipt=p)).committed["invalidation_id"]

            # Seed 2,000 heartbeats between invalidation and post-invalidation reviews.
            ts = f.clock().isoformat()
            hb = json.dumps({"attempt_id": "hb", "observed_activity": "tick"})
            f.store.write(lambda db: db.executemany(
                "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'report_activity','w',?,?)",
                [(pid, ts, hb)] * 2000,
            ))

            for sid in prereq_ids[:10]:
                res = seeded[sid]
                ev = (Evidence("recheck", res.artifact, None, f"recheck-{sid}", "passed", (), ()),)
                f.service.execute(f.command("record_review", {
                    "step_id": sid,
                    "review": Review(f"rev2-{sid}", res.artifact, "passed", (), ev, None),
                }, receipt=p))
                f.service.execute(f.command("resolve_invalidation", {
                    "invalidation_id": inv_ids[sid], "affected_step_id": sid, "disposition": "revalidated",
                    "corrective_step_id": None, "corrected_result_version": res.result_version,
                    "evidence": ev, "reason": "reval",
                }, receipt=p))
            f.store.write(lambda db: db.execute(
                "UPDATE holds SET active=0 WHERE plan_id=? AND json_extract(reason, '$.step_id')='consumer'", (pid,)
            ))

            assigned = f.assign(p, "consumer")
            bindings = tuple(
                Availability(
                    sid, seeded[sid].result_version, "observation", "final-base", None,
                    Evidence("ok", seeded[sid].artifact, None, f"avail-{sid}", "passed", (), ()),
                )
                for sid in prereq_ids
            )

            # Verify SQL statement budget inside _validate_bindings (~10 queries, <= 12).
            def check_budget(db: sqlite3.Connection):
                plan = plans._load_plan(db, pid)
                cstep = next(s for s in plan.steps if s.step_id == "consumer")
                row = attempts._attempt_row(db, pid, assigned.committed["attempt_id"])
                ctx = attempts._to_execution_context(attempts._object(row[7], "att")["context"])
                prepared = dataclasses.replace(ctx, checked_base="final-base")
                sql_log: list[str] = []
                db.set_trace_callback(sql_log.append)
                try:
                    attempts._validate_bindings(db, plan, cstep.definition, prepared, bindings)
                finally:
                    db.set_trace_callback(None)
                self.assertLessEqual(len(sql_log), 12, f"Expected <=12 SQL queries, got {len(sql_log)}: {sql_log}")

            f.store.read(check_budget)

            # Full E2E bind_availability + start_step.
            bound = f.service.execute(f.command("bind_availability", {
                "bindings": bindings, "checked_base": "final-base",
            }, receipt=p, attempt=assigned))
            start_cmd = dataclasses.replace(
                f.command("start_step", {
                    "origin_worker": "worker-a", "relay": None, "observed_activity": "started",
                }, receipt=p, attempt=assigned),
                actor="worker-a",
                expected_revision=None,
                ownership_version=None,
                attempt_version=bound.committed["version"],
            )
            started = f.service.execute(start_cmd)
            self.assertEqual(started.committed["step_id"], "consumer")

    def test_batched_vs_single_error_parity_across_failure_modes_and_ordering(self):
        with make_service() as f:
            p = f.create(steps=(
                step("p0", review_required=True),
                step("p1", review_required=True),
                step("p2", review_required=False),
                step("consumer", dependencies=("p0", "p1", "p2")),
            ))
            pid = p.current_metadata.plan_id
            r0 = seed_accepted_result(f, pid, "p0", ArtifactRef("code", "p0.py", "v1", "sha-p0", "p0 out"))
            r1 = seed_accepted_result(f, pid, "p1", ArtifactRef("observation", "p1.txt", "v1", None, "p1 out"))
            r2 = seed_accepted_result(f, pid, "p2", ArtifactRef("observation", "p2.txt", "v1", None, "p2 out"))

            ws_id = f.register(workspace("/tmp/ws-parity", 901), p)
            other_ws = f.register(workspace("/tmp/ws-other", 902), p)

            def mk_binding(res, *, method="observation", base="base-1", ws=None, digest=None,
                           summary="ok", check="chk", blockers=(), result="passed", prereq=None, rv=None):
                return Availability(
                    res.step_id if prereq is None else prereq,
                    res.result_version if rv is None else rv,
                    method,
                    base,
                    digest,
                    Evidence(summary, res.artifact, ws, check, result, (), blockers),
                )

            good_tuple = (
                mk_binding(r0, method="ancestor", ws=ws_id),
                mk_binding(r1, method="observation", ws=ws_id),
                mk_binding(r2, method="observation", ws=ws_id),
            )
            exec_ctx = dataclasses.replace(context(ws_id, writes=False), checked_base="base-1")

            def assert_exact_parity(bindings, *, expect_ok=False, expect_code=None):
                def run(db: sqlite3.Connection):
                    plan = plans._load_plan(db, pid)
                    cstep = next(s for s in plan.steps if s.step_id == "consumer")
                    batched = _capture_outcome(
                        lambda: attempts._validate_bindings(db, plan, cstep.definition, exec_ctx, bindings)
                    )
                    sequential = _capture_outcome(
                        lambda: [_reference_validate_single(db, plan, cstep.definition, exec_ctx, b) for b in bindings]
                    )
                    self.assertEqual(batched, sequential)
                    if expect_ok:
                        self.assertEqual(batched[0], "ok")
                    if expect_code is not None:
                        self.assertEqual(batched[0], "error")
                        self.assertEqual(batched[1], expect_code)
                f.store.read(run)

            # 1) All valid (with shared workspace_id resolved & cached).
            assert_exact_parity(good_tuple, expect_ok=True)
            # Single _validate_binding compatibility.
            f.store.read(lambda db: attempts._validate_binding(
                db, plans._load_plan(db, pid),
                next(s for s in plans._load_plan(db, pid).steps if s.step_id == "consumer").definition,
                exec_ctx, good_tuple[0],
            ))

            # 2) Pure-Python header, workspace, evidence, and method errors.
            assert_exact_parity((mk_binding(r0, method="ancestor", base="wrong"), good_tuple[1]), expect_code="invalid")
            assert_exact_parity((good_tuple[0], mk_binding(r1, ws=other_ws)), expect_code="invalid")
            assert_exact_parity((good_tuple[0], mk_binding(r1, blockers=("blocked",))), expect_code="invalid")
            assert_exact_parity((mk_binding(r0, method="observation"),), expect_code="invalid")
            assert_exact_parity((mk_binding(r0, method="equivalent", digest="sha-p0"),), expect_ok=True)
            assert_exact_parity((mk_binding(r0, method="equivalent", digest="wrong-digest"),), expect_code="invalid")
            assert_exact_parity((mk_binding(r0, method="ancestor", rv="nonexistent-rv"),), expect_code="invalid")

            # 3) Ordering precedence: p1 has corrupt accepted attempt JSON, while p0 has bad checked_base or missing checkpoint.
            orig_p1_payload = f.store.read(lambda db: db.execute(
                "SELECT payload FROM attempts WHERE plan_id=? AND attempt_id=?", (pid, r1.attempt_id)
            ).fetchone()[0])
            try:
                f.store.write(lambda db: db.execute(
                    "UPDATE attempts SET payload='{corrupt' WHERE plan_id=? AND attempt_id=?", (pid, r1.attempt_id)
                ))
                # p0 valid -> reaches p1 -> raises "The accepted attempt is malformed"
                assert_exact_parity(good_tuple, expect_code="invalid")
                # p0 bad base -> p0 fails BEFORE p1's corrupt attempt JSON!
                assert_exact_parity((mk_binding(r0, method="ancestor", base="wrong"), good_tuple[1]), expect_code="invalid")
                # p0 bad workspace -> p0 fails post-output check BEFORE p1's corrupt attempt JSON!
                assert_exact_parity((mk_binding(r0, method="ancestor", ws=other_ws), good_tuple[1]), expect_code="invalid")
            finally:
                f.store.write(lambda db: db.execute(
                    "UPDATE attempts SET payload=? WHERE plan_id=? AND attempt_id=?", (orig_p1_payload, pid, r1.attempt_id)
                ))

            # 4) Invalidation + resolution ordering with a corrupt resolve_invalidation BETWEEN p1's inv and p0's inv!
            #    p1 invalidated at seq A, placeholder resolve_invalidation at seq B, p0 invalidated at seq C.
            #    - When seq B is corrupted and validating (p0, p1): p0 is unresolved -> raises p0's 'held' (NOT seq B's 'invalid'!).
            #    - When p0 is revalidated + reviewed and seq B is corrupted: p0 passes -> reaches p1 -> hits seq B -> raises 'invalid'!
            ev1 = (Evidence("inv1", r1.artifact, None, "chk1", "passed", (), ()),)
            f.service.execute(f.command("invalidate_result", {
                "step_id": "p1", "result_version": r1.result_version, "reason": "inv p1", "evidence": ev1,
            }, receipt=p))
            mid_seq = f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,published_at,payload) "
                "VALUES(?,'resolve_invalidation','owner','2026-01-01T00:00:00Z','{}')",
                (pid,),
            ).lastrowid)
            ev0 = (Evidence("inv0", r0.artifact, None, "chk0", "passed", (), ()),)
            inv0 = f.service.execute(f.command("invalidate_result", {
                "step_id": "p0", "result_version": r0.result_version, "reason": "inv p0", "evidence": ev0,
            }, receipt=p)).committed["invalidation_id"]

            # Corrupt seq B: p0 is unresolved -> must raise 'held' on p0, NOT 'invalid' from seq B!
            f.store.write(lambda db: db.execute(
                "UPDATE events SET payload='{corrupt-resolution' WHERE sequence=?", (mid_seq,)
            ))
            assert_exact_parity((good_tuple[0], good_tuple[1]), expect_code="held")

            # Temporarily restore seq B to execute service commands revalidating p0, then re-corrupt seq B!
            f.store.write(lambda db: db.execute("UPDATE events SET payload='{}' WHERE sequence=?", (mid_seq,)))
            f.service.execute(f.command("record_review", {
                "step_id": "p0", "review": Review("rev-p0-post", r0.artifact, "passed", (), ev0, None),
            }, receipt=p))
            f.service.execute(f.command("resolve_invalidation", {
                "invalidation_id": inv0, "affected_step_id": "p0", "disposition": "revalidated",
                "corrective_step_id": None, "corrected_result_version": r0.result_version,
                "evidence": ev0, "reason": "reval p0",
            }, receipt=p))
            f.store.write(lambda db: db.execute(
                "UPDATE events SET payload='{corrupt-resolution' WHERE sequence=?", (mid_seq,)
            ))
            assert_exact_parity((good_tuple[0],), expect_ok=True)
            assert_exact_parity((good_tuple[0], good_tuple[1]), expect_code="invalid")
            f.store.write(lambda db: db.execute("UPDATE events SET payload='{}' WHERE sequence=?", (mid_seq,)))

            # 5) _worker_progress (start_step) error precedence:
            #    Clear holds so consumer can be assigned, bind p0 only (leave p1 missing),
            #    then invalidate p0 again: p0's 'held' MUST win over p1's missing-binding 'invalid'!
            f.store.write(lambda db: db.execute("UPDATE holds SET active=0 WHERE plan_id=?", (pid,)))
            consumer_assign = f.assign(p, "consumer")
            bound_p0 = f.service.execute(f.command("bind_availability", {
                "bindings": (mk_binding(r0, method="ancestor", base="final-base"),),
                "checked_base": "final-base",
            }, receipt=p, attempt=consumer_assign))
            # Invalidate p0 and clear holds so _require_start_scope passes and _worker_progress reaches binding validation.
            f.service.execute(f.command("invalidate_result", {
                "step_id": "p0", "result_version": r0.result_version, "reason": "inv p0 again", "evidence": ev0,
            }, receipt=p))
            f.store.write(lambda db: db.execute("UPDATE holds SET active=0 WHERE plan_id=?", (pid,)))

            start_cmd = dataclasses.replace(
                f.command("start_step", {
                    "origin_worker": "worker-a", "relay": None, "observed_activity": "try start",
                }, receipt=p, attempt=consumer_assign),
                actor="worker-a",
                expected_revision=None,
                ownership_version=None,
                attempt_version=bound_p0.committed["version"],
            )
            with self.assertRaises(DomainError) as ctx:
                f.service.execute(start_cmd)
            self.assertEqual(ctx.exception.code, "held")

            # 6) Unhashable JSON fields in an unrelated invalidate_result event must not crash batching,
            #    and a malformed invalidate_result event must NOT mask earlier _accepted_history failure on b0,
            #    while failing closed with exact message once b0 reaches _require_valid_result.
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,published_at,payload) "
                "VALUES(?,'invalidate_result','owner','2026-01-01T00:00:00Z',?)",
                (pid, json.dumps({"producer_step_id": ["unhashable"], "result_version": {"bad": 1}})),
            ))
            assert_exact_parity((good_tuple[2],), expect_ok=True)
            f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,published_at,payload) "
                "VALUES(?,'invalidate_result','owner','2026-01-01T00:00:00Z','{corrupt-inv')",
                (pid,),
            ))
            assert_exact_parity((mk_binding(r0, method="ancestor", rv="nonexistent-rv"), good_tuple[1]), expect_code="invalid")
            assert_exact_parity((good_tuple[0],), expect_code="invalid")

    def test_batch_prefetch_does_not_mask_earlier_prerequisite_errors(self):
        # Regression for Round 1 Medium finding #3:
        # 1) Prereq A fails (nonexistent result_version) while Prereq B has corrupt UTF-8 in attempts.payload.
        # 2) Prereq A fails (invalid availability method) while Prereq B has accepted_sequence = 2**63 (OverflowError).
        # 3) Prereq A is unresolved (held) while Prereq B has an earlier invalidation followed by corrupt UTF-8 resolve_invalidation.
        with make_service() as f:
            p = f.create(steps=(
                step("p0", review_required=True),
                step("p1", review_required=True),
                step("consumer", dependencies=("p0", "p1")),
            ))
            pid = p.current_metadata.plan_id
            r0 = seed_accepted_result(f, pid, "p0", ArtifactRef("code", "p0.py", "v1", "sha-p0", "p0 out"))
            r1 = seed_accepted_result(f, pid, "p1", ArtifactRef("observation", "p1.txt", "v1", None, "p1 out"))
            consumer_assign = f.assign(p, "consumer")

            def mk_binding(res, *, method="observation", rv=None, base="final-base"):
                return Availability(
                    res.step_id,
                    res.result_version if rv is None else rv,
                    method,
                    base,
                    None,
                    Evidence("ok", res.artifact, None, f"chk-{res.step_id}", "passed", (), ()),
                )

            good_0 = mk_binding(r0, method="ancestor")
            good_1 = mk_binding(r1, method="observation")
            exec_ctx = dataclasses.replace(context(None, writes=False), checked_base="final-base")
            orig_p1_payload = f.store.read(lambda db: db.execute(
                "SELECT payload FROM attempts WHERE plan_id=? AND attempt_id=?", (pid, r1.attempt_id)
            ).fetchone()[0])

            # Case 1: Prereq A nonexistent RV + Prereq B corrupt UTF-8 attempts.payload.
            bad_rv_0 = mk_binding(r0, method="ancestor", rv="nonexistent-rv")
            bad_rv_cmd = f.command("bind_availability", {
                "bindings": (bad_rv_0, good_1), "checked_base": "final-base",
            }, receipt=p, attempt=consumer_assign)
            try:
                f.store.write(lambda db: db.execute(
                    "UPDATE attempts SET payload=CAST(X'7B2278223A22FF227D' AS TEXT) WHERE plan_id=? AND attempt_id=?",
                    (pid, r1.attempt_id),
                ))

                def check_case1(db: sqlite3.Connection):
                    plan = plans._load_plan(db, pid)
                    cstep = next(s for s in plan.steps if s.step_id == "consumer")
                    ref = _capture_outcome(
                        lambda: [_reference_validate_single(db, plan, cstep.definition, exec_ctx, b) for b in (bad_rv_0, good_1)]
                    )
                    batched = _capture_outcome(
                        lambda: attempts._validate_bindings(db, plan, cstep.definition, exec_ctx, (bad_rv_0, good_1))
                    )
                    self.assertEqual(batched, ref)
                    self.assertEqual(batched, ("error", "invalid", "The exact accepted output has no unique coherent producer"))
                    # When Prereq A is valid, reaching Prereq B raises the exact OperationalError.
                    with self.assertRaises(sqlite3.OperationalError):
                        attempts._validate_bindings(db, plan, cstep.definition, exec_ctx, (good_0, good_1))

                f.store.read(check_case1)
                with self.assertRaises(DomainError) as ctx:
                    f.service.execute(bad_rv_cmd)
                self.assertEqual(ctx.exception.code, "invalid")
                self.assertEqual(str(ctx.exception), "The exact accepted output has no unique coherent producer")
            finally:
                f.store.write(lambda db: db.execute(
                    "UPDATE attempts SET payload=? WHERE plan_id=? AND attempt_id=?", (orig_p1_payload, pid, r1.attempt_id)
                ))

            # Case 2: Prereq A invalid availability method + Prereq B accepted_sequence = 2**63 (OverflowError).
            try:
                overflow_payload = json.loads(orig_p1_payload)
                overflow_payload["accepted_sequence"] = 9223372036854775808
                f.store.write(lambda db: db.execute(
                    "UPDATE attempts SET payload=? WHERE plan_id=? AND attempt_id=?",
                    (json.dumps(overflow_payload), pid, r1.attempt_id),
                ))
                bad_method_0 = mk_binding(r0, method="observation")  # code artifact cannot use observation

                def check_case2(db: sqlite3.Connection):
                    plan = plans._load_plan(db, pid)
                    cstep = next(s for s in plan.steps if s.step_id == "consumer")
                    ref = _capture_outcome(
                        lambda: [_reference_validate_single(db, plan, cstep.definition, exec_ctx, b) for b in (bad_method_0, good_1)]
                    )
                    batched = _capture_outcome(
                        lambda: attempts._validate_bindings(db, plan, cstep.definition, exec_ctx, (bad_method_0, good_1))
                    )
                    self.assertEqual(batched, ref)
                    self.assertEqual(
                        batched,
                        ("error", "invalid", "Availability method does not attest the exact accepted output at the final base"),
                    )
                    # When Prereq A is valid, reaching Prereq B raises the exact OverflowError.
                    with self.assertRaises(OverflowError):
                        attempts._validate_bindings(db, plan, cstep.definition, exec_ctx, (good_0, good_1))

                f.store.read(check_case2)
                with self.assertRaises(DomainError) as ctx:
                    f.service.execute(f.command("bind_availability", {
                        "bindings": (bad_method_0, good_1), "checked_base": "final-base",
                    }, receipt=p, attempt=consumer_assign))
                self.assertEqual(ctx.exception.code, "invalid")
                self.assertEqual(
                    str(ctx.exception),
                    "Availability method does not attest the exact accepted output at the final base",
                )
            finally:
                f.store.write(lambda db: db.execute(
                    "UPDATE attempts SET payload=? WHERE plan_id=? AND attempt_id=?", (orig_p1_payload, pid, r1.attempt_id)
                ))

            # Case 3: Prereq B invalidated at seq A, corrupt UTF-8 resolve_invalidation at seq B,
            # Prereq A invalidated at seq C (unresolved): validating (A, B) must report A's 'held'!
            ev1 = (Evidence("inv1", r1.artifact, None, "chk1", "passed", (), ()),)
            f.service.execute(f.command("invalidate_result", {
                "step_id": "p1", "result_version": r1.result_version, "reason": "inv p1", "evidence": ev1,
            }, receipt=p))
            mid_seq = f.store.write(lambda db: db.execute(
                "INSERT INTO events(plan_id,kind,actor,published_at,payload) "
                "VALUES(?,'resolve_invalidation','owner','2026-01-01T00:00:00Z','{}')",
                (pid,),
            ).lastrowid)
            ev0 = (Evidence("inv0", r0.artifact, None, "chk0", "passed", (), ()),)
            f.service.execute(f.command("invalidate_result", {
                "step_id": "p0", "result_version": r0.result_version, "reason": "inv p0", "evidence": ev0,
            }, receipt=p))
            f.store.write(lambda db: db.execute(
                "UPDATE events SET payload=CAST(X'FF' AS TEXT) WHERE sequence=?", (mid_seq,)
            ))

            def check_case3(db: sqlite3.Connection):
                plan = plans._load_plan(db, pid)
                cstep = next(s for s in plan.steps if s.step_id == "consumer")
                ref = _capture_outcome(
                    lambda: [_reference_validate_single(db, plan, cstep.definition, exec_ctx, b) for b in (good_0, good_1)]
                )
                batched = _capture_outcome(
                    lambda: attempts._validate_bindings(db, plan, cstep.definition, exec_ctx, (good_0, good_1))
                )
                self.assertEqual(batched, ref)
                self.assertEqual(batched[0], "error")
                self.assertEqual(batched[1], "held")

            f.store.read(check_case3)

    def test_batch_prefetch_never_swallows_sqlite_engine_or_transaction_ending_errors(self):
        # Regression for Round 2 High finding: real SQLite engine errors (e.g. SQLITE_IOERR_READ
        # causing automatic transaction rollback into autocommit mode, or non-UTF-8 OperationalError
        # with sqlite_errorcode set) must propagate immediately without sequential fallback or partial writes.
        with make_service() as f:
            p = f.create(steps=(
                step("p0", review_required=True),
                step("p1", review_required=True),
                step("consumer", dependencies=("p0", "p1")),
            ))
            pid = p.current_metadata.plan_id
            r0 = seed_accepted_result(f, pid, "p0", ArtifactRef("observation", "p0.txt", "v1", None, "p0 out"))
            r1 = seed_accepted_result(f, pid, "p1", ArtifactRef("observation", "p1.txt", "v1", None, "p1 out"))

            # Invalidate + post-review + revalidate p0 so all 4 batch-prefetch catch sites execute
            # (Phase 1 attempts, Phase 3 checkpoints, Phase 4 _ensure_resolutions, Phase 4 _ensure_review_provenance).
            ev0 = (Evidence("recheck", r0.artifact, None, "chk-p0", "passed", (), ()),)
            inv0 = f.service.execute(f.command("invalidate_result", {
                "step_id": "p0", "result_version": r0.result_version, "reason": "recheck", "evidence": ev0,
            }, receipt=p)).committed["invalidation_id"]
            f.service.execute(f.command("record_review", {
                "step_id": "p0", "review": Review("rev-p0-2", r0.artifact, "passed", (), ev0, None),
            }, receipt=p))
            f.service.execute(f.command("resolve_invalidation", {
                "invalidation_id": inv0, "affected_step_id": "p0", "disposition": "revalidated",
                "corrective_step_id": None, "corrected_result_version": r0.result_version,
                "evidence": ev0, "reason": "revalidated",
            }, receipt=p))
            f.store.write(lambda db: db.execute(
                "UPDATE holds SET active=0 WHERE plan_id=? AND json_extract(reason, '$.step_id')='consumer'", (pid,)
            ))
            consumer_assign = f.assign(p, "consumer")
            att_id = consumer_assign.committed["attempt_id"]

            bindings = (
                Availability("p0", r0.result_version, "observation", "final-base", None, ev0[0]),
                Availability("p1", r1.result_version, "observation", "final-base", None,
                             Evidence("ok", r1.artifact, None, "chk-p1", "passed", (), ())),
            )

            def durable_snapshot():
                return f.store.read(lambda db: (
                    db.execute("SELECT revision, updated_at FROM plans WHERE plan_id=?", (pid,)).fetchone(),
                    db.execute("SELECT state, version, payload FROM attempts WHERE plan_id=? AND attempt_id=?", (pid, att_id)).fetchone(),
                    db.execute("SELECT COUNT(*), COALESCE(MAX(sequence), 0) FROM events WHERE plan_id=?", (pid,)).fetchone(),
                ))

            # Cover all 4 prefetch catch sites across both fault modes (auto-rollback IOERR and in-tx engine error)
            # plus an auto-rollback error even if its text mentions UTF-8 decode.
            fault_sites = (
                ("phase1_attempts", "FROM attempts WHERE plan_id=? AND step_id IN"),
                ("phase3_checkpoints", "FROM checkpoints WHERE plan_id=? AND attempt_id IN"),
                ("phase4_resolutions", "kind='resolve_invalidation'"),
                ("phase4_review_provenance", "UNION ALL"),
            )
            fault_modes = (
                ("ioerr_auto_rollback", "disk I/O error", sqlite3.SQLITE_IOERR_READ, True),
                ("corrupt_in_tx", "database disk image is malformed", sqlite3.SQLITE_CORRUPT, False),
                ("utf8_msg_with_tx_rollback", "Could not decode to UTF-8 column 'payload'", None, True),
            )

            def assert_fault_propagates(operation_name: str, make_cmd):
                before = durable_snapshot()
                for site_label, sql_needle in fault_sites:
                    for mode_label, err_msg, err_code, do_rollback in fault_modes:
                        with self.subTest(op=operation_name, site=site_label, mode=mode_label):
                            cmd = make_cmd()
                            fired = {"done": False}

                            class _FaultingConnection(store_mod._OperationConnection):
                                def execute(self, sql, *args, **kwargs):
                                    if not fired["done"] and sql_needle in sql:
                                        fired["done"] = True
                                        if do_rollback and self.in_transaction:
                                            super().execute("ROLLBACK")
                                        err = sqlite3.OperationalError(err_msg)
                                        if err_code is not None:
                                            err.sqlite_errorcode = err_code
                                        raise err
                                    return super().execute(sql, *args, **kwargs)

                            with (
                                mock.patch.object(store_mod, "_OperationConnection", _FaultingConnection),
                                mock.patch.object(
                                    attempts, "_validate_binding_sequential", wraps=attempts._validate_binding_sequential
                                ) as seq_spy,
                            ):
                                with self.assertRaises(sqlite3.OperationalError) as caught:
                                    f.service.execute(cmd)
                            self.assertTrue(fired["done"], f"Fault did not trigger at {site_label}")
                            self.assertEqual(str(caught.exception), err_msg)
                            self.assertEqual(getattr(caught.exception, "sqlite_errorcode", None), err_code)
                            self.assertEqual(seq_spy.call_count, 0, "Engine/rollback error must never trigger sequential fallback")
                            self.assertEqual(durable_snapshot(), before, "Database state changed after aborted prefetch error")

            # 1) Test bind_availability E2E
            assert_fault_propagates(
                "bind_availability",
                lambda: f.command("bind_availability", {
                    "bindings": bindings, "checked_base": "final-base",
                }, receipt=p, attempt=consumer_assign),
            )

            # Commit bind_availability cleanly, then test start_step E2E across all 4 catch sites & 3 fault modes.
            bound = f.service.execute(f.command("bind_availability", {
                "bindings": bindings, "checked_base": "final-base",
            }, receipt=p, attempt=consumer_assign))
            assert_fault_propagates(
                "start_step",
                lambda: dataclasses.replace(
                    f.command("start_step", {
                        "origin_worker": "worker-a", "relay": None, "observed_activity": "starting",
                    }, receipt=p, attempt=consumer_assign),
                    actor="worker-a",
                    expected_revision=None,
                    ownership_version=None,
                    attempt_version=bound.committed["version"],
                ),
            )


if __name__ == "__main__":
    unittest.main()
