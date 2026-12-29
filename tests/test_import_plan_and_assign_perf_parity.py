"""Parity, conflict-matrix, lifecycle, and performance regression tests for Build 18:
import_plan batching, stored_receipt fast path, and assign_step direct _USE_NAMESPACE construction.
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import replace
import hashlib
import inspect
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from adaptive_planning import attempts, imports, plans, recovery, resources
from adaptive_planning.core import prepare_publication
from adaptive_planning.types import (
    ArtifactRef,
    Availability,
    DocumentRef,
    DomainError,
    Evidence,
    ExecutionContext,
    ExecutionContextClaims,
    ResourceClaim,
    Review,
)
from tests.service_fixtures import checkpoint, context, make_service, seed_orphan_use, step, workspace


def _make_legacy_snapshot(
    step_specs: list[tuple[str, str, list[str]]],
    *,
    task_id: str = "b18-legacy-task",
    mode: str = "complete-task",
) -> dict:
    steps = []
    for step_id, status, deps in step_specs:
        steps.append({
            "id": step_id,
            "title": f"Legacy step {step_id}",
            "status": status,
            "dependsOn": list(deps),
            "check": f"Check {step_id}",
            "evidence": ["historical evidence"] if status == "complete" else [],
        })
    any_running = any(status == "in-progress" for _, status, _ in step_specs)
    next_id = next((sid for sid, st, _ in step_specs if st in ("pending", "in-progress")), None)
    proposal = {
        "schemaVersion": 2,
        "taskId": task_id,
        "objective": "Build 18 parity legacy plan",
        "status": "running" if any_running else "planning",
        "executionMode": mode,
        "nextStepId": next_id,
        "changeSummary": "Legacy publish for Build 18 parity",
        "steps": steps,
    }
    return prepare_publication(
        proposal,
        None,
        timestamp="2026-10-06T00:00:00Z",
        generation="00000000-0000-4000-8000-00000000b018",
        expected_revision=0,
        expected_generation=None,
        authorization_note="b18 legacy authorization",
        max_file_bytes=10 * 1024 * 1024,
        max_history=100,
    )


class TestImportPlanBatchParity(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.f = self.enterContext(make_service(Path(self.tmp.name)))
        self.seed = self.f.create(steps=(step("setup"),), creation_id="seed-plan")

    def _import_payload(
        self,
        snapshot: dict,
        *,
        source_id: str | None = None,
        source_claim: ResourceClaim | None = None,
        known_contexts: dict | None = None,
        src_path: str = "/synthetic/b18/source",
        src_inode: int = 5000,
    ) -> dict:
        info = self.f.service.read_service_info()
        if source_id is None and source_claim is None:
            source_claim = replace(workspace(src_path, src_inode), host_id=info.host_id)
        return {
            "host_id": info.host_id,
            "source_directory_id": source_id,
            "source_directory_claim": source_claim,
            "original_task_id": snapshot["taskId"],
            "original_snapshot": snapshot,
            "provenance": DocumentRef("legacy.json", "main", "abc123", "v1", snapshot["taskId"]),
            "writers_stopped": "confirmed stopped for Build 18 test",
            "known_contexts": {} if known_contexts is None else known_contexts,
        }

    def _counts(self) -> dict[str, int]:
        tables = (
            "plans", "steps", "attempts", "holds", "store_hold_reasons",
            "resource_uses", "resources", "aliases", "capabilities", "events", "imports", "requests",
        )
        return self.f.store.read(lambda db: {
            t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables
        })

    def test_import_persisted_rows_and_namespace_byte_for_byte_parity(self):
        """Mixed import (writable claims, pre-registered context, read-only, unknown, pending) matches strict proofs."""
        info = self.f.service.read_service_info()
        prereg_repo = self.f.register(
            ResourceClaim(info.host_id, "repository", 7, 5100, "/synthetic/b18/prereg-repo", False, None, None),
            self.seed,
        )
        prereg_ws = self.f.register(
            workspace("/synthetic/b18/prereg-repo/wt-1", 5101, repository_id=prereg_repo),
            self.seed,
        )
        prereg_ext = self.f.register(
            ResourceClaim(info.host_id, "external", None, None, None, False, None, "b18-prereg-ext"),
            self.seed,
        )
        # Reconcile two path-only workspaces to test redirected ID canonicalization in pre-registered context.
        left_id = self.f.register(replace(workspace("/synthetic/b18/redir-left", 5102), device=None, inode=None), self.seed)
        right_id = self.f.register(replace(workspace("/synthetic/b18/redir-right", 5102), device=None, inode=None), self.seed)
        self.f.service.execute(self.f.command(
            "reconcile_resources",
            {
                "resource_ids": (left_id, right_id),
                "canonical_claim": workspace("/synthetic/b18/redir-canon", 5102),
                "reason": "b18 redirect test",
            },
            receipt=self.seed,
        ))
        survivor_id, retired_id = min(left_id, right_id), max(left_id, right_id)

        snap = _make_legacy_snapshot([
            ("s-claim-rw", "in-progress", []),
            ("s-prereg-rw", "in-progress", []),
            ("s-redir-rw", "in-progress", []),
            ("s-ro", "in-progress", []),
            ("s-unknown", "in-progress", []),
            ("s-pending", "pending", []),
        ])
        known = {
            "s-claim-rw": ExecutionContextClaims(
                "repository",
                ResourceClaim(info.host_id, "repository", 7, 5110, "/synthetic/b18/claim-repo", False, None, None),
                workspace("/synthetic/b18/claim-repo/wt-a", 5111),
                False,
                (ResourceClaim(info.host_id, "external", None, None, None, False, None, "b18-claim-ext"),),
                True,
                "base-1",
            ),
            "s-prereg-rw": ExecutionContext(
                "repository", prereg_repo, prereg_ws, False, (prereg_ext,), True, "base-2",
            ),
            "s-redir-rw": context(retired_id),
            "s-ro": ExecutionContext("read-only", prereg_repo, prereg_ws, False, (), False, None),
        }
        receipt = self.f.service.execute(self.f.command(
            "import_plan",
            self._import_payload(snap, known_contexts=known, src_path="/synthetic/b18/parity-src", src_inode=5099),
            key="b18-parity-import",
        ))
        plan_id = receipt.committed_metadata.plan_id

        def verify_db(db):
            # 1. origin_link validates cleanly and matches persisted event JSON
            origin = recovery.origin_link(db, plan_id)
            ev_raw = db.execute(
                "SELECT payload FROM events WHERE plan_id=? AND kind='import_plan'", (plan_id,)
            ).fetchone()[0]
            self.assertEqual(ev_raw, json.dumps(origin, sort_keys=True, ensure_ascii=False))
            self.assertEqual(set(origin["constructor_attempts"]), {"s-claim-rw", "s-prereg-rw", "s-redir-rw", "s-ro", "s-unknown"})

            # 2. Every imported attempt passes positive is_imported_attempt proof
            attempt_rows = db.execute(
                "SELECT attempt_id, step_id, assignee, state, version, definition_version, started_at, payload "
                "FROM attempts WHERE plan_id=? ORDER BY rowid",
                (plan_id,),
            ).fetchall()
            self.assertEqual([r[1] for r in attempt_rows], ["s-claim-rw", "s-prereg-rw", "s-redir-rw", "s-ro", "s-unknown"])

            for arow in attempt_rows:
                aid, sid, _, state, version, _, started_at, raw_payload = arow
                self.assertEqual((state, version, started_at), ("stale", 1, None))
                self.assertTrue(recovery.is_imported_attempt(db, plan_id, aid), f"{sid} failed is_imported_attempt")
                data = json.loads(raw_payload)
                # Stored payload is canonical sorted JSON
                self.assertEqual(raw_payload, json.dumps(data, sort_keys=True, ensure_ascii=False))
                if sid == "s-unknown":
                    self.assertNotIn(resources._USE_NAMESPACE, data)
                    self.assertIsNotNone(data.get("identity_hold_id"))
                    reason_row = db.execute(
                        "SELECT epoch, kind, resolved FROM store_hold_reasons WHERE reason_id=?",
                        (data["identity_hold_id"],),
                    ).fetchone()
                    self.assertEqual(reason_row, (self.f.epoch, "identity", 0))
                else:
                    # Byte-for-byte parity between stored _USE_NAMESPACE and strict resources.execution_uses!
                    stored_ns = data[resources._USE_NAMESPACE]
                    verified_ns, owned = resources.execution_uses(db, plan_id, aid)
                    self.assertEqual(
                        json.dumps(stored_ns, sort_keys=True, ensure_ascii=False),
                        json.dumps(verified_ns, sort_keys=True, ensure_ascii=False),
                    )
                    self.assertEqual(plans.canonical_bytes(stored_ns), plans.canonical_bytes(verified_ns))
                    self.assertIsNone(stored_ns["implementation"]["writer"])
                    self.assertEqual(stored_ns["groups"], {})
                    # Also verify that stripping _USE_NAMESPACE and re-running strict legacy inference yields exact same bytes!
                    stripped = {k: v for k, v in data.items() if k != resources._USE_NAMESPACE}
                    inferred_ns, _ = resources.execution_uses(
                        db, plan_id, aid,
                        attempt_row=(sid, arow[2], arow[5], json.dumps(stripped, sort_keys=True, ensure_ascii=False)),
                    )
                    self.assertEqual(plans.canonical_bytes(stored_ns), plans.canonical_bytes(inferred_ns))
                    if sid == "s-redir-rw":
                        self.assertEqual(data["context"]["workspace_id"], survivor_id)
                        self.assertEqual([m["resource_id"] for m in stored_ns["implementation"]["members"]], [survivor_id])
                    if sid == "s-ro":
                        self.assertEqual(stored_ns["implementation"]["members"], [])
                        self.assertEqual(owned, {})
                    if sid == "s-claim-rw":
                        self.assertEqual(len(stored_ns["implementation"]["members"]), 2)
                    if sid == "s-prereg-rw":
                        self.assertEqual(len(stored_ns["implementation"]["members"]), 2)

            # 3. Verify holds ordering: stale hold for each of 5 in-progress steps + identity hold right after s-unknown's stale hold
            holds = db.execute("SELECT hold_id, reason, active FROM holds WHERE plan_id=? ORDER BY rowid", (plan_id,)).fetchall()
            self.assertEqual(len(holds), 6)
            parsed_holds = [(h[0], json.loads(h[1]), h[2]) for h in holds]
            self.assertEqual([h[1]["kind"] for h in parsed_holds], ["stale", "stale", "stale", "stale", "stale", "identity"])
            self.assertEqual([h[1]["step_id"] for h in parsed_holds], ["s-claim-rw", "s-prereg-rw", "s-redir-rw", "s-ro", "s-unknown", "s-unknown"])
            self.assertTrue(all(h[2] == 1 for h in parsed_holds))

            # 4. Verify resource_uses rows all unresolved and match namespace members
            uses = db.execute(
                "SELECT use_id, resource_id, attempt_id, scope, status FROM resource_uses WHERE plan_id=? ORDER BY rowid",
                (plan_id,),
            ).fetchall()
            self.assertEqual(len(uses), 5)  # 2 (claim-rw) + 2 (prereg-rw) + 1 (redir-rw)
            self.assertTrue(all(u[4] == "unresolved" for u in uses))

        self.f.store.read(verify_db)

    def test_import_conflict_parity_intra_batch_and_cross_plan(self):
        """Every conflict rule (same ws, repo exclusive, nested path, case sensitivity, physical-only,
        cross-plan active/unresolved/orphan, mid-batch alias) matches resources.conflicting_uses and rolls back cleanly."""
        info = self.f.service.read_service_info()
        repo = self.f.register(
            ResourceClaim(info.host_id, "repository", 7, 5200, "/synthetic/b18/c-repo", False, None, None),
            self.seed,
        )
        wt1 = self.f.register(workspace("/synthetic/b18/c-wt1", 5201, repository_id=repo), self.seed)
        wt2 = self.f.register(workspace("/synthetic/b18/c-wt2", 5202, repository_id=repo), self.seed)

        # 1. Two independent worktrees under same repo (non-exclusive) + shared read-only on wt1 -> ALLOWED!
        ok_snap = _make_legacy_snapshot([
            ("s1", "in-progress", []),
            ("s2", "in-progress", []),
            ("s3", "in-progress", []),
            ("s4", "in-progress", []),
        ], task_id="b18-ok-shared")
        ok_known = {
            "s1": context(wt1, repository_id=repo),
            "s2": context(wt2, repository_id=repo),
            "s3": ExecutionContext("read-only", repo, wt1, False, (), False, None),
            "s4": ExecutionContext("read-only", repo, wt1, False, (), False, None),
        }
        ok_rcpt = self.f.service.execute(self.f.command(
            "import_plan",
            self._import_payload(ok_snap, known_contexts=ok_known, src_path="/synthetic/b18/ok-src", src_inode=5210),
        ))
        self.assertIsNotNone(ok_rcpt.private)

        # 2. Cross-plan unresolved conflict: wt1 is now unresolved from ok_rcpt; importing another plan writing wt1 fails!
        before = self._counts()
        snap_cross = _make_legacy_snapshot([("x1", "in-progress", [])], task_id="b18-cross-unresolved")
        with self.assertRaises(DomainError) as err:
            self.f.service.execute(self.f.command(
                "import_plan",
                self._import_payload(snap_cross, known_contexts={"x1": context(wt1, repository_id=repo)},
                                     src_path="/synthetic/b18/cross-src", src_inode=5211),
            ))
        self.assertEqual(err.exception.code, "resource_conflict")
        self.assertEqual(self._counts(), before)

        # 3. Cross-plan repo-exclusive conflict against existing unresolved workspace under same repo
        snap_repo_ex = _make_legacy_snapshot([("x1", "in-progress", [])], task_id="b18-cross-repo-ex")
        with self.assertRaises(DomainError) as err:
            self.f.service.execute(self.f.command(
                "import_plan",
                self._import_payload(
                    snap_repo_ex,
                    known_contexts={"x1": ExecutionContext("repository", repo, None, True, (), True, None)},
                    src_path="/synthetic/b18/cross-src2", src_inode=5212,
                ),
            ))
        self.assertEqual(err.exception.code, "resource_conflict")
        self.assertEqual(self._counts(), before)

        # 4. Cross-plan orphan conflict
        orphan_ws = self.f.register(workspace("/synthetic/b18/orphan-ws", 5220), self.seed)
        seed_orphan_use(self.f, orphan_ws)
        before_orphan = self._counts()
        with self.assertRaises(DomainError) as err:
            self.f.service.execute(self.f.command(
                "import_plan",
                self._import_payload(
                    _make_legacy_snapshot([("o1", "in-progress", [])], task_id="b18-orphan-clash"),
                    known_contexts={"o1": context(orphan_ws)},
                    src_path="/synthetic/b18/orphan-src", src_inode=5221,
                ),
            ))
        self.assertEqual(err.exception.code, "resource_conflict")
        self.assertEqual(self._counts(), before_orphan)

        # 5. Intra-batch conflict scenarios (all must raise resource_conflict and roll back completely)
        repo_claim_a = ResourceClaim(info.host_id, "repository", 7, 5300, "/synthetic/b18/ib-repo", False, None, None)
        intra_cases = {
            "same-workspace-claim": {
                "a": ExecutionContextClaims("non-repository", None, workspace("/synthetic/b18/ib-same", 5310), False, (), True, None),
                "b": ExecutionContextClaims("non-repository", None, workspace("/synthetic/b18/ib-same", 5310), False, (), True, None),
            },
            "repo-exclusive-then-child-worktree": {
                "a": ExecutionContextClaims("repository", repo_claim_a, None, True, (), True, None),
                "b": ExecutionContextClaims("repository", repo_claim_a, workspace("/synthetic/b18/ib-child-wt", 5301), False, (), True, None),
            },
            "child-worktree-then-repo-exclusive": {
                "a": ExecutionContextClaims("repository", repo_claim_a, workspace("/synthetic/b18/ib-child-wt2", 5302), False, (), True, None),
                "b": ExecutionContextClaims("repository", repo_claim_a, None, True, (), True, None),
            },
            "parent-path-then-nested-path": {
                "a": ExecutionContextClaims("non-repository", None, workspace("/synthetic/b18/nest", 5320), False, (), True, None),
                "b": ExecutionContextClaims("non-repository", None, workspace("/synthetic/b18/nest/sub", 5321), False, (), True, None),
            },
            "nested-path-then-parent-path": {
                "a": ExecutionContextClaims("non-repository", None, workspace("/synthetic/b18/nest2/sub", 5322), False, (), True, None),
                "b": ExecutionContextClaims("non-repository", None, workspace("/synthetic/b18/nest2", 5323), False, (), True, None),
            },
            "case-insensitive-nested-overlap": {
                "a": ExecutionContextClaims("non-repository", None, workspace("/synthetic/b18/CaseDir", 5330, case_insensitive=False), False, (), True, None),
                "b": ExecutionContextClaims("non-repository", None, workspace("/synthetic/b18/casedir/child", 5331, case_insensitive=True), False, (), True, None),
            },
            "same-external-identity": {
                "a": ExecutionContextClaims("external-only", None, None, False, (ResourceClaim(info.host_id, "external", None, None, None, False, None, "ib-ext-1"),), True, None),
                "b": ExecutionContextClaims("external-only", None, None, False, (ResourceClaim(info.host_id, "external", None, None, None, False, None, "ib-ext-1"),), True, None),
            },
            "physical-only-no-path-conflicts-with-fs": {
                "a": ExecutionContextClaims("non-repository", None, ResourceClaim(info.host_id, "workspace", 7, 5340, None, False, None, None), False, (), True, None),
                "b": ExecutionContextClaims("non-repository", None, workspace("/synthetic/b18/other-fs", 5341), False, (), True, None),
            },
            "mid-batch-readonly-alias-causes-subsequent-nested-conflict": {
                "a": ExecutionContextClaims("non-repository", None, workspace("/synthetic/b18/alias-orig", 5350), False, (), True, None),
                "b": ExecutionContextClaims("read-only", None, workspace("/synthetic/b18/alias-alt", 5350), False, (), False, None),
                "c": ExecutionContextClaims("non-repository", None, workspace("/synthetic/b18/alias-alt/child", 5351), False, (), True, None),
            },
        }
        for name, known_map in intra_cases.items():
            with self.subTest(case=name):
                before_case = self._counts()
                snap = _make_legacy_snapshot([(sid, "in-progress", []) for sid in known_map], task_id=f"b18-ib-{name}")
                with self.assertRaises(DomainError) as err:
                    self.f.service.execute(self.f.command(
                        "import_plan",
                        self._import_payload(snap, known_contexts=known_map, src_path=f"/synthetic/b18/ib-src-{name}", src_inode=5400 + len(name)),
                    ))
                self.assertEqual(err.exception.code, "resource_conflict")
                self.assertEqual(self._counts(), before_case)

        # 6. Case-sensitive disjoint paths + physical-only vs external-only MUST BE ALLOWED!
        disjoint_snap = _make_legacy_snapshot([
            ("cs-upper", "in-progress", []),
            ("cs-lower", "in-progress", []),
            ("ext-only", "in-progress", []),
        ], task_id="b18-disjoint-ok")
        disjoint_known = {
            "cs-upper": ExecutionContextClaims("non-repository", None, workspace("/synthetic/b18/SensDir", 5360, case_insensitive=False), False, (), True, None),
            "cs-lower": ExecutionContextClaims("non-repository", None, workspace("/synthetic/b18/sensdir", 5361, case_insensitive=False), False, (), True, None),
            "ext-only": ExecutionContextClaims("external-only", None, None, False, (ResourceClaim(info.host_id, "external", None, None, None, False, None, "b18-ext-ok"),), True, None),
        }
        ok_disjoint = self.f.service.execute(self.f.command(
            "import_plan",
            self._import_payload(disjoint_snap, known_contexts=disjoint_known, src_path="/synthetic/b18/disj-src", src_inode=5365),
        ))
        self.assertIsNotNone(ok_disjoint.private)

    def test_read_only_aliases_index_each_reserved_path_once(self):
        reserved = self.f.register(workspace("/synthetic/reserved", 5490), self.seed)
        seed_orphan_use(self.f, reserved)

        def check(db):
            batch = imports._BatchImportState(db, resources._Registry(db))
            index = batch.get_conflict_index()
            with mock.patch.object(index, "_index_norm_paths", wraps=index._index_norm_paths) as indexed:
                for i in range(12):
                    claim = workspace(f"/synthetic/alias-{i}", 5490)
                    read = ExecutionContextClaims("read-only", None, claim, False, (), False, None)
                    resolved = imports.resolve_context_claims(db, read, _batch=batch)
                    self.assertEqual(resolved.workspace_id, reserved)
            self.assertEqual(sum(len(call.args[0]) for call in indexed.call_args_list), 12)

            self.assertCountEqual(index._all_active_norm_paths, batch.registry.norm_paths(reserved))
            child = batch.register_claim(workspace("/synthetic/alias-11/child", 5491))
            self.assertNotEqual(child, reserved)
            self.assertTrue(index.has_conflict((child,), False))
            adjacent = batch.register_claim(workspace("/synthetic/alias-110", 5492))
            self.assertFalse(index.has_conflict((adjacent,), False))

        with plans.service_context("http://127.0.0.1:8790", self.f.clock):
            self.f.store.read(check)

    def test_first_alias_for_physical_only_reservation_limits_conflicts_to_its_path(self):
        claim = workspace("/synthetic/First", 5493, case_insensitive=True)
        reserved = self.f.register(replace(claim, canonical_path=None), self.seed)
        seed_orphan_use(self.f, reserved)

        def check(db):
            batch = imports._BatchImportState(db, resources._Registry(db))
            index = batch.get_conflict_index()
            other = batch.register_claim(workspace("/synthetic/other", 5494))
            self.assertTrue(index.has_conflict((other,), False))
            self.assertEqual(batch.register_claim(claim), reserved)
            self.assertFalse(index.has_conflict((other,), False))
            child = batch.register_claim(workspace("/synthetic/first/child", 5495))
            self.assertTrue(index.has_conflict((child,), False))

        with plans.service_context("http://127.0.0.1:8790", self.f.clock):
            self.f.store.read(check)

    def test_batch_conflict_index_exact_matrix_parity_with_conflicting_uses(self):
        """Directly verify _BatchConflictIndex.has_conflict matches bool(resources.conflicting_uses) across all combinations."""
        info = self.f.service.read_service_info()
        repo_a = self.f.register(ResourceClaim(info.host_id, "repository", 7, 5500, "/synthetic/b18/m-repo-a", False, None, None), self.seed)
        repo_b = self.f.register(ResourceClaim(info.host_id, "repository", 7, 5501, "/synthetic/b18/m-repo-b", False, None, None), self.seed)
        wt_a1 = self.f.register(workspace("/synthetic/b18/m-wt-a1", 5502, repository_id=repo_a), self.seed)
        wt_a2 = self.f.register(workspace("/synthetic/b18/m-wt-a2", 5503, repository_id=repo_a), self.seed)
        wt_b1 = self.f.register(workspace("/synthetic/b18/m-wt-b1", 5504, repository_id=repo_b), self.seed)
        cs_ws = self.f.register(workspace("/synthetic/b18/MatrixCS", 5505, case_insensitive=False), self.seed)
        cs_other = self.f.register(workspace("/synthetic/b18/matrixcs", 5506, case_insensitive=False), self.seed)
        ci_ws = self.f.register(workspace("/synthetic/b18/MatrixCI", 5507, case_insensitive=True), self.seed)
        ci_sub = self.f.register(workspace("/synthetic/b18/matrixci/sub", 5508, case_insensitive=False), self.seed)
        nested_a1 = self.f.register(workspace("/synthetic/b18/m-wt-a1/inner", 5509), self.seed)
        parent_a1 = self.f.register(workspace("/synthetic/b18", 5510), self.seed)
        ext_1 = self.f.register(ResourceClaim(info.host_id, "external", None, None, None, False, None, "m-ext-1"), self.seed)
        ext_2 = self.f.register(ResourceClaim(info.host_id, "external", None, None, None, False, None, "m-ext-2"), self.seed)
        nopath_ws = self.f.register(ResourceClaim(info.host_id, "workspace", 7, 5511, None, False, None, None), self.seed)

        # Seed active uses on wt_a1, cs_ws, ci_ws, ext_1
        pid = self.seed.committed_metadata.plan_id
        def seed_active(db):
            db.execute(
                "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
                "VALUES(?,'m-att','setup','w','active',1,'v1','{}')",
                (pid,),
            )
            for idx, (rid, scope) in enumerate(((wt_a1, "workspace"), (cs_ws, "workspace"), (ci_ws, "workspace"), (ext_1, "external"))):
                db.execute(
                    "INSERT INTO resource_uses(use_id,resource_id,plan_id,attempt_id,scope,status,created_at) "
                    "VALUES(?,?,?,'m-att',?,'active','2026-10-06T12:00:00+00:00')",
                    (f"m-use-{idx}", rid, pid, scope),
                )
        self.f.store.write(seed_active)

        probes = [
            ((), False),
            ((wt_a1,), False),
            ((wt_a2,), False),
            ((wt_a2,), True),
            ((repo_a,), False),
            ((repo_a,), True),
            ((repo_b,), True),
            ((wt_b1,), False),
            ((cs_other,), False),
            ((ci_sub,), False),
            ((nested_a1,), False),
            ((parent_a1,), False),
            ((ext_1,), False),
            ((ext_2,), False),
            ((nopath_ws,), False),
            ((wt_b1, ext_2), False),
            ((wt_b1, ext_1), False),
        ]

        def check_matrix(db):
            reg = resources._Registry(db)
            idx = imports._BatchConflictIndex(db, reg)
            for rids, repo_ex in probes:
                expected = bool(resources.conflicting_uses(db, rids, repo_ex, registry=reg))
                actual = idx.has_conflict(rids, repo_ex)
                self.assertEqual(actual, expected, f"Parity mismatch for rids={rids}, repo_exclusive={repo_ex}")

        self.f.store.read(check_matrix)

    def test_stored_receipt_replay_dedup_and_direct_tamper_fail_closed(self):
        """stored_receipt preserves grant only on original request, strips on dedup,
        and always enforces origin_link strictly."""
        snap = _make_legacy_snapshot([("step-1", "in-progress", [])], task_id="b18-stored-receipt")
        payload = self._import_payload(snap, src_path="/synthetic/b18/sr-src", src_inode=5600)
        cmd1 = self.f.command("import_plan", payload, key="b18-sr-1")
        r1 = self.f.service.execute(cmd1)
        token = r1.private.orchestrator_token
        plan_id = r1.committed_metadata.plan_id

        # Deduplicating import with a new key returns grant live but must NOT persist it in requests table.
        cmd2 = self.f.command("import_plan", payload, key="b18-sr-2")
        r2 = self.f.service.execute(cmd2)
        self.assertEqual(r2.private.orchestrator_token, token)
        holders = self.f.store.read(lambda db: db.execute(
            "SELECT key FROM requests WHERE response_payload LIKE ?", (f"%{token}%",)
        ).fetchall())
        self.assertEqual(holders, [("b18-sr-1",)])

        # Exact replay of both keys returns current grant, and takeover revokes disclosure for both.
        self.assertEqual(self.f.service.execute(cmd1).private.orchestrator_token, token)
        self.assertEqual(self.f.service.execute(cmd2).private.orchestrator_token, token)
        self.f.service.execute(self.f.command(
            "takeover",
            {"expected_ownership_version": r1.current_metadata.ownership_version, "reason": "b18 takeover"},
            receipt=r1,
        ))
        self.assertIsNone(self.f.service.execute(cmd1).private)
        self.assertIsNone(self.f.service.execute(cmd2).private)

        # Direct stored_receipt call (without immediately preceding import_plan) validates origin_link and fails closed if tampered.
        direct_ok = self.f.store.read(lambda db: imports.stored_receipt(db, cmd1, r1))
        self.assertEqual(direct_ok.private, r1.private)
        direct_dedup = self.f.store.read(lambda db: imports.stored_receipt(db, cmd2, r1))
        self.assertIsNone(direct_dedup.private)

        self.f.store.write(lambda db: db.execute("DELETE FROM events WHERE plan_id=? AND kind='import_plan'", (plan_id,)))
        with self.assertRaises(DomainError) as err:
            self.f.store.read(lambda db: imports.stored_receipt(db, cmd1, r1))
        self.assertEqual(err.exception.code, "invalid")

    def test_import_batch_bounded_registry_and_plan_loads(self):
        """50-step in-progress import with claims avoids O(N) _Registry rebuilds and O(N) _load_plan calls."""
        n = 50
        snap = _make_legacy_snapshot([(f"s-{i:03d}", "in-progress", []) for i in range(n)], task_id="b18-bounded-import")
        known = {
            f"s-{i:03d}": ExecutionContextClaims(
                "non-repository", None, workspace(f"/synthetic/b18/bound/ws-{i:03d}", 5700 + i), False, (), True, None
            )
            for i in range(n)
        }
        payload = self._import_payload(snap, known_contexts=known, src_path="/synthetic/b18/bound-src", src_inode=5699)
        cmd = self.f.command("import_plan", payload, key="b18-bounded-key")

        with mock.patch.object(resources, "_Registry", wraps=resources._Registry) as reg_spy, \
             mock.patch.object(plans, "_load_plan", wraps=plans._load_plan) as load_spy, \
             mock.patch.object(recovery, "origin_link", wraps=recovery.origin_link) as origin_spy:
            receipt = self.f.service.execute(cmd)

        # 1 in import_plan + 2 inside _commit_projection (project_plan + _validation_coordination) = 3 total!
        self.assertLessEqual(reg_spy.call_count, 4, f"Too many _Registry rebuilds: {reg_spy.call_count}")
        # Only _commit_projection loads plan (2 calls), zero inside create_unresolved_attempt loop!
        self.assertLessEqual(load_spy.call_count, 3, f"Too many _load_plan calls: {load_spy.call_count}")
        # stored_receipt always validates origin_link strictly (exactly 1 call on fresh import).
        self.assertEqual(origin_spy.call_count, 1, f"Expected 1 strict origin_link call, got {origin_spy.call_count}")
        plan_id = receipt.committed_metadata.plan_id
        self.assertEqual(
            self.f.store.read(lambda db: db.execute("SELECT COUNT(*) FROM attempts WHERE plan_id=?", (plan_id,)).fetchone()[0]),
            n,
        )

    def test_stored_receipt_savepoint_rollback_fails_closed(self):
        """After import_plan + SAVEPOINT ROLLBACK TO, stored_receipt must fail closed with DomainError('invalid')."""
        snap = _make_legacy_snapshot([("step-1", "in-progress", [])], task_id="b18-savepoint-rollback")
        payload = self._import_payload(snap, src_path="/synthetic/b18/sp-src", src_inode=5850)
        cmd = self.f.command("import_plan", payload, key="b18-sp-key")

        def run(db):
            db.execute("SAVEPOINT b18_sp")
            receipt = imports.import_plan(db, cmd)
            self.assertIsNotNone(receipt.private)
            db.execute("ROLLBACK TO b18_sp")
            db.execute("RELEASE b18_sp")
            with self.assertRaises(DomainError) as err:
                imports.stored_receipt(db, cmd, receipt)
            self.assertEqual(err.exception.code, "invalid")

        self.f.service._run_write(run)

    def test_unresolved_attempt_batch_enforces_intra_batch_conflicts_without_external_checker(self):
        """UnresolvedAttemptBatch rejects conflicting deferred writable reservations even without a custom conflict_checker."""
        plan_rcpt = self.f.create(steps=(step("a"), step("b")), creation_id="batch-conflict-plan")
        plan_id = plan_rcpt.committed_metadata.plan_id
        ws_id = self.f.register(workspace("/synthetic/b18/batch-dup-ws", 5860), plan_rcpt)
        before = self._counts()

        def run_conflicting_batch(db):
            reg = resources._Registry(db)
            batch = recovery.UnresolvedAttemptBatch(reg)
            plan = plans._load_plan(db, plan_id)
            plan_meta = (self.f.epoch, plan.generation, plan.updated_at)
            step_defs = {s.step_id: s.definition for s in plan.steps}
            recovery.create_unresolved_attempt(
                db, plan_id, "a", context(ws_id),
                source="import:batch-conflict-test",
                plan_meta=plan_meta, step_def_json=step_defs["a"], batch=batch,
            )
            recovery.create_unresolved_attempt(
                db, plan_id, "b", context(ws_id),
                source="import:batch-conflict-test",
                plan_meta=plan_meta, step_def_json=step_defs["b"], batch=batch,
            )
            batch.flush(db)

        with self.assertRaises(DomainError) as err:
            self.f.service._run_write(run_conflicting_batch)
        self.assertEqual(err.exception.code, "resource_conflict")
        self.assertEqual(self._counts(), before)

        # Also reject raw non-UnresolvedAttemptBatch objects passed to batch=.
        def run_bad_batch(db):
            recovery.create_unresolved_attempt(
                db, plan_id, "a", context(ws_id),
                source="import:bad-batch-test",
                batch={"attempts": [], "holds": [], "store_hold_reasons": [], "resource_uses": []},  # type: ignore[arg-type]
            )

        with self.assertRaises(DomainError) as err_bad:
            self.f.service._run_write(run_bad_batch)
        self.assertEqual(err_bad.exception.code, "invalid")
        self.assertEqual(self._counts(), before)

    def test_create_unresolved_attempt_serializes_only_validated_context(self):
        """create_unresolved_attempt accepts no external context_json; persisted context always matches reservation and execution_uses."""
        sig = inspect.signature(recovery.create_unresolved_attempt)
        self.assertNotIn("context_json", sig.parameters)

        plan_rcpt = self.f.create(steps=(step("a"), step("b")), creation_id="validated-ctx-plan")
        plan_id = plan_rcpt.committed_metadata.plan_id
        ws_a = self.f.register(workspace("/synthetic/b18/val-ws-a", 5870), plan_rcpt)
        ws_b = self.f.register(workspace("/synthetic/b18/val-ws-b", 5871), plan_rcpt)

        def run(db):
            reg = resources._Registry(db)
            batch = recovery.UnresolvedAttemptBatch(reg)
            plan = plans._load_plan(db, plan_id)
            plan_meta = (self.f.epoch, plan.generation, plan.updated_at)
            step_defs = {s.step_id: s.definition for s in plan.steps}
            ctx_a = context(ws_a)
            ctx_b = context(ws_b)
            aid_a = recovery.create_unresolved_attempt(
                db, plan_id, "a", ctx_a,
                source="import:val-ctx-test",
                plan_meta=plan_meta, step_def_json=step_defs["a"], batch=batch,
            )
            aid_b = recovery.create_unresolved_attempt(
                db, plan_id, "b", ctx_b,
                source="import:val-ctx-test",
                plan_meta=plan_meta, step_def_json=step_defs["b"], batch=batch,
            )
            batch.flush(db)
            for aid, expected_ctx, expected_ws in ((aid_a, ctx_a, ws_a), (aid_b, ctx_b, ws_b)):
                raw = db.execute("SELECT payload FROM attempts WHERE plan_id=? AND attempt_id=?", (plan_id, aid)).fetchone()[0]
                data = json.loads(raw)
                self.assertEqual(data["context"], plans.to_jsonable(expected_ctx))
                ns, owned = resources.execution_uses(db, plan_id, aid)
                self.assertEqual([m["resource_id"] for m in ns["implementation"]["members"]], [expected_ws])
                self.assertEqual(len(owned), 1)
                self.assertEqual(plans.canonical_bytes(data[resources._USE_NAMESPACE]), plans.canonical_bytes(ns))

        self.f.service._run_write(run)

    def test_direct_create_unresolved_attempt_legacy_signature_still_works(self):
        """Direct callers invoking recovery.create_unresolved_attempt without batch kwargs remain 100% compatible."""
        plan_rcpt = self.f.create(steps=(step("a"), step("b")), creation_id="direct-unresolved-plan")
        plan_id = plan_rcpt.committed_metadata.plan_id
        ws_id = self.f.register(workspace("/synthetic/b18/direct-unres", 5800), plan_rcpt)

        def run(db):
            a_known = recovery.create_unresolved_attempt(
                db, plan_id, "a", context(ws_id), source="import:direct-test",
            )
            a_unknown = recovery.create_unresolved_attempt(
                db, plan_id, "b", None, source="import:direct-test",
            )
            ns, owned = resources.execution_uses(db, plan_id, a_known)
            self.assertIsNone(ns["implementation"]["writer"])
            self.assertEqual(len(owned), 1)
            row_u = db.execute("SELECT payload FROM attempts WHERE plan_id=? AND attempt_id=?", (plan_id, a_unknown)).fetchone()
            self.assertIn("identity_hold_id", json.loads(row_u[0]))
            return a_known, a_unknown

        a_known, a_unknown = self.f.service._run_write(run)
        self.assertNotEqual(a_known, a_unknown)


class TestAssignStepNamespaceParityAndLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.f = self.enterContext(make_service(Path(self.tmp.name)))

    def test_assign_step_namespace_byte_for_byte_parity_across_context_variants(self):
        """Stored _USE_NAMESPACE in attempts.payload and assign_step event payload match resources.execution_uses byte-for-byte."""
        steps = (step("s-ro"), step("s-ws"), step("s-repo-ex"), step("s-multi"), step("s-redir"))
        p = self.f.create(mode="complete-task", steps=steps, creation_id="assign-parity-plan")
        pid = p.committed_metadata.plan_id
        info = self.f.service.read_service_info()

        ws1 = self.f.register(workspace("/synthetic/b18/a-ws1", 6001), p)
        repo = self.f.register(ResourceClaim(info.host_id, "repository", 7, 6002, "/synthetic/b18/a-repo", False, None, None), p)
        ws2 = self.f.register(workspace("/synthetic/b18/a-ws2", 6003), p)
        ext1 = self.f.register(ResourceClaim(info.host_id, "external", None, None, None, False, None, "a-ext-1"), p)
        ext2 = self.f.register(ResourceClaim(info.host_id, "external", None, None, None, False, None, "a-ext-2"), p)
        r_left = self.f.register(replace(workspace("/synthetic/b18/a-rleft", 6004), device=None, inode=None), p)
        r_right = self.f.register(replace(workspace("/synthetic/b18/a-rright", 6004), device=None, inode=None), p)
        self.f.service.execute(self.f.command(
            "reconcile_resources",
            {
                "resource_ids": (r_left, r_right),
                "canonical_claim": workspace("/synthetic/b18/a-rcanon", 6004),
                "reason": "assign redirect test",
            },
            receipt=p,
        ))
        survivor, retired = min(r_left, r_right), max(r_left, r_right)

        cases = [
            ("s-ro", context(None, writes=False), 0),
            ("s-ws", context(ws1), 1),
            ("s-repo-ex", ExecutionContext("repository", repo, None, True, (), True, None), 1),
            ("s-multi", context(ws2, external_ids=(ext1, ext2)), 3),
            ("s-redir", context(retired), 1),
        ]
        for step_id, exec_ctx, expected_members in cases:
            with self.subTest(step_id=step_id):
                rcpt = self.f.service.execute(self.f.command(
                    "assign_step",
                    {"step_id": step_id, "assignee": f"worker-{step_id}", "context": exec_ctx},
                    receipt=p,
                ))
                aid = rcpt.committed["attempt_id"]

                def verify(db):
                    raw_attempt = db.execute(
                        "SELECT payload FROM attempts WHERE plan_id=? AND attempt_id=?", (pid, aid)
                    ).fetchone()[0]
                    data = json.loads(raw_attempt)
                    self.assertEqual(raw_attempt, json.dumps(data, sort_keys=True, ensure_ascii=False))
                    stored_ns = data[resources._USE_NAMESPACE]
                    verified_ns, owned = resources.execution_uses(db, pid, aid)
                    # Exact byte-for-byte JSON and canonical_bytes parity
                    self.assertEqual(
                        json.dumps(stored_ns, sort_keys=True, ensure_ascii=False),
                        json.dumps(verified_ns, sort_keys=True, ensure_ascii=False),
                    )
                    self.assertEqual(plans.canonical_bytes(stored_ns), plans.canonical_bytes(verified_ns))
                    self.assertEqual(len(stored_ns["implementation"]["members"]), expected_members)
                    self.assertEqual(len(owned), expected_members)
                    writer = stored_ns["implementation"]["writer"]
                    self.assertEqual(writer["state"], "active")
                    self.assertEqual(writer["reason"], "Declared implementation assignment")
                    self.assertEqual(writer["epoch"], self.f.epoch)
                    self.assertEqual(writer["generation"], p.committed_metadata.generation)

                    # Verify assign_step event payload matches exact expected structure and canonical hash
                    ev_row = db.execute(
                        "SELECT sequence, payload FROM events WHERE plan_id=? AND kind='assign_step' AND sequence=?",
                        (pid, writer["sequence"]),
                    ).fetchone()
                    self.assertIsNotNone(ev_row)
                    ev = json.loads(ev_row[1])
                    self.assertEqual(ev_row[1], json.dumps(ev, sort_keys=True, ensure_ascii=False))
                    expected_transition = {
                        "role": "implementation",
                        "anchor": None,
                        "use_ids": [m["use_id"] for m in stored_ns["implementation"]["members"]],
                        "state": "active",
                        "epoch": self.f.epoch,
                        "generation": p.committed_metadata.generation,
                        "reason": "Declared implementation assignment",
                        "ownership_version": p.committed_metadata.ownership_version,
                        "actor": "synthetic-orchestrator",
                    }
                    self.assertEqual(ev["execution_transitions"], [expected_transition])
                    self.assertEqual(ev["attempt_id"], aid)
                    self.assertEqual(ev["step_id"], step_id)
                    if step_id == "s-redir":
                        self.assertEqual(data["context"]["workspace_id"], survivor)
                        self.assertEqual([m["resource_id"] for m in stored_ns["implementation"]["members"]], [survivor])

                self.f.store.read(verify)

    def test_assign_step_full_lifecycle_verification_review_accept_and_recovery(self):
        """Full lifecycle after optimized assign_step: start, checkpoint, reserve_verification (handoff + separate),
        record_review, release_resource_use, reopen_attempt, accept_step, and sweep_stale/resolve_attempt."""
        p = self.f.create(
            mode="complete-task",
            steps=(
                step("producer", review_required=True),
                step("consumer", dependencies=("producer",)),
                step("stale-step"),
            ),
            creation_id="assign-lifecycle-plan",
        )
        pid = p.committed_metadata.plan_id
        info = self.f.service.read_service_info()
        ws_prod = self.f.register(workspace("/synthetic/b18/lc-prod", 6101), p)
        ext_prod = self.f.register(ResourceClaim(info.host_id, "external", None, None, None, False, None, "lc-ext"), p)
        ws_verif_sep = self.f.register(workspace("/synthetic/b18/lc-verif-sep", 6102), p)
        ws_cons = self.f.register(workspace("/synthetic/b18/lc-cons", 6103), p)
        ws_stale = self.f.register(workspace("/synthetic/b18/lc-stale", 6104), p)

        # 1. Assign producer with multiple resources (workspace + external), start, checkpoint (submitted)
        prod_assign = self.f.service.execute(self.f.command(
            "assign_step",
            {"step_id": "producer", "assignee": "worker-a", "context": context(ws_prod, external_ids=(ext_prod,))},
            receipt=p,
        ))
        self.f.start(p, prod_assign)
        cp1 = checkpoint(artifact_version="lc-v1")
        self.f.submit(p, prod_assign, cp1)

        # 2. Reserve separate writable verification, record failed review, release verification, reopen_attempt!
        sep_verif = self.f.service.execute(self.f.command(
            "reserve_verification",
            {
                "step_id": "producer",
                "verifier": "verifier-1",
                "context": context(ws_verif_sep),
                "handoff_from": None,
                "stopped_reason": None,
            },
            receipt=p,
            attempt=prod_assign,
        ))
        fail_review = Review(
            reviewer="verifier-1",
            artifact=cp1.artifact,
            verdict="failed",
            findings=("Needs second pass",),
            evidence=(Evidence("Checked", cp1.artifact, None, "review check", "failed", (), ("needs fix",)),),
            verification_use_id=sep_verif.committed["use_id"],
        )
        self.f.service.execute(self.f.command(
            "record_review", {"step_id": "producer", "review": fail_review}, receipt=p, attempt=prod_assign,
        ))
        self.f.service.execute(self.f.command(
            "release_resource_use",
            {
                "use_id": sep_verif.committed["use_id"],
                "resource_ids": (ws_verif_sep,),
                "stopped": True,
                "reason": "verification complete",
            },
            receipt=p,
            attempt=prod_assign,
        ))
        self.f.service.execute(self.f.command(
            "reopen_attempt", {"reason": "fix review finding"}, receipt=p, attempt=prod_assign,
        ))

        # 3. Re-submit v2, reserve handoff verification on ws_prod, record passing review, release verifier, accept_step!
        cp2 = checkpoint(artifact_version="lc-v2")
        self.f.submit(p, prod_assign, cp2)
        orig_ws_use = self.f.store.read(lambda db: db.execute(
            "SELECT use_id FROM resource_uses WHERE plan_id=? AND attempt_id=? AND resource_id=?",
            (pid, prod_assign.committed["attempt_id"], ws_prod),
        ).fetchone()[0])
        handoff_verif = self.f.service.execute(self.f.command(
            "reserve_verification",
            {
                "step_id": "producer",
                "verifier": "verifier-2",
                "context": context(ws_prod),
                "handoff_from": orig_ws_use,
                "stopped_reason": "implementer stopped for handoff verification",
            },
            receipt=p,
            attempt=prod_assign,
        ))
        pass_review = Review(
            reviewer="verifier-2",
            artifact=cp2.artifact,
            verdict="passed",
            findings=(),
            evidence=(Evidence("Verified v2", cp2.artifact, None, "review check", "passed", (), ()),),
            verification_use_id=handoff_verif.committed["use_id"],
        )
        self.f.service.execute(self.f.command(
            "record_review", {"step_id": "producer", "review": pass_review}, receipt=p, attempt=prod_assign,
        ))
        self.f.service.execute(self.f.command(
            "release_resource_use",
            {
                "use_id": handoff_verif.committed["use_id"],
                "resource_ids": (ws_prod,),
                "stopped": True,
                "reason": "handoff verifier stopped",
            },
            receipt=p,
            attempt=prod_assign,
        ))
        accepted = self.f.service.execute(self.f.command(
            "accept_step",
            {
                "step_id": "producer",
                "artifact": cp2.artifact,
                "stopped_resource_ids": (ws_prod, ext_prod),
                "stopped_reason": "producer stopped all resources",
            },
            receipt=p,
            attempt=prod_assign,
        ))
        self.assertIn("result_version", accepted.committed)

        # 4. Assign consumer, bind_availability, start, submit, accept!
        cons_assign = self.f.service.execute(self.f.command(
            "assign_step",
            {"step_id": "consumer", "assignee": "worker-a", "context": context(ws_cons)},
            receipt=p,
        ))
        self.f.service.execute(self.f.command(
            "bind_availability",
            {
                "bindings": (Availability("producer", accepted.committed["result_version"], "ancestor", "base-final", None, cp2.evidence[0]),),
                "checked_base": "base-final",
            },
            receipt=p,
            attempt=cons_assign,
        ))
        self.f.start(p, cons_assign)
        cp_cons = checkpoint(artifact_version="cons-v1")
        self.f.submit(p, cons_assign, cp_cons)
        self.f.accept(p, cons_assign, cp_cons)

        # 5. Assign stale-step, sweep_stale, and resolve_attempt (confirm-owner + release)
        stale_assign = self.f.service.execute(self.f.command(
            "assign_step",
            {"step_id": "stale-step", "assignee": "worker-a", "context": context(ws_stale)},
            receipt=p,
        ))
        self.f.clock.advance(3600)
        swept = self.f.service.execute(self.f.command("sweep_stale", {}, receipt=p))
        self.assertEqual(swept.committed["attempt_ids"], (stale_assign.committed["attempt_id"],))
        self.f.service.execute(self.f.command(
            "resolve_attempt",
            {
                "resolution": "release",
                "reason": "stopping stale worker",
                "next_step_state": "blocked",
                "stopped_resource_ids": (ws_stale,),
                "replacement_assignee": None,
                "replacement_context": None,
                "attached_context": None,
            },
            receipt=p,
            attempt=stale_assign,
        ))
        # Verify every attempt's execution_uses still validates strictly via resources.execution_uses!
        for aid in (prod_assign.committed["attempt_id"], cons_assign.committed["attempt_id"], stale_assign.committed["attempt_id"]):
            self.f.store.read(lambda db, a=aid: resources.execution_uses(db, pid, a))

    def test_assign_step_skips_execution_uses_event_scan_and_respects_size_limit(self):
        """assign_step constructs _USE_NAMESPACE directly without calling resources.execution_uses or save_execution_uses."""
        steps = tuple(step(f"s-{i:02d}") for i in range(25))
        p = self.f.create(mode="complete-task", steps=steps, creation_id="assign-no-scan-plan")
        rids = [self.f.register(workspace(f"/synthetic/b18/noscan/ws-{i:02d}", 6200 + i), p) for i in range(25)]
        for i in range(20):
            self.f.service.execute(self.f.command(
                "assign_step",
                {"step_id": f"s-{i:02d}", "assignee": f"w-{i}", "context": context(rids[i])},
                receipt=p,
            ))

        cmd = self.f.command(
            "assign_step",
            {"step_id": "s-20", "assignee": "w-20", "context": context(rids[20])},
            receipt=p,
        )
        with mock.patch.object(resources, "execution_uses", wraps=resources.execution_uses) as eu_spy, \
             mock.patch.object(resources, "save_execution_uses", wraps=resources.save_execution_uses) as save_spy:
            rcpt = self.f.service.execute(cmd)

        self.assertEqual(eu_spy.call_count, 0)
        self.assertEqual(save_spy.call_count, 0)
        # Resulting attempt still passes strict resources.execution_uses verification!
        pid = p.committed_metadata.plan_id
        aid = rcpt.committed["attempt_id"]
        ns, owned = self.f.store.read(lambda db: resources.execution_uses(db, pid, aid))
        self.assertEqual(len(owned), 1)
        self.assertEqual(ns["implementation"]["writer"]["state"], "active")

        # Enforces MAX_FILE_BYTES limit on attempt payload cleanly without residue.
        before = self.f.store.read(lambda db: tuple(db.iterdump()))
        cmd_big = self.f.command(
            "assign_step",
            {"step_id": "s-21", "assignee": "w-21", "context": context(rids[21])},
            receipt=p,
        )
        with mock.patch.object(resources, "MAX_FILE_BYTES", 64):
            with self.assertRaises(DomainError) as err:
                self.f.service.execute(cmd_big)
        self.assertEqual(err.exception.code, "limit_exceeded")
        self.assertEqual(self.f.store.read(lambda db: tuple(db.iterdump())), before)


if __name__ == "__main__":
    unittest.main()
