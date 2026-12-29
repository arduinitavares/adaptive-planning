"""Tests for per-service AnyIO writer gate and decoupled coalesced Ledger.call() batching."""
from __future__ import annotations

import asyncio
import gc
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
import warnings
import weakref
from pathlib import Path
from unittest.mock import patch

import anyio
import anyio.to_thread
import httpx2
from starlette.applications import Starlette
from starlette.routing import Route

from adaptive_planning import measurement_service, measurements as measurements_mod, plans, transport
from adaptive_planning.admin import initialize_installation, load_service_token
from adaptive_planning.app import build_app
from adaptive_planning.config import Config
from adaptive_planning.management import action_endpoint
from adaptive_planning.measurements import Ledger
from adaptive_planning.types import DomainError
from tests.service_fixtures import draft, make_service
from tests.test_service_http import bound_ephemeral_socket
from tests.test_service_sdk import running_service


def _create_plan_cmd(epoch: str, idx: int) -> dict:
    return {
        "kind": "create_plan",
        "epoch": epoch,
        "key": str(uuid.uuid4()),
        "actor": "test-orch",
        "payload": {
            "creation_id": f"wg-{idx}-{uuid.uuid4().hex[:8]}",
            "draft": plans.to_jsonable(draft()),
            "new_plan_intent": f"Distinct plan {idx}",
        },
    }


async def _post_plan_actions(app, action: str, targets: list[dict]) -> tuple[int, dict]:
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
    return sent[0]["status"], json.loads(sent[1]["body"])


