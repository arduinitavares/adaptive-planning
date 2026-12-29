"""Regression, parity, and EXPLAIN QUERY PLAN tests for scoped _Registry, read-only bypass, and legacy _execution_uses memoization."""
from __future__ import annotations

from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from adaptive_planning import admin, attempts, plans, resources, schema
from adaptive_planning.config import Config
from adaptive_planning.store import Store
from adaptive_planning.types import (
    DomainError, ExecutionContext, HostWork, ResourceClaim, ResourceResolution,
)
from tests.service_fixtures import FakeClock, checkpoint, context, make_service, step, workspace


def _eqp_lines(db: sqlite3.Connection, sql: str, params=()) -> list[str]:
    return [row[3] for row in db.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]


def _seed_bulk_resources(db: sqlite3.Connection, count: int, *, host_id: str = "synthetic-host") -> tuple[str, str]:
    rows = []
    aliases = []
    for i in range(count):
        rid = f"bulk-res-{i:05d}"
        kind = "repository" if i % 10 == 0 else "workspace"
        parent = None if kind == "repository" else f"bulk-res-{(i // 10) * 10:05d}"
        path = f"/synthetic/bulk/{i:05d}"
        att = json.dumps(
            {"v": 1, "device": "7", "inode": str(50_000 + i), "case_insensitive": False, "external_identity": None},
            sort_keys=True, separators=(",", ":"),
        )
        rows.append((rid, host_id, kind, parent, att, path, "active", "2026-01-01T00:00:00+00:00"))
        aliases.append((f"bulk-al-{i:05d}", host_id, path, rid, "2026-01-01T00:00:00+00:00"))
    db.executemany(
        "INSERT INTO resources(resource_id,host_id,kind,repository_id,physical_identity,canonical_path,status,created_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        rows,
    )
    db.executemany(
        "INSERT INTO aliases(alias_id,host_id,canonical_path,resource_id,created_at) VALUES(?,?,?,?,?)",
        aliases,
    )
    return "bulk-res-00000", "bulk-res-00001"


