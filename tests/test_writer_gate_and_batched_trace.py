"""Tests for per-(event-loop, service) AnyIO async writer gate across MCP and HTTP plan actions."""
from __future__ import annotations

import asyncio
import gc
import json
import tempfile
import threading
import time
import unittest
import uuid
import weakref
from pathlib import Path
from unittest.mock import Mock, patch

import anyio
import anyio.to_thread
import httpx2
from starlette.applications import Starlette
from starlette.routing import Route

from adaptive_planning import plans, transport
from adaptive_planning.admin import initialize_installation, load_service_token
from adaptive_planning.app import build_app
from adaptive_planning.config import Config
from adaptive_planning.management import action_endpoint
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

    def test_abandoned_worker_does_not_wait_for_stopped_asyncio_loop(self):
        entered, finish = threading.Event(), threading.Event()
        workers = []

        def write():
            workers.append(threading.current_thread())
            entered.set()
            finish.wait(5)

        async def cancel():
            task = asyncio.create_task(transport.run_gated_write(self.f.service, write))
            with anyio.fail_after(2):
                while not entered.is_set():
                    await asyncio.sleep(0.005)
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertTrue(transport.writer_gate(self.f.service).locked())

        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(cancel())
            # The loop has stopped dispatching, but still accepts callbacks.
            finish.set()
            workers[0].join(timeout=1)
            self.assertFalse(workers[0].is_alive())
        finally:
            finish.set()
            # Allow a broken implementation to unwind even on assertion failure.
            loop.run_until_complete(asyncio.sleep(0))
            loop.close()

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
                    deadline = time.monotonic() + 2.0
                    while limiter.statistics().tasks_waiting < 1 and time.monotonic() < deadline:
                        await asyncio.sleep(0.005)
                    self.assertGreaterEqual(limiter.statistics().tasks_waiting, 1)
                    assert scope2 is not None
                    limiter.release_on_behalf_of(borrowed.pop())
                    scope2.cancel()
                    await t_contended
                    self.assertTrue(caught2)
            finally:
                for tok in borrowed:
                    limiter.release_on_behalf_of(tok)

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

    def _exercise_two_owner_actions(self, backend):
        svc = self.f.service
        app = Starlette(routes=[Route("/api/plan-actions", action_endpoint(svc), methods=["POST"])])
        targets = []
        for i in range(2):
            owner = self.f.create(creation_id=f"{backend}-{i}")
            meta = owner.current_metadata
            targets.append({
                "plan_id": meta.plan_id, "epoch": self.f.epoch, "generation": meta.generation,
                "revision": meta.revision, "ownership_version": meta.ownership_version,
                "key": str(uuid.uuid4()), "orchestrator_token": owner.private.orchestrator_token,
            })

        async def exercise():
            with anyio.fail_after(3):
                for target in targets:
                    status, result = await _post_plan_actions(app, "archive", [target])
                    self.assertEqual(status, 200, result)
                    self.assertTrue(result["results"][0]["ok"], result)
                    self.assertFalse(transport.writer_gate(svc).locked())

        with patch.object(svc, "manage_plans", wraps=svc.manage_plans) as manage:
            anyio.run(exercise, backend=backend)
            self.assertEqual(manage.call_count, 2)

    def test_management_writer_needs_no_asyncio_loop_lookup(self):
        with patch.object(transport, "asyncio") as aio:
            aio.get_running_loop.side_effect = RuntimeError("no running event loop")
            self._exercise_two_owner_actions("asyncio")

    def test_two_owner_actions_on_trio(self):
        try:
            import trio
        except ImportError:
            self.skipTest("Trio is an optional AnyIO backend")
        self._exercise_two_owner_actions("trio")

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

        asyncio.run(exercise())
        asyncio.run(exercise())

    def test_all_non_read_mcp_tools_use_writer_gate_and_all_read_tools_bypass_it(self):
        """Every mutation + record_measurement tool uses run_gated_write; every read tool bypasses the gate."""
        server = transport.build_mcp(self.f.service)
        tools = {t.name: t for t in server._tool_manager.list_tools()}
        self.assertEqual(set(tools), set(transport._ARGUMENTS))
        for name, tool in tools.items():
            if name in transport._READ_NAMES:
                self.assertFalse(tool.is_async, f"Read tool {name} must not wrap on async writer gate")
            else:
                self.assertTrue(tool.is_async, f"Write tool {name} must be wrapped with async writer gate")


if __name__ == "__main__":
    unittest.main()