class TestWriterGate(unittest.TestCase):
    def setUp(self):
        self.f = self.enterContext(make_service())

    def test_writer_burst_does_not_starve_http_or_mcp_reads_and_leaves_default_limiter_untouched(self):
        """More than 40 concurrent writers occupy at most 1 AnyIO thread, leaving 39 threads free for reads."""
        with tempfile.TemporaryDirectory(prefix="wg-burst-") as td:
            sock = bound_ephemeral_socket()
            self.addCleanup(sock.close)
            port = sock.getsockname()[1]
            cfg = Config(Path(td), base_url=f"http://127.0.0.1:{port}")
            initialize_installation(cfg)
            token = load_service_token(cfg)
            app = build_app(cfg)
            self.addCleanup(app.state.close)
            svc = app.state.service
            epoch = svc.read_service_info().epoch

            active_writers = 0
            max_active_writers = 0
            active_lock = threading.Lock()
            first_entered = threading.Event()
            release_first = threading.Event()
            real_execute = svc.execute

            def instrumented_execute(command):
                nonlocal active_writers, max_active_writers
                with active_lock:
                    active_writers += 1
                    if active_writers > max_active_writers:
                        max_active_writers = active_writers
                try:
                    if not first_entered.is_set():
                        first_entered.set()
                        release_first.wait(timeout=5.0)
                    return real_execute(command)
                finally:
                    with active_lock:
                        active_writers -= 1

            async def exercise():
                default_tokens = anyio.to_thread.current_default_thread_limiter().total_tokens
                self.assertEqual(default_tokens, 40)
                headers = {
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                }
                limits = httpx2.Limits(max_connections=80, max_keepalive_connections=80)
                with patch.object(svc, "execute", side_effect=instrumented_execute):
                    async with running_service(app, sock):
                        async with httpx2.AsyncClient(base_url=cfg.base_url, timeout=30.0, limits=limits) as client:
                            # Launch 50 (> 40 default AnyIO threads) concurrent create_plan writers.
                            # Writer #1 blocks inside execute() until readers finish!
                            async def send_writer(i: int):
                                resp = await client.post(
                                    "/mcp",
                                    headers=headers,
                                    json={
                                        "jsonrpc": "2.0",
                                        "id": i + 1,
                                        "method": "tools/call",
                                        "params": {
                                            "name": "create_plan",
                                            "arguments": {"command": _create_plan_cmd(epoch, i)},
                                        },
                                    },
                                )
                                return resp.status_code, resp.json()["result"]["isError"]

                            writer_tasks = [asyncio.create_task(send_writer(i)) for i in range(50)]
                            # Wait for first writer to occupy the single writer slot and others to queue
                            deadline = time.monotonic() + 5.0
                            while not first_entered.is_set() and time.monotonic() < deadline:
                                await asyncio.sleep(0.005)
                            self.assertTrue(first_entered.is_set())
                            await asyncio.sleep(0.05)

                            # While 50 writers are blocked/queued, HTTP dashboard reads AND MCP reads
                            # must complete rapidly on the remaining 39 AnyIO threads!
                            t0 = time.perf_counter()
                            http_reads = await asyncio.gather(*(client.get("/api/plan-index") for _ in range(10)))
                            mcp_reads = await asyncio.gather(*(
                                client.post(
                                    "/mcp",
                                    headers=headers,
                                    json={
                                        "jsonrpc": "2.0",
                                        "id": 1000 + i,
                                        "method": "tools/call",
                                        "params": {"name": "read_service_info", "arguments": {}},
                                    },
                                )
                                for i in range(5)
                            ))
                            read_wall_ms = (time.perf_counter() - t0) * 1000.0
                            self.assertTrue(all(r.status_code == 200 for r in http_reads))
                            self.assertTrue(all(r.status_code == 200 and not r.json()["result"]["isError"] for r in mcp_reads))
                            self.assertLess(read_wall_ms, 1000.0, f"Readers starved during writer burst: {read_wall_ms:.1f} ms")

                            release_first.set()
                            writer_results = await asyncio.gather(*writer_tasks)
                            self.assertTrue(all(st == 200 and not is_err for st, is_err in writer_results))
                            self.assertEqual(len(svc.read_plan_index(limit=100)["plans"]), 50)

                self.assertEqual(anyio.to_thread.current_default_thread_limiter().total_tokens, 40)

            try:
                asyncio.run(exercise())
            finally:
                release_first.set()

            self.assertEqual(max_active_writers, 1, f"Expected writer gate to serialize writers, saw {max_active_writers}")

    def test_cancelled_queued_mcp_writers_never_enter_threadpool_or_commit(self):
        """Requests cancelled while queued on writer_gate (native or AnyIO) produce zero unintended commits."""
        svc = self.f.service
        server = transport.build_mcp(svc)
        epoch = self.f.epoch
        first_entered = threading.Event()
        release_first = threading.Event()
        entered_ids: list[str] = []
        real_execute = svc.execute

        def gated_execute(command):
            cid = command.payload["creation_id"]
            entered_ids.append(cid)
            if cid.startswith("wg-0-"):
                first_entered.set()
                release_first.wait(timeout=5.0)
            return real_execute(command)

        async def exercise():
            with patch.object(svc, "execute", side_effect=gated_execute):
                t0 = asyncio.create_task(
                    server.call_tool("create_plan", {"command": _create_plan_cmd(epoch, 0)})
                )
                while not first_entered.is_set():
                    await asyncio.sleep(0.005)

                # Queue 2 writers that will be cancelled via native Task.cancel(),
                # 1 writer via AnyIO CancelScope, and 1 survivor that must succeed!
                t_native_1 = asyncio.create_task(
                    server.call_tool("create_plan", {"command": _create_plan_cmd(epoch, 1)})
                )
                t_native_2 = asyncio.create_task(
                    server.call_tool("create_plan", {"command": _create_plan_cmd(epoch, 2)})
                )
                anyio_cancelled = False
                anyio_scope: anyio.CancelScope | None = None

                async def run_with_scope():
                    nonlocal anyio_cancelled, anyio_scope
                    with anyio.CancelScope() as scope:
                        anyio_scope = scope
                        try:
                            await server.call_tool("create_plan", {"command": _create_plan_cmd(epoch, 3)})
                        except anyio.get_cancelled_exc_class():
                            anyio_cancelled = True

                t_anyio = asyncio.create_task(run_with_scope())
                # Let all queued writers block on writer_gate
                await asyncio.sleep(0.03)
                t_survivor = asyncio.create_task(
                    server.call_tool("create_plan", {"command": _create_plan_cmd(epoch, 4)})
                )
                await asyncio.sleep(0.02)

                # Cancel queued writers while writer 0 still holds the gate
                t_native_1.cancel()
                assert anyio_scope is not None
                anyio_scope.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await t_native_1
                await t_anyio
                self.assertTrue(anyio_cancelled)

                # Test the lock-handoff race: release writer 0 and immediately cancel t_native_2
                # before the event loop finishes resuming t_native_2.
                release_first.set()
                t_native_2.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await t_native_2

                res0 = await t0
                res_survivor = await t_survivor
                self.assertFalse(res0.is_error)
                self.assertFalse(res_survivor.is_error)

        try:
            asyncio.run(exercise())
        finally:
            release_first.set()

        # Only writer 0 and survivor 4 ever entered svc.execute() and committed!
        self.assertEqual(len(entered_ids), 2, entered_ids)
        self.assertTrue(entered_ids[0].startswith("wg-0-"))
        self.assertTrue(entered_ids[1].startswith("wg-4-"))
        self.assertEqual(len(svc.read_plan_index(limit=20)["plans"]), 2)

    def test_inflight_writer_finishes_before_releasing_gate_under_anyio_cancellation(self):
        """An in-flight writer cancelled via AnyIO CancelScope finishes cleanly before releasing writer_gate."""
        svc = self.f.service
        server = transport.build_mcp(svc)
        epoch = self.f.epoch
        first_entered = threading.Event()
        release_first = threading.Event()
        timeline: list[str] = []
        real_execute = svc.execute

        def traced_execute(command):
            cid = command.payload["creation_id"]
            if cid.startswith("wg-0-"):
                timeline.append("w0-start")
                first_entered.set()
                release_first.wait(timeout=5.0)
                res = real_execute(command)
                timeline.append("w0-end")
                return res
            timeline.append("w1-start")
            res = real_execute(command)
            timeline.append("w1-end")
            return res

        async def exercise():
            w0_cancelled = False
            with patch.object(svc, "execute", side_effect=traced_execute):
                async def run_w0():
                    nonlocal w0_cancelled
                    with anyio.CancelScope() as scope:
                        async def trigger_cancel():
                            while not first_entered.is_set():
                                await asyncio.sleep(0.005)
                            scope.cancel()
                            # Keep writer 0 running for 50ms AFTER cancel so any premature
                            # release of writer_gate would let w1 start before w0-end!
                            await asyncio.sleep(0.05)
                            release_first.set()

                        canceller = asyncio.create_task(trigger_cancel())
                        try:
                            await server.call_tool("create_plan", {"command": _create_plan_cmd(epoch, 0)})
                        except anyio.get_cancelled_exc_class():
                            w0_cancelled = True
                        await canceller

                task0 = asyncio.create_task(run_w0())
                while not first_entered.is_set():
                    await asyncio.sleep(0.005)
                task1 = asyncio.create_task(
                    server.call_tool("create_plan", {"command": _create_plan_cmd(epoch, 1)})
                )
                await task0
                res1 = await task1
                self.assertTrue(w0_cancelled)
                self.assertFalse(res1.is_error)

        try:
            asyncio.run(exercise())
        finally:
            release_first.set()

        self.assertEqual(timeline, ["w0-start", "w0-end", "w1-start", "w1-end"])

    def test_management_action_endpoint_shares_writer_gate_and_cancels_queued_cleanly(self):
        """POST /api/plan-actions serializes with MCP writers on writer_gate and cancels cleanly while queued."""
        svc = self.f.service
        p0 = self.f.create(creation_id="mgmt-0")
        p1 = self.f.create(creation_id="mgmt-1")
        meta0 = svc.read_plan(p0.current_metadata.plan_id).metadata
        meta1 = svc.read_plan(p1.current_metadata.plan_id).metadata

        def target_for(meta, owner):
            return {
                "plan_id": meta.plan_id,
                "epoch": meta.epoch,
                "generation": meta.generation,
                "revision": meta.revision,
                "ownership_version": meta.ownership_version,
                "key": str(uuid.uuid4()),
                "orchestrator_token": owner.private.orchestrator_token,
            }

        app = Starlette(routes=[Route("/api/plan-actions", action_endpoint(svc), methods=["POST"])])
        server = transport.build_mcp(svc)
        mcp_entered = threading.Event()
        release_mcp = threading.Event()
        manage_calls: list[list[str]] = []
        real_execute = svc.execute
        real_manage_plans = svc.manage_plans

        def hold_mcp(command):
            mcp_entered.set()
            release_mcp.wait(timeout=5.0)
            return real_execute(command)

        def tracked_manage_plans(action, targets):
            manage_calls.append([t["plan_id"] for t in targets])
            return real_manage_plans(action, targets)

        async def exercise():
            with (
                patch.object(svc, "execute", side_effect=hold_mcp),
                patch.object(svc, "manage_plans", side_effect=tracked_manage_plans),
            ):
                t_mcp = asyncio.create_task(
                    server.call_tool("create_plan", {"command": _create_plan_cmd(self.f.epoch, 99)})
                )
                while not mcp_entered.is_set():
                    await asyncio.sleep(0.005)

                # Queue two plan-action requests behind the active MCP writer
                t_cancel = asyncio.create_task(_post_plan_actions(app, "archive", [target_for(meta0, p0)]))
                t_keep = asyncio.create_task(_post_plan_actions(app, "archive", [target_for(meta1, p1)]))
                await asyncio.sleep(0.03)
                # Neither manage_plans call may have started while MCP holds writer_gate!
                self.assertEqual(manage_calls, [])

                t_cancel.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await t_cancel

                release_mcp.set()
                res_mcp = await t_mcp
                status_keep, body_keep = await t_keep
                self.assertFalse(res_mcp.is_error)
                self.assertEqual(status_keep, 200)
                self.assertTrue(body_keep["results"][0]["ok"])

        try:
            asyncio.run(exercise())
        finally:
            release_mcp.set()

        self.assertEqual(manage_calls, [[meta1.plan_id]])
        # p0 was cancelled while queued -> still NOT archived; p1 was archived.
        self.assertFalse(self.f.store.read(lambda db: db.execute(
            "SELECT 1 FROM events WHERE plan_id=? AND kind='archive_plan'", (meta0.plan_id,)
        ).fetchone()))
        self.assertTrue(self.f.store.read(lambda db: db.execute(
            "SELECT 1 FROM events WHERE plan_id=? AND kind='archive_plan'", (meta1.plan_id,)
        ).fetchone()))

    def test_writer_gate_supports_unhashable_and_non_weakrefable_service_doubles_without_leaking(self):
        """Unhashable, slotted/non-weakrefable, and dict service doubles serialize cleanly and are not pinned."""

        class UnhashableService:
            __hash__ = None  # type: ignore[assignment]

            def __init__(self) -> None:
                self.calls: list[str] = []

            def manage_plan(self, action, target):
                self.calls.append(target["plan_id"])
                return {
                    "plan_id": target["plan_id"],
                    "ok": True,
                    "action": action,
                    "status": "stopped",
                    "archived": action == "archive",
                    "revision": 2,
                    "replayed": False,
                }

        class NonWeakrefableSlottedService:
            __slots__ = ("calls",)

            def __init__(self) -> None:
                self.calls: list[str] = []

            def manage_plans(self, action, targets):
                self.calls.extend(t["plan_id"] for t in targets)
                return [
                    {
                        "plan_id": t["plan_id"],
                        "ok": True,
                        "action": action,
                        "status": "stopped",
                        "archived": action == "archive",
                        "revision": 2,
                        "replayed": False,
                    }
                    for t in targets
                ]

        class BothUnhashableAndSlotted:
            __slots__ = ("tag",)
            __hash__ = None  # type: ignore[assignment]

            def __init__(self, tag: str) -> None:
                self.tag = tag

        async def exercise():
            unhashable = UnhashableService()
            slotted = NonWeakrefableSlottedService()
            both = BothUnhashableAndSlotted("x")
            raw_dict = {"kind": "dict-double"}

            with self.assertRaises(TypeError):
                hash(unhashable)
            with self.assertRaises(TypeError):
                weakref.ref(slotted)
            with self.assertRaises(TypeError):
                hash(both)
            with self.assertRaises(TypeError):
                weakref.ref(both)

            # Overlapping acquisitions on each double serialize and share the exact gate object.
            for double in (unhashable, slotted, both, raw_dict):
                order: list[str] = []
                entered = asyncio.Event()
                release = asyncio.Event()

                async def holder():
                    async with transport.writer_gate(double):
                        order.append("first-in")
                        entered.set()
                        await release.wait()
                        order.append("first-out")

                async def waiter():
                    await entered.wait()
                    async with transport.writer_gate(double):
                        order.append("second-in")
                        order.append("second-out")

                t1 = asyncio.create_task(holder())
                t2 = asyncio.create_task(waiter())
                await entered.wait()
                await asyncio.sleep(0.01)
                self.assertEqual(order, ["first-in"])
                release.set()
                await asyncio.gather(t1, t2)
                self.assertEqual(order, ["first-in", "first-out", "second-in", "second-out"])

            # Distinct service objects do NOT block each other.
            a_entered = asyncio.Event()
            b_entered = asyncio.Event()
            release_both = asyncio.Event()

            async def hold_service(obj, ev):
                async with transport.writer_gate(obj):
                    ev.set()
                    await release_both.wait()

            ta = asyncio.create_task(hold_service(unhashable, a_entered))
            tb = asyncio.create_task(hold_service(slotted, b_entered))
            await asyncio.wait_for(asyncio.gather(a_entered.wait(), b_entered.wait()), timeout=1.0)
            release_both.set()
            await asyncio.gather(ta, tb)

            # Exercise action_endpoint directly on both unhashable (manage_plan) and slotted (manage_plans) doubles.
            for double in (unhashable, slotted):
                app = Starlette(routes=[Route("/api/plan-actions", action_endpoint(double), methods=["POST"])])
                status, payload = await _post_plan_actions(
                    app,
                    "archive",
                    [{
                        "plan_id": "p-double",
                        "epoch": "ep",
                        "generation": "gen",
                        "revision": 1,
                        "ownership_version": 1,
                        "key": str(uuid.uuid4()),
                        "orchestrator_token": "tok-double",
                    }],
                )
                self.assertEqual(status, 200)
                self.assertTrue(payload["results"][0]["ok"])

            # Verify zero pinning after idle: temporary service is garbage-collected immediately.
            class Ephemeral:
                pass

            eph = Ephemeral()
            eph_ref = weakref.ref(eph)
            async with transport.writer_gate(eph):
                self.assertIsNotNone(eph_ref())
            del eph
            gc.collect()
            self.assertIsNone(eph_ref(), "writer_gate must not pin idle service objects")
            state = transport._WRITER_GATES.get(None)
            self.assertIsNotNone(state)
            gates, held = state
            self.assertEqual(len(held), 0)
            self.assertEqual(len(gates), 0)

        # Run across two separate event loops on the same service to prove per-loop scoping!
        asyncio.run(exercise())
        asyncio.run(exercise())


