"""Parity and adversarial fail-closed tests for Build 16 linear-scan optimizations.

Covers:
1. checkpoints.affected_closure
2. checkpoints.install_holds
3. checkpoints._require_new_artifact_version
4. reviews._checkpoint_sequences
5. reviews._implementation_release_ids
"""
from __future__ import annotations

from dataclasses import replace
import json
import random
import unittest
from unittest import mock

from adaptive_planning import attempts, checkpoints, plans, resources, reviews
from adaptive_planning.types import (
    ArtifactRef,
    DomainError,
    Evidence,
    Reassessment,
    ResourceClaim,
)
from tests.service_fixtures import checkpoint, context, make_service, step, workspace


def _reference_affected_closure(snapshot, steps):
    """Exact pre-optimization affected_closure implementation for oracle parity checks."""
    nodes = snapshot.get("steps") if isinstance(snapshot, dict) else None
    if not isinstance(nodes, list) or not isinstance(steps, tuple):
        raise DomainError("invalid", "Reassessment requires a valid graph and identified step scope")
    dependencies = {}
    for node in nodes:
        if not isinstance(node, dict):
            raise DomainError("invalid", "Reassessment graph contains a malformed step")
        sid, deps = node.get("id"), node.get("dependsOn")
        if (not attempts._nonblank(sid) or sid in dependencies or not isinstance(deps, list)
                or any(not attempts._nonblank(dep) for dep in deps) or len(set(deps)) != len(deps)):
            raise DomainError("invalid", "Reassessment graph contains a malformed step or dependencies")
        dependencies[sid] = tuple(deps)
    if (any(not attempts._nonblank(sid) or sid not in dependencies for sid in steps)
            or len(set(steps)) != len(steps)
            or any(dep not in dependencies for deps in dependencies.values() for dep in deps)):
        raise DomainError("invalid", "Reassessment scope must identify distinct known steps")
    visited = set()
    remaining = set(dependencies)
    while remaining:
        ready = {sid for sid in remaining if set(dependencies[sid]) <= visited}
        if not ready:
            raise DomainError("invalid", "Reassessment graph contains a dependency cycle")
        visited.update(ready)
        remaining.difference_update(ready)
    affected = set(steps)
    while True:
        consumers = {sid for sid, deps in dependencies.items() if affected.intersection(deps)}
        if consumers <= affected:
            return tuple(sid for sid in dependencies if sid in affected)
        affected.update(consumers)


def _reference_checkpoint_sequences(connection, plan_id, attempt_id):
    """Exact pre-optimization _checkpoint_sequences implementation for oracle parity checks."""
    sequences = {row[0] for row in connection.execute(
        "SELECT sequence FROM checkpoints WHERE plan_id=? AND attempt_id=?", (plan_id, attempt_id))}
    for sequence, raw in connection.execute(
            "SELECT sequence,payload FROM events WHERE plan_id=? AND kind='record_checkpoint' ORDER BY sequence",
            (plan_id,)):
        data = attempts._object(raw, "checkpoint publication")
        if data.get("attempt_id") == attempt_id:
            sequences.add(sequence)
    return sorted(sequences)


def _reference_implementation_release_ids(connection, namespace, owned, canonical_ids, *, registry=None):
    """Exact pre-optimization _implementation_release_ids implementation for oracle parity checks."""
    if registry is None:
        registry = resources._Registry(connection)
    selected = [item["use_id"] for item in namespace["implementation"]["members"]
                if registry.resolve(owned[item["use_id"]][1]) in canonical_ids]
    if {registry.resolve(owned[uid][1]) for uid in selected} != canonical_ids:
        raise DomainError("invalid", "Stopped resources must belong to the exact original implementation cohort")
    for uid in selected:
        row = owned[uid]
        identity = registry.resolve(row[1])
        conflicts = set(resources.conflicting_uses(connection, (identity,), row[5] == "repository", registry=registry))
        if any(uid in group["source_use_ids"] and any(item["use_id"] in conflicts for item in group["members"])
               for group in namespace["groups"].values()):
            raise DomainError("resource_conflict", "Linked verifier obligations must be stopped and released before the parent guard")
    return selected


def _call_outcome(fn):
    try:
        return ("ok", fn())
    except DomainError as exc:
        return ("err", exc.code, str(exc))


