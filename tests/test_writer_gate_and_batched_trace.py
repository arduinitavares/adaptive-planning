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
from unittest.mock import Mock, patch

import anyio
import anyio.to_thread
import httpx2
from starlette.applications import Starlette
from starlette.routing import Route

from adaptive_planning import measurement_service, measurements as measurements_mod, plans, transport
from adaptive_planning.admin import initialize_installation, load_service_token
from adaptive_planning.app import PlanningService, build_app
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
                            deadline = time.monotonic() + 5.0
                            while not first_entered.is_set() and time.monotonic() < deadline:
                                await asyncio.sleep(0.005)
                            self.assertTrue(first_entered.is_set())
                            await asyncio.sleep(0.05)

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
                await asyncio.sleep(0.03)
                t_survivor = asyncio.create_task(
                    server.call_tool("create_plan", {"command": _create_plan_cmd(epoch, 4)})
                )
                await asyncio.sleep(0.02)

                t_native_1.cancel()
                assert anyio_scope is not None
                anyio_scope.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await t_native_1
                await t_anyio
                self.assertTrue(anyio_cancelled)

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

        self.assertEqual(len(entered_ids), 2, entered_ids)
        self.assertTrue(entered_ids[0].startswith("wg-0-"))
        self.assertTrue(entered_ids[1].startswith("wg-4-"))
        self.assertEqual(len(svc.read_plan_index(limit=20)["plans"]), 2)

    def test_double_native_task_cancel_keeps_writer_gate_held_until_worker_exits_across_all_paths(self):
        """Double Task.cancel() on a blocked write never lets a second write overlap across MCP, manage_plans, and manage_plan."""
        # 1. MCP write tool path
        svc = self.f.service
        server = transport.build_mcp(svc)
        epoch = self.f.epoch
        w1_entered = threading.Event()
        release_w1 = threading.Event()
        w2_entered = threading.Event()
        timeline: list[str] = []
        real_execute = svc.execute

        def traced_mcp(command):
            cid = command.payload["creation_id"]
            if cid.startswith("wg-0-"):
                timeline.append("w1-start")
                w1_entered.set()
                release_w1.wait(timeout=5.0)
                res = real_execute(command)
                timeline.append("w1-end")
                return res
            timeline.append("w2-start")
            w2_entered.set()
            res = real_execute(command)
            timeline.append("w2-end")
            return res

        async def exercise_mcp():
            with patch.object(svc, "execute", side_effect=traced_mcp):
                t1 = asyncio.create_task(server.call_tool("create_plan", {"command": _create_plan_cmd(epoch, 0)}))
                while not w1_entered.is_set():
                    await asyncio.sleep(0.005)
                t2 = asyncio.create_task(server.call_tool("create_plan", {"command": _create_plan_cmd(epoch, 1)}))
                await asyncio.sleep(0.01)

                # Cancel t1 TWICE to break out of AnyIO's shielded wait on native asyncio!
                t1.cancel()
                await asyncio.sleep(0)
                t1.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await t1

                # Worker 1 is STILL blocked; gate MUST remain held and t2 MUST NOT enter!
                await asyncio.sleep(0.05)
                self.assertTrue(transport.writer_gate(svc).locked())
                self.assertFalse(w2_entered.is_set(), f"w2 overlapped blocked w1! timeline={timeline}")

                release_w1.set()
                res2 = await t2
                self.assertFalse(res2.is_error)
                self.assertFalse(transport.writer_gate(svc).locked())

        try:
            asyncio.run(exercise_mcp())
        finally:
            release_w1.set()
        self.assertEqual(timeline, ["w1-start", "w1-end", "w2-start", "w2-end"])

        # 2. management.py action_endpoint: both manage_plans (batch) and manage_plan (fallback)
        for mode in ("manage_plans", "manage_plan"):
            with self.subTest(mode=mode):
                e1 = threading.Event()
                rel1 = threading.Event()
                e2 = threading.Event()
                tl: list[str] = []

                def make_receipt(action, item):
                    return {
                        "plan_id": item["plan_id"],
                        "ok": True,
                        "action": action,
                        "status": "stopped",
                        "archived": action == "archive",
                        "revision": 2,
                        "replayed": False,
                    }

                def run_item(action, payload):
                    pid = payload[0]["plan_id"] if mode == "manage_plans" else payload["plan_id"]
                    if pid == "p-first":
                        tl.append("w1-start")
                        e1.set()
                        rel1.wait(timeout=5.0)
                        tl.append("w1-end")
                    else:
                        tl.append("w2-start")
                        e2.set()
                        tl.append("w2-end")
                    if mode == "manage_plans":
                        return [make_receipt(action, item) for item in payload]
                    return make_receipt(action, payload)

                double = Mock(spec=[mode])
                getattr(double, mode).side_effect = run_item
                app = Starlette(routes=[Route("/api/plan-actions", action_endpoint(double), methods=["POST"])])

                def make_target(pid: str):
                    return {
                        "plan_id": pid,
                        "epoch": "ep",
                        "generation": "gen",
                        "revision": 1,
                        "ownership_version": 1,
                        "key": str(uuid.uuid4()),
                        "orchestrator_token": "tok-1",
                    }

                async def exercise_mgmt():
                    t1 = asyncio.create_task(_post_plan_actions(app, "archive", [make_target("p-first")]))
                    while not e1.is_set():
                        await asyncio.sleep(0.005)
                    t2 = asyncio.create_task(_post_plan_actions(app, "archive", [make_target("p-second")]))
                    await asyncio.sleep(0.01)

                    t1.cancel()
                    await asyncio.sleep(0)
                    t1.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await t1

                    await asyncio.sleep(0.05)
                    self.assertTrue(transport.writer_gate(double).locked())
                    self.assertFalse(e2.is_set(), f"{mode}: w2 overlapped blocked w1! timeline={tl}")

                    rel1.set()
                    status2, body2 = await t2
                    self.assertEqual(status2, 200)
                    self.assertTrue(body2["results"][0]["ok"])
                    self.assertFalse(transport.writer_gate(double).locked())

                try:
                    asyncio.run(exercise_mgmt())
                finally:
                    rel1.set()
                self.assertEqual(tl, ["w1-start", "w1-end", "w2-start", "w2-end"])

    def test_anyio_cancel_after_default_limiter_admission_before_worker_entry_commits_zero_plans(self):
        """Cancelling an AnyIO CancelScope right after default thread-limiter admission commits zero plans."""
        svc = self.f.service
        server = transport.build_mcp(svc)
        epoch = self.f.epoch
        execute_calls: list[str] = []
        real_execute = svc.execute

        def tracking_execute(command):
            execute_calls.append(command.payload["creation_id"])
            return real_execute(command)

        async def exercise():
            limiter = anyio.to_thread.current_default_thread_limiter()
            limiter_cls = type(limiter)
            real_acquire = limiter_cls.acquire_on_behalf_of
            active_scope: anyio.CancelScope | None = None
            cancelled_once = False

            async def acquire_then_cancel(self_limiter, borrower):
                nonlocal cancelled_once
                await real_acquire(self_limiter, borrower)
                if self_limiter is limiter and active_scope is not None and not cancelled_once:
                    cancelled_once = True
                    # Cancel the enclosing AnyIO scope right after limiter lends its token,
                    # before run_sync submits / enters the worker function!
                    active_scope.cancel()

            # Variant 1: Cancel immediately after limiter lends its token (unmocked worker path).
            with (
                patch.object(svc, "execute", side_effect=tracking_execute),
                patch.object(limiter_cls, "acquire_on_behalf_of", acquire_then_cancel),
            ):
                with anyio.CancelScope() as scope:
                    active_scope = scope
                    await server.call_tool("create_plan", {"command": _create_plan_cmd(epoch, 0)})
                self.assertTrue(scope.cancelled_caught)
                self.assertTrue(cancelled_once)

            self.assertFalse(transport.writer_gate(svc).locked())
            self.assertEqual(execute_calls, [])
            self.assertEqual(len(svc.read_plan_index(limit=20)["plans"]), 0)

            # Variant 2: Contended default limiter — occupy all 40 tokens, queue write on limiter,
            # release 1 token and immediately cancel the AnyIO scope in the same event-loop turn!
            borrowed = [object() for _ in range(int(limiter.total_tokens))]
            for tok in borrowed:
                limiter.acquire_on_behalf_of_nowait(tok)
            try:
                with patch.object(svc, "execute", side_effect=tracking_execute):
                    scope2: anyio.CancelScope | None = None
                    caught2 = False

                    async def run_contended():
                        nonlocal scope2, caught2
                        with anyio.CancelScope() as s2:
                            scope2 = s2
                            await server.call_tool("create_plan", {"command": _create_plan_cmd(epoch, 2)})
                        caught2 = s2.cancelled_caught

                    t_contended = asyncio.create_task(run_contended())
                    # Wait until t_contended has acquired writer_gate and queued on the full limiter
                    deadline = time.monotonic() + 2.0
                    while limiter.statistics().tasks_waiting < 1 and time.monotonic() < deadline:
                        await asyncio.sleep(0.005)
                    self.assertGreaterEqual(limiter.statistics().tasks_waiting, 1)
                    assert scope2 is not None
                    # Hand over one limiter token and cancel the scope in the same turn!
                    limiter.release_on_behalf_of(borrowed.pop())
                    scope2.cancel()
                    await t_contended
                    self.assertTrue(caught2)
            finally:
                for tok in borrowed:
                    limiter.release_on_behalf_of(tok)

            # Gate must be cleanly released and ZERO plans committed across both variants!
            self.assertFalse(transport.writer_gate(svc).locked())
            self.assertEqual(execute_calls, [])
            self.assertEqual(len(svc.read_plan_index(limit=20)["plans"]), 0)

            res = await server.call_tool("create_plan", {"command": _create_plan_cmd(epoch, 1)})
            self.assertFalse(res.is_error)
            self.assertEqual(len(svc.read_plan_index(limit=20)["plans"]), 1)

        asyncio.run(exercise())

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

                t_cancel = asyncio.create_task(_post_plan_actions(app, "archive", [target_for(meta0, p0)]))
                t_keep = asyncio.create_task(_post_plan_actions(app, "archive", [target_for(meta1, p1)]))
                await asyncio.sleep(0.03)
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
                    self.assertFalse(release_lock.is_set())
                    self.assertLess(single_ms, 100.0, f"Single call stalled under lock: {single_ms:.1f} ms")
                    self.assertLess(batch_ms, 120.0, f"10 concurrent calls stalled under lock: {batch_ms:.1f} ms")
                finally:
                    release_lock.set()
                    holder.join(timeout=5.0)

            asyncio.run(exercise())
            self.assertEqual(led.calls()["count"], 12)
            self.assertEqual(fix.service.read_measurements()["mcp_calls"]["count"], 12)

    def test_200_sequential_calls_coalesce_into_few_batched_commits(self):
        """200 sequential Ledger.call() invocations coalesce into far fewer than 200 SQLite commits."""
        with Ledger(self.db_path) as led:
            led.call("warmup", 0.5, "ok", "c")
            led.calls()
            batch_sizes: list[int] = []
            real_flush_batch = led._flush_batch_locked

            def count_batches(rows, **kwargs):
                batch_sizes.append(len(rows))
                return real_flush_batch(rows, **kwargs)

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

            led = Ledger(self.db_path)
            with patch.object(led._batcher, "_start_flush_locked"):
                for i in range(5):
                    led.call(f"sync-calls-{i}", 1.0, "ok", "c")
                self.assertEqual(len(led._pending_calls), 5)
            self.assertEqual(led.calls()["count"], 5)
            self.assertEqual(len(led._pending_calls), 0)

            with patch.object(led._batcher, "_start_flush_locked"):
                for i in range(4):
                    led.call(f"sync-agg-{i}", 2.0, "ok", "c")
                self.assertEqual(len(led._pending_calls), 4)
            _, _, _, mcp_calls = led.aggregate_report("ep", [], {"code": "c"})
            self.assertEqual(mcp_calls["count"], 9)
            self.assertEqual(len(led._pending_calls), 0)

            with patch.object(led._batcher, "_start_flush_locked"):
                for i in range(3):
                    led.call(f"sync-close-{i}", 3.0, "ok", "c")
                self.assertEqual(len(led._pending_calls), 3)
            led.close()
            self.assertEqual(len(led._pending_calls), 0)

            with Ledger(self.db_path) as reopened:
                self.assertEqual(reopened.calls()["count"], 12)
                for i in range(10):
                    reopened.call(f"bg-{i}", 0.5, "ok", "c")
                reopened.close(permanent=True)
                with self.assertRaises(DomainError) as closed_err:
                    reopened.call("after-close", 1.0, "ok", "c")
                self.assertEqual(closed_err.exception.code, "closed")

            with Ledger(self.db_path) as verify:
                self.assertEqual(verify.calls()["count"], 22)

            gc.collect()
            self.assertEqual(caught, [], [str(w.message) for w in caught])

        alive_flushers = [t for t in threading.enumerate() if t.name == "ledger-call-flush" and t.is_alive()]
        self.assertEqual(alive_flushers, [])

    def test_background_sqlite_lock_timeout_propagates_drop_and_sync_overflow_counts_once(self):
        """Real SQLite lock timeout reports in dropped_call_traces_since_process_start; sync overflow is never double-counted."""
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

            # 1. Synchronous queue overflow must count ONCE in dropped_call_traces_since_process_start (not twice!)
            drops_before = fix.service.read_measurements()["collection_health"]["dropped_call_traces_since_process_start"]
            with (
                patch.object(measurements_mod, "_MAX_PENDING_CALLS", 3),
                patch.object(led._batcher, "_start_flush_locked"),
            ):
                for i in range(3):
                    led.call(f"ok-{i}", 1.0, "ok", "c")
                with self.assertRaises(DomainError) as full_err:
                    led.call("overflow-direct", 1.0, "ok", "c")
                self.assertEqual(full_err.exception.code, "busy")
                self.assertEqual(led.dropped_calls, 1)
                self.assertEqual(led.background_dropped_calls, 0)

                fix.service.trace_measurement_call("read_service_info", 1.0, "ok")
                self.assertEqual(led.dropped_calls, 2)
                self.assertEqual(led.background_dropped_calls, 0)

            health_after_sync = fix.service.read_measurements()["collection_health"]
            self.assertEqual(health_after_sync["dropped_call_traces_since_process_start"], drops_before + 1)
            self.assertEqual(led.calls()["count"], 3)

            # 2. Real SQLite write-lock timeout on background flush propagates to collection_health!
            # Use a short 60ms busy_timeout on the background flush so the test triggers a genuine SQLite timeout fast.
            real_flush = led._flush_batch_locked

            def short_timeout_flush(rows, *, busy_timeout_ms=None, **kwargs):
                return real_flush(rows, busy_timeout_ms=60 if busy_timeout_ms is None else busy_timeout_ms, **kwargs)

            locker = sqlite3.connect(led.path, timeout=5)
            try:
                locker.execute("BEGIN IMMEDIATE")
                with patch.object(led, "_flush_batch_locked", side_effect=short_timeout_flush):
                    fix.service.trace_measurement_call("read_service_info", 2.0, "ok")
                    deadline = time.monotonic() + 2.0
                    while led.background_dropped_calls < 1 and time.monotonic() < deadline:
                        time.sleep(0.01)
                self.assertEqual(led.background_dropped_calls, 1)
            finally:
                locker.execute("ROLLBACK")
                locker.close()

            health_after_bg = fix.service.read_measurements()["collection_health"]
            self.assertEqual(health_after_bg["dropped_call_traces_since_process_start"], drops_before + 2)

        alive_flushers = [t for t in threading.enumerate() if t.name == "ledger-call-flush" and t.is_alive()]
        self.assertEqual(alive_flushers, [])

    def test_queued_trace_after_timeout_not_stranded_and_reads_do_not_stall_or_drop_under_lock(self):
        """Trace queued while batch #1 times out is never stranded; reads return WAL + folded pending fast without busy."""
        with make_service() as fix:
            p = fix.create(creation_id="contended-read")
            pid = p.current_metadata.plan_id
            led = measurement_service.ledger(fix.service)
            # Warm up rollups so aggregate_report takes the pure read WAL snapshot path
            fix.service.read_measurements(pid)

            # Part A: Trace #2 queued while trace #1 hits SQLite lock timeout is NOT stranded and persists once unlocked!
            batch1_entered = threading.Event()
            real_flush = led._flush_batch_locked
            first_seen = False

            def timed_flush(rows, *, busy_timeout_ms=None, **kwargs):
                nonlocal first_seen
                if not first_seen and any(r[1] == "trace-1" for r in rows):
                    first_seen = True
                    batch1_entered.set()
                    return real_flush(rows, busy_timeout_ms=80, **kwargs)
                return real_flush(rows, busy_timeout_ms=busy_timeout_ms, **kwargs)

            locker = sqlite3.connect(led.path, timeout=5)
            try:
                locker.execute("BEGIN IMMEDIATE")
                with patch.object(led, "_flush_batch_locked", side_effect=timed_flush):
                    led.call("trace-1", 1.0, "ok", "c")
                    self.assertTrue(batch1_entered.wait(timeout=2.0))
                    # Queue trace-2 while trace-1 is blocked waiting on SQLite lock
                    led.call("trace-2", 2.0, "ok", "c")

                    # Wait for trace-1 to hit its 80ms SQLite timeout and drop
                    deadline = time.monotonic() + 2.0
                    while led.background_dropped_calls < 1 and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertEqual(led.background_dropped_calls, 1)

                    # Release the lock; background flusher must retry and persist trace-2 automatically!
                    locker.execute("ROLLBACK")

                    # Verify via a separate raw SQLite read connection (WITHOUT calling led.calls()!)
                    raw_check = sqlite3.connect(led.path, timeout=5)
                    try:
                        deadline = time.monotonic() + 2.0
                        tools: list[str] = []
                        while time.monotonic() < deadline:
                            tools = [r[0] for r in raw_check.execute("SELECT tool FROM calls ORDER BY sequence")]
                            if "trace-2" in tools:
                                break
                            time.sleep(0.01)
                        self.assertEqual(tools, ["trace-2"])
                    finally:
                        raw_check.close()

                # Part B: During a 500ms active write lock, Ledger.calls() and read_measurements() return fast (<200ms)
                # with WAL snapshot + folded pending traces, never returning busy and never dropping queued traces!
                locker.execute("BEGIN IMMEDIATE")
                led.call("pending-a", 3.0, "ok", "c")
                led.call("pending-b", 4.0, "ok", "c")
                drops_before = led.dropped_calls

                t0 = time.perf_counter()
                calls_view = led.calls(limit=10)
                calls_ms = (time.perf_counter() - t0) * 1000.0
                self.assertLess(calls_ms, 200.0, f"Ledger.calls() stalled under write lock: {calls_ms:.1f} ms")
                self.assertEqual(calls_view["count"], 3)
                self.assertEqual([r["tool"] for r in calls_view["recent"]], ["pending-b", "pending-a", "trace-2"])

                t1 = time.perf_counter()
                rm_view = fix.service.read_measurements(pid)
                rm_ms = (time.perf_counter() - t1) * 1000.0
                self.assertLess(rm_ms, 200.0, f"read_measurements() stalled under write lock: {rm_ms:.1f} ms")
                self.assertEqual(rm_view["mcp_calls"]["count"], 3)
                self.assertEqual([r["tool"] for r in rm_view["mcp_calls"]["recent"]], ["pending-b", "pending-a", "trace-2"])

                # Release the write lock -> pending-a and pending-b persist cleanly with ZERO drops and ZERO duplicates!
                locker.execute("ROLLBACK")
            finally:
                try:
                    if locker.in_transaction:
                        locker.execute("ROLLBACK")
                finally:
                    locker.close()

            deadline = time.monotonic() + 2.0
            raw_check2 = sqlite3.connect(led.path, timeout=5)
            try:
                tools2: list[str] = []
                while time.monotonic() < deadline:
                    tools2 = [r[0] for r in raw_check2.execute("SELECT tool FROM calls ORDER BY sequence")]
                    if len(tools2) >= 3:
                        break
                    time.sleep(0.01)
                self.assertEqual(tools2, ["trace-2", "pending-a", "pending-b"])
            finally:
                raw_check2.close()
            self.assertEqual(led.dropped_calls, drops_before)
            self.assertEqual(led.calls()["count"], 3)

            # Part C (Deferred Low): Thread.start() failure resets _flush_scheduled cleanly so later flushes proceed
            with patch.object(threading.Thread, "start", side_effect=RuntimeError("thread limit")):
                with self.assertRaises(RuntimeError):
                    led.call("after-thread-err", 1.0, "ok", "c")
            self.assertFalse(led._batcher._flush_scheduled)
            self.assertEqual(led.calls()["count"], 4)

    def test_sibling_ledgers_and_services_share_immediate_same_process_visibility(self):
        """Two independent PlanningService / Ledger instances sharing one measurements.sqlite see 100/100 immediate reads."""
        with make_service() as fix:
            svc1 = fix.service
            svc2 = PlanningService(fix.store, base_url=svc1._base_url, clock=fix.clock)
            led1 = measurement_service.ledger(svc1)
            led2 = measurement_service.ledger(svc2)
            self.assertIsNot(led1, led2)
            self.assertIs(led1._batcher, led2._batcher)

            # 100/100 writes on svc1/led1 are immediately visible on svc2/led2
            for expected in range(1, 101):
                led1.call(f"sib-{expected}", 0.5, "ok", "c")
                self.assertEqual(led2.calls(limit=1)["count"], expected)
            self.assertEqual(svc2.read_measurements()["mcp_calls"]["count"], 100)

            # Closing led1 while led2 remains open leaves led2 functional and preserves shared traces
            led1.call("before-led1-close", 1.0, "ok", "c")
            led1.close(permanent=True)
            self.assertEqual(led2.calls()["count"], 101)
            led2.call("after-led1-close", 1.0, "ok", "c")
            self.assertEqual(led2.calls()["count"], 102)

            key = led2._batcher_key
            led2.close(permanent=True)
            self.assertNotIn(key, measurements_mod._CALL_BATCHERS)

        alive_flushers = [t for t in threading.enumerate() if t.name == "ledger-call-flush" and t.is_alive()]
        self.assertEqual(alive_flushers, [])

    @unittest.skipUnless(hasattr(os, "fork"), "POSIX fork required")
    def test_fork_flushes_pre_fork_and_resets_child_queue_without_duplicate_commits(self):
        """Pre-fork flushes queued parent calls cleanly; child clears pending queue and never double-commits."""
        with Ledger(self.db_path) as led:
            with patch.object(led._batcher, "_start_flush_locked"):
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
            self.assertEqual(led.calls()["count"], 3)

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
                            assert led._batcher._flush_scheduled is False
                            assert led._batcher._flush_threads == []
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

            res = led.calls(limit=10)
            self.assertEqual(res["count"], 5)
            tools = [r["tool"] for r in res["recent"]]
            self.assertEqual(
                tools,
                ["parent-contended-5", "parent-contended-4", "child-postfork-3", "parent-prefork-2", "parent-prefork-1"],
            )


if __name__ == "__main__":
    unittest.main()