class TestBatchedLedgerCallTracing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="batched-trace-")
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "measurements.sqlite"

    def test_mcp_calls_do_not_stall_under_180ms_measurements_write_lock(self):
        """Single and 10 concurrent MCP calls complete well under a 180ms measurements.sqlite write lock."""
        with make_service() as fix:
            led = measurement_service.ledger(fix.service)
            server = transport.build_mcp(fix.service)
            lock_acquired = threading.Event()
            release_lock = threading.Event()

            def hold_write_lock():
                conn = sqlite3.connect(led.path, timeout=5)
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    lock_acquired.set()
                    release_lock.wait(timeout=3.0)
                    conn.execute("ROLLBACK")
                finally:
                    conn.close()

            async def exercise():
                # Warm up ledger + MCP server
                warm = await server.call_tool("read_service_info", {})
                self.assertFalse(warm.is_error)

                holder = threading.Thread(target=hold_write_lock)
                holder.start()
                self.assertTrue(lock_acquired.wait(timeout=2.0))
                try:
                    t0 = time.perf_counter()
                    single = await server.call_tool("read_service_info", {})
                    single_ms = (time.perf_counter() - t0) * 1000.0
                    self.assertFalse(single.is_error)

                    t1 = time.perf_counter()
                    batch = await asyncio.gather(*(server.call_tool("read_service_info", {}) for _ in range(10)))
                    batch_ms = (time.perf_counter() - t1) * 1000.0
                    self.assertTrue(all(not r.is_error for r in batch))
                    # Lock is STILL held when all 11 calls have already returned!
                    self.assertFalse(release_lock.is_set())
                    self.assertLess(single_ms, 100.0, f"Single call stalled under lock: {single_ms:.1f} ms")
                    self.assertLess(batch_ms, 120.0, f"10 concurrent calls stalled under lock: {batch_ms:.1f} ms")
                finally:
                    release_lock.set()
                    holder.join(timeout=5.0)

            asyncio.run(exercise())
            # Synchronously flushed on calls() and read_measurements() -> all 12 calls visible!
            self.assertEqual(led.calls()["count"], 12)
            self.assertEqual(fix.service.read_measurements()["mcp_calls"]["count"], 12)

    def test_200_sequential_calls_coalesce_into_few_batched_commits(self):
        """200 sequential Ledger.call() invocations coalesce into far fewer than 200 SQLite commits."""
        with Ledger(self.db_path) as led:
            led.call("warmup", 0.5, "ok", "c")
            led.calls()
            batch_sizes: list[int] = []
            real_flush_batch = led._flush_batch_locked

            def count_batches(batch):
                batch_sizes.append(len(batch))
                return real_flush_batch(batch)

            with patch.object(led, "_flush_batch_locked", side_effect=count_batches):
                for i in range(200):
                    led.call(f"tool-{i}", float(i) * 0.1, "ok", "sha")
                res = led.calls(limit=5)

            self.assertEqual(res["count"], 201)
            self.assertEqual([r["tool"] for r in res["recent"]], [f"tool-{i}" for i in range(199, 194, -1)])
            self.assertEqual(sum(batch_sizes), 200)
            self.assertLessEqual(len(batch_sizes), 10, f"Expected coalesced batching, saw {len(batch_sizes)} commits")

    def test_flush_on_calls_aggregate_report_and_close_with_zero_orphan_threads_or_warnings(self):
        """calls(), aggregate_report(), and close() synchronously flush queued calls with 0 ResourceWarnings."""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)

            # 1. Flush on calls() even if background flusher hasn't run yet
            led = Ledger(self.db_path)
            with patch.object(led, "_start_flush_locked"):
                for i in range(5):
                    led.call(f"sync-calls-{i}", 1.0, "ok", "c")
                self.assertEqual(len(led._pending_calls), 5)
            self.assertEqual(led.calls()["count"], 5)
            self.assertEqual(len(led._pending_calls), 0)

            # 2. Flush on aggregate_report()
            with patch.object(led, "_start_flush_locked"):
                for i in range(4):
                    led.call(f"sync-agg-{i}", 2.0, "ok", "c")
                self.assertEqual(len(led._pending_calls), 4)
            _, _, _, mcp_calls = led.aggregate_report("ep", [], {"code": "c"})
            self.assertEqual(mcp_calls["count"], 9)
            self.assertEqual(len(led._pending_calls), 0)

            # 3. Flush on close() (both normal close and permanent close)
            with patch.object(led, "_start_flush_locked"):
                for i in range(3):
                    led.call(f"sync-close-{i}", 3.0, "ok", "c")
                self.assertEqual(len(led._pending_calls), 3)
            led.close()
            self.assertEqual(len(led._pending_calls), 0)
            # Reopen and verify all 12 calls persisted on disk
            with Ledger(self.db_path) as reopened:
                self.assertEqual(reopened.calls()["count"], 12)
                for i in range(10):
                    reopened.call(f"bg-{i}", 0.5, "ok", "c")
                reopened.close(permanent=True)
                with self.assertRaises(DomainError) as closed_err:
                    reopened.call("after-close", 1.0, "ok", "c")
                self.assertEqual(closed_err.exception.code, "closed")

            # Verify reopened permanent close persisted all 10 calls too
            with Ledger(self.db_path) as verify:
                self.assertEqual(verify.calls()["count"], 22)

            gc.collect()
            self.assertEqual(caught, [], [str(w.message) for w in caught])

        alive_flushers = [t for t in threading.enumerate() if t.name == "ledger-call-flush" and t.is_alive()]
        self.assertEqual(alive_flushers, [])

    def test_bounded_overflow_and_background_failure_accounting_and_validation(self):
        """Full queue fails closed with drop accounting matching record_drop; invalid inputs fail synchronously."""
        with make_service() as fix:
            led = measurement_service.ledger(fix.service)

            # Validation rejects bad types / non-finite numbers synchronously without poisoning queue
            for bad_args in (
                (None, 1.0, "ok", "c"),
                ("t", None, "ok", "c"),
                ("t", True, "ok", "c"),
                ("t", float("nan"), "ok", "c"),
                ("t", float("inf"), "ok", "c"),
                ("t", 1.0, None, "c"),
                ("t", 1.0, "ok", None),
            ):
                with self.subTest(bad_args=bad_args), self.assertRaises(DomainError) as err:
                    led.call(*bad_args)
                self.assertEqual(err.exception.code, "invalid")

            # Bounded overflow: cap queue at 3 while blocking background flush
            drops_before = getattr(fix.service, "_measurement_drops", 0)
            with (
                patch.object(measurements_mod, "_MAX_PENDING_CALLS", 3),
                patch.object(led, "_start_flush_locked"),
            ):
                for i in range(3):
                    led.call(f"ok-{i}", 1.0, "ok", "c")
                with self.assertRaises(DomainError) as full_err:
                    led.call("overflow-direct", 1.0, "ok", "c")
                self.assertEqual(full_err.exception.code, "busy")
                self.assertEqual(led.dropped_calls, 1)

                # Through service.trace_measurement_call -> increments _measurement_drops via record_drop
                fix.service.trace_measurement_call("read_service_info", 1.0, "ok")
                self.assertEqual(fix.service._measurement_drops, drops_before + 1)
                self.assertEqual(led.dropped_calls, 2)

            # All 3 accepted calls still commit cleanly on calls()
            self.assertEqual(led.calls()["count"], 3)

            # Background flush error accounts dropped batch cleanly and does not hang close()
            with patch.object(led, "_flush_batch_locked", side_effect=sqlite3.OperationalError("database is locked")):
                led.call("will-drop-bg", 1.0, "ok", "c")
                deadline = time.monotonic() + 2.0
                while led.dropped_calls < 3 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(led.dropped_calls, 3)

        alive_flushers = [t for t in threading.enumerate() if t.name == "ledger-call-flush" and t.is_alive()]
        self.assertEqual(alive_flushers, [])

    @unittest.skipUnless(hasattr(os, "fork"), "POSIX fork required")
    def test_fork_flushes_pre_fork_and_resets_child_queue_without_duplicate_commits(self):
        """Pre-fork flushes queued parent calls cleanly; child clears pending queue and never double-commits."""
        with Ledger(self.db_path) as led:
            # Part A: Uncontended pre-fork flush -> parent's queued call is persisted ONCE before fork,
            # child has 0 abandoned handles, 0 ResourceWarnings, and child's own call commits cleanly.
            with patch.object(led, "_start_flush_locked"):
                led.call("parent-prefork-1", 1.0, "ok", "c")
                led.call("parent-prefork-2", 1.0, "ok", "c")
                self.assertEqual(len(led._pending_calls), 2)

            r_fd, w_fd = os.pipe()
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                pid = os.fork()
            if pid == 0:
                os.close(r_fd)
                code = 0
                try:
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter("always", ResourceWarning)
                        assert len(measurements_mod._FORK_ABANDONED) == 0
                        assert len(led._pending_calls) == 0
                        assert led.calls()["count"] == 2
                        led.call("child-postfork-3", 2.0, "ok", "c")
                        assert led.calls()["count"] == 3
                        led.close()
                        gc.collect()
                        assert not caught, [str(w.message) for w in caught]
                    os.write(w_fd, b"prefork-ok")
                except BaseException as exc:
                    os.write(w_fd, repr(exc).encode())
                    code = 1
                finally:
                    os.close(w_fd)
                os._exit(code)
            os.close(w_fd)
            payload = os.read(r_fd, 4096)
            os.close(r_fd)
            _, status = os.waitpid(pid, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), 0, payload.decode(errors="replace"))
            self.assertEqual(payload, b"prefork-ok")
            # Parent sees exact 3 calls (zero duplicates!)
            self.assertEqual(led.calls()["count"], 3)

            # Part B: Contended fork while parent holds _write_lock AND has pending queued calls:
            # child clears _pending_calls, fences call() with DomainError("unsupported"), emits 0 ResourceWarnings,
            # and parent commits the queued calls exactly ONCE after lock release.
            held = threading.Event()
            release = threading.Event()

            def hold_writer():
                with led._connect():
                    held.set()
                    release.wait(timeout=10.0)

            t_hold = threading.Thread(target=hold_writer)
            t_hold.start()
            self.assertTrue(held.wait(timeout=3.0))
            led.call("parent-contended-4", 1.5, "ok", "c")
            led.call("parent-contended-5", 1.5, "ok", "c")

            r2, w2 = os.pipe()
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", DeprecationWarning)
                    pid2 = os.fork()
                if pid2 == 0:
                    os.close(r2)
                    code = 0
                    try:
                        with warnings.catch_warnings(record=True) as caught:
                            warnings.simplefilter("always", ResourceWarning)
                            assert len(led._pending_calls) == 0, "child must clear parent's pending calls"
                            assert led._flush_scheduled is False
                            assert led._flush_threads == []
                            try:
                                led.call("child-fenced", 1.0, "ok", "c")
                                raise AssertionError("Expected DomainError('unsupported') on fenced call()")
                            except DomainError as exc:
                                assert exc.code == "unsupported", exc.code
                            led.close()
                            gc.collect()
                            assert not caught, [str(w.message) for w in caught]
                        os.write(w2, b"contended-ok")
                    except BaseException as exc:
                        os.write(w2, repr(exc).encode())
                        code = 1
                    finally:
                        os.close(w2)
                    os._exit(code)
            finally:
                release.set()
                t_hold.join(timeout=5.0)
            os.close(w2)
            payload2 = os.read(r2, 4096)
            os.close(r2)
            _, status2 = os.waitpid(pid2, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status2), 0, payload2.decode(errors="replace"))
            self.assertEqual(payload2, b"contended-ok")

            # Parent committed contended calls 4 & 5 exactly once (total = 5)
            res = led.calls(limit=10)
            self.assertEqual(res["count"], 5)
            tools = [r["tool"] for r in res["recent"]]
            self.assertEqual(
                tools,
                ["parent-contended-5", "parent-contended-4", "child-postfork-3", "parent-prefork-2", "parent-prefork-1"],
            )


if __name__ == "__main__":
    unittest.main()