class TestAffectedClosureParity(unittest.TestCase):
    def test_order_and_transitive_closure_match_oracle_on_random_dags(self):
        rng = random.Random(20261229)
        for trial in range(40):
            n = rng.randint(0, 25)
            ids = [f"step-{i}" for i in range(n)]
            order = list(ids)
            rng.shuffle(order)
            topo = list(ids)
            rng.shuffle(topo)
            rank = {sid: idx for idx, sid in enumerate(topo)}
            nodes = []
            for sid in order:
                earlier = [other for other in topo[:rank[sid]] if rng.random() < 0.3]
                rng.shuffle(earlier)
                nodes.append({"id": sid, "dependsOn": earlier})
            snapshot = {"steps": nodes}
            k = rng.randint(0, min(4, n))
            seeds = tuple(rng.sample(ids, k))
            with self.subTest(trial=trial, n=n, seeds=seeds):
                self.assertEqual(
                    checkpoints.affected_closure(snapshot, seeds),
                    _reference_affected_closure(snapshot, seeds),
                )

    def test_error_parity_for_cycles_missing_roots_and_malformed_graphs(self):
        valid = {
            "steps": [
                {"id": "d", "dependsOn": ["c"]},
                {"id": "a", "dependsOn": []},
                {"id": "c", "dependsOn": ["b"]},
                {"id": "b", "dependsOn": []},
            ]
        }
        cases = [
            (None, ()),
            ({}, ()),
            ({"steps": "bad"}, ()),
            (valid, ["b"]),
            ({"steps": ["not-a-dict"]}, ()),
            ({"steps": [{"id": "", "dependsOn": []}]}, ()),
            ({"steps": [{"id": "  ", "dependsOn": []}]}, ()),
            ({"steps": [{"id": 123, "dependsOn": []}]}, ()),
            ({"steps": [{"id": "a", "dependsOn": []}, {"id": "a", "dependsOn": []}]}, ()),
            ({"steps": [{"id": "a", "dependsOn": "b"}]}, ()),
            ({"steps": [{"id": "a", "dependsOn": [""]}]}, ()),
            ({"steps": [{"id": "a", "dependsOn": ["b", ""]}]}, ()),
            ({"steps": [{"id": "a", "dependsOn": ["b", 123]}, {"id": "b", "dependsOn": []}]}, ()),
            ({"steps": [{"id": "a", "dependsOn": ["b", {}]}, {"id": "b", "dependsOn": []}]}, ()),
            ({"steps": [{"id": "a", "dependsOn": ["b", "b"]}, {"id": "b", "dependsOn": []}]}, ()),
            # Multi-error precedence: unknown dep + blank dep in same/later node
            ({"steps": [{"id": "a", "dependsOn": ["ghost", "  "]}]}, ()),
            ({"steps": [{"id": "a", "dependsOn": ["ghost"]}, {"id": "b", "dependsOn": ["c", "c"]}]}, ()),
            ({"steps": [{"id": "a", "dependsOn": ["ghost"]}, "not-a-dict"]}, ()),
            # Unknown dep / invalid scope
            ({"steps": [{"id": "a", "dependsOn": ["ghost"]}]}, ()),
            (valid, ("unknown",)),
            (valid, ("b", "b")),
            (valid, ("",)),
            (valid, ({},)),
            (valid, (123,)),
            # Cycles (self-loop, 2-cycle, 3-cycle, disconnected cycle with empty or acyclic seed)
            ({"steps": [{"id": "a", "dependsOn": ["a"]}]}, ("a",)),
            ({"steps": [{"id": "a", "dependsOn": ["b"]}, {"id": "b", "dependsOn": ["a"]}]}, ()),
            (
                {
                    "steps": [
                        {"id": "ok", "dependsOn": []},
                        {"id": "x", "dependsOn": ["y"]},
                        {"id": "y", "dependsOn": ["z"]},
                        {"id": "z", "dependsOn": ["x"]},
                    ]
                },
                ("ok",),
            ),
            # Valid edge cases
            ({"steps": []}, ()),
            (valid, ()),
            (valid, ("a", "b")),
            (valid, ("b",)),
        ]
        for idx, (snapshot, seeds) in enumerate(cases):
            with self.subTest(case=idx):
                self.assertEqual(
                    _call_outcome(lambda: checkpoints.affected_closure(snapshot, seeds)),
                    _call_outcome(lambda: _reference_affected_closure(snapshot, seeds)),
                )


