"""Explicit device correction preserves ordinary identity guards and replay."""
from __future__ import annotations

import copy
import hashlib
import json
import io
import os
import unittest
from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from adaptive_planning import admin, plans
from adaptive_planning.types import DomainError
from tests.service_fixtures import context, make_service, seed_orphan_use, workspace


class DeviceCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.f = self.enterContext(make_service(Path(self.tmp.name)))
        self.p = self.f.create()
        self.old = workspace("/synthetic/work", 100)
        self.rid = self.f.register(self.old, self.p)
        self.new = replace(self.old, device=8)
        self.evidence = {
            "summary": "Operator verified the stopped workspace and approved correcting its device record.",
            "artifact": {"kind": "observation", "identity": "synthetic-observation",
                         "version": "v1", "digest": "a" * 64, "summary": "Synthetic identity observation"},
            "workspace_id": self.rid, "check": "Compare current identity and retained provenance",
            "result": "passed", "limitations": ["This is operator attestation, not remote filesystem inspection."],
            "blockers": [],
        }

    def row(self, rid=None):
        columns = ("resource_id", "host_id", "kind", "repository_id",
                   "physical_identity", "canonical_path", "status")
        return self.f.store.read(lambda db: dict(zip(columns, db.execute(
            "SELECT " + ",".join(columns) + " FROM resources WHERE resource_id=?",
            (rid or self.rid,)).fetchone())))

    def identity_digest(self):
        return hashlib.sha256(json.dumps(self.row(), sort_keys=True,
            separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()

    def rows(self):
        return self.f.store.read(lambda db: {
            name: tuple(db.execute('SELECT * FROM "' + name + '" ORDER BY rowid'))
            for (name,) in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")})

    def payload(self, *, claim=None, correction=True, **changes):
        value = {"resource_ids": (self.rid,), "canonical_claim": claim or self.new,
                 "reason": "Explicit approved device attestation correction"}
        if correction:
            value["device_correction"] = {
                "expected_identity_digest": self.identity_digest(),
                "evidence": copy.deepcopy(self.evidence)}
        value.update(changes)
        return value

    def execute(self, payload=None, receipt=None):
        command = self.f.command("reconcile_resources", payload or self.payload(),
                                 receipt=receipt or self.p)
        return self.f.service.execute(command)

    def assert_rejected_unchanged(self, payload, codes):
        before = self.rows()
        with self.assertRaises(DomainError) as raised:
            self.execute(payload)
        self.assertIn(raised.exception.code, codes)
        self.assertEqual(self.rows(), before)

    def test_explicit_device_only_correction_preserves_identity_and_other_state(self):
        unrelated = self.f.register(workspace("/synthetic/unrelated", 200), self.p)
        seed_orphan_use(self.f, unrelated)
        before = self.rows()
        try:
            result = self.execute()
        except DomainError as error:
            self.fail("Explicit device correction is missing: " + error.code)
        self.assertEqual(result.committed["resource_id"], self.rid)
        self.assertTrue(result.committed["device_corrected"])
        self.assertEqual(set(result.committed), {"resource_id", "device_corrected", "evidence_artifact_digest"})
        self.assertEqual(result.committed["evidence_artifact_digest"], "a" * 64)
        events = json.dumps(plans.to_jsonable(self.f.service.read_events(result.current_metadata.plan_id)))
        self.assertNotIn("expected_identity_digest", events)
        self.assertNotIn("synthetic-observation", events)
        actual = self.row()
        self.assertEqual(json.loads(actual["physical_identity"])["device"], "8")
        for key in actual.keys() - {"physical_identity"}:
            self.assertEqual(actual[key], dict(zip(
                ("resource_id", "host_id", "kind", "repository_id", "physical_identity", "canonical_path", "status"),
                next(r for r in before["resources"] if r[0] == self.rid)[:7]))[key])
        after = self.rows()
        for table in before.keys() - {"resources", "plans", "events", "requests"}:
            self.assertEqual(after[table], before[table], table)
        self.assertEqual(self.f.register(self.new, self.p), self.rid)

    def test_export_preserves_only_public_device_correction_fields(self):
        payload = self.payload()
        self.execute(payload)
        destination = self.f.directory / "device-correction-export.json"
        admin.export_database(self.f.store, destination)

        exported = destination.read_text()
        event, = [event for event in json.loads(exported)["events"]
                  if event["kind"] == "reconcile_resources"]
        self.assertEqual(event["payload"], {
            "resource_id": self.rid,
            "device_corrected": True,
            "evidence_artifact_digest": self.evidence["artifact"]["digest"],
        })
        self.assertIs(event["payload"]["device_corrected"], True)
        for private in ("physical_identity", payload["device_correction"]["expected_identity_digest"],
                        self.evidence["summary"], self.evidence["artifact"]["identity"],
                        self.p.private.orchestrator_token):
            self.assertNotIn(private, exported)

    def test_ordinary_changed_device_remains_refused(self):
        self.assert_rejected_unchanged(self.payload(correction=False), {"resource_conflict"})

    def test_stale_digest_is_refused_without_residue(self):
        p = self.payload()
        p["device_correction"]["expected_identity_digest"] = "0" * 64
        self.assert_rejected_unchanged(p, {"stale"})

    def test_changed_identity_components_are_refused(self):
        for claim in [replace(self.new, inode=101),
                      replace(self.new, canonical_path="/synthetic/alias"),
                      replace(self.new, case_insensitive=True),
                      replace(self.new, kind="repository")]:
            with self.subTest(claim=claim):
                self.assert_rejected_unchanged(self.payload(claim=claim), {"resource_conflict", "invalid"})
        parent = self.f.register(replace(workspace("/synthetic/repository", 300), kind="repository"), self.p)
        self.assert_rejected_unchanged(
            self.payload(claim=replace(self.new, repository_id=parent)), {"resource_conflict"})

    def test_same_device_is_not_a_correction(self):
        self.assert_rejected_unchanged(self.payload(claim=self.old), {"invalid"})

    def test_failed_missing_or_unbound_evidence_is_refused(self):
        examples = []
        for mutate in [
                lambda e: e.update(result="observation"),
                lambda e: e.update(blockers=["pending operator check"]),
                lambda e: e.update(artifact=None),
                lambda e: e["artifact"].update(digest=None),
                lambda e: e.update(check=""),
                lambda e: e.update(workspace_id="another-workspace")]:
            p = self.payload()
            mutate(p["device_correction"]["evidence"])
            examples.append(p)
        p = self.payload()
        del p["device_correction"]["evidence"]
        examples.append(p)
        for p in examples:
            with self.subTest(p=p):
                self.assert_rejected_unchanged(p, {"invalid"})

    def test_new_key_collision_is_refused(self):
        self.f.register(replace(self.new, canonical_path="/synthetic/collision"), self.p)
        self.assert_rejected_unchanged(self.payload(), {"resource_conflict"})

    def test_redirect_history_requires_separate_recovery(self):
        alias = self.f.register(replace(workspace("/synthetic/alias", 100),
                                       device=None, inode=None), self.p)
        self.execute({"resource_ids": (self.rid, alias), "canonical_claim": self.old,
                      "reason": "Synthetic supported alias reconciliation"})
        self.assert_rejected_unchanged(self.payload(), {"held", "resource_conflict"})

    def add_writer(self, target, *, other=False):
        plan = self.f.create(creation_id="other-plan") if other else self.p
        self.f.service.execute(self.f.command(
            "assign_step", {"step_id": "a", "assignee": "worker-a", "context": context(target)},
            receipt=plan))

    def test_own_active_use_is_refused(self):
        self.add_writer(self.rid)
        self.assert_rejected_unchanged(self.payload(), {"held"})

    def test_other_plan_active_use_is_refused(self):
        self.add_writer(self.rid, other=True)
        self.assert_rejected_unchanged(self.payload(), {"held"})

    def test_child_path_active_use_is_refused(self):
        child = self.f.register(workspace("/synthetic/work/child", 900), self.p)
        self.add_writer(child, other=True)
        self.assert_rejected_unchanged(self.payload(), {"held"})

    def test_child_path_unresolved_use_is_refused(self):
        child = self.f.register(workspace("/synthetic/work/child", 900), self.p)
        seed_orphan_use(self.f, child)
        self.assert_rejected_unchanged(self.payload(), {"held"})

    def test_sibling_workspace_use_in_same_repository_is_refused(self):
        parent = self.f.register(replace(workspace("/synthetic/project", 300), kind="repository"), self.p)
        self.old = replace(workspace("/synthetic/project/one", 400), repository_id=parent)
        self.rid = self.f.register(self.old, self.p)
        self.new = replace(self.old, device=8)
        self.evidence["workspace_id"] = self.rid
        sibling = self.f.register(replace(workspace("/synthetic/project/two", 500), repository_id=parent), self.p)
        seed_orphan_use(self.f, sibling)
        self.assert_rejected_unchanged(self.payload(), {"held"})

    def test_parent_repository_use_is_refused(self):
        parent = self.f.register(replace(workspace("/synthetic/project", 300), kind="repository"), self.p)
        self.old = replace(workspace("/synthetic/project/one", 400), repository_id=parent)
        self.rid = self.f.register(self.old, self.p)
        self.new = replace(self.old, device=8)
        self.evidence["workspace_id"] = self.rid
        seed_orphan_use(self.f, parent)
        self.assert_rejected_unchanged(self.payload(), {"held"})

    def test_multiple_targets_are_refused(self):
        other = self.f.register(workspace("/synthetic/unrelated", 200), self.p)
        self.assert_rejected_unchanged(self.payload(resource_ids=(self.rid, other)), {"invalid"})

    def test_unknown_history_elsewhere_is_not_hidden(self):
        other = self.f.register(workspace("/synthetic/unrelated", 200), self.p)
        self.f.store.write(lambda db: db.execute("UPDATE resources SET physical_identity=NULL WHERE resource_id=?", (other,)))
        self.assert_rejected_unchanged(self.payload(), {"resource_conflict", "held"})

    def test_case_only_path_change_is_refused(self):
        self.old = replace(workspace("/synthetic/Case", 600), case_insensitive=True)
        self.rid = self.f.register(self.old, self.p)
        self.new = replace(self.old, device=8, canonical_path="/synthetic/case")
        self.evidence["workspace_id"] = self.rid
        self.assert_rejected_unchanged(self.payload(), {"resource_conflict"})

    def test_exact_replay_does_not_correct_twice(self):
        try:
            command = self.f.command("reconcile_resources", self.payload(), receipt=self.p)
        except DomainError as error:
            self.fail("Explicit correction cannot be parsed: " + error.code)
        first = self.f.service.execute(command)
        before = self.rows()
        replay = self.f.service.execute(command)
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.committed, first.committed)
        self.assertEqual(self.rows(), before)

    def test_legacy_payload_shape_is_unchanged(self):
        command = self.f.command("reconcile_resources", {
            "resource_ids": (self.rid,), "canonical_claim": self.old, "reason": "Legacy exact replay"},
            receipt=self.p)
        self.assertEqual(set(command.payload), {"resource_ids", "canonical_claim", "reason"})

    def test_remote_transport_rejects_operator_correction(self):
        from pydantic import TypeAdapter, ValidationError
        from adaptive_planning.transport import CommandInput
        from adaptive_planning.types import parse_command
        command = self.f.command("reconcile_resources", self.payload(correction=False, claim=self.old),
                                 receipt=self.p)
        raw = plans.to_jsonable(command)
        adapter = TypeAdapter(CommandInput)
        parsed = parse_command(adapter.validate_python(raw).model_dump(mode="python"))
        self.assertEqual(set(parsed.payload), {"resource_ids", "canonical_claim", "reason"})
        raw["payload"]["canonical_claim"] = plans.to_jsonable(self.new)
        raw["payload"]["device_correction"] = self.payload()["device_correction"]
        before = self.rows()
        with self.assertRaises(ValidationError):
            adapter.validate_python(raw)
        self.assertEqual(self.rows(), before)

    def test_null_correction_keeps_legacy_digest_and_replay(self):
        from adaptive_planning.types import parse_command
        command = self.f.command("reconcile_resources", self.payload(correction=False, claim=self.old), receipt=self.p)
        raw = plans.to_jsonable(command)
        raw["payload"]["device_correction"] = None
        parsed = parse_command(raw)
        self.assertEqual(plans.canonical_bytes(parsed), plans.canonical_bytes(command))
        self.f.service.execute(command)
        self.assertTrue(self.f.service.execute(parsed).replayed)

    def test_extra_registered_alias_requires_separate_recovery(self):
        self.assertEqual(self.f.register(replace(self.old, canonical_path="/synthetic/alias"), self.p), self.rid)
        self.assert_rejected_unchanged(self.payload(), {"held", "resource_conflict"})

    def test_publication_failure_rolls_back_update(self):
        before = self.rows()
        with patch("adaptive_planning.resources._publish", side_effect=RuntimeError("synthetic publication failure")):
            with self.assertRaisesRegex(RuntimeError, "synthetic publication failure"):
                self.execute()
        self.assertEqual(self.rows(), before)

    def invoke_cli(self, value, directory=None):
        from adaptive_planning.__main__ import main
        output, error = io.StringIO(), io.StringIO()
        data = value if isinstance(value, str) else json.dumps(plans.to_jsonable(value))
        environment = {"ADAPTIVE_PLANNING_DATA_DIR": str(directory or self.f.directory),
                       "ADAPTIVE_PLANNING_BASE_URL": "http://127.0.0.1:8790"}
        stdin = io.TextIOWrapper(io.BytesIO(data.encode("utf-8")))
        with patch.dict(os.environ, environment, clear=True), patch("sys.stdin", stdin), redirect_stdout(output), redirect_stderr(error):
            try:
                code = main(["repair-resource-device"])
            except SystemExit as e:
                code = e.code
        return code, output.getvalue(), error.getvalue()

    def test_operator_cli_corrects_existing_store_and_prints_no_grants(self):
        command = self.f.command("reconcile_resources", self.payload(correction=False), receipt=self.p)
        raw = plans.to_jsonable(command)
        raw["payload"]["device_correction"] = self.payload()["device_correction"]
        code, output, error = self.invoke_cli(raw)
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(self.row()["physical_identity"])["device"], "8")
        self.assertEqual(json.loads(output)["committed"]["resource_id"], self.rid)
        self.assertNotIn(command.orchestrator_token, output + error)
        self.assertNotIn(self.identity_digest(), output + error)

    def test_operator_cli_does_not_create_missing_store(self):
        missing = Path(self.tmp.name) / "missing"
        command = self.f.command("reconcile_resources", self.payload(), receipt=self.p)
        self.assertEqual(self.invoke_cli(command, missing),
                         (1, "", "Resource correction failed: not_initialized.\n"))
        self.assertFalse(missing.exists())

    def test_operator_cli_refuses_symlink_database(self):
        directory = Path(self.tmp.name) / "symlink-case"
        directory.mkdir()
        (directory / "planning.sqlite").symlink_to(self.f.directory / "planning.sqlite")
        command = self.f.command("reconcile_resources", self.payload(), receipt=self.p)
        before = self.rows()
        self.assertEqual(self.invoke_cli(command, directory),
                         (1, "", "Resource correction failed: not_initialized.\n"))
        self.assertEqual(self.rows(), before)
        self.assertEqual([p.name for p in directory.iterdir()], ["planning.sqlite"])

    def test_operator_cli_identifies_resource_conflict_without_echoing_the_claim(self):
        payload = self.payload(claim=replace(self.new, inode=101))
        command = self.f.command("reconcile_resources", payload, receipt=self.p)
        before = self.rows()
        self.assertEqual(self.invoke_cli(command),
                         (1, "", "Resource correction failed: resource_conflict.\n"))
        self.assertEqual(self.rows(), before)

    def test_operator_cli_refuses_malformed_and_ordinary_commands(self):
        command = self.f.command("register_resource", {"claim": workspace("/unwanted", 300)}, receipt=self.p)
        before = self.rows()
        for value in ["not JSON", command, {}, '{"kind":"reconcile_resources","kind":"register_resource"}']:
            with self.subTest(value=type(value).__name__):
                self.assertNotEqual(self.invoke_cli(value)[0], 0)
                self.assertEqual(self.rows(), before)

    def test_operator_cli_refuses_oversized_input_without_echo(self):
        from adaptive_planning.core import MAX_FILE_BYTES
        code, output, error = self.invoke_cli("x" * (MAX_FILE_BYTES + 1))
        self.assertNotEqual(code, 0)
        self.assertLess(len(output + error), 250)

    def test_operator_cli_refuses_invalid_grant_without_echo(self):
        command = self.f.command("reconcile_resources", self.payload(), receipt=self.p)
        command = replace(command, orchestrator_token="private-synthetic-invalid-grant")
        before = self.rows()
        code, output, error = self.invoke_cli(command)
        self.assertNotEqual(code, 0)
        self.assertNotIn(command.orchestrator_token, output + error)
        self.assertEqual(self.rows(), before)

    def test_operator_cli_does_not_bootstrap_empty_file(self):
        directory = Path(self.tmp.name) / "empty-case"
        directory.mkdir()
        (directory / "planning.sqlite").touch()
        command = self.f.command("reconcile_resources", self.payload(), receipt=self.p)
        self.assertNotEqual(self.invoke_cli(command, directory)[0], 0)
        self.assertEqual((directory / "planning.sqlite").stat().st_size, 0)
        self.assertEqual([p.name for p in directory.iterdir()], ["planning.sqlite"])

    def test_operator_cli_does_not_reinitialize_if_store_disappears_after_inspection(self):
        from adaptive_planning.store import Store
        command = self.f.command("reconcile_resources", self.payload(), receipt=self.p)
        self.f.store.close()
        database = self.f.directory / "planning.sqlite"
        retained = self.f.directory / "retained-synthetic.sqlite"
        def disappearing_store(path, *args, **kwargs):
            database.rename(retained)
            return Store(path, *args, **kwargs)
        with patch("adaptive_planning.__main__.Store", side_effect=disappearing_store):
            self.assertNotEqual(self.invoke_cli(command)[0], 0)
        self.assertTrue(retained.is_file())
        self.assertFalse(database.exists(), "The operator route created replacement authority after its pre-open check")

    def test_operator_cli_does_not_create_database_after_final_admission(self):
        from adaptive_planning.store import Store
        command = self.f.command("reconcile_resources", self.payload(), receipt=self.p)
        self.f.store.close()
        database = self.f.directory / "planning.sqlite"
        retained = self.f.directory / "retained-synthetic.sqlite"
        initialize = Store._init_installation
        def disappearing_after_admission(store):
            database.rename(retained)
            return initialize(store)
        with patch.object(Store, "_init_installation", disappearing_after_admission):
            self.assertNotEqual(self.invoke_cli(command)[0], 0)
        self.assertFalse(database.exists())
        self.assertTrue(retained.is_file())

    def test_operator_cli_does_not_initialize_empty_replacement_after_admission(self):
        from adaptive_planning.store import Store
        command = self.f.command("reconcile_resources", self.payload(), receipt=self.p)
        self.f.store.close()
        database = self.f.directory / "planning.sqlite"
        retained = self.f.directory / "retained-synthetic.sqlite"
        initialize = Store._init_installation
        def replaced_after_admission(store):
            database.rename(retained)
            database.touch()
            return initialize(store)
        with patch.object(Store, "_init_installation", replaced_after_admission):
            self.assertNotEqual(self.invoke_cli(command)[0], 0)
        self.assertEqual(database.stat().st_size, 0)
        self.assertTrue(retained.is_file())

    def test_concurrent_reservation_and_correction_are_serialized(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from adaptive_planning.app import PlanningService
        from adaptive_planning.store import Store
        store = Store(self.f.directory / "planning.sqlite", self.f.clock)
        self.addCleanup(store.close)
        other = PlanningService(store, base_url="http://127.0.0.1:8790", clock=self.f.clock)
        correction = self.f.command("reconcile_resources", self.payload(), receipt=self.p)
        assignment = self.f.command("assign_step", {"step_id": "a", "assignee": "worker-a", "context": context(self.rid)}, receipt=self.p)
        barrier = Barrier(2)
        def execute(service, command):
            barrier.wait(timeout=5)
            try:
                service.execute(command)
                return "passed"
            except DomainError as e:
                return e.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(execute, self.f.service, correction)
            b = pool.submit(execute, other, assignment)
            results = [a.result(timeout=10), b.result(timeout=10)]
        self.assertEqual(results.count("passed"), 1, results)
        self.assertIn(next(x for x in results if x != "passed"), {"conflict", "held"})