class TestScopedRegistryQueryPlansAndScaling(unittest.TestCase):
    def test_component_cte_and_legacy_event_queries_use_targeted_indexes(self):
        with make_service() as f:
            p = f.create()
            pid = p.current_metadata.plan_id
            repo_id, ws_id = f.store.write(lambda db: _seed_bulk_resources(db, 200))

            def check(db: sqlite3.Connection):
                cte_plan = _eqp_lines(db, resources._COMPONENT_CTE_SQL, (json.dumps([ws_id]),))
                cte_text = "\n".join(cte_plan)
                self.assertIn("idx_resource_redirects_survivor", cte_text)
                self.assertIn("sqlite_autoindex_resource_redirects_1", cte_text)
                self.assertIn("sqlite_autoindex_resources_1", cte_text)
                self.assertNotIn("SCAN resources", cte_text)
                self.assertNotIn("SCAN resource_redirects", cte_text)

                redir_plan = "\n".join(_eqp_lines(
                    db,
                    "SELECT retired_id, survivor_id FROM resource_redirects "
                    "WHERE retired_id IN (SELECT value FROM json_each(?))",
                    (json.dumps([ws_id, repo_id]),),
                ))
                self.assertIn("sqlite_autoindex_resource_redirects_1", redir_plan)
                self.assertNotIn("SCAN resource_redirects", redir_plan)

                alias_plan = "\n".join(_eqp_lines(
                    db,
                    "SELECT canonical_path, resource_id FROM aliases "
                    "WHERE host_id=? AND resource_id IN (SELECT value FROM json_each(?))",
                    ("synthetic-host", json.dumps([ws_id, repo_id])),
                ))
                self.assertIn("idx_aliases_host_resource", alias_plan)
                self.assertNotIn("SCAN aliases", alias_plan)

                legacy_plan = "\n".join(_eqp_lines(
                    db,
                    resources._LEGACY_EVENTS_INDEXED_SQL,
                    (pid, pid),
                ))
                self.assertIn("MERGE (UNION ALL)", legacy_plan)
                self.assertEqual(legacy_plan.count("idx_events_plan_kind_seq"), 2, legacy_plan)
                self.assertNotIn("SCAN events", legacy_plan)
                self.assertNotIn("TEMP B-TREE", legacy_plan)

            f.store.read(check)

    def test_fanin_redirects_use_survivor_index_and_stay_linear_pre_and_post_analyze(self):
        with make_service() as f:
            fan_in = 2500
            att = json.dumps(
                {"v": 1, "device": "7", "inode": "77777", "case_insensitive": False, "external_identity": None},
                sort_keys=True, separators=(",", ":"),
            )

            def seed_fan_in(db: sqlite3.Connection):
                rows = [("fan-surv", "synthetic-host", "workspace", None, att, "/synthetic/fan/surv", "active", "ts")]
                redirs = []
                aliases = [("fan-al-surv", "synthetic-host", "/synthetic/fan/surv", "fan-surv", "ts")]
                for i in range(fan_in):
                    rid = f"fan-ret-{i:04d}"
                    rows.append((rid, "synthetic-host", "workspace", None, None, f"/synthetic/fan/ret-{i:04d}", "retired", "ts"))
                    redirs.append((rid, "fan-surv", "ts"))
                    aliases.append((f"fan-al-{i:04d}", "synthetic-host", f"/synthetic/fan/ret-{i:04d}", rid, "ts"))
                db.executemany(
                    "INSERT INTO resources(resource_id,host_id,kind,repository_id,physical_identity,canonical_path,status,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    rows,
                )
                db.executemany(
                    "INSERT INTO resource_redirects(retired_id,survivor_id,created_at) VALUES(?,?,?)",
                    redirs,
                )
                db.executemany(
                    "INSERT INTO aliases(alias_id,host_id,canonical_path,resource_id,created_at) VALUES(?,?,?,?,?)",
                    aliases,
                )

            f.store.write(seed_fan_in)
            ctx = context("fan-surv")

            for stage in ("pre-analyze", "post-analyze"):
                if stage == "post-analyze":
                    f.store.write(lambda db: db.execute("ANALYZE"))

                def check(db: sqlite3.Connection, st=stage):
                    eqp_text = "\n".join(_eqp_lines(db, resources._COMPONENT_CTE_SQL, (json.dumps(["fan-surv"]),)))
                    self.assertIn("idx_resource_redirects_survivor", eqp_text, f"{st}:\n{eqp_text}")
                    self.assertNotIn("SCAN d", eqp_text, f"{st} regressed to SCAN d:\n{eqp_text}")

                    import time
                    t0 = time.perf_counter()
                    resolved = resources.resolve_context(db, ctx)
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    self.assertEqual(resolved, ("fan-surv",))
                    # Linear fan-in resolution stays ~10-20 ms; quadratic regression was 194-672 ms.
                    self.assertLess(elapsed_ms, 150.0, f"{st} resolve_context too slow: {elapsed_ms:.1f} ms")

                    scoped = resources._Registry.for_resources(db, ("fan-ret-0000",))
                    self.assertEqual(scoped.resolve("fan-ret-0000"), "fan-surv")
                    self.assertEqual(len(scoped.members("fan-surv")), fan_in + 1)

                f.store.read(check)

            # Verify graceful fallback if idx_resource_redirects_survivor is absent on an unmigrated DB.
            f.store.write(lambda db: db.execute("DROP INDEX IF EXISTS idx_resource_redirects_survivor"))
            self.assertEqual(f.store.read(lambda db: resources.resolve_context(db, ctx)), ("fan-surv",))

    def test_deep_redirect_chain_stays_linear_and_matches_full_registry(self):
        with make_service() as f:
            depth = 500
            att = json.dumps(
                {"v": 1, "device": "7", "inode": "88888", "case_insensitive": False, "external_identity": None},
                sort_keys=True, separators=(",", ":"),
            )

            def seed_chain(db: sqlite3.Connection):
                rows = [("ch-surv", "synthetic-host", "workspace", None, att, "/synthetic/ch/surv", "active", "ts")]
                redirs = []
                for i in range(depth):
                    rid = f"ch-{i:04d}"
                    nxt = "ch-surv" if i == depth - 1 else f"ch-{i + 1:04d}"
                    rows.append((rid, "synthetic-host", "workspace", None, None, f"/synthetic/ch/{i:04d}", "retired", "ts"))
                    redirs.append((rid, nxt, "ts"))
                db.executemany(
                    "INSERT INTO resources(resource_id,host_id,kind,repository_id,physical_identity,canonical_path,status,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    rows,
                )
                db.executemany(
                    "INSERT INTO resource_redirects(retired_id,survivor_id,created_at) VALUES(?,?,?)",
                    redirs,
                )

            f.store.write(seed_chain)

            def check(db: sqlite3.Connection):
                full = resources._Registry(db)
                scoped = resources._Registry.for_resources(db, ("ch-0000",))
                self.assertEqual(scoped.resolve("ch-0000"), full.resolve("ch-0000"))
                self.assertEqual(scoped.resolve("ch-0000"), "ch-surv")
                self.assertEqual(len(scoped.members("ch-surv")), depth + 1)

            f.store.read(check)

    def test_legacy_event_lookup_stays_indexed_post_analyze_with_50k_report_activity_events(self):
        with make_service() as f:
            p = f.create(steps=(step("s0"), step("s1"), step("s2")))
            pid = p.current_metadata.plan_id

            def seed_50k(db: sqlite3.Connection):
                plan = plans._load_plan(db, pid)
                epoch = plans._installation_epoch(db)
                ts = "2026-01-01T00:00:00+00:00"
                for i in range(3):
                    rid = f"l50-r-{i}"
                    aid = f"l50-a-{i}"
                    uid = f"l50-u-{i}"
                    path = f"/synthetic/l50/{i}"
                    att = json.dumps(
                        {"v": 1, "device": "7", "inode": str(91000 + i), "case_insensitive": False, "external_identity": None},
                        sort_keys=True, separators=(",", ":"),
                    )
                    db.execute(
                        "INSERT INTO resources(resource_id,host_id,kind,repository_id,physical_identity,canonical_path,status,created_at) "
                        "VALUES(?,'synthetic-host','workspace',NULL,?,?,'active',?)",
                        (rid, att, path, ts),
                    )
                    db.execute(
                        "INSERT INTO aliases(alias_id,host_id,canonical_path,resource_id,created_at) "
                        "VALUES(?,'synthetic-host',?,?,?)",
                        (f"l50-al-{i}", path, rid, ts),
                    )
                    defn = plan.steps[i].definition
                    payload = {
                        "epoch": epoch, "generation": plan.generation, "definition": defn,
                        "context": plans.to_jsonable(context(rid)), "last_activity": ts, "recovery_required": False,
                    }
                    db.execute(
                        "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
                        "VALUES(?,?,?,?,'accepted',1,?,?)",
                        (pid, aid, f"s{i}", f"worker-{i}", defn["definition_version"], json.dumps(payload, sort_keys=True)),
                    )
                    db.execute(
                        "INSERT INTO resource_uses(use_id,resource_id,plan_id,attempt_id,scope,status,created_at) "
                        "VALUES(?,?,?,?,'workspace','unresolved',?)",
                        (uid, rid, pid, aid, ts),
                    )
                    db.execute(
                        "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                        "VALUES(?,NULL,'assign_step','owner',?,?)",
                        (pid, ts, json.dumps({"attempt_id": aid, "step_id": f"s{i}", "version": 1, "definition_version": "v1"})),
                    )
                db.executemany(
                    "INSERT INTO events(plan_id,plan_revision,kind,actor,origin_worker,relay,published_at,payload) "
                    "VALUES(?,NULL,'report_activity','worker-0','worker-0',NULL,?,'{}')",
                    [(pid, ts)] * 50_000,
                )

            f.store.write(seed_50k)

            for stage in ("pre-analyze", "post-analyze"):
                if stage == "post-analyze":
                    f.store.write(lambda db: db.execute("ANALYZE"))

                def check(db: sqlite3.Connection, st=stage):
                    eqp_text = "\n".join(_eqp_lines(db, resources._LEGACY_EVENTS_INDEXED_SQL, (pid, pid)))
                    self.assertIn("MERGE (UNION ALL)", eqp_text, f"{st}:\n{eqp_text}")
                    self.assertEqual(eqp_text.count("idx_events_plan_kind_seq"), 2, f"{st}:\n{eqp_text}")
                    self.assertNotIn("SCAN events", eqp_text, f"{st}:\n{eqp_text}")
                    self.assertNotIn("TEMP B-TREE", eqp_text, f"{st}:\n{eqp_text}")

                    projected, hidden = resources.reservation_projections(db, pid)
                    self.assertEqual(len(projected), 3)
                    self.assertEqual(hidden, 0)
                    self.assertEqual({v.actor for v in projected.values()}, {"worker-0", "worker-1", "worker-2"})

                f.store.read(check)

            # Verify graceful fallback if idx_events_plan_kind_seq is absent on an unmigrated DB.
            f.store.write(lambda db: db.execute("DROP INDEX IF EXISTS idx_events_plan_kind_seq"))
            projected, hidden = f.store.read(lambda db: resources.reservation_projections(db, pid))
            self.assertEqual(len(projected), 3)
            self.assertEqual(hidden, 0)

    def test_scoped_registry_loads_only_connected_component_not_unrelated_rows(self):
        with make_service() as f:
            repo_id, ws_id = f.store.write(lambda db: _seed_bulk_resources(db, 1000))

            def check(db: sqlite3.Connection):
                statements: list[str] = []
                db.set_trace_callback(statements.append)
                try:
                    scoped = resources._Registry.for_resources(db, (ws_id,))
                    resolved = resources.resolve_context(db, context(ws_id, repository_id=repo_id))
                finally:
                    db.set_trace_callback(None)
                self.assertEqual(resolved, (ws_id,))
                self.assertEqual(set(scoped.rows), {ws_id, repo_id})
                self.assertEqual(scoped.parent(ws_id), repo_id)
                self.assertFalse(
                    any("FROM resources" in s and "WITH RECURSIVE" not in s and "WHERE" not in s for s in statements),
                    f"Unexpected full resources scan: {statements}",
                )

            f.store.read(check)

    def test_ensure_indexes_adds_resource_redirects_survivor_index_to_older_v2_store(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "planning.sqlite"
            clock = FakeClock()
            with Store(db_path, clock, host_id="h1"):
                pass
            with closing(sqlite3.connect(db_path)) as raw:
                raw.execute("DROP INDEX IF EXISTS idx_resource_redirects_survivor")
                raw.commit()
                raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                before = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                self.assertNotIn("idx_resource_redirects_survivor", before)
            with Store(db_path, clock, host_id="h1") as upgraded:
                after = upgraded.read(
                    lambda db: {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                )
                self.assertIn("idx_resource_redirects_survivor", after)


class TestScopedRegistryParityAndFailClosed(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.f = self.enterContext(make_service(Path(self.tmp.name)))
        self.p = self.f.create(steps=(step("a"), step("b"), step("c")))
        self.pid = self.p.current_metadata.plan_id

    def test_multihop_redirect_tree_and_redirected_parent_repo_full_parity(self):
        repo_a = self.f.register(replace(workspace("/synthetic/repo-a", 10), kind="repository", device=None, inode=None), self.p)
        repo_b = self.f.register(replace(workspace("/synthetic/repo-b", 10), kind="repository", device=None, inode=None), self.p)
        repo_surv = self.f.service.execute(self.f.command("reconcile_resources", {
            "resource_ids": (repo_a, repo_b),
            "canonical_claim": replace(workspace("/synthetic/repo-canonical", 10), kind="repository"),
            "reason": "merge repos",
        }, receipt=self.p)).committed["resource_id"]
        repo_ret = repo_b if repo_surv == repo_a else repo_a

        # Workspace attached to retired parent repo, with 2-hop + branching workspace redirect tree:
        # w1 -> w2 -> w3 and w4 -> w3.
        w1 = self.f.register(replace(workspace("/synthetic/ws-1", 11, repository_id=repo_ret), device=None, inode=None), self.p)
        w2 = self.f.register(replace(workspace("/synthetic/ws-2", 11, repository_id=repo_surv), device=None, inode=None), self.p)
        w4 = self.f.register(replace(workspace("/synthetic/ws-4", 11, repository_id=repo_surv), device=None, inode=None), self.p)
        # Reconcile w1 + w2 into w2, then merge (w2, w4) with a new w3 path into w3.
        first_ws = self.f.service.execute(self.f.command("reconcile_resources", {
            "resource_ids": (w1, w2),
            "canonical_claim": workspace("/synthetic/ws-2", 11, repository_id=repo_surv),
            "reason": "first ws merge",
        }, receipt=self.p)).committed["resource_id"]
        w3 = self.f.register(replace(workspace("/synthetic/ws-3", 11, repository_id=repo_surv), device=None, inode=None), self.p)
        final_ws = self.f.service.execute(self.f.command("reconcile_resources", {
            "resource_ids": (first_ws, w4, w3),
            "canonical_claim": workspace("/synthetic/ws-3", 11, repository_id=repo_surv),
            "reason": "second ws merge",
        }, receipt=self.p)).committed["resource_id"]
        self.assertEqual(final_ws, w3)

        # Add unrelated resources so scoped only loads the component.
        self.f.store.write(lambda db: _seed_bulk_resources(db, 100))

        # Seed an active use on retired w1 to test conflicting_uses across the full tree.
        def seed_use(db: sqlite3.Connection):
            db.execute(
                "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
                "VALUES(?,'att-w1','a','worker','accepted',1,'v1','{}')",
                (self.pid,),
            )
            db.execute(
                "INSERT INTO resource_uses(use_id,resource_id,plan_id,attempt_id,scope,status,created_at) "
                "VALUES('use-w1',?,?,'att-w1','workspace','active','ts')",
                (w1, self.pid),
            )
        self.f.store.write(seed_use)

        def check_parity(db: sqlite3.Connection):
            full = resources._Registry(db)
            for seed in (w1, w2, w3, w4):
                with self.subTest(seed=seed):
                    scoped = resources._Registry.for_resources(db, (seed,))
                    self.assertEqual(scoped.resolve(seed), full.resolve(seed))
                    self.assertEqual(
                        {m.resource_id for m in scoped.members(final_ws)},
                        {m.resource_id for m in full.members(final_ws)},
                    )
                    self.assertEqual(
                        {m.resource_id for m in scoped.members(repo_surv)},
                        {m.resource_id for m in full.members(repo_surv)},
                    )
                    self.assertEqual(scoped.parent(seed), full.parent(seed))
                    self.assertEqual(scoped.supported_history(final_ws), full.supported_history(final_ws))
                    self.assertEqual(set(scoped.paths(final_ws)), set(full.paths(final_ws)))
                    self.assertEqual(
                        resources.resolve_context(db, context(seed, repository_id=repo_ret)),
                        resources.resolve_context(db, context(seed, repository_id=repo_ret), registry=full),
                    )
                    self.assertEqual(
                        resources.canonical_context(db, context(seed, repository_id=repo_ret)),
                        resources.canonical_context(db, context(seed, repository_id=repo_ret), registry=full),
                    )
                    self.assertEqual(
                        resources.conflicting_uses(db, (seed,), False),
                        resources.conflicting_uses(db, (seed,), False, registry=full),
                    )
                    self.assertEqual(resources.conflicting_uses(db, (seed,), False), ("use-w1",))

        self.f.store.read(check_parity)

    def test_redirect_cycle_terminates_and_fails_closed_identically_to_full_registry(self):
        a = self.f.register(workspace("/synthetic/cyc-a", 20), self.p)
        b = self.f.register(workspace("/synthetic/cyc-b", 21), self.p)

        def create_cycle(db: sqlite3.Connection):
            db.execute("DROP TRIGGER IF EXISTS trg_resource_redirects_no_cycle_insert")
            db.execute("UPDATE resources SET status='retired' WHERE resource_id IN (?, ?)", (a, b))
            db.execute("INSERT INTO resource_redirects(retired_id, survivor_id, created_at) VALUES(?, ?, 'ts')", (a, b))
            db.execute("INSERT INTO resource_redirects(retired_id, survivor_id, created_at) VALUES(?, ?, 'ts')", (b, a))

        self.f.store.write(create_cycle)

        def check(db: sqlite3.Connection):
            with self.assertRaises(DomainError) as full_err:
                resources._Registry(db)
            with self.assertRaises(DomainError) as scoped_err:
                resources._Registry.for_resources(db, (a,))
            self.assertEqual(scoped_err.exception.code, full_err.exception.code)
            self.assertEqual(scoped_err.exception.code, "held")
            self.assertEqual(str(scoped_err.exception), str(full_err.exception))

        self.f.store.read(check)

    def test_contradictory_inbound_history_fails_closed_even_when_seeded_from_survivor_and_rolls_back_atomically(self):
        good = self.f.register(workspace("/synthetic/good-ws", 30), self.p)
        surv = self.f.register(workspace("/synthetic/surv-ws", 31), self.p)
        bad_ret = self.f.register(workspace("/synthetic/bad-ret", 32), self.p)

        def corrupt_history(db: sqlite3.Connection):
            # Retire bad_ret (inode 32) into surv (inode 31) -> contradictory physical history!
            db.execute("UPDATE resources SET status='retired' WHERE resource_id=?", (bad_ret,))
            db.execute(
                "INSERT INTO resource_redirects(retired_id, survivor_id, created_at) VALUES(?, ?, 'ts')",
                (bad_ret, surv),
            )

        self.f.store.write(corrupt_history)

        def check(db: sqlite3.Connection):
            with self.assertRaises(DomainError) as full_err:
                resources._Registry(db)
            with self.assertRaises(DomainError) as scoped_err:
                resources._Registry.for_resources(db, (surv,))
            self.assertEqual(scoped_err.exception.code, "held")
            self.assertEqual(str(scoped_err.exception), str(full_err.exception))

            # Dynamic expansion on an existing scoped registry must roll back completely on failure
            # so a second resolve(surv) cannot observe stale partially-populated roots!
            reg = resources._Registry.for_resources(db, (good,))
            self.assertEqual(reg.resolve(good), good)
            for _ in range(2):
                with self.assertRaises(DomainError) as dyn_err:
                    reg.resolve(surv)
                self.assertEqual(dyn_err.exception.code, "held")
                self.assertNotIn(surv, reg.rows)
                self.assertNotIn(surv, reg.roots)
                self.assertNotIn(bad_ret, reg.rows)

        self.f.store.read(check)

    def test_corrupt_orphan_alias_and_dangling_redirect_fail_closed_in_scoped_component(self):
        ws = self.f.register(workspace("/synthetic/corrupt-target", 40), self.p)
        with TemporaryDirectory() as td:
            db_path = Path(td) / "corrupt.sqlite"
            with closing(sqlite3.connect(db_path)) as db:
                schema.initialize_schema(db)
                db.execute("PRAGMA foreign_keys = OFF")
                db.execute(
                    "INSERT INTO installation(id,epoch,schema_version,host_id,authority_kind,created_at) "
                    "VALUES(1,'e1',2,'h1','authority','ts')"
                )
                att = json.dumps(
                    {"v": 1, "device": "7", "inode": "40", "case_insensitive": False, "external_identity": None},
                    sort_keys=True, separators=(",", ":"),
                )
                # Case 1: orphan alias pointing to missing resource id
                db.execute("INSERT INTO aliases VALUES('al-orphan','h1','/synthetic/orphan','missing-rid','ts')")
                with self.assertRaises(DomainError) as full_err:
                    resources._Registry(db)
                with self.assertRaises(DomainError) as scoped_err:
                    resources._Registry.for_resources(db, ("missing-rid",))
                self.assertEqual(scoped_err.exception.code, full_err.exception.code)
                self.assertEqual(str(scoped_err.exception), str(full_err.exception))

                # Case 2: dangling redirect target
                db.execute("DELETE FROM aliases")
                db.execute(
                    "INSERT INTO resources VALUES(?,'h1','workspace',NULL,?,'/synthetic/d','retired','ts')",
                    (ws, att),
                )
                db.execute("INSERT INTO resource_redirects VALUES(?,'ghost-survivor','ts')", (ws,))
                with self.assertRaises(DomainError) as full_err2:
                    resources._Registry(db)
                with self.assertRaises(DomainError) as scoped_err2:
                    resources._Registry.for_resources(db, (ws,))
                self.assertEqual(scoped_err2.exception.code, full_err2.exception.code)
                self.assertEqual(str(scoped_err2.exception), str(full_err2.exception))

    def test_dynamic_expansion_and_matches_promotion_parity(self):
        w1 = self.f.register(workspace("/synthetic/dyn-1", 50), self.p)
        w2 = self.f.register(workspace("/synthetic/dyn-2", 51), self.p)

        def check(db: sqlite3.Connection):
            scoped = resources._Registry.for_resources(db, (w1,))
            self.assertEqual(set(scoped.rows), {w1})
            self.assertEqual(scoped.resolve(w2), w2)
            self.assertEqual(set(scoped.rows), {w1, w2})
            with self.assertRaises(DomainError) as nf:
                scoped.resolve("nonexistent-resource")
            self.assertEqual(nf.exception.code, "not_found")

            # matches() promotes scoped registry to full so no candidate is ever missed.
            scoped2 = resources._Registry.for_resources(db, (w1,))
            full = resources._Registry(db)
            probe = workspace("/synthetic/dyn-2", 51)
            c1, a1 = resources._claim(scoped2, probe)
            c2, a2 = resources._claim(full, probe)
            self.assertEqual(scoped2.matches(c1, a1), full.matches(c2, a2))

        self.f.store.read(check)

    def test_unicode_casefold_non_v1_and_decode_fast_path_parity(self):
        # Unicode casefolding cases where Python casefold() differs from SQLite ASCII COLLATE NOCASE:
        # Kelvin sign U+212A -> 'k', long s U+017F -> 's', sharp s 'ß' -> 'ss', accented 'É' -> 'é'.
        k_rid = self.f.register(workspace("/synthetic/kelvin-\u212a", 60, case_insensitive=True), self.p)
        s_rid = self.f.register(workspace("/synthetic/long-\u017f", 61, case_insensitive=True), self.p)
        ss_rid = self.f.register(workspace("/synthetic/stra\u00dfe", 62, case_insensitive=True), self.p)
        e_rid = self.f.register(workspace("/synthetic/caf\u00c9", 63, case_insensitive=True), self.p)

        # Same physical key + ASCII/Unicode casefolded alias resolves to the exact same canonical resource.
        self.assertEqual(self.f.register(workspace("/synthetic/kelvin-k", 60, case_insensitive=True), self.p), k_rid)
        self.assertEqual(self.f.register(workspace("/synthetic/long-s", 61, case_insensitive=True), self.p), s_rid)
        self.assertEqual(self.f.register(workspace("/synthetic/STRASSE", 62, case_insensitive=True), self.p), ss_rid)
        self.assertEqual(self.f.register(workspace("/synthetic/caf\u00e9", 63, case_insensitive=True), self.p), e_rid)

        # Different physical key with ASCII path colliding via Unicode casefold MUST raise resource_conflict.
        for colliding_path, inode in (
            ("/synthetic/kelvin-K", 64),
            ("/synthetic/long-S", 65),
            ("/synthetic/strasse", 66),
            ("/synthetic/caf\u00e9", 67),
        ):
            with self.subTest(colliding_path=colliding_path):
                with self.assertRaises(DomainError) as err:
                    self.f.register(workspace(colliding_path, inode, case_insensitive=False), self.p)
                self.assertEqual(err.exception.code, "resource_conflict")

        # Exhaustive _decode fast-path vs json.loads parity.
        def slow_decode(raw):
            if raw is None:
                return None
            try:
                value = json.loads(raw, object_pairs_hook=resources._unique_object)
            except (ValueError, TypeError, RecursionError):
                return None
            if (not isinstance(value, dict) or set(value) != resources._FIELDS
                    or type(value["v"]) is not int or value["v"] != 1):
                return None
            device, inode, case, external = (
                value[k] for k in ("device", "inode", "case_insensitive", "external_identity")
            )
            if type(case) is not bool:
                return None
            if (device is not None or inode is not None) and not (resources._decimal(device) and resources._decimal(inode)):
                return None
            if external is not None and (not isinstance(external, str) or not external or "\0" in external
                                         or len(external) > resources.MAX_TEXT_LEN):
                return None
            return resources._Attestation(device, inode, case, external)

        samples = [
            None,
            "",
            "{broken",
            '{"case_insensitive":false,"device":"0","external_identity":null,"inode":"0","v":1}',
            '{"case_insensitive":true,"device":"7","external_identity":null,"inode":"99999999999999999999","v":1}',
            '{"case_insensitive":false,"device":null,"external_identity":null,"inode":null,"v":1}',
            '{"case_insensitive":true,"device":null,"external_identity":"ext-plain-1","inode":null,"v":1}',
            '{"case_insensitive":false,"device":null,"external_identity":"ext-unicode-\u00e9","inode":null,"v":1}',
            '{"case_insensitive":false,"device":null,"external_identity":"ext\\"quote\\\\slash","inode":null,"v":1}',
            '{"case_insensitive":false,"device":null,"external_identity":"ext\\u0000nul","inode":null,"v":1}',
            '{"case_insensitive":false,"device":null,"external_identity":"ext\\\\u0000lit","inode":null,"v":1}',
            '{"case_insensitive":false,"device":"07","external_identity":null,"inode":"1","v":1}',
            '{"case_insensitive":false,"device":"\u0667","external_identity":null,"inode":"1","v":1}',
            '{"case_insensitive":false,"device":"7","external_identity":null,"inode":"1","v":1,"v":1}',
            '{"v":1,"device":"7","inode":"1","case_insensitive":false,"external_identity":null}',
            '{"case_insensitive":false,"device":"7","external_identity":null,"inode":"1","v":2}',
            '{"case_insensitive":false,"device":null,"external_identity":"","inode":null,"v":1}',
            '{"case_insensitive":false,"device":null,"external_identity":"' + ("a" * (resources.MAX_TEXT_LEN + 1)) + '","inode":null,"v":1}',
            '{"case_insensitive":false,"device":"' + ("9" * 1024) + '","external_identity":null,"inode":"1","v":1}',
            '{"case_insensitive":false,"device":"' + ("9" * 1025) + '","external_identity":null,"inode":"1","v":1}',
        ]
        for raw in samples:
            with self.subTest(raw=repr(raw)[:64]):
                self.assertEqual(resources._decode(raw), slow_decode(raw))

        # Non-v1 / duplicate-key row in DB must still hold register_claim and resolve_context.
        self.f.store.write(lambda db: db.execute(
            "INSERT INTO resources(resource_id,host_id,kind,physical_identity,canonical_path,status,created_at) "
            "VALUES('dup-key-legacy','synthetic-host','workspace',?,'/synthetic/dup-legacy','active','ts')",
            ('{"v":1,"v":1,"device":"7","inode":"999","case_insensitive":false,"external_identity":null}',),
        ))
        with self.assertRaises(DomainError) as reg_err:
            self.f.register(workspace("/synthetic/blocked-by-dup", 68), self.p)
        self.assertEqual(reg_err.exception.code, "held")
        with self.assertRaises(DomainError) as res_err:
            self.f.store.read(lambda db: resources.resolve_context(db, context("dup-key-legacy")))
        self.assertEqual(res_err.exception.code, "held")

    def test_register_and_reconcile_validate_without_a_second_registry(self):
        self.f.store.write(lambda db: _seed_bulk_resources(db, 100))
        seed_calls: list[tuple[bool, object]] = []
        real_init = resources._Registry.__init__

        def track_init(self_reg, db, *, seed_ids=None):
            seed_calls.append((seed_ids is None, seed_ids))
            return real_init(self_reg, db, seed_ids=seed_ids)

        with mock.patch.object(resources._Registry, "__init__", track_init), mock.patch.object(
            resources._Registry, "_validate_registered", autospec=True, side_effect=resources._Registry._validate_registered,
        ) as validate:
            a = self.f.register(replace(workspace("/synthetic/scoped-post-a", 70), device=None, inode=None), self.p)
        validate.assert_called_once()
        self.assertEqual(seed_calls, [(True, None)])

        b = self.f.register(replace(workspace("/synthetic/scoped-post-b", 70), device=None, inode=None), self.p)
        seed_calls.clear()
        with mock.patch.object(resources._Registry, "__init__", track_init), mock.patch.object(
            resources._Registry, "_validate_reconciled", autospec=True, side_effect=resources._Registry._validate_reconciled,
        ) as validate:
            self.f.service.execute(self.f.command("reconcile_resources", {
                "resource_ids": (a, b),
                "canonical_claim": workspace("/synthetic/scoped-post-c", 70),
                "reason": "scoped post-write check",
            }, receipt=self.p))
        validate.assert_called_once()
        self.assertEqual(seed_calls, [(True, None)])


class TestReadOnlyBypassParity(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.f = self.enterContext(make_service(Path(self.tmp.name)))
        self.p = self.f.create(steps=(step("a"), step("b", ("a",))))
        self.pid = self.p.current_metadata.plan_id
        self.f.store.write(lambda db: _seed_bulk_resources(db, 200))

    def test_pure_readonly_lifecycle_never_constructs_registry(self):
        with mock.patch.object(resources, "_Registry", wraps=resources._Registry) as reg_spy:
            assigned = self.f.service.execute(self.f.command("assign_step", {
                "step_id": "a", "assignee": "worker-a", "context": context(None, writes=False),
            }, receipt=self.p))
            started = self.f.start(self.p, assigned)
            cp = checkpoint()
            self.f.submit(self.p, started, cp)
            # Reopen read-only submitted attempt without constructing _Registry.
            cur = self.f.service.read_plan(self.pid)
            att = next(x for x in cur.coordination.attempts if x.attempt_id == started.committed["attempt_id"])
            reopen_cmd = replace(
                self.f.command("reopen_attempt", {"reason": "re-check read-only"}, receipt=self.p),
                attempt_id=att.attempt_id, attempt_version=att.version, definition_version=att.definition_version,
            )
            reopened = self.f.service.execute(reopen_cmd)
            self.assertEqual(reg_spy.call_count, 0, "Pure read-only lifecycle must not instantiate _Registry")

            # Also verify resolve_context and canonical_context skip _Registry on empty read-only.
            self.assertEqual(self.f.store.read(lambda db: resources.resolve_context(db, context(None, writes=False))), ())
            ro = context(None, writes=False)
            self.assertEqual(self.f.store.read(lambda db: resources.canonical_context(db, ro)), ro)
            self.assertEqual(reg_spy.call_count, 0)

            # Resubmit with a fresh artifact version, accept step a, then bind_availability on step b.
            art2 = replace(cp.artifact, version="v2")
            cp2 = replace(
                cp,
                artifact=art2,
                evidence=tuple(replace(ev, artifact=art2) for ev in cp.evidence),
            )
            self.f.submit(self.p, reopened, cp2)
            acc = self.f.accept(self.p, reopened, cp2)
            assigned_b = self.f.service.execute(self.f.command("assign_step", {
                "step_id": "b", "assignee": "worker-a", "context": context(None, writes=False),
            }, receipt=self.p))
            from adaptive_planning.types import Availability
            binding_code = Availability("a", acc.committed["result_version"], "ancestor", "base-1", None, cp2.evidence[0])
            bind_cmd = replace(
                self.f.command("bind_availability", {"bindings": (binding_code,), "checked_base": "base-1"}, receipt=self.p),
                attempt_id=assigned_b.committed["attempt_id"],
                attempt_version=1,
                definition_version=assigned_b.committed["definition_version"],
            )
            self.f.service.execute(bind_cmd)
            self.assertEqual(reg_spy.call_count, 0)

    def test_malformed_and_nonempty_readonly_contexts_do_not_bypass_validation(self):
        # Invalid read-only shapes must fail closed with DomainError("invalid").
        bad_contexts = (
            ExecutionContext("read-only", None, None, False, (), True, None),
            ExecutionContext("read-only", None, None, True, (), False, None),
            ExecutionContext("read-only", None, None, False, (), 0, None),  # type: ignore[arg-type]
            ExecutionContext("read-only", None, None, 0, (), False, None),  # type: ignore[arg-type]
            ExecutionContext("read-only", "", None, False, (), False, None),
            ExecutionContext("read-only", None, "", False, (), False, None),
            ExecutionContext("read-only", None, None, False, ("",), False, None),
            "not-a-context",
        )
        for bad in bad_contexts:
            with self.subTest(bad=bad):
                with self.assertRaises(DomainError) as err:
                    self.f.store.read(lambda db, c=bad: resources.resolve_context(db, c))
                self.assertEqual(err.exception.code, "invalid")

        # Non-empty read-only referencing an unknown or legacy resource must still validate via scoped _Registry.
        with self.assertRaises(DomainError) as nf:
            self.f.store.read(lambda db: resources.resolve_context(db, context("no-such-ws", writes=False)))
        self.assertEqual(nf.exception.code, "not_found")

        # Tampered owned resource_use on a pure read-only attempt must still be caught on start_step!
        assigned = self.f.service.execute(self.f.command("assign_step", {
            "step_id": "a", "assignee": "worker-a", "context": context(None, writes=False),
        }, receipt=self.p))
        aid = assigned.committed["attempt_id"]
        self.f.store.write(lambda db: db.execute(
            "INSERT INTO resource_uses(use_id,resource_id,plan_id,attempt_id,scope,status,created_at) "
            "VALUES('rogue-use','bulk-res-00001',?,?,'workspace','active','ts')",
            (self.pid, aid),
        ))
        with self.assertRaises(DomainError) as err:
            self.f.start(self.p, assigned)
        self.assertEqual(err.exception.code, "invalid")


class TestLegacyExecutionUsesMemoization(unittest.TestCase):
    def _seed_legacy_plan(self, f, n_attempts: int = 40, n_events: int = 100):
        steps = tuple(step(f"ls-{i:03d}") for i in range(n_attempts))
        p = f.create(steps=steps)
        pid = p.current_metadata.plan_id

        def seed(db: sqlite3.Connection):
            plan = plans._load_plan(db, pid)
            epoch = plans._installation_epoch(db)
            ts = "2026-01-01T00:00:00+00:00"
            for i in range(n_attempts):
                rid = f"leg-r-{i:03d}"
                aid = f"leg-a-{i:03d}"
                uid = f"leg-u-{i:03d}"
                sid = f"ls-{i:03d}"
                path = f"/synthetic/leg/{i:03d}"
                att_json = json.dumps(
                    {"v": 1, "device": "7", "inode": str(7000 + i), "case_insensitive": False, "external_identity": None},
                    sort_keys=True, separators=(",", ":"),
                )
                db.execute(
                    "INSERT INTO resources(resource_id,host_id,kind,repository_id,physical_identity,canonical_path,status,created_at) "
                    "VALUES(?,'synthetic-host','workspace',NULL,?,?,'active',?)",
                    (rid, att_json, path, ts),
                )
                db.execute(
                    "INSERT INTO aliases(alias_id,host_id,canonical_path,resource_id,created_at) "
                    "VALUES(?,'synthetic-host',?,?,?)",
                    (f"leg-al-{i:03d}", path, rid, ts),
                )
                defn = plan.steps[i].definition
                payload = {
                    "epoch": epoch,
                    "generation": plan.generation,
                    "definition": defn,
                    "context": plans.to_jsonable(context(rid)),
                    "last_activity": ts,
                    "recovery_required": False,
                }
                db.execute(
                    "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
                    "VALUES(?,?,?,?,'accepted',1,?,?)",
                    (pid, aid, sid, f"legacy-worker-{i}", defn["definition_version"], json.dumps(payload, sort_keys=True)),
                )
                db.execute(
                    "INSERT INTO resource_uses(use_id,resource_id,plan_id,attempt_id,scope,status,created_at) "
                    "VALUES(?,?,?,?,'workspace','unresolved',?)",
                    (uid, rid, pid, aid, ts),
                )
            for j in range(n_events):
                db.execute(
                    "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                    "VALUES(?,NULL,'assign_step','owner',?,?)",
                    (pid, ts, json.dumps({
                        "attempt_id": f"leg-a-{j % n_attempts:03d}",
                        "step_id": f"ls-{j % n_attempts:03d}",
                        "version": 1,
                        "definition_version": "v1",
                    })),
                )

        f.store.write(seed)
        return p, pid

    def test_legacy_reservation_projections_scans_events_once_and_matches_unscanned_parity(self):
        with make_service() as f:
            _, pid = self._seed_legacy_plan(f, n_attempts=40, n_events=100)

            def check(db: sqlite3.Connection):
                statements: list[str] = []
                db.set_trace_callback(statements.append)
                try:
                    projected, hidden = resources.reservation_projections(db, pid)
                finally:
                    db.set_trace_callback(None)
                self.assertEqual(len(projected), 40)
                self.assertEqual(hidden, 0)
                legacy_scans = [
                    s for s in statements
                    if "kind='assign_step'" in s and "kind='reserve_verification'" in s
                ]
                self.assertEqual(len(legacy_scans), 1, f"Expected single legacy event scan, got {len(legacy_scans)}")

                # Verify exact decoded output for every single attempt vs scanner=None.
                by_attempt = {v.attempt_id: v for v in projected.values()}
                for i in range(40):
                    aid = f"leg-a-{i:03d}"
                    self.assertEqual(by_attempt[aid].actor, f"legacy-worker-{i}")
                    self.assertEqual(by_attempt[aid].resource_ids, (f"leg-r-{i:03d}",))
                    ns_unscanned, _ = resources.execution_uses(db, pid, aid, scanner=None)
                    self.assertEqual(ns_unscanned["source"]["assignee"], f"legacy-worker-{i}")

            f.store.read(check)

    def test_legacy_scanner_parity_on_blocked_events_and_corrupt_json_payloads(self):
        for corruption in ("none", "malformed-after", "malformed-before", "dup-key-after", "non-object-after"):
            with self.subTest(corruption=corruption), make_service() as f:
                _, pid = self._seed_legacy_plan(f, n_attempts=4, n_events=4)

                def mutate(db: sqlite3.Connection):
                    ts = "2026-01-01T00:00:01+00:00"
                    if corruption == "malformed-before":
                        first_seq = db.execute(
                            "SELECT MIN(sequence) FROM events WHERE plan_id=? AND kind='assign_step'", (pid,)
                        ).fetchone()[0]
                        db.execute("UPDATE events SET payload='{broken-json' WHERE sequence=?", (first_seq,))
                    # Mark leg-a-001 with explicit execution_transitions on assign_step
                    db.execute(
                        "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                        "VALUES(?,NULL,'assign_step','owner',?,?)",
                        (pid, ts, json.dumps({"attempt_id": "leg-a-001", "execution_transitions": []})),
                    )
                    # Mark leg-a-002 with reserve_verification use_id
                    db.execute(
                        "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                        "VALUES(?,NULL,'reserve_verification','owner',?,?)",
                        (pid, ts, json.dumps({"attempt_id": "leg-a-002", "use_id": "u-ver"})),
                    )
                    if corruption == "malformed-after":
                        db.execute(
                            "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                            "VALUES(?,NULL,'reserve_verification','owner',?,'{broken-json')",
                            (pid, ts),
                        )
                    elif corruption == "dup-key-after":
                        db.execute(
                            "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                            "VALUES(?,NULL,'reserve_verification','owner',?,'{\"attempt_id\":\"x\",\"attempt_id\":\"y\"}')",
                            (pid, ts),
                        )
                    elif corruption == "non-object-after":
                        db.execute(
                            "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                            "VALUES(?,NULL,'reserve_verification','owner',?,'[1,2,3]')",
                            (pid, ts),
                        )

                f.store.write(mutate)

                def check(db: sqlite3.Connection):
                    scanner = resources._PlanUseEventScanner(db, pid)
                    try:
                        for i in range(4):
                            aid = f"leg-a-{i:03d}"
                            try:
                                ref = ("ok", resources.execution_uses(db, pid, aid, scanner=None)[0])
                            except DomainError as e:
                                ref = ("err", e.code, str(e))
                            try:
                                got = ("ok", resources.execution_uses(db, pid, aid, scanner=scanner)[0])
                            except DomainError as e:
                                got = ("err", e.code, str(e))
                            self.assertEqual(got, ref, f"Parity mismatch for {aid} under {corruption}")
                    finally:
                        scanner.close()

                f.store.read(check)

    def test_modern_plan_never_executes_legacy_event_scan(self):
        with make_service() as f:
            p = f.create(steps=(step("a"), step("b")))
            pid = p.current_metadata.plan_id
            w1 = f.register(workspace("/synthetic/mod-1", 80), p)
            w2 = f.register(workspace("/synthetic/mod-2", 81), p)
            f.service.execute(f.command("assign_step", {
                "step_id": "a", "assignee": "w1", "context": context(w1),
            }, receipt=p))
            f.service.execute(f.command("assign_step", {
                "step_id": "b", "assignee": "w2", "context": context(w2),
            }, receipt=p))

            def check(db: sqlite3.Connection):
                statements: list[str] = []
                db.set_trace_callback(statements.append)
                try:
                    projected, hidden = resources.reservation_projections(db, pid)
                finally:
                    db.set_trace_callback(None)
                self.assertEqual(len(projected), 2)
                self.assertEqual(hidden, 0)
                self.assertFalse(
                    any("kind='assign_step'" in s and "kind='reserve_verification'" in s for s in statements),
                    f"Unexpected legacy event scan on modern plan: {statements}",
                )

            f.store.read(check)

    def test_non_utf8_later_assign_event_preserves_lazy_stop_and_scanner_reuse_error_parity(self):
        with make_service() as f:
            _, pid = self._seed_legacy_plan(f, n_attempts=4, n_events=0)

            def seed_events(db: sqlite3.Connection):
                ts = "2026-01-01T00:00:01+00:00"
                # First two legacy attempts have explicit execution_transitions markers.
                db.execute(
                    "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                    "VALUES(?,NULL,'assign_step','owner',?,?)",
                    (pid, ts, json.dumps({"attempt_id": "leg-a-000", "execution_transitions": []})),
                )
                db.execute(
                    "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                    "VALUES(?,NULL,'assign_step','owner',?,?)",
                    (pid, ts, json.dumps({"attempt_id": "leg-a-001", "execution_transitions": []})),
                )
                # Later assignment event contains non-UTF-8 SQLite TEXT bytes.
                db.execute(
                    "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                    "VALUES(?,NULL,'assign_step','owner',?,CAST(X'80FF' AS TEXT))",
                    (pid, ts),
                )
                # Keep only the two blocked attempts' uses on the plan for the read_plan / read_coordination check.
                db.execute(
                    "DELETE FROM resource_uses WHERE plan_id=? AND attempt_id IN ('leg-a-002', 'leg-a-003')",
                    (pid,),
                )

            f.store.write(seed_events)

            # Both earlier blocked attempts must stop lazily BEFORE reading the non-UTF-8 row,
            # allowing read_plan and read_coordination to project them conservatively (matching base).
            plan_view = f.service.read_plan(pid)
            coord_page = f.service.read_coordination(pid)
            plan_res = {r.attempt_id: r for r in plan_view.coordination.reservations}
            coord_res = {item.value.attempt_id: item.value for item in coord_page.items if item.kind == "reservation"}
            self.assertEqual(set(plan_res), {"leg-a-000", "leg-a-001"})
            self.assertEqual(plan_res, coord_res)
            for aid in ("leg-a-000", "leg-a-001"):
                self.assertEqual(plan_res[aid].actor, "")
                self.assertTrue(plan_res[aid].writer_active)
                self.assertTrue(plan_res[aid].unresolved)

            # Reusing the same scanner after hitting the non-UTF-8 OperationalError must NEVER treat
            # the aborted scan as complete or permit a blocked/unverified attempt.
            def check_scanner_reuse(db: sqlite3.Connection):
                scanner = resources._PlanUseEventScanner(db, pid)
                try:
                    # 1. Clean attempt leg-a-002 advances past leg-a-000 and leg-a-001 and hits OperationalError.
                    with self.assertRaises(sqlite3.OperationalError):
                        resources.execution_uses(db, pid, "leg-a-002", scanner=scanner)
                    # 2. Earlier blocked attempts seen before the corrupt row remain blocked with DomainError('invalid').
                    for blocked_aid in ("leg-a-000", "leg-a-001"):
                        with self.assertRaises(DomainError) as err:
                            resources.execution_uses(db, pid, blocked_aid, scanner=scanner)
                        self.assertEqual(err.exception.code, "invalid")
                    # 3. Re-checking leg-a-002 or another unblocked attempt leg-a-003 STILL raises OperationalError!
                    for unblocked_aid in ("leg-a-002", "leg-a-003"):
                        with self.assertRaises(sqlite3.OperationalError):
                            resources.execution_uses(db, pid, unblocked_aid, scanner=scanner)
                finally:
                    scanner.close()

                # Also verify lazy ordering when blocked attempts are checked first, then clean attempt.
                scanner2 = resources._PlanUseEventScanner(db, pid)
                try:
                    for blocked_aid in ("leg-a-000", "leg-a-001"):
                        with self.assertRaises(DomainError) as err:
                            resources.execution_uses(db, pid, blocked_aid, scanner=scanner2)
                        self.assertEqual(err.exception.code, "invalid")
                    with self.assertRaises(sqlite3.OperationalError):
                        resources.execution_uses(db, pid, "leg-a-002", scanner=scanner2)
                    with self.assertRaises(sqlite3.OperationalError):
                        resources.execution_uses(db, pid, "leg-a-003", scanner=scanner2)
                finally:
                    scanner2.close()

            f.store.read(check_scanner_reuse)

    def test_mixed_kind_legacy_event_interleaving_parity_before_undecodable_row(self):
        scenarios = (
            (
                "rv-use-id-before-undecodable-assign",
                "assign_step", json.dumps({"attempt_id": "leg-a-000", "step_id": "ls-000"}),
                "reserve_verification", json.dumps({"attempt_id": "leg-a-000", "use_id": "u-ver"}),
                "assign_step",
            ),
            (
                "rv-malformed-before-undecodable-assign",
                "assign_step", json.dumps({"attempt_id": "leg-a-000", "step_id": "ls-000"}),
                "reserve_verification", "{broken-json",
                "assign_step",
            ),
            (
                "assign-transitions-before-undecodable-rv",
                "reserve_verification", json.dumps({"attempt_id": "other-attempt"}),
                "assign_step", json.dumps({"attempt_id": "leg-a-000", "execution_transitions": []}),
                "reserve_verification",
            ),
            (
                "assign-malformed-before-undecodable-rv",
                "reserve_verification", json.dumps({"attempt_id": "other-attempt"}),
                "assign_step", "{broken-json",
                "reserve_verification",
            ),
        )
        for name, k1, p1, k2, p2, k_bad in scenarios:
            for mode in ("pre-analyze", "post-analyze", "missing-index-fallback"):
                with self.subTest(scenario=name, mode=mode), make_service() as f:
                    _, pid = self._seed_legacy_plan(f, n_attempts=2, n_events=0)

                    def seed_mixed(db: sqlite3.Connection, _k1=k1, _p1=p1, _k2=k2, _p2=p2, _kb=k_bad, _m=mode):
                        ts = "2026-01-01T00:00:01+00:00"
                        db.execute(
                            "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                            "VALUES(?,NULL,?,'owner',?,?)",
                            (pid, _k1, ts, _p1),
                        )
                        db.execute(
                            "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                            "VALUES(?,NULL,?,'owner',?,?)",
                            (pid, _k2, ts, _p2),
                        )
                        db.execute(
                            "INSERT INTO events(plan_id,plan_revision,kind,actor,published_at,payload) "
                            "VALUES(?,NULL,?,'owner',?,CAST(X'80FF' AS TEXT))",
                            (pid, _kb, ts),
                        )
                        # Keep only leg-a-000's resource_use on the plan for read_plan / read_coordination checks.
                        db.execute(
                            "DELETE FROM resource_uses WHERE plan_id=? AND attempt_id='leg-a-001'",
                            (pid,),
                        )
                        if _m == "post-analyze":
                            db.execute("ANALYZE")
                        elif _m == "missing-index-fallback":
                            db.execute("DROP INDEX IF EXISTS idx_events_plan_kind_seq")

                    f.store.write(seed_mixed)

                    # read_plan and read_coordination must stop lazily at event 2 (DomainError)
                    # and project leg-a-000 conservatively without raising OperationalError.
                    plan_view = f.service.read_plan(pid)
                    coord_page = f.service.read_coordination(pid)
                    plan_res = {r.attempt_id: r for r in plan_view.coordination.reservations}
                    coord_res = {
                        item.value.attempt_id: item.value
                        for item in coord_page.items
                        if item.kind == "reservation"
                    }
                    self.assertEqual(set(plan_res), {"leg-a-000"})
                    self.assertEqual(plan_res, coord_res)
                    self.assertEqual(plan_res["leg-a-000"].actor, "")
                    self.assertTrue(plan_res["leg-a-000"].writer_active)
                    self.assertTrue(plan_res["leg-a-000"].unresolved)

                    def check_direct_and_reuse(db: sqlite3.Connection):
                        # Without scanner: stops lazily at event 2 with DomainError('invalid').
                        with self.assertRaises(DomainError) as err_no_sc:
                            resources.execution_uses(db, pid, "leg-a-000", scanner=None)
                        self.assertEqual(err_no_sc.exception.code, "invalid")

                        # With scanner reuse: leg-a-000 stops lazily twice with exact same DomainError('invalid').
                        scanner = resources._PlanUseEventScanner(db, pid)
                        try:
                            for _ in range(2):
                                with self.assertRaises(DomainError) as err_sc:
                                    resources.execution_uses(db, pid, "leg-a-000", scanner=scanner)
                                self.assertEqual(err_sc.exception.code, "invalid")
                                self.assertEqual(str(err_sc.exception), str(err_no_sc.exception))
                        finally:
                            scanner.close()

                    f.store.read(check_direct_and_reuse)


class TestPartialOrphanReleaseParity(unittest.TestCase):
    def test_partial_orphan_release_with_unrelated_writable_assignment_keeps_reads_working(self):
        with TemporaryDirectory() as td:
            directory = Path(td)
            clock = FakeClock()
            with make_service(directory, clock) as initial:
                initial.create(steps=(step("init"),), creation_id="pre-restore")
                backup = directory / "backup.sqlite"
                admin.backup_database(initial.store, backup)
            admin.restore_database(Config(directory), backup, preserve_current=directory / "preserved.sqlite")
            with make_service(directory, clock) as f:
                owner = f.create(steps=(step("a"), step("b")), creation_id="post-restore")
                owner_pid = owner.current_metadata.plan_id
                c1 = workspace("/synthetic/partial-orphan-1", 620)
                c2 = workspace("/synthetic/partial-orphan-2", 621)
                work = HostWork("w-partial", "actor-partial", "running", (), (c1, c2), checkpoint().evidence)
                cutoff = f.service.read_service_info().restore_cutoff

                # 1. Declare two independent orphan resources under one host work cohort and lift store hold.
                f.service.execute(f.command(
                    "resolve_store_hold",
                    {
                        "backup_cutoff": cutoff,
                        "inventory_complete": True,
                        "absent_work_inventory": (work,),
                        "resource_resolutions": (),
                        "reason": "declare two-member orphan cohort",
                    },
                    receipt=owner,
                ))
                initial_orphan = f.service.read_plan(owner_pid).coordination.reservations[0]
                self.assertEqual(len(initial_orphan.resource_ids), 2)
                r1, r2 = initial_orphan.resource_ids

                # 2. Assign an unrelated writable workspace on the plan (ensuring scoped projection_registry loads).
                unrelated_ws = f.register(workspace("/synthetic/unrelated-writable", 622), owner)
                f.service.execute(f.command(
                    "assign_step",
                    {"step_id": "a", "assignee": "worker-a", "context": context(unrelated_ws)},
                    receipt=owner,
                ))

                # 3. Stop ONLY one orphan member (r1) via resolve_store_hold, leaving r2 active.
                f.service.execute(f.command(
                    "resolve_store_hold",
                    {
                        "backup_cutoff": cutoff,
                        "inventory_complete": True,
                        "absent_work_inventory": (work,),
                        "resource_resolutions": (
                            ResourceResolution(None, "w-partial", (r1,), "stopped", "stop first orphan member"),
                        ),
                        "reason": "partial orphan member stop",
                    },
                    receipt=owner,
                ))

                # 4. Subsequent read_plan and read_coordination must succeed and match full-registry projection!
                plan_view = f.service.read_plan(owner_pid)
                coord_page = f.service.read_coordination(owner_pid)
                plan_reservations = plan_view.coordination.reservations
                coord_reservations = tuple(item.value for item in coord_page.items if item.kind == "reservation")
                self.assertEqual(plan_reservations, coord_reservations)

                by_actor = {r.actor: r for r in plan_reservations}
                self.assertEqual(set(by_actor), {"actor-partial", "worker-a"})
                self.assertEqual(by_actor["actor-partial"].resource_ids, (r2,))
                self.assertTrue(by_actor["actor-partial"].writer_active)
                self.assertTrue(by_actor["actor-partial"].unresolved)
                self.assertEqual(by_actor["worker-a"].resource_ids, (unrelated_ws,))

                # Exact parity against full _Registry(db) passed via get_registry.
                def check_full_parity(db: sqlite3.Connection):
                    scoped_proj = resources.reservation_projections(db, owner_pid)
                    full_reg = resources._Registry(db)
                    full_proj = resources.reservation_projections(db, owner_pid, get_registry=lambda: full_reg)
                    self.assertEqual(scoped_proj, full_proj)

                    # Also verify non-preloaded _OrphanContext with a scoped registry missing r1!
                    narrow_reg = resources._Registry.for_resources(db, (unrelated_ws,))
                    def get_narrow():
                        return narrow_reg
                    get_narrow._loaded = True
                    ctx = resources._OrphanContext(db, get_registry=get_narrow)
                    cohort = resources.orphan_cohort(db, "w-partial", _ctx=ctx)
                    self.assertEqual(cohort["resource_ids"], (r2,))

                f.store.read(check_full_parity)


if __name__ == "__main__":
    unittest.main()
