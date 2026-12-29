"""Targeted parity and invariant regression tests for resource registry, verifiers, orphans, and restore recovery."""
from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import uuid

from adaptive_planning import admin, recovery, resources
from adaptive_planning.config import Config
from adaptive_planning.types import DomainError, ExecutionContextClaims, HostWork, ResourceClaim, ResourceResolution
from tests.service_fixtures import checkpoint, context, make_service, step, workspace


class TestRegistryAliasAndConflictParity(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.f = self.enterContext(make_service(Path(self.tmp.name)))
        self.p = self.f.create(steps=(step("a"), step("b"), step("c")))

    def test_alias_matching_case_sensitivity_unsupported_and_redirects_parity(self):
        # Case-sensitive paths with differing case remain distinct.
        upper = self.f.register(workspace("/synthetic/Alpha", 101, case_insensitive=False), self.p)
        lower = self.f.register(workspace("/synthetic/alpha", 102, case_insensitive=False), self.p)
        self.assertNotEqual(upper, lower)

        # Case-insensitive incoming claim forces folded comparison against case-sensitive stored paths.
        with self.assertRaises(DomainError) as ci_clash:
            self.f.register(workspace("/synthetic/ALPHA", 103, case_insensitive=True), self.p)
        self.assertEqual(ci_clash.exception.code, "resource_conflict")

        # Case-insensitive stored resource forces folded comparison against case-sensitive incoming claim.
        beta = self.f.register(workspace("/synthetic/Beta", 104, case_insensitive=True), self.p)
        with self.assertRaises(DomainError) as cs_clash:
            self.f.register(workspace("/synthetic/beta", 105, case_insensitive=False), self.p)
        self.assertEqual(cs_clash.exception.code, "resource_conflict")
        self.assertEqual(beta, self.f.register(workspace("/synthetic/bEtA", 104, case_insensitive=True), self.p))

        # Reconcile SQL-NULL retired rows one at a time so no unlisted legacy row blocks reconciliation.
        ci_surv = self.f.register(workspace("/synthetic/SurvCI", 106, case_insensitive=True), self.p)
        cs_surv = self.f.register(workspace("/synthetic/SurvCS", 107, case_insensitive=False), self.p)

        def seed_null_one(rid, path):
            def _ins(db):
                db.execute(
                    "INSERT INTO resources(resource_id,host_id,kind,canonical_path,created_at) "
                    "VALUES(?,'synthetic-host','workspace',?,'ts')",
                    (rid, path),
                )
                db.execute(
                    "INSERT INTO aliases(alias_id,host_id,canonical_path,resource_id) "
                    "VALUES(?,'synthetic-host',?,?)",
                    (rid, path, rid),
                )
            self.f.store.write(_ins)

        seed_null_one("null-ci-retired", "/synthetic/LegacyCI")
        self.f.service.execute(self.f.command(
            "reconcile_resources",
            {
                "resource_ids": ("null-ci-retired", ci_surv),
                "canonical_claim": workspace("/synthetic/SurvCI", 106, case_insensitive=True),
                "reason": "attach null legacy to case-insensitive survivor",
            },
            receipt=self.p,
        ))
        seed_null_one("null-cs-retired", "/synthetic/LegacyCS")
        self.f.service.execute(self.f.command(
            "reconcile_resources",
            {
                "resource_ids": ("null-cs-retired", cs_surv),
                "canonical_claim": workspace("/synthetic/SurvCS", 107, case_insensitive=False),
                "reason": "attach null legacy to case-sensitive survivor",
            },
            receipt=self.p,
        ))

        # Folded lookup hits null-ci-retired via inherited case_insensitive=True policy.
        with self.assertRaises(DomainError) as inherited_ci:
            self.f.register(workspace("/synthetic/legacyci", 108, case_insensitive=False), self.p)
        self.assertEqual(inherited_ci.exception.code, "resource_conflict")

        # Case-sensitive lookup misses null-cs-retired when case differs, but matches exact case.
        distinct_cs = self.f.register(workspace("/synthetic/legacycs", 109, case_insensitive=False), self.p)
        self.assertNotEqual(distinct_cs, cs_surv)
        self.assertEqual(
            self.f.register(replace(workspace("/synthetic/LegacyCS", 107, case_insensitive=False), device=None, inode=None), self.p),
            cs_surv,
        )

        # Verify direct (1st call) and indexed (2nd+ call) matches() return identical tuples on every case,
        # including unsupported legacy rows.
        self.f.store.write(lambda db: db.execute(
            "INSERT INTO resources(resource_id,host_id,kind,physical_identity,canonical_path,created_at) "
            "VALUES('opaque-legacy','synthetic-host','workspace','opaque-v0','/synthetic/Opaque','ts')"
        ))

        def check_matches_parity(db):
            probe_claims = [
                workspace("/synthetic/Alpha", 101, case_insensitive=False),
                workspace("/synthetic/ALPHA", 999, case_insensitive=True),
                replace(workspace("/synthetic/opaque", 110, case_insensitive=False), device=None, inode=None),
                replace(workspace("/synthetic/disjoint-path-only", 110, case_insensitive=False), device=None, inode=None),
                workspace("/synthetic/disjoint-phys", 111, case_insensitive=False),
                replace(workspace("/synthetic/legacyci", 112, case_insensitive=False), device=None, inode=None),
                replace(workspace("/synthetic/legacycs", 112, case_insensitive=False), device=None, inode=None),
                ResourceClaim("synthetic-host", "external", None, None, None, False, None, "ext-probe"),
            ]
            # Fresh registry for direct call, shared registry for indexed call.
            indexed_reg = resources._Registry(db)
            # Trigger index build by running one call first, then verify every probe matches fresh direct call.
            first_c, first_a = resources._claim(indexed_reg, probe_claims[0])
            indexed_reg.matches(first_c, first_a)
            for raw_claim in probe_claims:
                direct_reg = resources._Registry(db)
                c1, a1 = resources._claim(direct_reg, raw_claim)
                c2, a2 = resources._claim(indexed_reg, raw_claim)
                direct_res = direct_reg.matches(c1, a1)
                indexed_res = indexed_reg.matches(c2, a2)
                self.assertEqual(direct_res, indexed_res, f"Mismatch for {raw_claim}")
            # Confirm unsupported fail-closed rules on path-only vs physical claims:
            c_op, a_op = resources._claim(indexed_reg, probe_claims[2])
            self.assertEqual(indexed_reg.matches(c_op, a_op), ({"opaque-legacy"}, set(), {"opaque-legacy"}))
            c_dp, a_dp = resources._claim(indexed_reg, probe_claims[3])
            self.assertEqual(indexed_reg.matches(c_dp, a_dp), (set(), set(), set()))
            c_ph, a_ph = resources._claim(indexed_reg, probe_claims[4])
            self.assertEqual(indexed_reg.matches(c_ph, a_ph), (set(), set(), {"opaque-legacy"}))

        self.f.store.read(check_matches_parity)

    def test_conflicting_uses_covering_index_sorting_and_shared_registry_parity(self):
        repo = self.f.register(replace(workspace("/synthetic/repo-x", 200), kind="repository"), self.p)
        ws1 = self.f.register(workspace("/synthetic/repo-x/w1", 201, repository_id=repo), self.p)
        ws2 = self.f.register(workspace("/synthetic/repo-x/w2", 202, repository_id=repo), self.p)
        nested = self.f.register(workspace("/synthetic/repo-x/w1/sub", 203), self.p)
        ext = self.f.register(ResourceClaim("synthetic-host", "external", None, None, None, False, None, "ext-1"), self.p)

        pid = self.p.current_metadata.plan_id
        def seed_uses(db):
            db.execute(
                "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
                "VALUES(?,'att-c','a','w','accepted',1,'v1','{}')",
                (pid,),
            )
            rows = [
                ("u-zzz", ws1, pid, "att-c", None, "workspace", "active", "ts"),
                ("u-aaa", nested, pid, "att-c", None, "workspace", "unresolved", "ts"),
                ("u-mmm", ext, pid, "att-c", None, "external", "active", "ts"),
                ("u-rel-1", ws1, pid, "att-c", None, "workspace", "released", "ts"),
                ("u-rel-2", ws2, pid, "att-c", None, "workspace", "released", "ts"),
            ]
            db.executemany("INSERT INTO resource_uses VALUES(?,?,?,?,?,?,?,?)", rows)

        self.f.store.write(seed_uses)

        def check(db):
            plan = db.execute(
                "EXPLAIN QUERY PLAN SELECT use_id, resource_id, scope FROM resource_uses "
                "WHERE status IN ('active', 'unresolved')"
            ).fetchall()
            detail = " ".join(row[3] for row in plan)
            self.assertIn("idx_resource_uses_live_use_id", detail)

            reg = resources._Registry(db)
            for ids, excl, expected in (
                ((ws1,), False, ("u-aaa", "u-zzz")),
                ((ws2,), False, ()),
                ((ws2,), True, ("u-zzz",)),
                ((ws1, ext), False, ("u-aaa", "u-mmm", "u-zzz")),
                ((), False, ()),
            ):
                self.assertEqual(resources.conflicting_uses(db, ids, excl), expected)
                self.assertEqual(resources.conflicting_uses(db, ids, excl, registry=reg), expected)

        self.f.store.read(check)

    def test_decode_fast_path_and_fallback_parity(self):
        valid_cases = [
            '{"case_insensitive":false,"device":"7","external_identity":null,"inode":"100","v":1}',
            '{"case_insensitive":true,"device":"0","external_identity":null,"inode":"0","v":1}',
            '{"case_insensitive":false,"device":null,"external_identity":null,"inode":null,"v":1}',
            '{"v":1,"device":"7","inode":"100","case_insensitive":false,"external_identity":null}',
            '{"case_insensitive":false,"device":null,"external_identity":"ext-id","inode":null,"v":1}',
            '{"case_insensitive":false,"device":"7","external_identity":null,"inode":"100","v":1}\n',
        ]
        for raw in valid_cases:
            self.assertIsNotNone(resources._decode(raw), raw)

        invalid_cases = [
            None,
            "{broken",
            '{"case_insensitive":false,"device":"7","external_identity":null,"inode":null,"v":1}',
            '{"case_insensitive":false,"device":null,"external_identity":null,"inode":"100","v":1}',
            '{"case_insensitive":false,"device":"07","external_identity":null,"inode":"100","v":1}',
            '{"v":1,"v":1,"device":"7","inode":"100","case_insensitive":false,"external_identity":null}',
            '{"case_insensitive":false,"device":"7","external_identity":null,"inode":"100","v":1,"extra":1}',
        ]
        for raw in invalid_cases:
            self.assertIsNone(resources._decode(raw), repr(raw))


class TestVerifierProvenanceAndSingleScan(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.f = self.enterContext(make_service(Path(self.tmp.name)))
        self.p = self.f.create(steps=tuple(step(f"s{i}", review_required=True) for i in range(4)))
        self.pid = self.p.current_metadata.plan_id
        self.attempts = []
        self.anchors = []
        for i in range(4):
            imp_rid = self.f.register(workspace(f"/synthetic/ver-imp-{i}", 300 + i * 2), self.p)
            ver_rid = self.f.register(workspace(f"/synthetic/ver-rev-{i}", 301 + i * 2), self.p)
            a = self.f.service.execute(self.f.command(
                "assign_step", {"step_id": f"s{i}", "assignee": "worker-a", "context": context(imp_rid)}, receipt=self.p,
            ))
            a = self.f.start(self.p, a)
            self.f.submit(self.p, a, checkpoint())
            v = self.f.service.execute(self.f.command(
                "reserve_verification",
                {"step_id": f"s{i}", "verifier": f"reviewer-{i}", "context": context(ver_rid),
                 "handoff_from": None, "stopped_reason": None},
                receipt=self.p,
            ))
            self.attempts.append(a.committed["attempt_id"])
            self.anchors.append(v.committed["use_id"])

    def test_reservation_projections_scans_plan_events_once_across_all_verified_attempts(self):
        def check(db):
            statements = []
            db.set_trace_callback(statements.append)
            try:
                projected, hidden = resources.reservation_projections(db, self.pid)
            finally:
                db.set_trace_callback(None)
            self.assertEqual(hidden, 0)
            actors = {view.use_id: view.actor for view in projected.values()}
            for i, anchor in enumerate(self.anchors):
                self.assertEqual(actors[anchor], f"reviewer-{i}")
            scans = [s for s in statements if "FROM events WHERE plan_id=" in s and "ORDER BY sequence" in s]
            self.assertEqual(len(scans), 1)

        self.f.store.read(check)

    def test_cross_kind_earlier_mention_and_midstream_duplicate_key_fail_closed(self):
        # 1. Insert a cross-kind mention of anchors[2] BEFORE its genuine reserve_verification.
        target_anchor = self.anchors[2]
        def plant_cross_kind(db):
            first_seq = db.execute("SELECT MIN(sequence) FROM events WHERE plan_id=?", (self.pid,)).fetchone()[0]
            # Replace the earliest plan event (create_plan) payload with a cross-kind use_id mention.
            db.execute(
                "UPDATE events SET payload=? WHERE sequence=?",
                (json.dumps({"use_id": target_anchor, "summary": "tampered"}), first_seq),
            )

        self.f.store.write(plant_cross_kind)
        with self.assertRaises(DomainError) as err:
            self.f.store.read(lambda db: resources.execution_uses(db, self.pid, self.attempts[2]))
        self.assertEqual(err.exception.code, "invalid")

        # In reservation_projections, attempt 0 stays decoded while tampered attempt 2 falls back conservatively.
        projected = self.f.store.read(lambda db: resources.reservation_projections(db, self.pid)[0])
        by_use = {v.use_id: v for v in projected.values()}
        self.assertEqual(by_use[self.anchors[0]].actor, "reviewer-0")
        self.assertEqual(by_use[target_anchor].actor, "")

    def test_midstream_duplicate_key_event_preserves_prior_attempts_and_fails_later_attempts(self):
        # Plant a duplicate-key JSON payload on an event strictly between anchors[0] and anchors[3].
        def plant_dup_key(db):
            seq0 = db.execute(
                "SELECT sequence FROM events WHERE plan_id=? AND kind='reserve_verification' "
                "AND json_extract(payload,'$.use_id')=?", (self.pid, self.anchors[0])
            ).fetchone()[0]
            seq3 = db.execute(
                "SELECT sequence FROM events WHERE plan_id=? AND kind='reserve_verification' "
                "AND json_extract(payload,'$.use_id')=?", (self.pid, self.anchors[3])
            ).fetchone()[0]
            mid_seq = db.execute(
                "SELECT sequence FROM events WHERE plan_id=? AND sequence > ? AND sequence < ? "
                "AND kind='start_step' LIMIT 1", (self.pid, seq0, seq3)
            ).fetchone()[0]
            db.execute("UPDATE events SET payload=? WHERE sequence=?", ('{"dup":1,"dup":2}', mid_seq))

        self.f.store.write(plant_dup_key)
        # Attempt 0's anchor is before the duplicate-key event -> still succeeds.
        self.f.store.read(lambda db: resources.execution_uses(db, self.pid, self.attempts[0]))
        # Attempt 3's anchor is after the duplicate-key event -> must fail closed.
        with self.assertRaises(DomainError) as err:
            self.f.store.read(lambda db: resources.execution_uses(db, self.pid, self.attempts[3]))
        self.assertEqual(err.exception.code, "invalid")

        projected = self.f.store.read(lambda db: resources.reservation_projections(db, self.pid)[0])
        by_use = {v.use_id: v for v in projected.values()}
        self.assertEqual(by_use[self.anchors[0]].actor, "reviewer-0")
        self.assertEqual(by_use[self.anchors[3]].actor, "")

    def test_unpaired_utf16_surrogate_in_verifier_activation_reason_fails_closed(self):
        # Release the verifier on attempts[0] so the released group stays in namespace history,
        # then replace its original reserve_verification activation reason with an unpaired surrogate.
        target_attempt = self.attempts[0]
        target_anchor = self.anchors[0]
        ver_rid = self.f.store.read(lambda db: db.execute(
            "SELECT resource_id FROM resource_uses WHERE use_id=?", (target_anchor,)
        ).fetchone()[0])
        self.f.service.execute(self.f.command(
            "release_resource_use",
            {"use_id": target_anchor, "resource_ids": (ver_rid,), "reason": "done verifying", "stopped": True},
            receipt=self.p,
        ))
        def plant_surrogate(db):
            seq, raw = db.execute(
                "SELECT sequence, payload FROM events WHERE plan_id=? AND kind='reserve_verification' "
                "AND json_extract(payload,'$.use_id')=?", (self.pid, target_anchor)
            ).fetchone()
            payload = json.loads(raw)
            for tr in payload["execution_transitions"]:
                if tr.get("role") == "verification":
                    tr["reason"] = "bad-\ud800-reason"
            # ensure_ascii=True emits valid JSON text with an escaped unpaired UTF-16 surrogate (\ud800).
            db.execute("UPDATE events SET payload=? WHERE sequence=?", (json.dumps(payload, ensure_ascii=True), seq))

        self.f.store.write(plant_surrogate)
        # Direct proof fails closed with invalid.
        with self.assertRaises(DomainError) as err:
            self.f.store.read(lambda db: resources.execution_uses(db, self.pid, target_attempt))
        self.assertEqual(err.exception.code, "invalid")
        # reservation_projections falls back conservatively for that attempt's live implementation use.
        projected = self.f.store.read(lambda db: resources.reservation_projections(db, self.pid)[0])
        impl_uses = self.f.store.read(lambda db: [
            r[0] for r in db.execute(
                "SELECT use_id FROM resource_uses WHERE plan_id=? AND attempt_id=? AND status='active'",
                (self.pid, target_attempt),
            )
        ])
        self.assertEqual(len(impl_uses), 1)
        by_use = {v.use_id: v for v in projected.values()}
        self.assertEqual(by_use[impl_uses[0]].actor, "")
        self.assertEqual(by_use[self.anchors[1]].actor, "reviewer-1")
        # Restore of a backup containing the unpaired surrogate must also fail closed.
        directory = Path(self.tmp.name)
        bkp = directory / "surrogate-bkp.sqlite"
        admin.backup_database(self.f.store, bkp)
        self.f.store.close()
        with self.assertRaises(DomainError):
            admin.restore_database(Config(directory), bkp, preserve_current=directory / "surrogate-pres.sqlite")


class TestOrphanMultiDeclarationAndCorruption(unittest.TestCase):
    def restored_fixture(self, directory: Path):
        with make_service(directory) as f:
            backup = directory / "backup.sqlite"
            admin.backup_database(f.store, backup)
        admin.restore_database(Config(directory), backup, preserve_current=directory / "preserved.sqlite")
        restored = make_service(directory)
        self.addCleanup(restored.cleanup)
        owner = restored.create(creation_id="owner")
        return restored, owner

    def inventory(self, f, owner, works=(), resolutions=(), complete=True):
        return f.service.execute(f.command(
            "resolve_store_hold",
            {
                "backup_cutoff": f.service.read_service_info().restore_cutoff,
                "inventory_complete": complete,
                "absent_work_inventory": works,
                "resource_resolutions": resolutions,
                "reason": "synthetic inventory test",
            },
            receipt=owner,
        ))

    def test_multi_orphan_single_event_scan_and_chained_attachment(self):
        with TemporaryDirectory() as td:
            f, owner = self.restored_fixture(Path(td))
            works = tuple(
                HostWork(f"w-{i}", f"actor-{i}", "running", (), (workspace(f"/synthetic/orph-{i}", 500 + i),), checkpoint().evidence)
                for i in range(5)
            )
            # Also create an unknown orphan and attach identity (creates prior_producer_id chain!).
            self.inventory(f, owner, (*works, HostWork("w-attach", "actor-attach", "unknown", (), (), checkpoint().evidence)), complete=False)
            attached = HostWork("w-attach", "actor-attach", "running", (), (workspace("/synthetic/orph-attach", 599),), checkpoint().evidence)
            self.inventory(f, owner, (*works, attached), complete=True)
            unrelated = f.create(steps=(step("x"),), creation_id="unrelated")

            def check(db):
                statements = []
                db.set_trace_callback(statements.append)
                try:
                    with patch.object(recovery, "_load_restore_producers", wraps=recovery._load_restore_producers) as load_rest:
                        proj, _ = resources.reservation_projections(db, unrelated.current_metadata.plan_id)
                finally:
                    db.set_trace_callback(None)
                self.assertEqual(len(proj), 6)
                self.assertEqual(load_rest.call_count, 1)
                decl_scans = [s for s in statements if "kind='host_work_declared'" in s]
                self.assertEqual(len(decl_scans), 1)

            f.store.read(check)

    def test_orphan_duplicate_corrupt_and_wrong_actor_events_fail_closed(self):
        for corruption in ("duplicate", "dup-key-json", "wrong-actor"):
            with self.subTest(corruption=corruption), TemporaryDirectory() as td:
                f, owner = self.restored_fixture(Path(td))
                works = (
                    HostWork("w-a", "actor-a", "running", (), (workspace("/synthetic/corrupt-a", 601),), checkpoint().evidence),
                    HostWork("w-b", "actor-b", "running", (), (workspace("/synthetic/corrupt-b", 602),), checkpoint().evidence),
                )
                self.inventory(f, owner, works, complete=True)

                def tamper(db):
                    if corruption == "duplicate":
                        row = db.execute(
                            "SELECT actor,published_at,payload FROM events WHERE kind='host_work_declared' LIMIT 1"
                        ).fetchone()
                        db.execute(
                            "INSERT INTO events(kind,actor,published_at,payload) VALUES('host_work_declared',?,?,?)",
                            row,
                        )
                    elif corruption == "dup-key-json":
                        db.execute(
                            "INSERT INTO events(kind,actor,published_at,payload) "
                            "VALUES('host_work_declared','local-administrator','ts','{\"producer_id\":\"x\",\"producer_id\":\"x\"}')"
                        )
                    else:
                        db.execute(
                            "UPDATE events SET actor='worker-a' WHERE sequence="
                            "(SELECT MIN(sequence) FROM events WHERE kind='host_work_declared')"
                        )

                f.store.write(tamper)
                with self.assertRaises(DomainError) as read_err:
                    f.service.read_plan(owner.current_metadata.plan_id)
                self.assertEqual(read_err.exception.code, "invalid")
                with self.assertRaises(DomainError) as hold_err:
                    self.inventory(f, owner, (), (), complete=False)
                self.assertEqual(hold_err.exception.code, "invalid")

    def test_resolve_store_hold_invalidates_orphan_cache_on_same_call_mutations(self):
        with TemporaryDirectory() as td:
            f, owner = self.restored_fixture(Path(td))
            c1 = workspace("/synthetic/multi-1", 610)
            c2 = workspace("/synthetic/multi-2", 611)
            work = HostWork("w-multi", "actor-m", "running", (), (c1, c2), checkpoint().evidence)
            self.inventory(f, owner, (work,), complete=True)
            res_view = f.service.read_plan(owner.current_metadata.plan_id).coordination.reservations[0]
            r1, r2 = res_view.resource_ids
            # Stop both members in two separate resolutions within ONE resolve_store_hold call.
            self.inventory(
                f, owner, (work,),
                (
                    ResourceResolution(None, "w-multi", (r1,), "stopped", "stop first member"),
                    ResourceResolution(None, "w-multi", (r2,), "stopped", "stop second member"),
                ),
                complete=True,
            )
            self.assertEqual(f.service.read_plan(owner.current_metadata.plan_id).coordination.reservations, ())


class TestRestoreAncestryAndStageParity(unittest.TestCase):
    def build_depth_chain(self, directory: Path, depth: int):
        with make_service(directory) as f:
            p = f.create(steps=(step("a"),))
            pid = p.current_metadata.plan_id
            a = f.assign(p, "a")
            aid = a.committed["attempt_id"]
            backup = directory / "base.sqlite"
            admin.backup_database(f.store, backup)
        first = admin.restore_database(Config(directory), backup, preserve_current=directory / "preserved.sqlite")
        leaf_id = first["restore_id"]
        with make_service(directory) as f:
            def seed_chain(db):
                leaf_row = db.execute(
                    "SELECT restore_id,prior_epoch,new_epoch,host_id,source_digest,source_cutoff,payload "
                    "FROM restore_origins WHERE restore_id=?", (leaf_id,),
                ).fetchone()
                leaf_origin = json.loads(leaf_row[6])
                leaf_att = json.loads(db.execute(
                    "SELECT payload FROM restore_attempt_origins WHERE restore_id=? AND plan_id=? AND attempt_id=?",
                    (leaf_id, pid, aid),
                ).fetchone()[0])
                chain = [leaf_id]
                prev_epoch = leaf_row[2]
                prev_gen = leaf_origin["generations"][pid][1]
                prev_att = leaf_att
                prev_holds = [leaf_att["hold"], *leaf_att["source"]["owned_holds"]]
                ts_base = datetime(2026, 10, 6, 15, 0, 0, tzinfo=timezone.utc)
                for idx in range(1, depth):
                    rid = f"depth-{idx:03d}"
                    new_epoch = f"epoch-depth-{idx:03d}"
                    new_gen = f"gen-depth-{idx:03d}"
                    lineage = list(reversed(chain))
                    origin = {
                        **leaf_origin,
                        "restore_id": rid,
                        "source_metadata": {**leaf_origin["source_metadata"], "epoch": prev_epoch},
                        "generations": {pid: [prev_gen, new_gen]},
                        "lineage_restore_ids": lineage,
                        "inherited_inventory": [f"restore-inventory:{x}" for x in lineage],
                    }
                    enc = json.dumps(origin, sort_keys=True)
                    ts = (ts_base + timedelta(seconds=idx)).isoformat()
                    db.execute("INSERT INTO restore_origins VALUES(?,?,?,?,?,?,?)",
                               (rid, prev_epoch, new_epoch, leaf_row[3], leaf_row[4], leaf_row[5], enc))
                    ev = dict(restore_id=rid, epoch=new_epoch, backup_cutoff=leaf_row[5],
                              origin_digest=hashlib.sha256(enc.encode()).hexdigest())
                    db.execute("INSERT INTO events(kind,actor,published_at,payload) VALUES('database_restored','local-administrator',?,?)",
                               (ts, json.dumps(ev, sort_keys=True)))
                    hold_id = uuid.uuid4().hex
                    source_id = f"restore:{rid}:{pid}:{aid}"
                    hold_reason = json.dumps(dict(kind="stale", step_id="a", source_id=source_id,
                                                  reason="Restored ownership requires reconciliation."), sort_keys=True)
                    db.execute("INSERT INTO holds VALUES(?,?,?,1,?)", (hold_id, pid, hold_reason, ts))
                    rec = dict(
                        format=1,
                        source=dict(
                            attempt_row=list(prev_att["restored_row"]),
                            capabilities=leaf_att["source"]["capabilities"],
                            uses=leaf_att["source"]["uses"],
                            owned_holds=list(prev_holds),
                        ),
                        kind="native",
                        prior_restore_id=chain[-1],
                        restored_row=list(prev_att["restored_row"]),
                        hold=[hold_id, hold_reason],
                    )
                    trans = dict(
                        restore_id=rid, attempt_id=aid, step_id="a", from_state="stale",
                        from_version=prev_att["restored_row"][5], to_state="stale",
                        to_version=prev_att["restored_row"][5], hold_id=hold_id, source_id=source_id,
                        record_digest=hashlib.sha256(json.dumps(rec, sort_keys=True).encode()).hexdigest(),
                    )
                    ev_id = db.execute(
                        "INSERT INTO events(plan_id,kind,actor,published_at,payload) VALUES(?,'restore_attempt','local-administrator',?,?)",
                        (pid, ts, json.dumps(trans, sort_keys=True)),
                    ).lastrowid
                    rec["transition"] = dict(trans, event_id=ev_id)
                    db.execute("INSERT INTO restore_attempt_origins VALUES(?,?,?,?)",
                               (rid, pid, aid, json.dumps(rec, sort_keys=True)))
                    chain.append(rid)
                    prev_epoch = new_epoch
                    prev_gen = new_gen
                    prev_att = rec
                    prev_holds = [[hold_id, hold_reason], *prev_holds]
                db.execute("UPDATE installation SET epoch=? WHERE id=1", (prev_epoch,))
                db.execute("UPDATE plans SET generation=? WHERE plan_id=?", (prev_gen, pid))
                return chain

            chain = f.store.write(seed_chain)
        return pid, aid, chain

    def test_depth_30_restored_proof_validates_origins_once_and_catches_midchain_tamper(self):
        with TemporaryDirectory() as td:
            directory = Path(td)
            pid, aid, chain = self.build_depth_chain(directory, depth=30)
            with make_service(directory) as f:
                with patch.object(recovery, "_load_restore_producers", wraps=recovery._load_restore_producers) as load_prod:
                    proof = f.store.read(lambda db: recovery.restored_proof(db, pid, aid))
                self.assertEqual(proof[4], "native")
                self.assertEqual(load_prod.call_count, 1)

                # Tamper mid-chain ancestor origin at depth 15 -> must fail closed.
                mid_rid = chain[15]
                f.store.write(lambda db: db.execute(
                    "UPDATE restore_origins SET source_digest=? WHERE restore_id=?", ("0" * 64, mid_rid),
                ))
                with self.assertRaises(DomainError) as err:
                    f.store.read(lambda db: recovery.restored_proof(db, pid, aid))
                self.assertEqual(err.exception.code, "invalid")

    def test_resolve_attempt_reuses_restored_proof_once_without_redundant_reproofs(self):
        with TemporaryDirectory() as td:
            directory = Path(td)
            shutil.copyfile(Path(__file__).parent / "fixtures/service_v1.sqlite", directory / "planning.sqlite")
            admin.migrate_installation(Config(directory), directory / "backups")
            with make_service(directory) as f:
                admin.backup_database(f.store, directory / "src.sqlite")
            admin.restore_database(Config(directory), directory / "src.sqlite", preserve_current=directory / "pres.sqlite")
            provenance = json.loads((Path(__file__).parent / "fixtures/service_v1_provenance.json").read_text())
            with make_service(directory) as f:
                # 1. Restored imported attempt with unknown context: attach-context proves once.
                pid_unknown = provenance["named_ids"]["imported_plans"][1]
                state = f.service.read_plan(pid_unknown)
                takeover = f.service.execute(replace(
                    f.command("takeover", {"expected_ownership_version": state.metadata.ownership_version, "reason": "takeover"}),
                    plan_id=pid_unknown, generation=state.metadata.generation,
                    expected_revision=state.metadata.revision, ownership_version=state.metadata.ownership_version,
                ))
                att = state.coordination.attempts[0]
                attach_cmd = replace(
                    f.command(
                        "resolve_attempt",
                        {
                            "resolution": "attach-context",
                            "reason": "attach context once",
                            "next_step_state": "pending",
                            "stopped_resource_ids": (),
                            "replacement_assignee": None,
                            "replacement_context": None,
                            "attached_context": ExecutionContextClaims(
                                "non-repository", None, workspace("/synthetic/proof-reuse-imp", 701), False, (), True, None
                            ),
                        },
                        receipt=takeover,
                    ),
                    attempt_id=att.attempt_id, attempt_version=att.version, definition_version=att.definition_version,
                )
                with patch.object(recovery, "_restored_proof_inner", wraps=recovery._restored_proof_inner) as rp_mock:
                    f.service.execute(attach_cmd)
                self.assertEqual(rp_mock.call_count, 1)

                # 2. Release that same restored imported attempt: proves once (not 3-4x).
                att2 = f.service.read_plan(pid_unknown).coordination.attempts[0]
                release_cmd = replace(
                    f.command(
                        "resolve_attempt",
                        {
                            "resolution": "release",
                            "reason": "release once",
                            "next_step_state": "pending",
                            "stopped_resource_ids": (),
                            "replacement_assignee": None,
                            "replacement_context": None,
                            "attached_context": None,
                        },
                        receipt=takeover,
                    ),
                    attempt_id=att2.attempt_id, attempt_version=att2.version, definition_version=att2.definition_version,
                )
                with patch.object(recovery, "_restored_proof_inner", wraps=recovery._restored_proof_inner) as rp_mock:
                    f.service.execute(release_cmd)
                self.assertEqual(rp_mock.call_count, 1)
                self.assertFalse(any(h.kind in ("stale", "identity") for h in f.service.read_plan(pid_unknown).coordination.holds))

    def test_restore_stage_parity_across_mixed_native_verifier_swept_imported_and_chained_attempts(self):
        with TemporaryDirectory() as td:
            directory = Path(td)
            shutil.copyfile(Path(__file__).parent / "fixtures/service_v1.sqlite", directory / "planning.sqlite")
            admin.migrate_installation(Config(directory), directory / "backups")
            provenance = json.loads((Path(__file__).parent / "fixtures/service_v1_provenance.json").read_text())
            with make_service(directory) as f:
                # Attach context to the unknown-context imported plan so store_hold clears and we can
                # also create live native attempts alongside both stale imported obligations.
                imp_unknown_pid = provenance["named_ids"]["imported_plans"][1]
                imp_state = f.service.read_plan(imp_unknown_pid)
                imp_owner = f.service.execute(replace(
                    f.command("takeover", {"expected_ownership_version": imp_state.metadata.ownership_version, "reason": "attach"}),
                    plan_id=imp_unknown_pid, generation=imp_state.metadata.generation,
                    expected_revision=imp_state.metadata.revision, ownership_version=imp_state.metadata.ownership_version,
                ))
                imp_att = imp_state.coordination.attempts[0]
                f.service.execute(replace(
                    f.command(
                        "resolve_attempt",
                        {
                            "resolution": "attach-context",
                            "reason": "attach imported context",
                            "next_step_state": "pending",
                            "stopped_resource_ids": (),
                            "replacement_assignee": None,
                            "replacement_context": None,
                            "attached_context": ExecutionContextClaims(
                                "non-repository", None, workspace("/synthetic/mix-imp-attached", 799), False, (), True, None
                            ),
                        },
                        receipt=imp_owner,
                    ),
                    attempt_id=imp_att.attempt_id, attempt_version=imp_att.version,
                    definition_version=imp_att.definition_version,
                ))
                # Add a plan with assigned, active, submitted+verifier, and swept-stale native attempts.
                p = f.create(steps=(step("s0"), step("s1"), step("s2", review_required=True), step("s3")), creation_id="mixed")
                pid = p.current_metadata.plan_id
                r0 = f.register(workspace("/synthetic/mix-0", 800), p)
                r1 = f.register(workspace("/synthetic/mix-1", 801), p)
                r2 = f.register(workspace("/synthetic/mix-2", 802), p)
                r2v = f.register(workspace("/synthetic/mix-2v", 803), p)
                r3 = f.register(workspace("/synthetic/mix-3", 804), p)
                a0 = f.service.execute(f.command("assign_step", {"step_id": "s0", "assignee": "worker-a", "context": context(r0)}, receipt=p))
                a1 = f.start(p, f.service.execute(f.command("assign_step", {"step_id": "s1", "assignee": "worker-a", "context": context(r1)}, receipt=p)))
                a2 = f.start(p, f.service.execute(f.command("assign_step", {"step_id": "s2", "assignee": "worker-a", "context": context(r2)}, receipt=p)))
                f.submit(p, a2, checkpoint())
                f.service.execute(f.command(
                    "reserve_verification",
                    {"step_id": "s2", "verifier": "reviewer", "context": context(r2v), "handoff_from": None, "stopped_reason": None},
                    receipt=p,
                ))
                a3 = f.service.execute(f.command("assign_step", {"step_id": "s3", "assignee": "worker-a", "context": context(r3)}, receipt=p))
                # Sweep s3 stale (advance clock, sweep all, then confirm s0/s1/s2 so s3 remains swept-stale).
                f.clock.advance(901)
                f.service.execute(f.command("sweep_stale", {}, receipt=p))
                for att in (a0, a1, a2):
                    f.service.execute(f.command(
                        "resolve_attempt",
                        {
                            "resolution": "confirm-owner", "reason": "confirm active", "next_step_state": "pending",
                            "stopped_resource_ids": (), "replacement_assignee": None,
                            "replacement_context": None, "attached_context": None,
                        },
                        receipt=p, attempt=att,
                    ))
                first_bkp = directory / "first.sqlite"
                admin.backup_database(f.store, first_bkp)

            # First restore (processes native assigned/active/submitted+verifier/swept-stale + imported known/unknown).
            admin.restore_database(Config(directory), first_bkp, preserve_current=directory / "pres1.sqlite")
            with make_service(directory) as f:
                second_bkp = directory / "second.sqlite"
                admin.backup_database(f.store, second_bkp)
            # Second restore (processes all of them again as chained restored attempts!).
            admin.restore_database(Config(directory), second_bkp, preserve_current=directory / "pres2.sqlite")

            with make_service(directory) as f:
                # Every single live attempt across both native and imported plans must pass restored_proof!
                live = f.store.read(lambda db: db.execute(
                    "SELECT plan_id, attempt_id, state FROM attempts WHERE state IN ('assigned','active','submitted','stale')"
                ).fetchall())
                self.assertGreaterEqual(len(live), 6)
                for l_pid, l_aid, l_state in live:
                    self.assertEqual(l_state, "stale")
                    f.store.read(lambda db, p=l_pid, a=l_aid: recovery.restored_proof(db, p, a))
                # All capabilities revoked and no active resource_uses remain.
                self.assertEqual(f.store.read(lambda db: db.execute("SELECT COUNT(*) FROM capabilities WHERE revoked=0").fetchone()[0]), 0)
                self.assertEqual(f.store.read(lambda db: db.execute("SELECT COUNT(*) FROM resource_uses WHERE status='active'").fetchone()[0]), 0)
                # Imported plans retained their exact imported kind.
                imp_pid = provenance["named_ids"]["imported_plans"][0]
                imp_aid = f.service.read_plan(imp_pid).coordination.attempts[0].attempt_id
                self.assertEqual(f.store.read(lambda db: recovery.restored_proof(db, imp_pid, imp_aid)[4]), "imported")

    def test_restore_stage_fails_closed_on_corrupt_assign_event_and_detached_prior_restore_id(self):
        # 1. Corrupt assign_step event on a plan fails closed in _restore_stage (even with cached constructors).
        with TemporaryDirectory() as td:
            directory = Path(td)
            with make_service(directory) as f:
                p = f.create(steps=(step("a"), step("b")))
                f.assign(p, "a")
                f.assign(p, "b")
                source = directory / "bad-assign.sqlite"
                admin.backup_database(f.store, source)
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("UPDATE events SET payload='{broken' WHERE kind='assign_step'")
            with self.assertRaises(DomainError):
                admin.restore_database(Config(directory), source, preserve_current=directory / "pres.sqlite")

        # 2. Detached prior_restore_id pointing to an absent restore_id fails closed in restored_proof.
        with TemporaryDirectory() as td:
            directory = Path(td)
            pid, aid, chain = self.build_depth_chain(directory, depth=3)
            with make_service(directory) as f:
                head_rid = chain[-1]
                def corrupt_prior(db):
                    raw = db.execute(
                        "SELECT payload FROM restore_attempt_origins WHERE restore_id=? AND plan_id=? AND attempt_id=?",
                        (head_rid, pid, aid),
                    ).fetchone()[0]
                    rec = json.loads(raw)
                    rec["prior_restore_id"] = "nonexistent-restore-id"
                    unsigned = {k: v for k, v in rec.items() if k != "transition"}
                    rec["transition"]["record_digest"] = hashlib.sha256(
                        json.dumps(unsigned, sort_keys=True).encode()
                    ).hexdigest()
                    ev_payload = {k: v for k, v in rec["transition"].items() if k != "event_id"}
                    db.execute("UPDATE events SET payload=? WHERE sequence=?",
                               (json.dumps(ev_payload, sort_keys=True), rec["transition"]["event_id"]))
                    db.execute(
                        "UPDATE restore_attempt_origins SET payload=? WHERE restore_id=? AND plan_id=? AND attempt_id=?",
                        (json.dumps(rec, sort_keys=True), head_rid, pid, aid),
                    )
                f.store.write(corrupt_prior)
                with self.assertRaises(DomainError) as err:
                    f.store.read(lambda db: recovery.restored_proof(db, pid, aid))
                self.assertEqual(err.exception.code, "invalid")

    def test_native_restore_rejects_contradictory_duplicate_generation_capability(self):
        with TemporaryDirectory() as td:
            directory = Path(td)
            with make_service(directory) as f:
                p = f.create(steps=(step("a"),))
                pid = p.current_metadata.plan_id
                gen = p.current_metadata.generation
                att = f.assign(p, "a")
                aid = att.committed["attempt_id"]
                base_bkp = directory / "base.sqlite"
                admin.backup_database(f.store, base_bkp)

            contradictory_payloads = (
                f'{{"attempt_id":"{aid}","generation":"wrong-gen","generation":"{gen}"}}',
                f'{{"attempt_id":"{aid}","generation":"{gen}","generation":"wrong-gen"}}',
                f'{{"attempt_id":"other","attempt_id":"{aid}","generation":"{gen}"}}',
                f'{{"attempt_id":"{aid}","attempt_id":"other","generation":"{gen}"}}',
            )
            for idx, bad_payload in enumerate(contradictory_payloads):
                src = directory / f"native-bad-{idx}.sqlite"
                shutil.copyfile(base_bkp, src)
                with closing(sqlite3.connect(src)) as db, db:
                    db.execute("UPDATE capabilities SET payload=? WHERE plan_id=? AND role='attempt'", (bad_payload, pid))
                    # Standalone _native_origin must also reject this contradictory payload.
                    plan = recovery.plans._load_plan(db, pid)
                    row = recovery.attempts._attempt_row(db, pid, aid)
                    data = json.loads(row[7])
                    with self.assertRaises(DomainError) as err:
                        recovery._native_origin(db, plan, row, data)
                    self.assertEqual(err.exception.code, "unsupported")
                # Full restore_database (using _restore_stage batch capability load) must fail closed.
                with patch.object(admin, "_restore_stage", wraps=admin._restore_stage) as stage_mock:
                    with self.assertRaises(DomainError) as err:
                        admin.restore_database(Config(directory), src, preserve_current=directory / f"pres-{idx}.sqlite")
                self.assertEqual(stage_mock.call_count, 1)
                self.assertEqual(err.exception.code, "invalid")

    def test_coexisting_native_grants_fail_closed_across_restore_and_confirm_owner(self):
        # Coexisting valid grant + duplicate-key grant must fail closed identically in BOTH
        # batch restore_database and standalone confirm-owner / _native_origin.
        # Coexisting valid grant + clean extra capability for another generation must be refused
        # by restore_database rather than installing an unreconcilable 2-grant authority.
        with TemporaryDirectory() as td:
            directory = Path(td)
            ambiguous_extras: tuple[str, ...] = ()
            with make_service(directory) as f:
                p = f.create(steps=(step("a"),))
                pid = p.current_metadata.plan_id
                gen = p.current_metadata.generation
                att = f.assign(p, "a")
                aid = att.committed["attempt_id"]
                epoch = f.store.read(lambda db: db.execute("SELECT epoch FROM installation").fetchone()[0])
                # Sweep the attempt stale so confirm-owner exercises standalone swept_target -> _native_origin.
                f.clock.advance(901)
                f.service.execute(f.command("sweep_stale", {}, receipt=p))
                swept = f.service.read_plan(pid).coordination.attempts[0]
                base_bkp = directory / "coexist-base.sqlite"
                admin.backup_database(f.store, base_bkp)

                # 1-3 (standalone): Valid grant + duplicate-key grant in all three ambiguous forms.
                ambiguous_extras = (
                    f'{{"attempt_id":"{aid}","generation":"wrong-gen","generation":"{gen}"}}',
                    f'{{"attempt_id":"{aid}","generation":"{gen}","generation":"wrong-gen"}}',
                    f'{{"attempt_id":"other","attempt_id":"{aid}","generation":"{gen}"}}',
                )
                for idx, extra_payload in enumerate(ambiguous_extras):
                    cap_id = f"coexist-dup-{idx}"
                    f.store.write(lambda db, cid=cap_id, pl=extra_payload: db.execute(
                        "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                        "VALUES(?,?,?,?,?,NULL,0,?)",
                        (cid, epoch, pid, "attempt", f"{idx:064x}", pl),
                    ))
                    try:
                        # Standalone _native_origin rejects.
                        def check_standalone(db):
                            pl_obj = recovery.plans._load_plan(db, pid)
                            row = recovery.attempts._attempt_row(db, pid, aid)
                            recovery._native_origin(db, pl_obj, row, json.loads(row[7]))
                        with self.assertRaises(DomainError) as err:
                            f.store.read(check_standalone)
                        self.assertEqual(err.exception.code, "unsupported")

                        # Real confirm-owner command (swept_target -> standalone _native_origin) rejects.
                        confirm_cmd = replace(
                            f.command(
                                "resolve_attempt",
                                {
                                    "resolution": "confirm-owner", "reason": "confirm", "next_step_state": "pending",
                                    "stopped_resource_ids": (), "replacement_assignee": None,
                                    "replacement_context": None, "attached_context": None,
                                },
                                receipt=p,
                            ),
                            attempt_id=swept.attempt_id,
                            attempt_version=swept.version,
                            definition_version=swept.definition_version,
                        )
                        with self.assertRaises(DomainError) as err:
                            f.service.execute(confirm_cmd)
                        self.assertEqual(err.exception.code, "unsupported")
                    finally:
                        f.store.write(lambda db, cid=cap_id: db.execute(
                            "DELETE FROM capabilities WHERE capability_id=?", (cid,)
                        ))

            # Service fixture is now closed so restore_database acquires maintenance_ownership and
            # genuinely invokes _restore_stage (never failing early with 'busy').
            for idx, extra_payload in enumerate(ambiguous_extras):
                cap_id = f"coexist-dup-{idx}"
                src = directory / f"coexist-dup-src-{idx}.sqlite"
                shutil.copyfile(base_bkp, src)
                with closing(sqlite3.connect(src)) as db, db:
                    db.execute(
                        "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                        "VALUES(?,?,?,?,?,NULL,0,?)",
                        (cap_id, epoch, pid, "attempt", f"{idx:064x}", extra_payload),
                    )
                with patch.object(admin, "_restore_stage", wraps=admin._restore_stage) as stage_mock:
                    with self.assertRaises(DomainError) as err:
                        admin.restore_database(Config(directory), src, preserve_current=directory / f"coexist-dup-pres-{idx}.sqlite")
                self.assertEqual(stage_mock.call_count, 1)
                self.assertEqual(err.exception.code, "invalid")

            # 4: Valid grant + extra clean capability row for same attempt_id with another generation:
            # restore_database must refuse to install an unreconcilable 2-grant authority.
            extra_clean = directory / "coexist-clean-src.sqlite"
            shutil.copyfile(base_bkp, extra_clean)
            with closing(sqlite3.connect(extra_clean)) as db, db:
                db.execute(
                    "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                    "VALUES(?,?,?,?,?,NULL,0,?)",
                    ("coexist-other-gen", epoch, pid, "attempt", "b" * 64,
                     json.dumps({"attempt_id": aid, "generation": "other-generation"}, sort_keys=True)),
                )
            with closing(sqlite3.connect(directory / "planning.sqlite")) as db:
                before_epoch = db.execute("SELECT epoch FROM installation").fetchone()[0]
            with patch.object(admin, "_restore_stage", wraps=admin._restore_stage) as stage_mock:
                with self.assertRaises(DomainError) as err:
                    admin.restore_database(Config(directory), extra_clean, preserve_current=directory / "coexist-clean-pres.sqlite")
            self.assertEqual(stage_mock.call_count, 1)
            self.assertEqual(err.exception.code, "unsupported")
            with closing(sqlite3.connect(directory / "planning.sqlite")) as db:
                after_epoch = db.execute("SELECT epoch FROM installation").fetchone()[0]
            self.assertEqual(after_epoch, before_epoch)

    def test_repeated_native_restore_rejects_extra_duplicate_key_capability_symmetrically(self):
        # On a 2nd restore of a native attempt, injecting an extra duplicate-key capability row
        # must fail closed symmetrically whether the target attempt_id is first or second.
        with TemporaryDirectory() as td:
            directory = Path(td)
            with make_service(directory) as f:
                p = f.create(steps=(step("a"),))
                pid = p.current_metadata.plan_id
                att = f.assign(p, "a")
                aid = att.committed["attempt_id"]
                bkp1 = directory / "bkp1.sqlite"
                admin.backup_database(f.store, bkp1)
            admin.restore_database(Config(directory), bkp1, preserve_current=directory / "pres1.sqlite")
            with make_service(directory) as f:
                epoch2 = f.store.read(lambda db: db.execute("SELECT epoch FROM installation").fetchone()[0])
                gen2 = f.store.read(lambda db: db.execute("SELECT generation FROM plans WHERE plan_id=?", (pid,)).fetchone()[0])
                bkp2 = directory / "bkp2.sqlite"
                admin.backup_database(f.store, bkp2)

            cases = (
                ("target-first-active", 0, f'{{"attempt_id":"{aid}","attempt_id":"other","generation":"{gen2}"}}'),
                ("other-first-active", 0, f'{{"attempt_id":"other","attempt_id":"{aid}","generation":"{gen2}"}}'),
                ("target-first-revoked", 1, f'{{"attempt_id":"{aid}","attempt_id":"other","generation":"{gen2}"}}'),
                ("other-first-revoked", 1, f'{{"attempt_id":"other","attempt_id":"{aid}","generation":"{gen2}"}}'),
            )
            for idx, (label, revoked_flag, extra_payload) in enumerate(cases):
                src = directory / f"repeat-dup-{idx}.sqlite"
                shutil.copyfile(bkp2, src)
                with closing(sqlite3.connect(src)) as db, db:
                    db.execute(
                        "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                        "VALUES(?,?,?,?,?,NULL,?,?)",
                        (f"repeat-extra-{idx}", epoch2, pid, "attempt", f"{idx + 10:064x}", revoked_flag, extra_payload),
                    )
                with patch.object(admin, "_restore_stage", wraps=admin._restore_stage) as stage_mock:
                    with self.assertRaises(DomainError, msg=label) as err:
                        admin.restore_database(Config(directory), src, preserve_current=directory / f"repeat-pres-{idx}.sqlite")
                self.assertEqual(stage_mock.call_count, 1, msg=label)
                self.assertEqual(err.exception.code, "unsupported", msg=label)

    def test_sparse_restore_ignores_unrelated_origins(self):
        # Most attempts arrived after the last restore. Only a0 has saved ancestry.
        live = json.dumps([["p", f"a{i}"] for i in range(1000)])
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("""CREATE TABLE restore_attempt_origins(
                restore_id TEXT, plan_id TEXT, attempt_id TEXT, payload TEXT,
                PRIMARY KEY(restore_id, plan_id, attempt_id))""")
            db.executemany("INSERT INTO restore_attempt_origins VALUES(?,?,?,?)", [
                ("head", "p", "a0", '{"prior_restore_id":"prior"}'),
                ("prior", "p", "a0", '{}'),
            ])

            def work():
                ticks = 0
                def progress():
                    nonlocal ticks
                    ticks += 1
                    return 0

                db.set_progress_handler(progress, 100)
                try:
                    rows = list(admin._live_restore_origins(db, live, "head"))
                finally:
                    db.set_progress_handler(None, 0)
                self.assertCountEqual([r[:3] for r in rows], [("head", "p", "a0"), ("prior", "p", "a0")])
                return ticks

            baseline = work()
            db.executemany("INSERT INTO restore_attempt_origins VALUES(?,?,?,?)",
                           ((f"old{i}", "p", "terminal", "{}") for i in range(100)))
            self.assertLess(work(), 2 * baseline)

    def test_restore_stage_preloads_only_live_attempt_origins_and_events(self):
        # Restore a backup with 1 live restored attempt and many unrelated terminal restored attempts
        # across both the same plan and a second completed plan. Verify:
        # 1) restore succeeds and live attempt's full lineage remains verifiable,
        # 2) _restore_stage never fetches any terminal attempt-origin payload or terminal restore event.
        with TemporaryDirectory() as td:
            directory = Path(td)
            n_term_same = 12
            n_term_other = 12
            with make_service(directory) as f:
                p_live = f.create(steps=tuple(step(f"s{i}") for i in range(n_term_same + 1)), creation_id="live-plan")
                pid_live = p_live.current_metadata.plan_id
                r_shared = f.register(workspace("/synthetic/scoped-preload", 8900), p_live)
                live_aid = f.service.execute(f.command(
                    "assign_step",
                    {"step_id": "s0", "assignee": "worker-live", "context": context(r_shared, writes=False)},
                    receipt=p_live,
                )).committed["attempt_id"]
                term_same_aids = []
                for i in range(1, n_term_same + 1):
                    a = f.service.execute(f.command(
                        "assign_step",
                        {"step_id": f"s{i}", "assignee": f"worker-ts-{i}", "context": context(r_shared, writes=False)},
                        receipt=p_live,
                    ))
                    term_same_aids.append(a.committed["attempt_id"])

                p_other = f.create(steps=tuple(step(f"o{i}") for i in range(n_term_other)), creation_id="other-plan")
                pid_other = p_other.current_metadata.plan_id
                term_other_aids = []
                for i in range(n_term_other):
                    a = f.service.execute(f.command(
                        "assign_step",
                        {"step_id": f"o{i}", "assignee": f"worker-to-{i}", "context": context(r_shared, writes=False)},
                        receipt=p_other,
                    ))
                    term_other_aids.append(a.committed["attempt_id"])

                bkp1 = directory / "bkp1.sqlite"
                admin.backup_database(f.store, bkp1)

            # First restore stamps restore_attempt_origins and restore_attempt events for all 25 attempts.
            admin.restore_database(Config(directory), bkp1, preserve_current=directory / "pres1.sqlite")

            # Release every terminal attempt so only (pid_live, live_aid) remains live.
            with make_service(directory) as f:
                for target_pid, target_aids in ((pid_live, term_same_aids), (pid_other, term_other_aids)):
                    st = f.service.read_plan(target_pid)
                    owner = f.service.execute(replace(
                        f.command("takeover", {"expected_ownership_version": st.metadata.ownership_version, "reason": "release terminal"}),
                        plan_id=target_pid, generation=st.metadata.generation,
                        expected_revision=st.metadata.revision, ownership_version=st.metadata.ownership_version,
                    ))
                    by_aid = {a.attempt_id: a for a in st.coordination.attempts}
                    for t_aid in target_aids:
                        att = by_aid[t_aid]
                        f.service.execute(replace(
                            f.command(
                                "resolve_attempt",
                                {
                                    "resolution": "release", "reason": "done terminal", "next_step_state": "pending",
                                    "stopped_resource_ids": (), "replacement_assignee": None,
                                    "replacement_context": None, "attached_context": None,
                                },
                                receipt=owner,
                            ),
                            attempt_id=att.attempt_id, attempt_version=att.version,
                            definition_version=att.definition_version,
                        ))
                bkp2 = directory / "bkp2.sqlite"
                admin.backup_database(f.store, bkp2)

            # Prepare 2nd restore stage and spy on all rows fetched from restore_attempt_origins and events.
            from adaptive_planning.store import admitted_image, inspect_image
            authority = directory / "planning.sqlite"
            meta = inspect_image(authority)
            stage = directory / "stage-scoped.sqlite"
            with admitted_image(bkp2, versions=(1, 2), authority_kind="backup", host_id=meta["host_id"]) as (clone, src_meta, src_digest, src_binding):
                with closing(sqlite3.connect(clone)) as db:
                    admin._copy(db, stage, retain_cutoff=True)

            fetched_origin_keys: list[tuple[str, str]] = []
            fetched_event_aids: list[str] = []
            terminal_set = {(pid_live, a) for a in term_same_aids} | {(pid_other, a) for a in term_other_aids}
            real_connect = admin.sqlite3.connect

            class SpyCursor:
                def __init__(self, inner, sql: str):
                    self._inner = inner
                    self._sql = sql
                    self.lastrowid = inner.lastrowid

                def _record(self, row):
                    if row is None:
                        return None
                    if "restore_attempt_origins" in self._sql and self._sql.lstrip().upper().startswith(("SELECT", "WITH")):
                        fetched_origin_keys.append((row[1], row[2]))
                    elif "FROM events" in self._sql and "WHERE sequence IN" in self._sql:
                        try:
                            ev = json.loads(row[4])
                        except Exception:
                            ev = {}
                        if isinstance(ev, dict) and isinstance(ev.get("attempt_id"), str):
                            fetched_event_aids.append(ev["attempt_id"])
                    return row

                def fetchone(self):
                    return self._record(self._inner.fetchone())

                def fetchall(self):
                    return [self._record(r) for r in self._inner.fetchall()]

                def __iter__(self):
                    for r in self._inner:
                        yield self._record(r)

            class SpyConnection:
                def __init__(self, inner):
                    self._inner = inner

                def execute(self, sql, params=()):
                    return SpyCursor(self._inner.execute(sql, params), sql)

                def __enter__(self):
                    self._inner.__enter__()
                    return self

                def __exit__(self, *args):
                    return self._inner.__exit__(*args)

                def close(self):
                    return self._inner.close()

                def __getattr__(self, name):
                    return getattr(self._inner, name)

            with patch.object(admin.sqlite3, "connect", side_effect=lambda *a, **kw: SpyConnection(real_connect(*a, **kw))), \
                    patch.object(recovery, "restored_proof", wraps=recovery.restored_proof) as proof:
                admin._restore_stage(stage, src_meta, src_digest, src_binding)

            # Terminal grants in the live plan must not be retained in the proof cache.
            cached = proof.call_args.kwargs["cap_cache"]
            self.assertEqual(len(cached), 1)
            self.assertEqual(json.loads(next(iter(cached.values()))[7])["attempt_id"], live_aid)

            # Only the 1 live attempt's origin record and 1 restore_attempt event were preloaded; zero terminal rows!
            self.assertEqual(fetched_origin_keys, [(pid_live, live_aid)])
            self.assertEqual(fetched_event_aids, [live_aid])
            self.assertFalse(any(k in terminal_set for k in fetched_origin_keys))

            # Verify live attempt's chained lineage (depth 2) passes full restored_proof after restore.
            with closing(sqlite3.connect(stage)) as db:
                _, _, rec, _, kind = recovery.restored_proof(db, pid_live, live_aid)
                self.assertEqual(kind, "native")
                self.assertIsNotNone(rec["prior_restore_id"])

    def test_imported_restore_rejects_forbidden_duplicate_key_capability(self):
        with TemporaryDirectory() as td:
            directory = Path(td)
            shutil.copyfile(Path(__file__).parent / "fixtures/service_v1.sqlite", directory / "planning.sqlite")
            admin.migrate_installation(Config(directory), directory / "backups")
            provenance = json.loads((Path(__file__).parent / "fixtures/service_v1_provenance.json").read_text())
            imp_pid = provenance["named_ids"]["imported_plans"][0]
            with make_service(directory) as f:
                imp_aid = f.service.read_plan(imp_pid).coordination.attempts[0].attempt_id
                epoch = f.store.read(lambda db: db.execute("SELECT epoch FROM installation").fetchone()[0])
                base_bkp = directory / "imp-base.sqlite"
                admin.backup_database(f.store, base_bkp)

            forbidden_payloads = (
                f'{{"attempt_id":"{imp_aid}","attempt_id":"other-attempt"}}',
                f'{{"attempt_id":"other-attempt","attempt_id":"{imp_aid}"}}',
            )
            for idx, bad_payload in enumerate(forbidden_payloads):
                src = directory / f"imp-bad-{idx}.sqlite"
                shutil.copyfile(base_bkp, src)
                with closing(sqlite3.connect(src)) as db, db:
                    db.execute(
                        "INSERT INTO capabilities(capability_id,epoch,plan_id,role,secret_hash,valid_until,revoked,payload) "
                        "VALUES(?,?,?,?,?,NULL,0,?)",
                        (f"forbid-{idx}", epoch, imp_pid, "attempt", "a" * 64, bad_payload),
                    )
                    # Standalone _imported_proof rejects in both key orders.
                    with self.assertRaises(DomainError) as err:
                        recovery._imported_proof(db, imp_pid, imp_aid)
                    self.assertEqual(err.exception.code, "invalid")
                # Full restore_database (using _restore_stage batch capability load) rejects in both key orders.
                with patch.object(admin, "_restore_stage", wraps=admin._restore_stage) as stage_mock:
                    with self.assertRaises(DomainError) as err:
                        admin.restore_database(Config(directory), src, preserve_current=directory / f"imp-pres-{idx}.sqlite")
                self.assertEqual(stage_mock.call_count, 1)
                self.assertEqual(err.exception.code, "invalid")

    def test_repeated_restore_scans_origins_events_and_holds_linearly(self):
        with TemporaryDirectory() as td:
            directory = Path(td)
            n_attempts = 12
            with make_service(directory) as f:
                p = f.create(steps=tuple(step(f"s{i}") for i in range(n_attempts)))
                pid = p.current_metadata.plan_id
                r = f.register(workspace("/synthetic/repeat-shared", 8800), p)
                aids = []
                for i in range(n_attempts):
                    a = f.service.execute(f.command(
                        "assign_step",
                        {"step_id": f"s{i}", "assignee": f"worker-{i}", "context": context(r, writes=False)},
                        receipt=p,
                    ))
                    aids.append(a.committed["attempt_id"])
            cfg = Config(directory)
            for k in range(3):
                with make_service(directory) as f:
                    bkp = directory / f"r-{k}.sqlite"
                    admin.backup_database(f.store, bkp)
                admin.restore_database(cfg, bkp, preserve_current=directory / f"p-{k}.sqlite")

            # Prepare 4th restore stage and trace every SQL statement inside _restore_stage.
            with make_service(directory) as f:
                bkp4 = directory / "r-4.sqlite"
                admin.backup_database(f.store, bkp4)
            from adaptive_planning.store import admitted_image, inspect_image
            authority = directory / "planning.sqlite"
            meta = inspect_image(authority)
            stage = directory / "stage-4.sqlite"
            with admitted_image(bkp4, versions=(1, 2), authority_kind="backup", host_id=meta["host_id"]) as (clone, src_meta, src_digest, src_binding):
                with closing(sqlite3.connect(clone)) as db:
                    admin._copy(db, stage, retain_cutoff=True)

            statements: list[str] = []
            real_connect = admin.sqlite3.connect
            def traced_connect(*args, **kwargs):
                conn = real_connect(*args, **kwargs)
                conn.set_trace_callback(statements.append)
                return conn

            with patch.object(admin.sqlite3, "connect", side_effect=traced_connect):
                admin._restore_stage(stage, src_meta, src_digest, src_binding)

            origin_scans = [s for s in statements if "restore_attempt_origins" in s and s.lstrip().upper().startswith(("SELECT", "WITH"))]
            restore_event_scans = [s for s in statements if "FROM events" in s and "WHERE sequence IN" in s]
            hold_scans = [s for s in statements if "FROM holds" in s]
            self.assertEqual(len(origin_scans), 1)
            self.assertEqual(len(restore_event_scans), 1)
            self.assertEqual(len(hold_scans), 1)
            self.assertFalse(any("kind='restore_attempt'" in s for s in statements))

            # Verify every restored attempt passes standalone restored_proof without full-table holds/event scans.
            with closing(sqlite3.connect(stage)) as db:
                standalone_stmts: list[str] = []
                db.set_trace_callback(standalone_stmts.append)
                try:
                    recovery.restored_proof(db, pid, aids[0])
                finally:
                    db.set_trace_callback(None)
                self.assertFalse(any("kind='restore_attempt'" in s for s in standalone_stmts))
                self.assertFalse(any("FROM holds WHERE plan_id=" in s and "hold_id" not in s for s in standalone_stmts))
                for aid in aids[1:]:
                    recovery.restored_proof(db, pid, aid)


if __name__ == "__main__":
    unittest.main()
