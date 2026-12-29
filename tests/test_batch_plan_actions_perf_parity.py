"""Parity, savepoint isolation, and batch transaction tests for Build 13 plan actions."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from starlette.applications import Starlette
from starlette.routing import Route

from adaptive_planning import lifecycle, plans
from adaptive_planning.app import PlanningService
from adaptive_planning.management import action_endpoint
from adaptive_planning.store import Store
from adaptive_planning.types import DomainError
from tests.service_fixtures import (
    FakeClock,
    checkpoint,
    context,
    draft,
    make_service,
    seed_accepted_result,
    step,
    workspace,
)
from tests.test_service_plans import (
    insert_attempt,
    insert_hold,
    insert_owned_use,
    insert_store_hold,
)


def _target_for(service, owner, **overrides) -> dict:
    meta = service.read_plan(owner.current_metadata.plan_id).metadata
    return {
        "plan_id": meta.plan_id,
        "epoch": meta.epoch,
        "generation": meta.generation,
        "revision": meta.revision,
        "ownership_version": meta.ownership_version,
        "key": str(uuid.uuid4()),
        "orchestrator_token": owner.private.orchestrator_token,
        **overrides,
    }


def _sequential_manage_plans(service, action: str, targets: list[dict]) -> list[dict]:
    results = []
    for target in targets:
        plan_id = target.get("plan_id") if isinstance(target, dict) and isinstance(target.get("plan_id"), str) else ""
        try:
            results.append(service.manage_plan(action, target))
        except DomainError as error:
            results.append(lifecycle.domain_failure(plan_id, error))
        except Exception:
            results.append(lifecycle.item_error(plan_id, "internal_error"))
    return results


async def _post_actions(app, action: str, targets: list[dict]) -> tuple[int, dict]:
    body = json.dumps({"action": action, "targets": targets}).encode("utf-8")
    sent = []
    delivered = False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/plan-actions",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "owner_controls": True,
    }
    await app(scope, receive, send)
    start, resp = sent[0], sent[1]
    return start["status"], json.loads(resp["body"])


def _raw_db_state(store) -> dict:
    def read(db: sqlite3.Connection) -> dict:
        return {
            "plans": db.execute(
                "SELECT plan_id, generation, revision, status, title, ownership_version, created_at, updated_at, payload "
                "FROM plans ORDER BY plan_id"
            ).fetchall(),
            "events": db.execute(
                "SELECT sequence, plan_revision, plan_id, kind, actor, origin_worker, relay, published_at, payload "
                "FROM events ORDER BY sequence"
            ).fetchall(),
            "requests": db.execute(
                "SELECT epoch, key, command_digest, plan_id, response_payload, created_at "
                "FROM requests ORDER BY rowid"
            ).fetchall(),
        }

    return store.read(read)


def _clone_store(source_store: Store, clock: FakeClock) -> tuple[tempfile.TemporaryDirectory, Store, PlanningService]:
    temp_dir = tempfile.TemporaryDirectory(prefix="parity-clone-")
    clone_dir = Path(temp_dir.name)
    os.chmod(clone_dir, 0o700)
    clone_db = clone_dir / "planning.sqlite"

    def checkpoint_and_copy(db: sqlite3.Connection) -> None:
        dest = sqlite3.connect(clone_db)
        try:
            db.backup(dest)
        finally:
            dest.close()

    source_store.read(checkpoint_and_copy)
    os.chmod(clone_db, 0o600)
    clone_store = Store(clone_db, clock, host_id=source_store.host_id, require_existing=True)
    clone_service = PlanningService(clone_store, base_url="http://127.0.0.1:8790", clock=clock)
    return temp_dir, clone_store, clone_service


class TestBatchPlanActionsParity(unittest.TestCase):
    def _seed_parity_fixture(self):
        fix = self.enterContext(make_service())
        owners = []
        # 0: fresh planning plan
        owners.append(fix.create(steps=(step("a"), step("b", ("a",))), creation_id="p0"))
        # 1: plan with 1 completed attempt + released workspace resource
        p1 = fix.create(steps=(step("a"), step("b")), creation_id="p1")
        ws_id = fix.register(workspace("/tmp/parity-ws", inode=4242), p1)
        assigned = fix.service.execute(fix.command(
            "assign_step",
            {"step_id": "a", "assignee": "worker-a", "context": context(ws_id, writes=True)},
            receipt=p1,
        ))
        active = fix.start(p1, assigned)
        cp = checkpoint()
        sub = fix.submit(p1, active, cp)
        fix.service.execute(fix.command(
            "accept_step",
            {
                "step_id": "a",
                "artifact": cp.artifact,
                "stopped_resource_ids": (ws_id,),
                "stopped_reason": "Clean stop",
            },
            receipt=p1,
            attempt=sub,
        ))
        owners.append(p1)
        # 2: complete plan
        p2 = fix.create(steps=(step("a"),), creation_id="p2")
        seed_accepted_result(fix, p2.current_metadata.plan_id, "a", checkpoint().artifact)
        owners.append(p2)
        # 3: active live attempt (should fail archive with held)
        p3 = fix.create(steps=(step("a"), step("b")), creation_id="p3")
        fix.start(p3, fix.assign(p3, "a"))
        owners.append(p3)
        # 4: plan with unresolved resource use (should fail archive with held)
        p4 = fix.create(steps=(step("a"),), creation_id="p4")
        insert_owned_use(fix.store, p4.current_metadata.plan_id, "a", status="unresolved")
        owners.append(p4)
        # 5: plan with active hold (should fail archive with held)
        p5 = fix.create(steps=(step("a"),), creation_id="p5")
        insert_hold(fix.store, p5.current_metadata.plan_id, "hold-5", "a")
        owners.append(p5)
        # 6: paused plan with completed step (eligible for finish & archive)
        p6 = fix.create(steps=(step("a"),), creation_id="p6")
        fix.service.manage_plan("pause", _target_for(fix.service, p6))
        seed_accepted_result(fix, p6.current_metadata.plan_id, "a", checkpoint().artifact)
        owners.append(p6)
        # 7: fresh plan whose token gets fenced via takeover
        p7 = fix.create(steps=(step("a"),), creation_id="p7")
        fix.service.execute(fix.command(
            "takeover",
            {"expected_ownership_version": p7.current_metadata.ownership_version, "reason": "Transfer"},
            receipt=p7,
        ))
        owners.append(p7)
        # 8: fresh plan for stale-revision conflict
        p8 = fix.create(steps=(step("a"),), creation_id="p8")
        owners.append(p8)
        # 9: first-step plan with block_reason
        p9 = fix.create(mode="first-step", steps=(step("a"), step("b")), creation_id="p9")
        draft_p9 = fix.service.read_plan(p9.current_metadata.plan_id).draft
        fix.service.execute(fix.command(
            "revise_plan",
            {
                "draft": replace(draft_p9, block_reason="Waiting on review"),
                "reason": "Block plan",
                "authorization_change": None,
                "retire_steps": (),
            },
            receipt=p9,
        ))
        owners.append(p9)
        return fix, owners

    def test_sequential_vs_batched_full_lifecycle_parity(self):
        fix_seq, owners = self._seed_parity_fixture()
        clone_clock = FakeClock(fix_seq.clock())
        clone_dir, store_bat, svc_bat = _clone_store(fix_seq.store, clone_clock)
        self.addCleanup(clone_dir.cleanup)
        self.addCleanup(store_bat.close)

        def build_targets(service, keys_prefix):
            return [
                _target_for(service, owners[0], key=f"{keys_prefix}-0"),
                _target_for(service, owners[1], key=f"{keys_prefix}-1"),
                _target_for(service, owners[2], key=f"{keys_prefix}-2"),
                _target_for(service, owners[3], key=f"{keys_prefix}-3"),  # live attempt -> held
                _target_for(service, owners[4], key=f"{keys_prefix}-4"),  # unresolved use -> held
                _target_for(service, owners[5], key=f"{keys_prefix}-5"),  # plan hold -> held
                _target_for(service, owners[6], key=f"{keys_prefix}-6"),  # paused complete -> ok
                _target_for(service, owners[7], key=f"{keys_prefix}-7"),  # fenced -> fenced
                _target_for(service, owners[8], key=f"{keys_prefix}-8", revision=999),  # stale rev -> conflict
                _target_for(service, owners[9], key=f"{keys_prefix}-9"),  # blocked first-step -> ok
            ]

        # 1. Mixed batch archive
        t_seq = build_targets(fix_seq.service, "batch-parity-archive")
        t_bat = build_targets(svc_bat, "batch-parity-archive")
        res_seq = _sequential_manage_plans(fix_seq.service, "archive", t_seq)
        res_bat = svc_bat.manage_plans("archive", t_bat)
        self.assertEqual(res_bat, res_seq)
        self.assertEqual([r["ok"] for r in res_bat], [True, True, True, False, False, False, True, False, False, True])

        # Exact replay of the same batch
        rep_seq = _sequential_manage_plans(fix_seq.service, "archive", t_seq)
        rep_bat = svc_bat.manage_plans("archive", t_bat)
        self.assertEqual(rep_bat, rep_seq)
        self.assertTrue(rep_bat[0]["replayed"])

        # 2. Restore archived plans + non-archived plans
        r_seq = [_target_for(fix_seq.service, owners[i], key=f"batch-parity-restore-{i}") for i in (0, 1, 2, 6, 9)]
        r_bat = [_target_for(svc_bat, owners[i], key=f"batch-parity-restore-{i}") for i in (0, 1, 2, 6, 9)]
        self.assertEqual(
            svc_bat.manage_plans("restore", r_bat),
            _sequential_manage_plans(fix_seq.service, "restore", r_seq),
        )

        # 3. Resume paused plans (including running with active attempt, blocked, and planning)
        u_seq = [_target_for(fix_seq.service, owners[i], key=f"batch-parity-resume-{i}") for i in (0, 1, 3, 9)]
        u_bat = [_target_for(svc_bat, owners[i], key=f"batch-parity-resume-{i}") for i in (0, 1, 3, 9)]
        self.assertEqual(
            svc_bat.manage_plans("resume", u_bat),
            _sequential_manage_plans(fix_seq.service, "resume", u_seq),
        )

        # 4. Pause (including active-attempt plan, already-complete plan -> conflict)
        p_seq = [_target_for(fix_seq.service, owners[i], key=f"batch-parity-pause-{i}") for i in (0, 2, 3)]
        p_bat = [_target_for(svc_bat, owners[i], key=f"batch-parity-pause-{i}") for i in (0, 2, 3)]
        self.assertEqual(
            svc_bat.manage_plans("pause", p_bat),
            _sequential_manage_plans(fix_seq.service, "pause", p_seq),
        )

        # 5. Finish (paused terminal plan -> complete; unfinished plan -> conflict with requirement labels)
        f_seq = [_target_for(fix_seq.service, owners[i], key=f"batch-parity-finish-{i}") for i in (0, 2, 6)]
        f_bat = [_target_for(svc_bat, owners[i], key=f"batch-parity-finish-{i}") for i in (0, 2, 6)]
        self.assertEqual(
            svc_bat.manage_plans("finish", f_bat),
            _sequential_manage_plans(fix_seq.service, "finish", f_seq),
        )

        # Byte-for-byte DB parity across plans, events (with exact sequence), and requests
        self.assertEqual(_raw_db_state(store_bat), _raw_db_state(fix_seq.store))

        # Every plan's derived status matches read_plan, and every mutated plan's persisted status column matches
        for idx, owner in enumerate(owners):
            pid = owner.current_metadata.plan_id
            view = svc_bat.read_plan(pid)
            self.assertEqual(view.status, plans.derive_plan_status(view))
            if idx in (0, 1, 2, 3, 6, 9):
                db_status = store_bat.read(
                    lambda db, p=pid: db.execute("SELECT status FROM plans WHERE plan_id = ?", (p,)).fetchone()[0]
                )
                self.assertEqual(db_status, view.status)

    def test_mid_batch_unexpected_exception_rolls_back_only_failed_item(self):
        fix = self.enterContext(make_service())
        p0 = fix.create(creation_id="iso-0")
        p1 = fix.create(creation_id="iso-1")
        p2 = fix.create(creation_id="iso-2")
        id0, id1, id2 = (p.current_metadata.plan_id for p in (p0, p1, p2))
        targets = [_target_for(fix.service, p) for p in (p0, p1, p2)]

        before_p1 = fix.store.read(
            lambda db: (
                db.execute("SELECT revision, status, updated_at, payload FROM plans WHERE plan_id = ?", (id1,)).fetchone(),
                db.execute("SELECT sequence, kind FROM events WHERE plan_id = ? ORDER BY sequence", (id1,)).fetchall(),
                db.execute("SELECT key FROM requests WHERE plan_id = ?", (id1,)).fetchall(),
            )
        )
        real_insert_event = plans._insert_event

        def fail_after_event_on_p1(db, plan_id, revision, kind, actor, ts, payload):
            real_insert_event(db, plan_id, revision, kind, actor, ts, payload)
            if plan_id == id1:
                raise RuntimeError(f"sensitive-{targets[1]['orchestrator_token']}")

        with patch.object(plans, "_insert_event", side_effect=fail_after_event_on_p1):
            results = fix.service.manage_plans("archive", targets)

        self.assertEqual([r["ok"] for r in results], [True, False, True])
        self.assertEqual(results[1]["code"], "internal_error")
        self.assertNotIn("sensitive", results[1]["message"])
        self.assertNotIn(targets[1]["orchestrator_token"], results[1]["message"])

        # p0 and p2 committed cleanly; p1 has zero partial mutations
        self.assertTrue(fix.store.read(lambda db: lifecycle.is_archived(db, id0)))
        self.assertFalse(fix.store.read(lambda db: lifecycle.is_archived(db, id1)))
        self.assertTrue(fix.store.read(lambda db: lifecycle.is_archived(db, id2)))
        after_p1 = fix.store.read(
            lambda db: (
                db.execute("SELECT revision, status, updated_at, payload FROM plans WHERE plan_id = ?", (id1,)).fetchone(),
                db.execute("SELECT sequence, kind FROM events WHERE plan_id = ? ORDER BY sequence", (id1,)).fetchall(),
                db.execute("SELECT key FROM requests WHERE plan_id = ?", (id1,)).fetchall(),
            )
        )
        self.assertEqual(after_p1, before_p1)

        # Sequence numbers for p0 and p2 archive events are consecutive (rolled-back p1 event left no gap)
        seq0 = fix.service.read_events(id0)[-1].sequence
        seq2 = fix.service.read_events(id2)[-1].sequence
        self.assertEqual(seq2, seq0 + 1)

    def test_corrupted_graph_rejected_with_exact_invalid_error_and_savepoint_rollback(self):
        fix = self.enterContext(make_service())
        p_good = fix.create(creation_id="corrupt-good")
        p_bad = fix.create(creation_id="corrupt-bad")
        bad_id = p_bad.current_metadata.plan_id
        # Corrupt step state to 'in-progress' without any backing attempt or hold
        fix.store.write(
            lambda db: db.execute("UPDATE steps SET state = 'in-progress' WHERE plan_id = ? AND step_id = 'a'", (bad_id,))
        )
        before_bad = fix.store.read(
            lambda db: db.execute("SELECT revision, status, payload FROM plans WHERE plan_id = ?", (bad_id,)).fetchone()
        )
        # Single manage_plan raises exact DomainError("invalid", ...)
        with self.assertRaises(DomainError) as exc:
            fix.service.manage_plan("pause", _target_for(fix.service, p_bad))
        self.assertEqual(exc.exception.code, "invalid")
        self.assertEqual(exc.exception.message, "The action would leave the plan in an invalid state")

        # Batch manage_plans isolates the invalid plan and commits the valid one
        results = fix.service.manage_plans(
            "archive",
            [_target_for(fix.service, p_bad), _target_for(fix.service, p_good)],
        )
        self.assertEqual([r["ok"] for r in results], [False, True])
        self.assertEqual(results[0]["code"], "invalid")
        self.assertFalse(fix.store.read(lambda db: lifecycle.is_archived(db, bad_id)))
        self.assertTrue(fix.store.read(lambda db: lifecycle.is_archived(db, p_good.current_metadata.plan_id)))
        after_bad = fix.store.read(
            lambda db: db.execute("SELECT revision, status, payload FROM plans WHERE plan_id = ?", (bad_id,)).fetchone()
        )
        self.assertEqual(after_bad, before_bad)

        # plan-only plan with active attempt + block_reason + stop_reason: stopped is valid,
        # but resuming to blocked in plan-only mode with an in-progress step is rejected by validate_service_graph.
        po = fix.create(mode="plan-only", steps=(step("a"),), creation_id="corrupt-po")
        po_id = po.current_metadata.plan_id
        draft_po = fix.service.read_plan(po_id).draft
        fix.service.execute(fix.command(
            "revise_plan",
            {
                "draft": replace(draft_po, block_reason="Blocked", stop_reason="Paused"),
                "reason": "Pause and block",
                "authorization_change": None,
                "retire_steps": (),
            },
            receipt=po,
        ))
        insert_attempt(fix.store, po_id, "att-po", "a", "active")
        fix.store.write(
            lambda db: db.execute("UPDATE steps SET state = 'in-progress' WHERE plan_id = ? AND step_id = 'a'", (po_id,))
        )
        with self.assertRaises(DomainError) as po_err:
            fix.service.manage_plan("resume", _target_for(fix.service, po))
        self.assertEqual(po_err.exception.code, "invalid")
        self.assertEqual(po_err.exception.message, "The action would leave the plan in an invalid state")

    def test_duplicate_plan_ids_and_keys_in_single_batch_match_sequential(self):
        fix = self.enterContext(make_service())
        p1 = fix.create(creation_id="dup-1")
        p2 = fix.create(creation_id="dup-2")
        p3 = fix.create(creation_id="dup-3")

        t1_rev1_a = _target_for(fix.service, p1)
        t1_rev1_b = _target_for(fix.service, p1)  # stale after first item increments rev to 2
        t1_rev2_c = _target_for(fix.service, p1, revision=t1_rev1_a["revision"] + 1)  # no-op archive on rev 2
        t2_key = str(uuid.uuid4())
        t2_first = _target_for(fix.service, p2, key=t2_key)
        t2_replay = dict(t2_first)  # exact same command & key -> replayed: True
        t3_bad = _target_for(fix.service, p3, orchestrator_token="wrong-token")
        t3_good = _target_for(fix.service, p3)

        results = fix.service.manage_plans(
            "archive",
            [t1_rev1_a, t1_rev1_b, t1_rev2_c, t2_first, t2_replay, t3_bad, t3_good],
        )
        self.assertEqual([r["ok"] for r in results], [True, False, True, True, True, False, True])
        self.assertEqual(results[0]["revision"], 2)
        self.assertEqual(results[1]["code"], "conflict")
        self.assertEqual(results[2]["revision"], 2)
        self.assertFalse(results[2]["replayed"])
        self.assertFalse(results[3]["replayed"])
        self.assertTrue(results[4]["replayed"])
        self.assertEqual(results[5]["code"], "forbidden")
        self.assertEqual(results[6]["revision"], 2)

    def test_no_dangling_savepoints_after_mixed_batch_and_errors(self):
        fix = self.enterContext(make_service())
        p0 = fix.create(creation_id="sp-0")
        p1 = fix.create(creation_id="sp-1")
        insert_attempt(fix.store, p1.current_metadata.plan_id, "att-1", "a", "active")
        p2 = fix.create(creation_id="sp-2")
        targets = [_target_for(fix.service, p) for p in (p0, p1, p2)]

        real_insert_event = plans._insert_event

        def boom_on_p2(db, plan_id, revision, kind, actor, ts, payload):
            real_insert_event(db, plan_id, revision, kind, actor, ts, payload)
            if plan_id == p2.current_metadata.plan_id:
                raise RuntimeError("injected unexpected failure")

        def verify_inside_write(db: sqlite3.Connection):
            with patch.object(plans, "_insert_event", side_effect=boom_on_p2):
                res = lifecycle.manage_plans(db, "archive", targets)
            self.assertEqual([r["ok"] for r in res], [True, False, False])
            self.assertEqual(res[1]["code"], "held")
            self.assertEqual(res[2]["code"], "internal_error")
            # Confirm every savepoint was released from SQLite's savepoint stack
            for idx in range(len(targets)):
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute(f"RELEASE SAVEPOINT sp_{idx}")
            return res

        with plans.service_context("http://127.0.0.1:8790", fix.clock):
            fix.store.write(verify_inside_write)

    def test_operational_error_inside_savepoint_and_outer_abort_handling(self):
        fix = self.enterContext(make_service())
        p0 = fix.create(creation_id="op-0")
        p1 = fix.create(creation_id="op-1")
        p2 = fix.create(creation_id="op-2")
        targets = [_target_for(fix.service, p) for p in (p0, p1, p2)]

        # 1. OperationalError("database is locked") while transaction stays open -> isolated "busy"
        real_manage = lifecycle._manage_plan

        def locked_on_p1(db, action, target, *, installation=None):
            if target["plan_id"] == p1.current_metadata.plan_id:
                raise sqlite3.OperationalError("database is locked")
            return real_manage(db, action, target, installation=installation)

        with patch.object(lifecycle, "_manage_plan", side_effect=locked_on_p1):
            res = fix.service.manage_plans("archive", targets)
        self.assertEqual([r["ok"] for r in res], [True, False, True])
        self.assertEqual(res[1]["code"], "busy")

        # 2. If SQLite aborts the outer transaction, retry the original requests
        # independently. Only the second one keeps failing.
        p3 = fix.create(creation_id="op-3")
        p4 = fix.create(creation_id="op-4")
        t_abort = [_target_for(fix.service, p3), _target_for(fix.service, p4)]

        def abort_outer_on_p4(db, action, target, *, installation=None):
            if target["plan_id"] == p4.current_metadata.plan_id:
                db.execute("ROLLBACK")
                raise sqlite3.OperationalError("disk I/O error")
            return real_manage(db, action, target, installation=installation)

        with patch.object(lifecycle, "_manage_plan", side_effect=abort_outer_on_p4):
            result = fix.service.manage_plans("archive", t_abort)
        self.assertEqual([item["ok"] for item in result], [True, False])
        self.assertEqual(result[1]["code"], "internal_error")
        self.assertTrue(fix.store.read(lambda db: lifecycle.is_archived(db, p3.current_metadata.plan_id)))
        self.assertFalse(fix.store.read(lambda db: lifecycle.is_archived(db, p4.current_metadata.plan_id)))

    def test_empty_targets_validation_and_closed_store(self):
        fix = self.enterContext(make_service())
        self.assertEqual(fix.service.manage_plans("archive", []), [])
        with self.assertRaises(DomainError) as bad_action:
            fix.service.manage_plans("delete", [])
        self.assertEqual(bad_action.exception.code, "invalid")
        with self.assertRaises(DomainError) as bad_targets:
            fix.service.manage_plans("archive", "not-a-list")  # type: ignore[arg-type]
        self.assertEqual(bad_targets.exception.code, "invalid")

        # Malformed target inside batch produces item-level "invalid" without breaking other items
        p0 = fix.create(creation_id="empty-0")
        results = fix.service.manage_plans("archive", [{"plan_id": "bad-shape"}, _target_for(fix.service, p0)])
        self.assertEqual([r["ok"] for r in results], [False, True])
        self.assertEqual(results[0], lifecycle.item_error("bad-shape", "invalid"))

        # Closed store rejects even empty targets
        fix.store.close()
        with self.assertRaises(DomainError) as closed_err:
            fix.service.manage_plans("archive", [])
        self.assertEqual(closed_err.exception.code, "closed")

    def test_ready_step_ids_matches_status_facts_across_modes_and_controls(self):
        fix = self.enterContext(make_service())
        # complete-task with dependency, hold, and completed step
        p_ct = fix.create(mode="complete-task", steps=(step("a"), step("b", ("a",)), step("c")), creation_id="ct")
        # first-step with claimed step
        p_fs = fix.create(mode="first-step", steps=(step("a"), step("b")), creation_id="fs")
        # plan-only
        p_po = fix.create(mode="plan-only", steps=(step("a"),), creation_id="po")

        # Complete step a on p_ct so step b becomes ready
        seed_accepted_result(fix, p_ct.current_metadata.plan_id, "a", checkpoint().artifact)
        insert_hold(fix.store, p_ct.current_metadata.plan_id, "hold-c", "c")

        # Claim step a on p_fs via assign + accept
        a_fs = fix.start(p_fs, fix.assign(p_fs, "a"))
        cp = checkpoint()
        fix.accept(p_fs, fix.submit(p_fs, a_fs, cp), cp)

        def compare_all(db: sqlite3.Connection):
            _, store_hold, restore_cutoff = lifecycle._installation_state(db)
            for owner in (p_ct, p_fs, p_po):
                plan = plans._load_plan(db, owner.current_metadata.plan_id)
                expected = plans._status_facts(db, plan)
                actual, _, _, _ = lifecycle._lifecycle_facts(db, plan, store_hold, restore_cutoff)
                self.assertEqual(actual, expected)

        with plans.service_context("http://127.0.0.1:8790", fix.clock):
            fix.store.read(compare_all)

        # Also compare under active store hold
        insert_store_hold(fix.store, fix.epoch)
        with plans.service_context("http://127.0.0.1:8790", fix.clock):
            fix.store.read(compare_all)

    def _create_near_limit_complete_task(self, fix, creation_id: str, headroom_bytes: int):
        """Create a valid complete-task plan whose projected PlanView sits within headroom_bytes of MAX_PAGE_BYTES."""
        big_text = "x" * 10000
        # 172 steps * ~20,100 bytes * 3 copies (draft + legacy_snapshot + legacy_publication) ~= 10.37 MB
        steps = tuple(
            replace(step(f"s{i:03d}"), title=big_text, completion_check=big_text)
            for i in range(172)
        )
        base_draft = draft(mode="complete-task", steps=steps)
        probe = fix.service.execute(fix.command(
            "create_plan",
            {"creation_id": f"{creation_id}-probe", "draft": base_draft, "new_plan_intent": "Probe size"},
        ))
        probe_size = len(plans.canonical_bytes(fix.service.read_plan(probe.current_metadata.plan_id)))
        delta = plans.MAX_PAGE_BYTES - headroom_bytes - probe_size
        self.assertGreater(delta, 0)
        # Adding characters to draft.facts increases PlanView size by exactly 1 byte per ASCII char
        # (facts appear in draft only, not in legacy_snapshot/legacy_publication).
        pad_chunks = []
        remaining = delta - 3  # account for comma + quotes on first added fact
        while remaining > 0:
            chunk = min(remaining, 9000)
            pad_chunks.append("p" * chunk)
            remaining -= chunk + 3  # comma + two quotes for next fact
        padded_draft = replace(base_draft, facts=(*base_draft.facts, *pad_chunks))
        owner = fix.service.execute(fix.command(
            "create_plan",
            {"creation_id": creation_id, "draft": padded_draft, "new_plan_intent": "Near-limit plan"},
        ))
        view = fix.service.read_plan(owner.current_metadata.plan_id)
        actual_size = len(plans.canonical_bytes(view))
        self.assertLessEqual(actual_size, plans.MAX_PAGE_BYTES)
        self.assertGreater(actual_size, plans.MAX_PAGE_BYTES - headroom_bytes - 512)
        return owner

    def test_resume_of_large_paused_plan_only_draft_enforces_max_page_bytes_and_rolls_back(self):
        fix = self.enterContext(make_service())
        big_text = "a" * 10000
        steps = tuple(
            replace(step(f"s{i:03d}"), title=big_text, completion_check=big_text)
            for i in range(180)
        )
        paused_draft = replace(draft(mode="plan-only", steps=steps), stop_reason="Paused on creation")
        owner = fix.service.execute(fix.command(
            "create_plan",
            {"creation_id": "huge-plan-only", "draft": paused_draft, "new_plan_intent": "Large paused plan-only"},
        ))
        plan_id = owner.current_metadata.plan_id
        initial_view = fix.service.read_plan(plan_id)
        self.assertEqual(initial_view.status, "stopped")
        self.assertIsNone(initial_view.legacy_publication)

        before = _raw_db_state(fix.store)

        # Single manage_plan rejects with exact limit_exceeded and rolls back all tables
        with self.assertRaises(DomainError) as exc:
            fix.service.manage_plan("resume", _target_for(fix.service, owner))
        self.assertEqual(exc.exception.code, "limit_exceeded")
        self.assertEqual(_raw_db_state(fix.store), before)
        self.assertEqual(fix.service.read_plan(plan_id).metadata.revision, 1)

        # Batched manage_plans rejects with exact public error shape and rolls back savepoint cleanly
        res = fix.service.manage_plans("resume", [_target_for(fix.service, owner)])
        self.assertEqual(res, [lifecycle.item_error(plan_id, "internal_error")])
        self.assertEqual(_raw_db_state(fix.store), before)
        self.assertEqual(fix.service.read_plan(plan_id).status, "stopped")

    def test_batch_archive_and_restore_isolate_near_limit_plan_from_siblings(self):
        fix = self.enterContext(make_service())
        sib_before = fix.create(creation_id="near-sib-before")
        near_archive = self._create_near_limit_complete_task(fix, "near-archive", headroom_bytes=80)
        sib_after = fix.create(creation_id="near-sib-after")
        near_arch_id = near_archive.current_metadata.plan_id

        before_near = fix.store.read(
            lambda db: (
                db.execute("SELECT revision, status, updated_at, payload FROM plans WHERE plan_id = ?", (near_arch_id,)).fetchone(),
                db.execute("SELECT sequence, kind FROM events WHERE plan_id = ? ORDER BY sequence", (near_arch_id,)).fetchall(),
                db.execute("SELECT key FROM requests WHERE plan_id = ?", (near_arch_id,)).fetchall(),
            )
        )

        # Batch archive: near-limit plan overflows MAX_PAGE_BYTES and rolls back; siblings commit cleanly
        res_archive = fix.service.manage_plans(
            "archive",
            [_target_for(fix.service, sib_before), _target_for(fix.service, near_archive), _target_for(fix.service, sib_after)],
        )
        self.assertEqual([r["ok"] for r in res_archive], [True, False, True])
        self.assertEqual(res_archive[1], lifecycle.item_error(near_arch_id, "internal_error"))
        self.assertTrue(fix.store.read(lambda db: lifecycle.is_archived(db, sib_before.current_metadata.plan_id)))
        self.assertFalse(fix.store.read(lambda db: lifecycle.is_archived(db, near_arch_id)))
        self.assertTrue(fix.store.read(lambda db: lifecycle.is_archived(db, sib_after.current_metadata.plan_id)))
        after_near = fix.store.read(
            lambda db: (
                db.execute("SELECT revision, status, updated_at, payload FROM plans WHERE plan_id = ?", (near_arch_id,)).fetchone(),
                db.execute("SELECT sequence, kind FROM events WHERE plan_id = ? ORDER BY sequence", (near_arch_id,)).fetchall(),
                db.execute("SELECT key FROM requests WHERE plan_id = ?", (near_arch_id,)).fetchall(),
            )
        )
        self.assertEqual(after_near, before_near)
        self.assertEqual(fix.service.read_plan(near_arch_id).metadata.revision, 1)

        # Now create a near-limit plan with just enough headroom to archive, then overflow on restore
        near_restore = self._create_near_limit_complete_task(fix, "near-restore", headroom_bytes=260)
        near_rest_id = near_restore.current_metadata.plan_id
        archived_ok = fix.service.manage_plan("archive", _target_for(fix.service, near_restore))
        self.assertTrue(archived_ok["archived"])
        self.assertEqual(fix.service.read_plan(near_rest_id).metadata.revision, 2)

        before_restore = fix.store.read(
            lambda db: (
                db.execute("SELECT revision, status, updated_at, payload FROM plans WHERE plan_id = ?", (near_rest_id,)).fetchone(),
                db.execute("SELECT sequence, kind FROM events WHERE plan_id = ? ORDER BY sequence", (near_rest_id,)).fetchall(),
                db.execute("SELECT key FROM requests WHERE plan_id = ?", (near_rest_id,)).fetchall(),
            )
        )

        res_restore = fix.service.manage_plans(
            "restore",
            [_target_for(fix.service, sib_before), _target_for(fix.service, near_restore), _target_for(fix.service, sib_after)],
        )
        self.assertEqual([r["ok"] for r in res_restore], [True, False, True])
        self.assertEqual(res_restore[1], lifecycle.item_error(near_rest_id, "internal_error"))
        self.assertFalse(fix.store.read(lambda db: lifecycle.is_archived(db, sib_before.current_metadata.plan_id)))
        self.assertTrue(fix.store.read(lambda db: lifecycle.is_archived(db, near_rest_id)))
        self.assertFalse(fix.store.read(lambda db: lifecycle.is_archived(db, sib_after.current_metadata.plan_id)))
        after_restore = fix.store.read(
            lambda db: (
                db.execute("SELECT revision, status, updated_at, payload FROM plans WHERE plan_id = ?", (near_rest_id,)).fetchone(),
                db.execute("SELECT sequence, kind FROM events WHERE plan_id = ? ORDER BY sequence", (near_rest_id,)).fetchall(),
                db.execute("SELECT key FROM requests WHERE plan_id = ?", (near_rest_id,)).fetchall(),
            )
        )
        self.assertEqual(after_restore, before_restore)
        self.assertEqual(fix.service.read_plan(near_rest_id).metadata.revision, 2)
        self.assertEqual(fix.service.read_plan(sib_before.current_metadata.plan_id).metadata.revision, 3)
        self.assertEqual(fix.service.read_plan(sib_after.current_metadata.plan_id).metadata.revision, 3)

    def test_ordinary_plans_stay_on_fast_path_without_commit_projection(self):
        fix = self.enterContext(make_service())
        steps_50 = tuple(
            replace(step(f"s{i:03d}"), title=f'Step {i} "quoted" \\ emoji 🚀\nline2')
            for i in range(50)
        )
        p1 = fix.create(steps=steps_50, creation_id="fast-1")
        ws_id = fix.register(workspace("/tmp/fast-ws", inode=9876), p1)
        assigned = fix.service.execute(fix.command(
            "assign_step",
            {"step_id": "s000", "assignee": "worker-a", "context": context(ws_id, writes=True)},
            receipt=p1,
        ))
        active = fix.start(p1, assigned)
        cp = checkpoint()
        sub = fix.submit(p1, active, cp)
        fix.service.execute(fix.command(
            "accept_step",
            {
                "step_id": "s000",
                "artifact": cp.artifact,
                "stopped_resource_ids": (ws_id,),
                "stopped_reason": "Done",
            },
            receipt=p1,
            attempt=sub,
        ))
        p2 = fix.create(steps=steps_50, creation_id="fast-2")

        with patch.object(plans, "_commit_projection", side_effect=AssertionError("fast path must not call _commit_projection")):
            res_archive = fix.service.manage_plans("archive", [_target_for(fix.service, p1), _target_for(fix.service, p2)])
            self.assertEqual([r["ok"] for r in res_archive], [True, True])
            res_restore = fix.service.manage_plans("restore", [_target_for(fix.service, p1), _target_for(fix.service, p2)])
            self.assertEqual([r["ok"] for r in res_restore], [True, True])
            res_resume = fix.service.manage_plans("resume", [_target_for(fix.service, p1), _target_for(fix.service, p2)])
            self.assertEqual([r["ok"] for r in res_resume], [True, True])

        # Verify upper bound strictly bounds actual projected PlanView size
        for owner in (p1, p2):
            pid = owner.current_metadata.plan_id
            view = fix.service.read_plan(pid)
            actual_bytes = len(plans.canonical_bytes(view))

            def compute_bound(db: sqlite3.Connection, p=pid, v=view) -> int:
                epoch, _, restore_cutoff = lifecycle._installation_state(db)
                plan = plans._load_plan(db, p)
                actor, _ = lifecycle.current_ownership(db, p)
                return lifecycle._projection_size_upper_bound(
                    db, plan, plan.revision, epoch, restore_cutoff, actor, v.metadata.dashboard_url,
                )

            with plans.service_context("http://127.0.0.1:8790", fix.clock):
                bound = fix.store.read(compute_bound)
            self.assertGreaterEqual(bound, actual_bytes)
            self.assertLess(bound, plans.MAX_PAGE_BYTES)


class TestBatchPlanActionsEndpointIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_outer_rollback_retries_items_once_with_the_original_keys(self):
        with make_service() as fix:
            targets = [_target_for(fix.service, fix.create(creation_id=f"abort-{i}")) for i in range(3)]
            ids = [target["plan_id"] for target in targets]
            app = Starlette(routes=[Route("/api/plan-actions", action_endpoint(fix.service), methods=["POST"])])

            # Fail the middle item in both the batch and its independent retry.
            def fail_middle(db):
                middle = db.execute("SELECT quote(?)", (ids[1],)).fetchone()[0]
                db.execute(f"""
                    CREATE TRIGGER fail_archive BEFORE INSERT ON events
                    WHEN NEW.kind = 'archive_plan' AND NEW.plan_id = {middle}
                    BEGIN SELECT RAISE(ROLLBACK, 'private storage details'); END
                """)
            fix.store.write(fail_middle)
            with patch.object(fix.store, "write", wraps=fix.store.write) as write:
                status, payload = await _post_actions(app, "archive", targets)
            self.assertEqual(status, 200)
            results = payload["results"]
            self.assertEqual([r["ok"] for r in results], [True, False, True])
            self.assertEqual(results[1], lifecycle.item_error(ids[1], "internal_error"))
            self.assertEqual(write.call_count, 4)
            self.assertEqual(fix.store.read(lambda db: [lifecycle.is_archived(db, pid) for pid in ids]),
                             [True, False, True])
            fix.store.write(lambda db: db.execute("DROP TRIGGER fail_archive"))
            _, retry = await _post_actions(app, "archive", targets)
            self.assertEqual([r["replayed"] for r in retry["results"]], [True, False, True])
            self.assertEqual(fix.store.read(lambda db: db.execute(
                "SELECT COUNT(*) FROM events WHERE kind='archive_plan'").fetchone()[0]), 3)

    async def test_sqlite_memory_rollback_isolates_the_oversized_item(self):
        with make_service() as fix:
            targets = [_target_for(fix.service, fix.create(creation_id=f"heap-{i}")) for i in range(3)]
            app = Starlette(routes=[Route("/api/plan-actions", action_endpoint(fix.service), methods=["POST"])])
            manage = lifecycle._manage_plan
            keys = []

            def exhaust_heap(db, action, target, **kwargs):
                keys.append(target["key"])
                result = manage(db, action, target, **kwargs)
                if target["plan_id"] == targets[1]["plan_id"]:
                    # Model SQLITE_NOMEM without changing the process-wide SQLite heap limit.
                    db.execute("ROLLBACK")
                    raise MemoryError
                return result

            with patch.object(lifecycle, "_manage_plan", side_effect=exhaust_heap):
                _, payload = await _post_actions(app, "archive", targets)

            self.assertEqual([r["ok"] for r in payload["results"]], [True, False, True])
            self.assertEqual(payload["results"][1], lifecycle.item_error(targets[1]["plan_id"], "internal_error"))
            self.assertEqual(keys, [t["key"] for t in targets[:2] + targets])
            archived = fix.store.read(lambda db: db.execute(
                "SELECT plan_id FROM events WHERE kind='archive_plan' ORDER BY sequence").fetchall())
            self.assertEqual([row[0] for row in archived], [targets[0]["plan_id"], targets[2]["plan_id"]])

    async def test_uncertain_commit_outcome_does_not_retry(self):
        with make_service() as fix:
            targets = [_target_for(fix.service, fix.create(creation_id=f"unknown-{i}")) for i in range(2)]
            app = Starlette(routes=[Route("/api/plan-actions", action_endpoint(fix.service), methods=["POST"])])
            write = fix.store.write

            def after_commit(operation):
                write(operation)
                raise sqlite3.OperationalError("private storage details")

            with patch.object(fix.store, "write", side_effect=after_commit) as calls:
                _, payload = await _post_actions(app, "archive", targets)
            self.assertEqual(calls.call_count, 1)
            self.assertEqual(payload["results"], [lifecycle.item_error(t["plan_id"], "internal_error")
                                                  for t in targets])
            _, retry = await _post_actions(app, "archive", targets)
            self.assertTrue(all(r["replayed"] for r in retry["results"]))

    async def test_interrupted_batch_does_not_restart_cancelled_writes(self):
        with make_service() as fix:
            targets = [_target_for(fix.service, fix.create(creation_id=f"interrupt-{i}")) for i in range(2)]
            app = Starlette(routes=[Route("/api/plan-actions", action_endpoint(fix.service), methods=["POST"])])

            def interrupted(db, action, items):
                lifecycle.manage_plan(db, action, items[0])
                db.execute("ROLLBACK")
                error = sqlite3.OperationalError("interrupted")
                error.sqlite_errorcode = sqlite3.SQLITE_INTERRUPT
                raise error

            with patch.object(lifecycle, "manage_plans", side_effect=interrupted), \
                    patch.object(fix.store, "write", wraps=fix.store.write) as writes:
                _, payload = await _post_actions(app, "archive", targets)
            self.assertEqual(writes.call_count, 1)
            self.assertFalse(any(item["ok"] for item in payload["results"]))
            self.assertFalse(fix.store.read(
                lambda db: any(lifecycle.is_archived(db, t["plan_id"]) for t in targets)))

    async def test_endpoint_uses_single_store_write_and_single_threadpool_hop(self):
        with make_service() as fix:
            owners = [fix.create(creation_id=f"ep-{i}") for i in range(25)]
            targets = [_target_for(fix.service, o) for o in owners]
            # Strip grants on two items to verify mixed missing/empty grant handling
            del targets[3]["orchestrator_token"]
            targets[7]["orchestrator_token"] = ""
            # Stale revision on one item
            targets[12]["revision"] = 999

            write_threads = []
            real_write = fix.store.write

            def counting_write(operation):
                write_threads.append(threading.get_ident())
                return real_write(operation)

            app = Starlette(routes=[Route("/api/plan-actions", action_endpoint(fix.service), methods=["POST"])])
            with patch.object(fix.store, "write", side_effect=counting_write):
                status, payload = await _post_actions(app, "archive", targets)

            self.assertEqual(status, 200)
            # Single Store.write transaction for all 23 runnable targets, running off the event loop!
            self.assertEqual(len(write_threads), 1)
            self.assertNotEqual(write_threads[0], threading.get_ident())

            results = payload["results"]
            self.assertEqual(len(results), 25)
            self.assertEqual([r["plan_id"] for r in results], [t["plan_id"] for t in targets])
            self.assertEqual(results[3]["code"], "forbidden")
            self.assertEqual(results[7]["code"], "forbidden")
            self.assertEqual(results[12]["code"], "conflict")
            ok_indices = [i for i, r in enumerate(results) if r["ok"] is True]
            self.assertEqual(len(ok_indices), 22)
            for idx in ok_indices:
                self.assertTrue(fix.store.read(lambda db, p=targets[idx]["plan_id"]: lifecycle.is_archived(db, p)))

    async def test_endpoint_skips_store_write_when_all_targets_lack_grant(self):
        with make_service() as fix:
            owners = [fix.create(creation_id=f"nogrant-{i}") for i in range(3)]
            targets = [_target_for(fix.service, o, orchestrator_token="") for o in owners]
            app = Starlette(routes=[Route("/api/plan-actions", action_endpoint(fix.service), methods=["POST"])])
            with patch.object(fix.store, "write") as write_mock:
                status, payload = await _post_actions(app, "archive", targets)
            self.assertEqual(status, 200)
            write_mock.assert_not_called()
            self.assertEqual([r["code"] for r in payload["results"]], ["forbidden", "forbidden", "forbidden"])

    async def test_endpoint_maps_outer_busy_error_to_all_runnable_items(self):
        with make_service() as fix:
            owners = [fix.create(creation_id=f"busy-{i}") for i in range(3)]
            targets = [_target_for(fix.service, o) for o in owners]
            targets[1]["orchestrator_token"] = ""
            app = Starlette(routes=[Route("/api/plan-actions", action_endpoint(fix.service), methods=["POST"])])
            with patch.object(fix.store, "write", side_effect=DomainError("busy", "Database is busy")):
                status, payload = await _post_actions(app, "archive", targets)
            self.assertEqual(status, 200)
            self.assertEqual([r["code"] for r in payload["results"]], ["busy", "forbidden", "busy"])
            self.assertTrue(all(r["ok"] is False for r in payload["results"]))

    async def test_endpoint_sanitizes_hostile_batch_results_and_prevents_secret_leak(self):
        items = [
            {
                "plan_id": f"plan-{i}",
                "epoch": "ep",
                "generation": "gen",
                "revision": 1,
                "ownership_version": 1,
                "key": f"00000000-0000-4000-8000-{i:012x}",
                "orchestrator_token": f"secret-token-{i}",
            }
            for i in range(1, 6)
        ]
        service = Mock(spec=["manage_plans"])
        service.manage_plans.return_value = [
            # Extra unexpected field stripped
            {"plan_id": "plan-1", "ok": True, "action": "archive", "status": "stopped",
             "archived": True, "revision": 2, "replayed": False, "leak": "secret-token-1"},
            # Hostile error message containing secret replaced with safe constant
            {"plan_id": "plan-2", "ok": False, "code": "conflict", "message": "leaked secret-token-2"},
            # Allowlisted requirement message preserved
            {"plan_id": "plan-3", "ok": False, "code": "held",
             "message": "Resolve active worker attempts. Release active reservations."},
            # Mismatched plan_id rejected as internal_error
            {"plan_id": "wrong-id", "ok": False, "code": "conflict", "message": "x"},
            # Invalid status rejected as internal_error
            {"plan_id": "plan-5", "ok": True, "action": "archive", "status": "secret-token-5",
             "archived": True, "revision": 2, "replayed": False},
        ]
        app = Starlette(routes=[Route("/api/plan-actions", action_endpoint(service), methods=["POST"])])
        status, payload = await _post_actions(app, "archive", items)
        self.assertEqual(status, 200)
        results = payload["results"]
        self.assertNotIn("secret-token-", json.dumps(payload))
        self.assertEqual(set(results[0]), {"plan_id", "ok", "action", "status", "archived", "revision", "replayed"})
        self.assertEqual(results[1]["code"], "conflict")
        self.assertEqual(results[1]["message"], lifecycle.ITEM_MESSAGES["conflict"])
        self.assertEqual(results[2]["message"], "Resolve active worker attempts. Release active reservations.")
        self.assertEqual(results[3]["code"], "internal_error")
        self.assertEqual(results[4]["code"], "internal_error")

        # Wrong return length or non-list falls back safely to internal_error for all runnable items
        service.manage_plans.return_value = [{"plan_id": "plan-1", "ok": True}]
        status, payload = await _post_actions(app, "archive", items)
        self.assertEqual(status, 200)
        self.assertEqual([r["code"] for r in payload["results"]], ["internal_error"] * 5)


if __name__ == "__main__":
    unittest.main()