class TestInstallHoldsParity(unittest.TestCase):
    def setUp(self):
        self.f = make_service()
        self.addCleanup(self.f.cleanup)
        self.p = self.f.create(steps=(step("a"), step("b", ("a",)), step("c", ("b",)), step("d")))
        self.plan_id = self.p.current_metadata.plan_id

    def _active(self, sid="a"):
        assigned = self.f.assign(self.p, sid)
        return self.f.start(self.p, assigned)

    def test_unchanged_short_circuits_without_project_plan_or_closure(self):
        active = self._active("a")
        val = checkpoint("passed")
        rec = self.f.submit(self.p, active, val)
        cp_id = rec.committed["checkpoint_id"]

        with (
            mock.patch.object(plans, "project_plan", side_effect=AssertionError("project_plan must not be called")),
            mock.patch.object(checkpoints, "affected_closure", side_effect=AssertionError("affected_closure must not be called")),
        ):
            self.f.store.write(lambda db: checkpoints.install_holds(db, self.plan_id, cp_id, val.reassessment))

        holds = self.f.store.read(lambda db: db.execute("SELECT * FROM holds WHERE plan_id=?", (self.plan_id,)).fetchall())
        self.assertEqual(holds, [])

    def test_unchanged_still_enforces_validation_invariants(self):
        active = self._active("a")
        val = checkpoint("passed")
        rec = self.f.submit(self.p, active, val)
        cp_id = rec.committed["checkpoint_id"]

        # Mismatched reassessment is rejected
        different = replace(val.reassessment, reason="Different reason")
        with self.assertRaises(DomainError) as err:
            self.f.store.write(lambda db: checkpoints.install_holds(db, self.plan_id, cp_id, different))
        self.assertEqual(err.exception.code, "invalid")

        # Tampered stored unchanged reassessment with affected_steps or unbounded=True is rejected
        for bad_reassess in (
            replace(val.reassessment, affected_steps=("b",)),
            replace(val.reassessment, unbounded=True),
            replace(val.reassessment, summary="   "),
            replace(val.reassessment, reason=""),
            replace(val.reassessment, facts=("  ",)),
        ):
            with self.subTest(bad_reassess=bad_reassess):
                def tamper_and_call(db):
                    bad_json = plans.to_jsonable(bad_reassess)
                    ev = json.loads(db.execute("SELECT payload FROM events WHERE sequence=?", (int(cp_id),)).fetchone()[0])
                    ev["checkpoint"]["reassessment"] = bad_json
                    db.execute("UPDATE events SET payload=? WHERE sequence=?", (json.dumps(ev, sort_keys=True), int(cp_id)))
                    db.execute("UPDATE checkpoints SET reassessment=? WHERE plan_id=? AND sequence=?",
                               (json.dumps(bad_json, sort_keys=True), self.plan_id, int(cp_id)))
                    checkpoints.install_holds(db, self.plan_id, cp_id, bad_reassess)

                with self.assertRaises(DomainError) as caught:
                    self.f.store.write(tamper_and_call)
                self.assertEqual(caught.exception.code, "invalid")

    def test_material_bounded_and_unbounded_install_holds_without_project_plan(self):
        active = self._active("a")
        val = checkpoint("passed", affected=("b",))
        rec = self.f.submit(self.p, active, val)
        cp_id = rec.committed["checkpoint_id"]

        def reinstall(db):
            db.execute("DELETE FROM holds WHERE plan_id=?", (self.plan_id,))
            checkpoints.install_holds(db, self.plan_id, cp_id, val.reassessment)

        with mock.patch.object(plans, "project_plan", side_effect=AssertionError("project_plan must not be called")):
            self.f.store.write(reinstall)

        installed = self.f.store.read(
            lambda db: [
                (json.loads(r[0])["step_id"], json.loads(r[0])["source_id"], json.loads(r[0])["kind"])
                for r in db.execute("SELECT reason FROM holds WHERE plan_id=? ORDER BY rowid", (self.plan_id,))
            ]
        )
        self.assertEqual(installed, [("b", cp_id, "reassessment"), ("c", cp_id, "reassessment")])

        # Unbounded material reassessment installs a single plan-wide hold (step_id=None)
        active_d = self._active("d")
        val_unb = checkpoint("passed", unbounded=True)
        rec_unb = self.f.submit(self.p, active_d, val_unb)
        unb_id = rec_unb.committed["checkpoint_id"]
        with mock.patch.object(plans, "project_plan", side_effect=AssertionError("project_plan must not be called")):
            self.f.store.write(
                lambda db: (
                    db.execute("DELETE FROM holds WHERE plan_id=?", (self.plan_id,)),
                    checkpoints.install_holds(db, self.plan_id, unb_id, val_unb.reassessment),
                )
            )
        unb_holds = self.f.store.read(
            lambda db: [json.loads(r[0])["step_id"] for r in db.execute("SELECT reason FROM holds WHERE plan_id=?", (self.plan_id,))]
        )
        self.assertEqual(unb_holds, [None])

    def test_material_rejects_invalid_empty_closure_and_unknown_step(self):
        active = self._active("a")
        val = checkpoint("passed", affected=("b",))
        rec = self.f.submit(self.p, active, val)
        cp_id = rec.committed["checkpoint_id"]

        for bad_reassess in (
            replace(val.reassessment, affected_steps=(), unbounded=False),
            replace(val.reassessment, affected_steps=("nonexistent",), unbounded=False),
            replace(val.reassessment, affected_steps=("nonexistent",), unbounded=True),
        ):
            with self.subTest(bad_reassess=bad_reassess):
                def tamper_and_call(db):
                    bad_json = plans.to_jsonable(bad_reassess)
                    ev = json.loads(db.execute("SELECT payload FROM events WHERE sequence=?", (int(cp_id),)).fetchone()[0])
                    ev["checkpoint"]["reassessment"] = bad_json
                    db.execute("UPDATE events SET payload=? WHERE sequence=?", (json.dumps(ev, sort_keys=True), int(cp_id)))
                    db.execute("UPDATE checkpoints SET reassessment=? WHERE plan_id=? AND sequence=?",
                               (json.dumps(bad_json, sort_keys=True), self.plan_id, int(cp_id)))
                    checkpoints.install_holds(db, self.plan_id, cp_id, bad_reassess)

                with self.assertRaises(DomainError) as caught:
                    self.f.store.write(tamper_and_call)
                self.assertEqual(caught.exception.code, "invalid")

    def test_recovery_checkpoint_source_parity(self):
        active = self._active("a")
        self.f.clock.advance(901)
        self.f.service.execute(self.f.command("sweep_stale", {}, receipt=self.p))
        val_unch = checkpoint("passed")
        cmd_unch = replace(
            self.f.command("record_checkpoint", {"checkpoint": val_unch}, receipt=self.p, attempt=active),
            expected_revision=None,
            ownership_version=None,
        )
        rec_unch = self.f.service.execute(cmd_unch)
        rec_id = rec_unch.committed["recovery_event_id"]

        with (
            mock.patch.object(plans, "project_plan", side_effect=AssertionError("project_plan must not be called")),
            mock.patch.object(checkpoints, "affected_closure", wraps=checkpoints.affected_closure) as closure_spy,
        ):
            self.f.store.write(lambda db: checkpoints.install_holds(db, self.plan_id, rec_id, val_unch.reassessment))
            # _reassessment_source validates the frozen recovery source_graph once; install_holds must not recompute it.
            self.assertEqual(closure_spy.call_count, 1)
        reassessment_holds = self.f.store.read(
            lambda db: [
                json.loads(r[0])
                for r in db.execute("SELECT reason FROM holds WHERE plan_id=?", (self.plan_id,))
                if json.loads(r[0]).get("kind") == "reassessment"
            ]
        )
        self.assertEqual(reassessment_holds, [])

        # Material recovery checkpoint installs holds without project_plan
        a_ver = self.f.store.read(
            lambda db: db.execute(
                "SELECT version FROM attempts WHERE plan_id=? AND attempt_id=?",
                (self.plan_id, active.committed["attempt_id"]),
            ).fetchone()[0]
        )
        active_v = replace(active, committed={**active.committed, "version": a_ver})
        val_mat = checkpoint("passed", affected=("b",), artifact_version="v2")
        cmd_mat = replace(
            self.f.command("record_checkpoint", {"checkpoint": val_mat}, receipt=self.p, attempt=active_v),
            expected_revision=None,
            ownership_version=None,
        )
        rec_mat = self.f.service.execute(cmd_mat)
        mat_id = rec_mat.committed["recovery_event_id"]
        with mock.patch.object(plans, "project_plan", side_effect=AssertionError("project_plan must not be called")):
            self.f.store.write(
                lambda db: (
                    db.execute("DELETE FROM holds WHERE plan_id=?", (self.plan_id,)),
                    checkpoints.install_holds(db, self.plan_id, mat_id, val_mat.reassessment),
                )
            )
        installed = self.f.store.read(
            lambda db: [json.loads(r[0])["step_id"] for r in db.execute("SELECT reason FROM holds WHERE plan_id=? ORDER BY rowid", (self.plan_id,))]
        )
        self.assertEqual(installed, ["b", "c"])


class TestCheckpointSequencesParity(unittest.TestCase):
    def setUp(self):
        self.f = make_service()
        self.addCleanup(self.f.cleanup)
        self.p = self.f.create(steps=(step("a"), step("b")))
        self.plan_id = self.p.current_metadata.plan_id
        a1 = self.f.start(self.p, self.f.assign(self.p, "a"))
        self.f.submit(self.p, a1, checkpoint("passed"))
        self.target_aid = a1.committed["attempt_id"]
        a2 = self.f.start(self.p, self.f.assign(self.p, "b"))
        self.f.submit(self.p, a2, checkpoint("passed"))
        self.other_aid = a2.committed["attempt_id"]

    _DEFAULT = object()

    def _assert_oracle_parity(self, aid=_DEFAULT):
        target = self.target_aid if aid is self._DEFAULT else aid
        opt = self.f.store.read(lambda db: _call_outcome(lambda: reviews._checkpoint_sequences(db, self.plan_id, target)))
        ref = self.f.store.read(lambda db: _call_outcome(lambda: _reference_checkpoint_sequences(db, self.plan_id, target)))
        self.assertEqual(opt, ref)
        return opt

    def _insert_raw_event(self, payload, *, also_in_checkpoints_for=None):
        def op(db):
            cur = db.execute(
                "INSERT INTO events(plan_id,plan_revision,kind,actor,origin_worker,relay,published_at,payload) "
                "VALUES(?,99,'record_checkpoint','worker-a','worker-a',NULL,'2026-10-06T12:20:00+00:00',?)",
                (self.plan_id, payload),
            )
            seq = cur.lastrowid
            if also_in_checkpoints_for is not None:
                db.execute(
                    "INSERT INTO checkpoints(plan_id,attempt_id,sequence,outcome,check_name,evidence,origin_worker,"
                    "relay,artifact,reassessment,created_at) VALUES(?,?,?,?,?,?,?,?,NULL,?,?)",
                    (self.plan_id, also_in_checkpoints_for, seq, "passed", "c", "[]", "worker-a", None, "{}", "2026-10-06T12:20:00+00:00"),
                )
            return seq
        return self.f.store.write(op)

    def _delete_event(self, seq):
        def op(db):
            db.execute("DELETE FROM checkpoints WHERE plan_id=? AND sequence=?", (self.plan_id, seq))
            db.execute("DELETE FROM events WHERE plan_id=? AND sequence=?", (self.plan_id, seq))
        self.f.store.write(op)

    def test_adversarial_json_payloads_match_oracle_exactly(self):
        t = self.target_aid
        o = self.other_aid
        # Escape first char of target_aid via \uXXXX so literal target_aid is NOT a substring
        esc_target = f"\\u{ord(t[0]):04x}{t[1:]}"
        cases = [
            # Duplicate keys (both orders, with and without checkpoints row for other)
            ("dup_other_then_target_evonly", f'{{"attempt_id":"{o}","attempt_id":"{t}"}}', None),
            ("dup_other_then_target_in_cp", f'{{"attempt_id":"{o}","attempt_id":"{t}"}}', o),
            ("dup_target_then_other_evonly", f'{{"attempt_id":"{t}","attempt_id":"{o}"}}', None),
            # Escaped key and escaped value
            ("escaped_key", f'{{"\\u0061ttempt_id":"{t}"}}', None),
            ("dup_escaped_key", f'{{"attempt_id":"{o}","\\u0061ttempt_id":"{t}"}}', o),
            ("escaped_value", f'{{"attempt_id":"{esc_target}"}}', None),
            # Escaped NUL inside value
            ("escaped_nul_val", f'{{"attempt_id":"{t}\\u0000suffix"}}', None),
            # Raw trailing NUL & embedded NUL (including on row already in checkpoints!)
            ("trailing_nul_evonly", "{}\x00junk", None),
            ("trailing_nul_in_cp_target", f'{{"attempt_id":"{t}"}}\x00junk', t),
            ("trailing_nul_in_cp_other", f'{{"attempt_id":"{o}"}}\x00junk', o),
            ("embedded_nul_in_str", f'{{"attempt_id":"{o}","x":"a\x00b"}}', o),
            # Non-object JSON (including on row already in checkpoints!)
            ("array_evonly", "[]", None),
            ("array_in_cp_target", "[]", t),
            ("null_json", "null", o),
            ("int_json", "123", None),
            ("str_json", '"hello"', None),
            # Malformed JSON / JSON5 / BOM (including on row already in checkpoints!)
            ("truncated_json", "{bad", o),
            ("json5_single_quote", f"{{'attempt_id':'{o}'}}", o),
            ("json5_trailing_comma", f'{{"attempt_id":"{o}",}}', o),
            ("utf8_bom", f'\ufeff{{"attempt_id":"{t}"}}', None),
            ("unescaped_newline", f'{{"attempt_id":"{o}","x":"a\nb"}}', o),
            # Python-accepted NaN / Infinity / leading whitespace
            ("nan_value_target", f'{{"attempt_id":"{t}","x":NaN}}', None),
            ("inf_value_other", f'{{"attempt_id":"{o}","x":Infinity}}', o),
            ("neg_inf_value", f'{{"attempt_id":"{t}","x":-Infinity}}', None),
            ("leading_ws", f'  \n\t{{"attempt_id":"{t}"}}', None),
            # Non-TEXT SQLite storage classes
            ("blob_valid_json", f'{{"attempt_id":"{t}"}}'.encode("utf-8"), None),
            ("blob_bad_utf8", b'{"attempt_id":"\xff"}', None),
            ("integer_col", 42, None),
            # Plain missing-checkpoints event-only row
            ("event_only_match", f'{{"attempt_id":"{t}"}}', None),
            ("event_only_other", f'{{"attempt_id":"{o}"}}', None),
            # Normal payload with backslashes (\n, \") that are NOT \u escapes
            ("backslashes_no_u", f'{{"attempt_id":"{o}","x":"line1\\n\\"quoted\\""}}', o),
        ]
        for name, payload, cp_aid in cases:
            with self.subTest(case=name):
                seq = self._insert_raw_event(payload, also_in_checkpoints_for=cp_aid)
                try:
                    self._assert_oracle_parity()
                finally:
                    self._delete_event(seq)

    def test_special_attempt_id_characters_and_types_match_oracle(self):
        for special_aid, payload in (
            ("slash/aid", '{"attempt_id":"slash\\/aid"}'),
            ('quote"aid', '{"attempt_id":"quote\\"aid"}'),
            ("nul\x00aid", '{"attempt_id":"nul\\u0000aid"}'),
            ("", '{"attempt_id":""}'),
            (None, '{"attempt_id":null}'),
            (None, '{"other":1}'),
        ):
            with self.subTest(special_aid=special_aid, payload=payload):
                seq = self._insert_raw_event(payload)
                try:
                    res = self._assert_oracle_parity(special_aid)
                    self.assertEqual(res[0], "ok")
                    self.assertIn(seq, res[1])
                finally:
                    self._delete_event(seq)


class TestRequireNewArtifactVersionParity(unittest.TestCase):
    def setUp(self):
        self.f = make_service()
        self.addCleanup(self.f.cleanup)
        self.p = self.f.create(steps=(step("a"),))
        self.plan_id = self.p.current_metadata.plan_id
        self.a = self.f.start(self.p, self.f.assign(self.p, "a"))
        self.attempt_id = self.a.committed["attempt_id"]
        self.v1 = ArtifactRef("code", "synthetic-artifact", "v1", None, "v1")
        self.v2 = ArtifactRef("code", "synthetic-artifact", "v2", None, "v2")

    def _seed_artifactless_streak(self, count: int):
        ev_none = Evidence("ok", None, None, "check", "passed", (), ())
        reass = Reassessment("ok", (), (), "unchanged", "ok", (), False, None)
        cp_none = replace(checkpoint("passed"), artifact=None, evidence=(ev_none,), check="check", reassessment=reass)
        cp_json = plans.to_jsonable(cp_none)

        def op(db):
            row = db.execute(
                "SELECT step_id, assignee, version, definition_version, payload FROM attempts "
                "WHERE plan_id=? AND attempt_id=?",
                (self.plan_id, self.attempt_id),
            ).fetchone()
            att_data = json.loads(row[4])
            ev_json = json.dumps(cp_json["evidence"], sort_keys=True, ensure_ascii=False)
            re_json = json.dumps(cp_json["reassessment"], sort_keys=True, ensure_ascii=False)
            ts = "2026-10-06T12:05:00+00:00"
            seqs = []
            for i in range(count):
                payload = {
                    "attempt_id": self.attempt_id,
                    "step_id": row[0],
                    "version": row[2] + i + 1,
                    "definition_version": row[3],
                    "definition": att_data["definition"],
                    "checkpoint": cp_json,
                }
                cur = db.execute(
                    "INSERT INTO events(plan_id,plan_revision,kind,actor,origin_worker,relay,published_at,payload) "
                    "VALUES(?,?,'record_checkpoint',?,?,NULL,?,?)",
                    (self.plan_id, 20 + i, row[1], row[1], ts, json.dumps(payload, sort_keys=True, ensure_ascii=False)),
                )
                seq = cur.lastrowid
                payload["checkpoint_id"] = str(seq)
                db.execute("UPDATE events SET payload=? WHERE plan_id=? AND sequence=?",
                           (json.dumps(payload, sort_keys=True, ensure_ascii=False), self.plan_id, seq))
                db.execute(
                    "INSERT INTO checkpoints(plan_id,attempt_id,sequence,outcome,check_name,evidence,origin_worker,"
                    "relay,artifact,reassessment,created_at) VALUES(?,?,?,?,?,?,?,?,NULL,?,?)",
                    (self.plan_id, self.attempt_id, seq, "passed", "check", ev_json, row[1], None, re_json, ts),
                )
                seqs.append(seq)
            return seqs

        return self.f.store.write(op)

    def test_artifactless_streak_checks_latest_artifact_and_skips_null_rows(self):
        self.f.submit(self.p, self.a, checkpoint("passed", artifact_version="v1"))
        self._seed_artifactless_streak(40)

        with mock.patch.object(checkpoints, "_linked_checkpoint", wraps=checkpoints._linked_checkpoint) as spy:
            self.f.store.read(lambda db: checkpoints._require_new_artifact_version(db, self.plan_id, self.attempt_id, self.v2))
            self.assertEqual(spy.call_count, 1)

        with self.assertRaises(DomainError) as err:
            self.f.store.read(lambda db: checkpoints._require_new_artifact_version(db, self.plan_id, self.attempt_id, self.v1))
        self.assertEqual(err.exception.code, "invalid")

        # Artifact=None is always a no-op
        self.f.store.read(lambda db: checkpoints._require_new_artifact_version(db, self.plan_id, self.attempt_id, None))

    def test_artifactless_only_attempt_accepts_first_explicit_artifact(self):
        self._seed_artifactless_streak(20)
        with mock.patch.object(checkpoints, "_linked_checkpoint", wraps=checkpoints._linked_checkpoint) as spy:
            self.f.store.read(lambda db: checkpoints._require_new_artifact_version(db, self.plan_id, self.attempt_id, self.v1))
            self.assertEqual(spy.call_count, 0)

    def test_event_only_and_divergent_checkpoints_fail_closed(self):
        self.f.submit(self.p, self.a, checkpoint("passed", artifact_version="v1"))
        seqs = self._seed_artifactless_streak(5)

        # 1. Event-only checkpoint beyond latest artifact must fail closed
        def add_event_only(db):
            return db.execute(
                "INSERT INTO events(plan_id,plan_revision,kind,actor,origin_worker,relay,published_at,payload) "
                "VALUES(?,99,'record_checkpoint','worker-a','worker-a',NULL,'2026-10-06T12:10:00+00:00',?)",
                (self.plan_id, json.dumps({"attempt_id": self.attempt_id})),
            ).lastrowid

        ev_only_seq = self.f.store.write(add_event_only)
        with self.assertRaises(DomainError) as err:
            self.f.store.read(lambda db: checkpoints._require_new_artifact_version(db, self.plan_id, self.attempt_id, self.v2))
        self.assertEqual(err.exception.code, "invalid")
        self.f.store.write(lambda db: db.execute("DELETE FROM events WHERE sequence=?", (ev_only_seq,)))

        # 2. checkpoints.artifact = 'null' (JSON null text) falls back to earlier real v1 artifact
        last_seq = seqs[-1]
        self.f.store.write(
            lambda db: db.execute("UPDATE checkpoints SET artifact='null' WHERE plan_id=? AND sequence=?", (self.plan_id, last_seq))
        )
        with self.assertRaises(DomainError) as err:
            self.f.store.read(lambda db: checkpoints._require_new_artifact_version(db, self.plan_id, self.attempt_id, self.v1))
        self.assertEqual(err.exception.code, "invalid")
        self.f.store.read(lambda db: checkpoints._require_new_artifact_version(db, self.plan_id, self.attempt_id, self.v2))
        self.f.store.write(
            lambda db: db.execute("UPDATE checkpoints SET artifact=NULL WHERE plan_id=? AND sequence=?", (self.plan_id, last_seq))
        )

        # 3. Divergent events.payload.checkpoint.artifact != null when checkpoints.artifact IS NULL fails closed
        def diverge_event_artifact(db):
            raw = db.execute("SELECT payload FROM events WHERE sequence=?", (last_seq,)).fetchone()[0]
            data = json.loads(raw)
            data["checkpoint"]["artifact"] = plans.to_jsonable(self.v1)
            db.execute("UPDATE events SET payload=? WHERE sequence=?", (json.dumps(data, sort_keys=True), last_seq))

        self.f.store.write(diverge_event_artifact)
        with self.assertRaises(DomainError) as err:
            self.f.store.read(lambda db: checkpoints._require_new_artifact_version(db, self.plan_id, self.attempt_id, self.v2))
        self.assertEqual(err.exception.code, "invalid")

    def test_reopened_classification_correction_and_intervening_artifactless_parity(self):
        observed = Evidence("extra detail", self.v1, None, "detail check", "observation", (), ())
        passed = Evidence("main check", self.v1, None, "Synthetic checkpoint check", "passed", (), ())
        initial = replace(checkpoint("passed", artifact_version="v1"), artifact=self.v1, evidence=(passed, observed))
        corrected = replace(initial, evidence=(passed, replace(observed, result="passed")))

        self.f.submit(self.p, self.a, initial)
        self.f.service.execute(self.f.command("reopen_attempt", {"reason": "reclassify observation"}, receipt=self.p, attempt=self.a))
        cur_ver = self.f.store.read(
            lambda db: db.execute(
                "SELECT version FROM attempts WHERE plan_id=? AND attempt_id=?",
                (self.plan_id, self.attempt_id),
            ).fetchone()[0]
        )
        reopened = replace(self.a, committed={**self.a.committed, "version": cur_ver})
        # Same-version classification correction succeeds when sequence == latest_seq
        self.f.submit(self.p, reopened, corrected)

        # After an intervening artifact-less checkpoint, same-version correction is rejected
        self.f.service.execute(self.f.command("reopen_attempt", {"reason": "reopen again"}, receipt=self.p, attempt=reopened))
        cur_ver2 = self.f.store.read(
            lambda db: db.execute(
                "SELECT version FROM attempts WHERE plan_id=? AND attempt_id=?",
                (self.plan_id, self.attempt_id),
            ).fetchone()[0]
        )
        reopened2 = replace(self.a, committed={**self.a.committed, "version": cur_ver2})
        artifactless = replace(
            checkpoint("passed"),
            artifact=None,
            evidence=(Evidence("artifactless note", None, None, "Synthetic checkpoint check", "passed", (), ()),),
        )
        self.f.submit(self.p, reopened2, artifactless)
        self.f.service.execute(self.f.command("reopen_attempt", {"reason": "reopen third"}, receipt=self.p, attempt=reopened2))
        cur_ver3 = self.f.store.read(
            lambda db: db.execute(
                "SELECT version FROM attempts WHERE plan_id=? AND attempt_id=?",
                (self.plan_id, self.attempt_id),
            ).fetchone()[0]
        )
        reopened3 = replace(self.a, committed={**self.a.committed, "version": cur_ver3})
        with self.assertRaises(DomainError) as err:
            self.f.submit(self.p, reopened3, corrected)
        self.assertEqual(err.exception.code, "invalid")


class TestImplementationReleaseIdsParity(unittest.TestCase):
    def setUp(self):
        self.f = make_service()
        self.addCleanup(self.f.cleanup)
        self.p = self.f.create(steps=(step("a"),))
        self.plan_id = self.p.current_metadata.plan_id

    def _assert_parity(self, ns, owned, canonical_ids):
        opt = self.f.store.read(lambda db: _call_outcome(lambda: reviews._implementation_release_ids(db, ns, owned, canonical_ids)))
        ref = self.f.store.read(lambda db: _call_outcome(lambda: _reference_implementation_release_ids(db, ns, owned, canonical_ids)))
        self.assertEqual(opt, ref)
        return opt

    def test_empty_groups_short_circuits_and_preserves_validation(self):
        ext_ids = tuple(
            self.f.register(ResourceClaim("synthetic-host", "external", None, None, None, False, None, f"ext-{i}"), self.p)
            for i in range(5)
        )
        assigned = self.f.service.execute(
            self.f.command(
                "assign_step",
                {"step_id": "a", "assignee": "worker-a", "context": context(None, external_ids=ext_ids, writes=True)},
                receipt=self.p,
            )
        )
        active = self.f.start(self.p, assigned)
        self.f.submit(self.p, active, checkpoint("passed"))
        aid = active.committed["attempt_id"]
        ns, owned = self.f.store.read(lambda db: resources.execution_uses(db, self.plan_id, aid))

        with mock.patch.object(resources, "conflicting_uses", side_effect=AssertionError("conflicting_uses must not be called when groups empty")):
            selected = self.f.store.read(lambda db: reviews._implementation_release_ids(db, ns, owned, set(ext_ids)))
        self.assertEqual(len(selected), 5)

        # Subset, empty, and unknown resource parity
        self._assert_parity(ns, owned, set(ext_ids[:2]))
        self._assert_parity(ns, owned, set())
        err = self._assert_parity(ns, owned, {"unknown-resource-id"})
        self.assertEqual(err[0], "err")
        self.assertEqual(err[1], "invalid")

    def test_non_empty_groups_conflict_unresolved_disjoint_and_released_parity(self):
        ext_ids = tuple(
            self.f.register(ResourceClaim("synthetic-host", "external", None, None, None, False, None, f"grp-ext-{i}"), self.p)
            for i in range(4)
        )
        disjoint_ext = self.f.register(
            ResourceClaim("synthetic-host", "external", None, None, None, False, None, "disjoint-verifier"),
            self.p,
        )
        assigned = self.f.service.execute(
            self.f.command(
                "assign_step",
                {"step_id": "a", "assignee": "worker-a", "context": context(None, external_ids=ext_ids, writes=True)},
                receipt=self.p,
            )
        )
        active = self.f.start(self.p, assigned)
        self.f.submit(self.p, active, checkpoint("passed"))
        aid = active.committed["attempt_id"]

        # 1. Disjoint verifier group (source_use_ids=[]) never blocks implementation release
        self.f.service.execute(
            self.f.command(
                "reserve_verification",
                {
                    "step_id": "a",
                    "verifier": "verifier-disjoint",
                    "context": context(None, external_ids=(disjoint_ext,), writes=True),
                    "handoff_from": None,
                    "stopped_reason": None,
                },
                receipt=self.p,
                attempt=active,
            )
        )
        ns, owned = self.f.store.read(lambda db: resources.execution_uses(db, self.plan_id, aid))
        res = self._assert_parity(ns, owned, set(ext_ids))
        self.assertEqual(res[0], "ok")

        # 2. Linked handoff verifier group on ext_ids[0] blocks ext_ids[0] but NOT ext_ids[1:]
        handoff_use = ns["implementation"]["members"][0]["use_id"]
        v_receipt = self.f.service.execute(
            self.f.command(
                "reserve_verification",
                {
                    "step_id": "a",
                    "verifier": "verifier-handoff",
                    "context": context(None, external_ids=(ext_ids[0],), writes=True),
                    "handoff_from": handoff_use,
                    "stopped_reason": "implementation paused for verifier",
                },
                receipt=self.p,
                attempt=active,
            )
        )
        v_anchor = v_receipt.committed["use_id"]
        ns, owned = self.f.store.read(lambda db: resources.execution_uses(db, self.plan_id, aid))

        conflict_res = self._assert_parity(ns, owned, {ext_ids[0]})
        self.assertEqual(conflict_res[0], "err")
        self.assertEqual(conflict_res[1], "resource_conflict")

        all_res = self._assert_parity(ns, owned, set(ext_ids))
        self.assertEqual(all_res[0], "err")
        self.assertEqual(all_res[1], "resource_conflict")

        non_overlap_res = self._assert_parity(ns, owned, set(ext_ids[1:]))
        self.assertEqual(non_overlap_res[0], "ok")

        # 3. Unresolved verifier member still blocks
        self.f.store.write(lambda db: db.execute("UPDATE resource_uses SET status='unresolved' WHERE use_id=?", (v_anchor,)))
        unresolved_res = self._assert_parity(ns, owned, {ext_ids[0]})
        self.assertEqual(unresolved_res[0], "err")
        self.assertEqual(unresolved_res[1], "resource_conflict")

        # 4. Released verifier member no longer blocks
        self.f.store.write(lambda db: db.execute("UPDATE resource_uses SET status='released' WHERE use_id=?", (v_anchor,)))
        released_res = self._assert_parity(ns, owned, set(ext_ids))
        self.assertEqual(released_res[0], "ok")

    def test_repository_and_workspace_overlap_conflict_parity(self):
        repo_id = self.f.register(
            ResourceClaim("synthetic-host", "repository", 7, 9001, "/synthetic/repo-rel", False, None, None),
            self.p,
        )
        ws_id = self.f.register(
            workspace("/synthetic/repo-rel/wt-1", 9002, repository_id=repo_id),
            self.p,
        )
        assigned = self.f.service.execute(
            self.f.command(
                "assign_step",
                {
                    "step_id": "a",
                    "assignee": "worker-a",
                    "context": context(None, repository_id=repo_id, writes=True),
                },
                receipt=self.p,
            )
        )
        active = self.f.start(self.p, assigned)
        self.f.submit(self.p, active, checkpoint("passed"))
        aid = active.committed["attempt_id"]
        ns, _ = self.f.store.read(lambda db: resources.execution_uses(db, self.plan_id, aid))
        repo_use = ns["implementation"]["members"][0]["use_id"]

        self.f.service.execute(
            self.f.command(
                "reserve_verification",
                {
                    "step_id": "a",
                    "verifier": "verifier-wt",
                    "context": context(ws_id, repository_id=repo_id, writes=True),
                    "handoff_from": repo_use,
                    "stopped_reason": "repo writer stopped for workspace verifier",
                },
                receipt=self.p,
                attempt=active,
            )
        )
        ns, owned = self.f.store.read(lambda db: resources.execution_uses(db, self.plan_id, aid))
        res = self._assert_parity(ns, owned, {repo_id})
        self.assertEqual(res[0], "err")
        self.assertEqual(res[1], "resource_conflict")

    def test_retired_redirect_resolution_parity(self):
        ext_a = self.f.register(
            ResourceClaim("synthetic-host", "external", None, None, None, False, None, "redirect-a"),
            self.p,
        )
        ext_b = self.f.register(
            ResourceClaim("synthetic-host", "external", None, None, None, False, None, "redirect-b"),
            self.p,
        )
        assigned = self.f.service.execute(
            self.f.command(
                "assign_step",
                {"step_id": "a", "assignee": "worker-a", "context": context(None, external_ids=(ext_a,), writes=True)},
                receipt=self.p,
            )
        )
        active = self.f.start(self.p, assigned)
        self.f.submit(self.p, active, checkpoint("passed"))
        aid = active.committed["attempt_id"]

        # Simulate retired ext_a redirected to survivor ext_b (e.g. post-reconcile alias history)
        def install_redirect(db):
            db.execute("UPDATE resources SET status='retired', physical_identity=NULL WHERE resource_id=?", (ext_a,))
            db.execute(
                "INSERT INTO resource_redirects(retired_id, survivor_id, created_at) VALUES(?,?,?)",
                (ext_a, ext_b, "2026-10-06T12:15:00+00:00"),
            )
        self.f.store.write(install_redirect)
        ns, owned = self.f.store.read(lambda db: resources.execution_uses(db, self.plan_id, aid))

        # Stopping by canonical survivor ext_b succeeds; stopping by retired ext_a is rejected
        ok_res = self._assert_parity(ns, owned, {ext_b})
        self.assertEqual(ok_res[0], "ok")
        self.assertEqual(len(ok_res[1]), 1)

        bad_res = self._assert_parity(ns, owned, {ext_a})
        self.assertEqual(bad_res[0], "err")
        self.assertEqual(bad_res[1], "invalid")


if __name__ == "__main__":
    unittest.main()
