"""Service worker isolation, MCP wire compactness, and stream cleanup."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, asynccontextmanager
import hashlib
import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
import uuid

import anyio.to_thread
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server._streamable_http_modern import _mcp_param_rejection
from mcp.shared.inbound import InboundModernRoute
from mcp.types import CallToolResult, JSONRPCRequest, TextContent
from starlette.requests import Request
import uvicorn

from adaptive_planning import plans, transport
from adaptive_planning.admin import initialize_installation, load_service_token
from adaptive_planning.app import build_app
from adaptive_planning.config import Config
from adaptive_planning.types import Authorization, Command, PlanDraft, StepDefinition
from adaptive_planning.workers import workers_for
from tests.service_fixtures import draft, make_service


def _bound_socket() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(256)
    return sock


def _mcp_2026_body(req_id: int, tool_name: str, arguments: dict) -> bytes:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {
                "name": tool_name,
                "arguments": arguments,
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientCapabilities": {},
                },
            },
        },
        separators=(",", ":"),
    ).encode("utf-8")


def _mcp_2026_headers(token: str, tool_name: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": "2026-07-28",
        "Mcp-Method": "tools/call",
        "Mcp-Name": tool_name,
    }


def _create_plan_wire(epoch: str, key: str, creation_id: str, objective: str) -> dict:
    return {
        "kind": "create_plan",
        "epoch": epoch,
        "key": key,
        "actor": "test-owner",
        "payload": {
            "creation_id": creation_id,
            "draft": {
                "objective": objective,
                "acceptance_criteria": ["Passes"],
                "constraints": [],
                "facts": [],
                "assumptions": [],
                "next_check": "Verify",
                "authorization": {
                    "mode": "complete-task",
                    "interval": "",
                    "since_revision": 0,
                    "note": "Test",
                    "baseline": [],
                    "claimed": None,
                },
                "steps": [
                    {
                        "step_id": "a",
                        "title": "Step A",
                        "dependencies": [],
                        "completion_check": "Done",
                        "document": None,
                        "definition_version": "v1",
                        "review_required": False,
                        "final_gate": False,
                    }
                ],
                "documents": [],
                "workspace_refs": [],
                "workflow": None,
                "horizon": 10,
                "stop_reason": None,
                "block_reason": None,
            },
            "new_plan_intent": f"Independent {creation_id}",
        },
    }


class _LiveUvicornApp:
    """Run build_app(config) on an ephemeral TCP port inside a background thread with loop inspection."""

    def __init__(self, data_dir: Path) -> None:
        self.sock = _bound_socket()
        self.port = self.sock.getsockname()[1]
        self.config = Config(data_dir, base_url=f"http://127.0.0.1:{self.port}")
        initialize_installation(self.config)
        self.token = load_service_token(self.config)
        self.app = build_app(self.config)
        self.loop: asyncio.AbstractEventLoop | None = None
        self.server: uvicorn.Server | None = None
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> _LiveUvicornApp:
        outer_app = self.app
        orig_lifespan = outer_app.router.lifespan_context

        @asynccontextmanager
        async def wrapped_lifespan(app_inst):
            self.loop = asyncio.get_running_loop()
            async with orig_lifespan(app_inst):
                self._ready.set()
                yield

        outer_app.router.lifespan_context = wrapped_lifespan

        def run() -> None:
            try:
                self.server = uvicorn.Server(
                    uvicorn.Config(outer_app, log_config=None, lifespan="on", access_log=False)
                )
                asyncio.run(self.server.serve(sockets=[self.sock]))
            except BaseException as exc:
                self._error = exc
                self._ready.set()

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=15):
            raise RuntimeError("Live Uvicorn server failed to start")
        if self._error is not None:
            raise self._error
        time.sleep(0.05)
        return self

    def live_task_count(self) -> int:
        assert self.loop is not None

        async def _count() -> int:
            return sum(1 for t in asyncio.all_tasks() if not t.done())

        return asyncio.run_coroutine_threadsafe(_count(), self.loop).result(timeout=5.0)

    def borrowed_worker_tokens(self) -> int:
        assert self.loop is not None

        async def _borrowed() -> int:
            return anyio.to_thread.current_default_thread_limiter().borrowed_tokens

        return asyncio.run_coroutine_threadsafe(_borrowed(), self.loop).result(timeout=5.0)

    def __exit__(self, *args) -> None:
        if self.server is not None:
            self.server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=15)
        self.sock.close()


class TestAnyioThreadLimiterLifespan(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = Path(self._tmp.name)
        self.config = Config(self.data_dir)
        initialize_installation(self.config)

    def test_native_cancellation_does_not_release_a_running_writer(self):
        async def exercise():
            workers = workers_for(self)
            started, release, second = threading.Event(), threading.Event(), threading.Event()

            def slow_write():
                started.set()
                if not release.wait(timeout=5):
                    raise RuntimeError("writer timed out")

            active = asyncio.create_task(workers.write(slow_write))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                active.cancel()
                await asyncio.sleep(0)
                active.cancel()
                queued = asyncio.create_task(workers.write(second.set))
                async with asyncio.timeout(2):
                    while not active.done() and not workers.writer.statistics().tasks_waiting:
                        await asyncio.sleep(0)
                self.assertFalse(active.done())
                # A read should still finish in the other slot.
                self.assertTrue(await asyncio.wait_for(workers.run(lambda: True), 2))
                self.assertEqual(workers.capacity.borrowed_tokens, 1)
                self.assertFalse(second.is_set())
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await active
            await asyncio.wait_for(queued, 2)
            self.assertTrue(second.is_set())
            self.assertEqual(workers.capacity.borrowed_tokens, 0)

        asyncio.run(exercise())

    def test_cancel_while_waiting_for_host_worker_never_runs_write(self):
        async def exercise():
            host = anyio.to_thread.current_default_thread_limiter()
            initial = host.total_tokens
            workers = workers_for(self)
            called = threading.Event()
            try:
                host.total_tokens = 1
                async with host:
                    task = asyncio.create_task(workers.write(called.set))
                    async with asyncio.timeout(2):
                        while not host.statistics().tasks_waiting:
                            await asyncio.sleep(0)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 2)
                await asyncio.wait_for(workers.write(lambda: None), 2)
                self.assertFalse(called.is_set())
            finally:
                host.total_tokens = initial

        asyncio.run(exercise())

    def test_cancel_at_host_permit_handoff_does_not_commit_queued_plan(self):
        async def exercise(service):
            server = transport.build_mcp(service)
            epoch = service.read_service_info().epoch
            host = anyio.to_thread.current_default_thread_limiter()
            initial = host.total_tokens
            try:
                host.total_tokens = 1
                async with host:
                    task = asyncio.create_task(server.call_tool("create_plan", {
                        "command": _create_plan_wire(epoch, "queued", "queued-id", "Cancelled"),
                    }))
                    async with asyncio.timeout(2):
                        while not host.statistics().tasks_waiting:
                            await asyncio.sleep(0)
                # Release and cancel in the same turn, before the waiter resumes.
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 2)
                self.assertEqual(len(service.list_plans()), 0)
                result = await asyncio.wait_for(server.call_tool("create_plan", {
                    "command": _create_plan_wire(epoch, "next", "next-id", "Next"),
                }), 2)
                self.assertFalse(result.is_error)
                self.assertEqual(len(service.list_plans()), 1)
                self.assertEqual(host.borrowed_tokens, 0)
            finally:
                host.total_tokens = initial

        with make_service() as fixture:
            asyncio.run(exercise(fixture.service))

    def test_cancellation_at_final_worker_checkpoint_prevents_submission(self):
        async def exercise(service, native):
            server = transport.build_mcp(service)
            epoch = service.read_service_info().epoch
            host = anyio.to_thread.current_default_thread_limiter()
            ready, resume = asyncio.Event(), asyncio.Event()
            scope = anyio.CancelScope()
            limiter_type = type(host)
            acquire = limiter_type.acquire

            async def pause_before_submit(limiter):
                await acquire(limiter)
                if limiter is not host:
                    return
                try:
                    # A deadline can expire during the shielded yield at the
                    # end of admission, before the request submits its work.
                    with anyio.CancelScope(shield=True):
                        ready.set()
                        await resume.wait()
                except BaseException:
                    limiter.release()
                    raise

            async def create():
                with scope:
                    await server.call_tool("create_plan", {
                        "command": _create_plan_wire(epoch, "deadline", "deadline-id", "Cancelled"),
                    })

            with patch.object(limiter_type, "acquire", pause_before_submit):
                task = asyncio.create_task(create())
                try:
                    await asyncio.wait_for(ready.wait(), 2)
                    resume.set()
                    if native:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await asyncio.wait_for(task, 2)
                    else:
                        scope.cancel()
                        await asyncio.wait_for(task, 2)
                        self.assertTrue(scope.cancelled_caught)
                finally:
                    resume.set()
                    await asyncio.gather(task, return_exceptions=True)
            self.assertEqual(len(service.list_plans()), 0)
            self.assertEqual(host.borrowed_tokens, 0)
            result = await asyncio.wait_for(server.call_tool("create_plan", {
                "command": _create_plan_wire(epoch, "next", "next-id", "Next"),
            }), 2)
            self.assertFalse(result.is_error)
            self.assertEqual(len(service.list_plans()), 1)

        for native in (False, True):
            with self.subTest(native=native), make_service() as fixture:
                asyncio.run(exercise(fixture.service, native))

    def test_cancel_submitted_writes_reuses_the_only_worker(self):
        async def exercise():
            loop = asyncio.get_running_loop()
            # asyncio.run owns and shuts down this loop's executor.
            executor = ThreadPoolExecutor(max_workers=1)
            loop.set_default_executor(executor)
            workers = workers_for(self)
            host = anyio.to_thread.current_default_thread_limiter()
            host.total_tokens = 1
            entered, submitted = asyncio.Event(), asyncio.Event()
            release = threading.Event()
            calls = []

            def occupy():
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(5):
                    raise RuntimeError("blocked worker timed out")
                return threading.get_ident()

            busy = loop.run_in_executor(None, occupy)
            submit = executor.submit

            def observe(*args, **kwargs):
                future = submit(*args, **kwargs)
                submitted.set()
                return future

            try:
                await asyncio.wait_for(entered.wait(), 2)
                with patch.object(executor, "submit", observe):
                    for i in range(24):
                        submitted.clear()
                        task = asyncio.create_task(workers.write(calls.append, i))
                        await asyncio.wait_for(submitted.wait(), 2)
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await asyncio.wait_for(task, 2)
                        self.assertEqual(host.borrowed_tokens, 0)
                        self.assertEqual(workers.capacity.borrowed_tokens, 0)
            finally:
                release.set()
                worker_id = await busy
            self.assertEqual(await asyncio.wait_for(workers.write(threading.get_ident), 2), worker_id)
            self.assertEqual(calls, [])

        asyncio.run(exercise())

    def test_static_assets_are_available_while_both_data_workers_are_busy(self):
        async def exercise():
            app = build_app(self.config)
            async with app.router.lifespan_context(app), httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url=self.config.base_url
            ) as client:
                service = app.state.service
                read = service._run_read
                entered = threading.Barrier(3)
                release = threading.Event()

                def hold(operation):
                    entered.wait(timeout=5)
                    if not release.wait(timeout=5):
                        raise RuntimeError("read timed out")
                    return read(operation)

                with patch.object(service, "_run_read", side_effect=hold):
                    reads = [asyncio.create_task(client.get("/api/plan-index")) for _ in range(2)]
                    try:
                        await asyncio.to_thread(entered.wait, 5)
                        self.assertEqual(workers_for(service).capacity.borrowed_tokens, 2)
                        paths = ("/app.js", "/style.css", "/measurements.css")
                        assets = await asyncio.wait_for(asyncio.gather(*(client.get(p) for p in paths)), 2)
                        self.assertTrue(all(r.status_code == 200 and r.content for r in assets))
                        self.assertTrue(all(not task.done() for task in reads))
                    finally:
                        release.set()
                        responses = await asyncio.gather(*reads)
                    self.assertTrue(all(r.status_code == 200 for r in responses))

        asyncio.run(exercise())

    def test_two_slow_writers_leave_http_and_mcp_reads_available_per_service(self):
        other = Config(self.data_dir / "second")
        initialize_installation(other)

        async def exercise():
            release = threading.Event()
            writes, reads = [], []
            async with AsyncExitStack() as stack:
                clients, started, limits = [], [], []
                for number, config in enumerate((self.config, other)):
                    app = build_app(config)
                    await stack.enter_async_context(app.router.lifespan_context(app))
                    service = app.state.service
                    limits.append(workers_for(service))
                    token = load_service_token(config)
                    client = await stack.enter_async_context(httpx2.AsyncClient(
                        transport=httpx2.ASGITransport(app=app), base_url=config.base_url))
                    clients.append((client, token))
                    entered = threading.Event()
                    started.append(entered)

                    def hold(db, command, execute=service._execute, ready=entered):
                        ready.set()
                        if not release.wait(timeout=10):
                            raise RuntimeError("writer timed out")
                        return execute(db, command)

                    stack.enter_context(patch.object(service, "_execute", side_effect=hold))
                    command = _create_plan_wire(service.read_service_info().epoch, f"hold-{number}",
                                                f"plan-{number}", "Slow write")
                    writes.append(asyncio.create_task(client.post(
                        "/mcp", headers=_mcp_2026_headers(token, "create_plan"),
                        content=_mcp_2026_body(1, "create_plan", {"command": command}))))
                try:
                    for entered in started:
                        self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                    # With the remaining slot held, both kinds of read must queue
                    # on their own service. Releasing it lets each pair finish.
                    async with AsyncExitStack() as held:
                        for workers in limits:
                            self.assertEqual(workers.capacity.total_tokens, 2)
                            self.assertEqual(workers.capacity.borrowed_tokens, 1)
                            await held.enter_async_context(workers.capacity)
                        for client, token in clients:
                            reads.append(asyncio.create_task(client.get("/api/plan-index")))
                            reads.append(asyncio.create_task(client.post(
                                "/mcp", headers=_mcp_2026_headers(token, "read_service_info"),
                                content=_mcp_2026_body(2, "read_service_info", {}))))
                        async with asyncio.timeout(3):
                            for workers in limits:
                                while workers.capacity.statistics().tasks_waiting < 2:
                                    await asyncio.sleep(0)
                    done, _ = await asyncio.wait(reads, timeout=3)
                    self.assertEqual(len(done), 4, "both services must serve reads before writes finish")
                    self.assertTrue(all(not task.done() for task in writes))
                finally:
                    release.set()
                    responses = await asyncio.gather(*writes, *reads)
                for response in responses:
                    self.assertEqual(response.status_code, 200)
                    if response.request.method == "POST":
                        self.assertFalse(response.json()["result"].get("isError"))

        asyncio.run(exercise())

    def test_lifespans_leave_default_thread_limiter_unchanged(self):
        async def exercise():
            limiter = anyio.to_thread.current_default_thread_limiter()
            initial = limiter.total_tokens
            self.assertGreater(initial, 2)

            # 1. A service limits its own work without modifying the embedding application.
            app1 = build_app(self.config)
            async with app1.router.lifespan_context(app1):
                self.assertEqual(limiter.total_tokens, initial)
            self.assertEqual(limiter.total_tokens, initial)

            # 2. Overlapping lifespans and cancellation leave the host limit unchanged.
            app_a = build_app(self.config)
            app_b = build_app(self.config)
            ready_a, ready_b = asyncio.Event(), asyncio.Event()
            stop_a, stop_b = asyncio.Event(), asyncio.Event()

            async def run_one(app, ready, stop):
                async with app.router.lifespan_context(app):
                    ready.set()
                    await stop.wait()

            task_a = asyncio.create_task(run_one(app_a, ready_a, stop_a))
            task_b = asyncio.create_task(run_one(app_b, ready_b, stop_b))
            try:
                await asyncio.wait_for(asyncio.gather(ready_a.wait(), ready_b.wait()), timeout=5.0)
                self.assertEqual(limiter.total_tokens, initial)
                # First exits while the second is still running.
                stop_a.set()
                await task_a
                self.assertEqual(limiter.total_tokens, initial)
                # Cancel the second.
                task_b.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task_b
                self.assertEqual(limiter.total_tokens, initial)
            finally:
                for task in (task_a, task_b):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(task_a, task_b, return_exceptions=True)

            # 3. Failed startup inside session_manager.run() restores prior limit.
            app_fail = build_app(self.config)

            @asynccontextmanager
            async def broken_run():
                raise RuntimeError("synthetic startup failure")
                yield

            with patch.object(app_fail.state.mcp.session_manager, "run", broken_run):
                with self.assertRaisesRegex(RuntimeError, "synthetic startup failure"):
                    async with app_fail.router.lifespan_context(app_fail):
                        self.fail("unexpected startup success")
            self.assertEqual(limiter.total_tokens, initial)

            # 4. Pre-existing tighter limit (< 2) is respected and untouched.
            limiter.total_tokens = 1
            try:
                app_tight = build_app(self.config)
                async with app_tight.router.lifespan_context(app_tight):
                    self.assertEqual(limiter.total_tokens, 1)
                self.assertEqual(limiter.total_tokens, 1)
            finally:
                limiter.total_tokens = initial

        asyncio.run(exercise())


class TestMcpHeaderValidationShortCircuit(unittest.TestCase):
    def setUp(self):
        self.f = make_service()
        self.addCleanup(self.f.cleanup)
        self.created = self.f.create()

    def test_no_x_mcp_header_installs_short_circuit_callable_and_skips_schema_walk(self):
        server = transport.build_mcp(self.f.service)
        lookup = server._lowlevel_server.get_tool_input_schema
        self.assertIsNotNone(lookup, "get_tool_input_schema must be a callable returning None, not None")
        self.assertTrue(callable(lookup))
        self.assertIsNone(lookup("create_plan"))
        self.assertIsNone(lookup("read_events"))

        epoch = self.f.service.read_service_info().epoch
        cmd_wire = _create_plan_wire(epoch, "hdr-k1", "hdr-c1", "Header check")
        req = JSONRPCRequest(
            jsonrpc="2.0",
            id=1,
            method="tools/call",
            params={"name": "create_plan", "arguments": {"command": cmd_wire}},
        )
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "headers": [
                (b"host", b"127.0.0.1:8790"),
                (b"mcp-protocol-version", b"2026-07-28"),
                (b"content-type", b"application/json"),
            ],
        }
        request = Request(scope)
        verdict = InboundModernRoute(protocol_version="2026-07-28", client_info=None, client_capabilities=None)

        with patch(
            "mcp.server._streamable_http_modern.validate_mcp_param_headers",
            side_effect=AssertionError("validate_mcp_param_headers should not be called"),
        ), patch(
            "mcp.server._streamable_http_modern._tool_input_schema",
            side_effect=AssertionError("_tool_input_schema fallback should not be called"),
        ):
            rejection = asyncio.run(_mcp_param_rejection(server._lowlevel_server, request, req, verdict, None))
        self.assertIsNone(rejection)

    def test_x_mcp_header_detection_preserves_sdk_lookup_when_declared(self):
        self.assertFalse(transport._schema_has_x_mcp_header({"type": "object", "properties": {"a": {"type": "string"}}}))
        self.assertTrue(
            transport._schema_has_x_mcp_header(
                {
                    "type": "object",
                    "$defs": {
                        "Nested": {
                            "type": "object",
                            "properties": {"tenant": {"type": "string", "x-mcp-header": "Tenant"}},
                        }
                    },
                }
            )
        )
        # If any cached tool spec declares x-mcp-header, build_mcp must NOT short-circuit get_tool_input_schema.
        base_server = transport.build_mcp(self.f.service)
        self.assertIs(base_server._lowlevel_server.get_tool_input_schema, transport._no_x_mcp_header_schema)
        patched_spec = transport._TOOL_SPECS["read_plan"]._replace(has_x_mcp_header=True)
        with patch.dict(transport._TOOL_SPECS, {"read_plan": patched_spec}):
            guarded = transport.build_mcp(self.f.service)
        self.assertIsNot(guarded._lowlevel_server.get_tool_input_schema, transport._no_x_mcp_header_schema)
        self.assertEqual(guarded._lowlevel_server.get_tool_input_schema("read_plan")["type"], "object")


class TestCompactMcpReadWireAndBounds(unittest.TestCase):
    def setUp(self):
        self.f = make_service()
        self.addCleanup(self.f.cleanup)
        self.created = self.f.create()
        self.plan_id = self.created.current_metadata.plan_id

    def test_all_read_tools_emit_compact_json_matching_structured_content(self):
        server = transport.build_mcp(self.f.service)
        calls = (
            ("read_service_info", {}),
            ("list_plans", {}),
            ("read_plan_index", {"limit": 25}),
            ("read_plan", {"plan_id": self.plan_id}),
            ("read_events", {"plan_id": self.plan_id, "after": 0, "limit": 100}),
            ("list_ready", {"plan_id": self.plan_id}),
            ("read_coordination", {"plan_id": self.plan_id}),
            ("read_measurements", {"plan_id": self.plan_id}),
        )
        self.assertEqual({name for name, _ in calls}, set(transport._READ_NAMES))

        async def exercise():
            for name, args in calls:
                with self.subTest(tool=name):
                    res = await server.call_tool(name, args)
                    self.assertFalse(res.is_error, res.content)
                    self.assertEqual(len(res.content), 1)
                    text = res.content[0].text
                    self.assertNotIn("\n  ", text)
                    self.assertEqual(json.loads(text), res.structured_content)
                    expected = json.dumps(res.structured_content, separators=(",", ":"), ensure_ascii=False)
                    self.assertEqual(text, expected)

        asyncio.run(exercise())

    def test_utf8_exact_page_limit_and_dispatch_defense_in_depth(self):
        server = transport.build_mcp(self.f.service)
        # Multi-byte UTF-8 objective so len(text) < len(text.encode('utf-8'))
        unicode_objective = "Plano 🚀 計画 проверка " * 20
        view = self.f.service.read_plan(self.plan_id)
        from dataclasses import replace

        unicode_view = replace(view, draft=replace(view.draft, objective=unicode_objective))
        with patch.object(self.f.service, "read_plan", return_value=unicode_view):
            ok = asyncio.run(server.call_tool("read_plan", {"plan_id": self.plan_id}))
            self.assertFalse(ok.is_error)
            text = ok.content[0].text
            self.assertFalse(text.isascii())
            exact_bytes = len(text.encode("utf-8"))
            self.assertGreater(exact_bytes, len(text))

            with patch.object(plans, "MAX_PAGE_BYTES", exact_bytes):
                at_limit = asyncio.run(server.call_tool("read_plan", {"plan_id": self.plan_id}))
                self.assertFalse(at_limit.is_error)

            with patch.object(plans, "MAX_PAGE_BYTES", exact_bytes - 1):
                over_limit = asyncio.run(server.call_tool("read_plan", {"plan_id": self.plan_id}))
                self.assertTrue(over_limit.is_error)
                self.assertEqual(over_limit.structured_content["error"]["code"], "limit_exceeded")

        # Defense-in-depth in _dispatch_tool if super().call_tool returns an oversized CallToolResult directly.
        oversized = CallToolResult(
            content=[TextContent(type="text", text='{"ok":"' + ("é" * 200) + '"}')],
            structured_content={"ok": "é" * 200},
        )
        exact = len(oversized.content[0].text.encode("utf-8"))
        with patch.object(transport.MCPServer, "call_tool", return_value=oversized):
            with patch.object(plans, "MAX_PAGE_BYTES", exact):
                res_ok = asyncio.run(server.call_tool("read_service_info", {}))
                self.assertFalse(res_ok.is_error)
            with patch.object(plans, "MAX_PAGE_BYTES", exact - 1):
                res_err = asyncio.run(server.call_tool("read_service_info", {}))
                self.assertTrue(res_err.is_error)
                self.assertEqual(res_err.structured_content["error"]["code"], "limit_exceeded")

        # Lone UTF-16 surrogate fails safely with secret-free internal_error.
        surrogate_view = replace(view, legacy_snapshot={"bad": "\ud800"})
        with patch.object(self.f.service, "read_plan", return_value=surrogate_view):
            err = asyncio.run(server.call_tool("read_plan", {"plan_id": self.plan_id}))
            self.assertTrue(err.is_error)
            self.assertEqual(err.structured_content["error"]["code"], "internal_error")

    def test_large_nested_read_events_succeeds_compact_over_uvicorn_and_both_mcp_protocols(self):
        with TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            with _LiveUvicornApp(data_dir) as srv:
                svc = srv.app.state.service
                epoch = svc.read_service_info().epoch
                created = svc.execute(
                    Command(
                        "create_plan",
                        epoch,
                        "large-events-plan",
                        "owner",
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        {"creation_id": "large-events-cid", "draft": draft(), "new_plan_intent": None},
                    )
                )
                plan_id = created.current_metadata.plan_id
                nested_payload = {
                    "checkpoint": {
                        "outcome": "passed",
                        "check": "suite",
                        "evidence": [
                            {
                                "summary": f"Item {j}",
                                "check": f"c{j}",
                                "result": "passed",
                                "limitations": ["a", "b", "c", "d", "e", "f"],
                                "blockers": ["x", "y"],
                                "artifact": {
                                    "kind": "code",
                                    "identity": f"m{j}.py",
                                    "version": f"v{j}",
                                    "digest": "abcdef0123456789",
                                    "summary": "ok",
                                },
                                "meta": {
                                    "tags": ["t1", "t2", "t3", "t4"],
                                    "nested": {"k1": 1, "k2": 2, "k3": 3, "k4": [1, 2, 3, 4]},
                                },
                            }
                            for j in range(16)
                        ],
                    }
                }
                payload_json = json.dumps(nested_payload, separators=(",", ":"))
                rows = [
                    (plan_id, 1, "checkpoint_recorded", "worker-a", "worker-a", None, "2026-12-29T00:00:00+00:00", payload_json)
                    for _ in range(1000)
                ]
                svc._store.write(
                    lambda db: db.executemany(
                        "INSERT INTO events (plan_id, plan_revision, kind, actor, origin_worker, relay, published_at, payload) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        rows,
                    )
                )
                # Confirm indent=2 would have falsely exceeded MAX_PAGE_BYTES while compact JSON is well under it.
                events = svc.read_events(plan_id, after=0, limit=1000)
                pub = {"events": transport._public_json(events)}
                compact_len = len(json.dumps(pub, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
                indented_len = len(json.dumps(pub, indent=2, ensure_ascii=False).encode("utf-8"))
                self.assertLess(compact_len, plans.MAX_PAGE_BYTES)
                self.assertGreater(indented_len, plans.MAX_PAGE_BYTES)

                async def verify_clients():
                    headers = {"Authorization": f"Bearer {srv.token}"}
                    for mode in ("auto", "legacy"):
                        with self.subTest(mode=mode):
                            async with httpx2.AsyncClient(headers=headers, timeout=30.0) as http_client:
                                async with Client(
                                    streamable_http_client(srv.config.base_url + "/mcp", http_client=http_client),
                                    mode=mode,
                                ) as client:
                                    res = await client.call_tool("read_events", {"plan_id": plan_id, "after": 0, "limit": 1000})
                                    self.assertFalse(res.is_error, f"mode={mode} failed: {res.structured_content}")
                                    self.assertEqual(len(res.structured_content["events"]), 1000)
                                    text = res.content[0].text
                                    self.assertEqual(len(text.encode("utf-8")), compact_len)
                                    self.assertNotIn("\n  ", text)
                                    self.assertEqual(json.loads(text), res.structured_content)

                asyncio.run(verify_clients())


class TestLiveRuntimeConcurrencyAndStatelessGuard(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = Path(self._tmp.name) / "data"

    def _seed_plans(self, srv: _LiveUvicornApp, count: int = 30) -> str:
        svc = srv.app.state.service
        epoch = svc.read_service_info().epoch
        for i in range(count):
            svc.execute(
                Command(
                    "create_plan",
                    epoch,
                    f"seed-{i}",
                    "owner",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    {
                        "creation_id": f"seed-cid-{i}",
                        "draft": PlanDraft(
                            objective=f"Seed plan {i}",
                            acceptance_criteria=("Pass",),
                            constraints=(),
                            facts=(),
                            assumptions=(),
                            next_check="Next",
                            authorization=Authorization("complete-task", "", 0, "Seed", (), None),
                            steps=(StepDefinition("a", "Step A", (), "Done", None, "v1", False, False),),
                            documents=(),
                            workspace_refs=(),
                            workflow=None,
                            horizon=10,
                            stop_reason=None,
                            block_reason=None,
                        ),
                        "new_plan_intent": f"Distinct seed plan {i}",
                    },
                )
            )
        return epoch

    def test_legacy_get_streams_release_tasks_on_disconnect_and_modern_get_is_post_only(self):
        with _LiveUvicornApp(self.data_dir) as srv:
            tasks_before = srv.live_task_count()
            host = f"127.0.0.1:{srv.port}"

            async def send_raw(method: str, extra_headers: str = "") -> tuple[int, dict[str, str]]:
                reader, writer = await asyncio.open_connection("127.0.0.1", srv.port)
                try:
                    req = (
                        f"{method} /mcp HTTP/1.1\r\n"
                        f"Host: {host}\r\n"
                        f"Authorization: Bearer {srv.token}\r\n"
                        f"{extra_headers}"
                        f"Connection: close\r\n\r\n"
                    ).encode("ascii")
                    writer.write(req)
                    await writer.drain()
                    header_bytes = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
                    lines = header_bytes.decode("latin-1").split("\r\n")
                    status = int(lines[0].split(" ", 2)[1])
                    hdrs = {}
                    for line in lines[1:]:
                        if ":" in line:
                            k, v = line.split(":", 1)
                            hdrs[k.strip().lower()] = v.strip()
                    return status, hdrs
                finally:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except Exception:
                        pass

            async def exercise():
                # 10 concurrent GET /mcp SSE clients (legacy/no-header + 2025-11-25 + 2026-07-28)
                reqs = (
                    [send_raw("GET", "Accept: text/event-stream\r\n") for _ in range(4)]
                    + [send_raw("GET", "Accept: text/event-stream\r\nMCP-Protocol-Version: 2025-11-25\r\n") for _ in range(3)]
                    + [send_raw("GET", "Accept: text/event-stream\r\nMCP-Protocol-Version: 2026-07-28\r\n") for _ in range(3)]
                )
                results = await asyncio.gather(*reqs)
                for status, hdrs in results[:7]:
                    self.assertEqual(status, 200)
                    self.assertTrue(hdrs["content-type"].startswith("text/event-stream"))
                    self.assertEqual(hdrs.get("x-accel-buffering"), "no")
                for status, hdrs in results[7:]:
                    self.assertEqual(status, 405)
                    self.assertEqual(hdrs.get("allow"), "POST")
                # Once the sockets close the SDK releases per-connection tasks.
                # Its first stream can leave a single shared shutdown watcher.
                async with asyncio.timeout(5):
                    while srv.live_task_count() > tasks_before + 1:
                        await asyncio.sleep(0.01)

                del_status, _ = await send_raw("DELETE")
                self.assertEqual(del_status, 405)

                # Unauthenticated GET /mcp still returns 401 from RequestBoundary first.
                async with httpx2.AsyncClient(base_url=srv.config.base_url, timeout=10.0) as client:
                    unauth = await client.get("/mcp", headers={"Accept": "text/event-stream"})
                    self.assertEqual(unauth.status_code, 401)

                # POST /mcp via official mcp.Client still works in both auto and legacy modes.
                async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {srv.token}"}, timeout=10.0) as http_client:
                    for mode in ("auto", "legacy"):
                        async with Client(
                            streamable_http_client(srv.config.base_url + "/mcp", http_client=http_client),
                            mode=mode,
                        ) as client:
                            info = await client.call_tool("read_service_info", {})
                            self.assertFalse(info.is_error)

            asyncio.run(exercise())

    def test_slow_trickling_posts_do_not_starve_fast_gets_and_mixed_100_clients_succeed(self):
        with _LiveUvicornApp(self.data_dir) as srv:
            epoch = self._seed_plans(srv, count=30)
            host = f"127.0.0.1:{srv.port}"
            body_bytes = _mcp_2026_body(1, "read_service_info", {})
            split_at = len(body_bytes) // 2

            async def run_trickle_test():
                in_flight = 0
                all_in_flight = asyncio.Event()
                release_bodies = asyncio.Event()

                async def trickle_post() -> int:
                    nonlocal in_flight
                    reader, writer = await asyncio.open_connection("127.0.0.1", srv.port)
                    try:
                        header = (
                            f"POST /mcp HTTP/1.1\r\n"
                            f"Host: {host}\r\n"
                            f"Authorization: Bearer {srv.token}\r\n"
                            f"Accept: application/json\r\n"
                            f"Content-Type: application/json\r\n"
                            f"MCP-Protocol-Version: 2026-07-28\r\n"
                            f"Mcp-Method: tools/call\r\n"
                            f"Mcp-Name: read_service_info\r\n"
                            f"Content-Length: {len(body_bytes)}\r\n"
                            f"Connection: close\r\n\r\n"
                        ).encode("ascii")
                        writer.write(header + body_bytes[:split_at])
                        await writer.drain()
                        in_flight += 1
                        if in_flight == 50:
                            all_in_flight.set()
                        await asyncio.wait_for(release_bodies.wait(), timeout=15.0)
                        writer.write(body_bytes[split_at:])
                        await writer.drain()
                        resp = await asyncio.wait_for(reader.read(4096), timeout=15.0)
                        return int(resp.split(b" ", 2)[1])
                    finally:
                        writer.close()
                        try:
                            await writer.wait_closed()
                        except Exception:
                            pass

                slow_tasks = [asyncio.create_task(trickle_post()) for _ in range(50)]
                try:
                    await asyncio.wait_for(all_in_flight.wait(), timeout=5.0)
                    limits = httpx2.Limits(max_connections=60, max_keepalive_connections=60)
                    async with httpx2.AsyncClient(base_url=srv.config.base_url, limits=limits, timeout=15.0) as client:
                        responses = await asyncio.wait_for(
                            asyncio.gather(*(client.get("/?limit=25") for _ in range(50))),
                            timeout=5.0,
                        )
                    self.assertTrue(all(r.status_code == 200 for r in responses))
                    # All 50 slow POST bodies are deterministically still paused in-flight.
                    self.assertFalse(any(task.done() for task in slow_tasks))
                finally:
                    release_bodies.set()
                slow_statuses = await asyncio.wait_for(asyncio.gather(*slow_tasks), timeout=15.0)
                self.assertTrue(all(status == 200 for status in slow_statuses))

            asyncio.run(run_trickle_test())

            # Concurrent write + read mix: 10 mutations + 45 HTTP + 45 MCP = 100 concurrent clients.
            async def run_mixed_100():
                limits = httpx2.Limits(max_connections=120, max_keepalive_connections=120)
                async with httpx2.AsyncClient(base_url=srv.config.base_url, limits=limits, timeout=30.0) as client:
                    async def mut(i: int):
                        wire = _create_plan_wire(epoch, f"mix-k-{i}", f"mix-c-{i}", f"Mixed plan {i}")
                        r = await client.post(
                            "/mcp",
                            content=_mcp_2026_body(i + 1, "create_plan", {"command": wire}),
                            headers=_mcp_2026_headers(srv.token, "create_plan"),
                        )
                        self.assertEqual(r.status_code, 200)
                        data = r.json()
                        self.assertFalse(data["result"].get("isError"), data)

                    async def http_get():
                        r = await client.get("/?limit=25")
                        self.assertEqual(r.status_code, 200)

                    async def mcp_read(i: int):
                        r = await client.post(
                            "/mcp",
                            content=_mcp_2026_body(100 + i, "read_plan_index", {"limit": 25}),
                            headers=_mcp_2026_headers(srv.token, "read_plan_index"),
                        )
                        self.assertEqual(r.status_code, 200)
                        data = r.json()
                        self.assertFalse(data["result"].get("isError"), data)

                    await asyncio.gather(
                        *(mut(i) for i in range(10)),
                        *(http_get() for _ in range(45)),
                        *(mcp_read(i) for i in range(45)),
                    )

            asyncio.run(run_mixed_100())
            self.assertEqual(len(srv.app.state.service.list_plans()), 40)

    def test_single_blocked_writer_never_starves_concurrent_readers(self):
        with _LiveUvicornApp(self.data_dir) as srv:
            epoch = self._seed_plans(srv, count=10)
            writer_entered = threading.Event()
            release_writer = threading.Event()
            svc = srv.app.state.service
            orig_execute = svc.execute

            def slow_execute(command):
                writer_entered.set()
                if not release_writer.wait(timeout=10.0):
                    raise RuntimeError("Writer gate timed out")
                return orig_execute(command)

            async def exercise():
                limits = httpx2.Limits(max_connections=30, max_keepalive_connections=30)
                async with httpx2.AsyncClient(base_url=srv.config.base_url, limits=limits, timeout=15.0) as client:
                    wire = _create_plan_wire(epoch, "blk-k1", "blk-c1", "Blocked writer plan")
                    writer_task = asyncio.create_task(
                        client.post(
                            "/mcp",
                            content=_mcp_2026_body(1, "create_plan", {"command": wire}),
                            headers=_mcp_2026_headers(srv.token, "create_plan"),
                        )
                    )
                    # Wait until the blocked writer is actively holding 1 of the 2 worker tokens.
                    await asyncio.to_thread(writer_entered.wait, 5.0)
                    self.assertTrue(writer_entered.is_set())

                    # Concurrent HTTP + MCP reads MUST still finish while the writer is blocked!
                    http_reads = [client.get("/api/plan-index?limit=10") for _ in range(10)]
                    mcp_reads = [
                        client.post(
                            "/mcp",
                            content=_mcp_2026_body(10 + i, "read_plan_index", {"limit": 10}),
                            headers=_mcp_2026_headers(srv.token, "read_plan_index"),
                        )
                        for i in range(10)
                    ]
                    responses = await asyncio.wait_for(asyncio.gather(*http_reads, *mcp_reads), timeout=5.0)
                    self.assertTrue(all(r.status_code == 200 for r in responses))
                    self.assertFalse(writer_task.done(), "Writer should still be blocked while reads finished")

                    # Now release the writer and verify it succeeds too.
                    release_writer.set()
                    writer_resp = await asyncio.wait_for(writer_task, timeout=5.0)
                    self.assertEqual(writer_resp.status_code, 200)
                    self.assertFalse(writer_resp.json()["result"].get("isError"))

            with patch.object(svc, "execute", side_effect=slow_execute):
                asyncio.run(exercise())

    def test_competing_writers_never_starve_concurrent_http_and_mcp_reads(self):
        with _LiveUvicornApp(self.data_dir) as srv:
            epoch = self._seed_plans(srv, count=10)
            svc = srv.app.state.service
            num_writers = 12
            entered_count = 0
            all_writers_arrived = threading.Event()
            active_in_txn = threading.Event()
            release_txn = threading.Event()
            paused_once = False
            pause_lock = threading.Lock()

            orig_stack = srv.app.middleware_stack

            async def observing_stack(scope, receive, send):
                nonlocal entered_count
                if scope["type"] == "http" and scope.get("path") == "/mcp" and scope.get("method") == "POST":
                    headers = dict((bytes(k).lower(), bytes(v)) for k, v in scope.get("headers", ()))
                    if headers.get(b"mcp-name") == b"create_plan":
                        entered_count += 1
                        if entered_count == num_writers:
                            all_writers_arrived.set()
                await orig_stack(scope, receive, send)

            srv.app.middleware_stack = observing_stack

            orig_inner_execute = svc._execute

            def gated_inner_execute(db, command):
                nonlocal paused_once
                should_pause = False
                with pause_lock:
                    if not paused_once:
                        paused_once = True
                        should_pause = True
                if should_pause:
                    # Inside the real SQLite BEGIN IMMEDIATE write transaction holding worker token #1.
                    active_in_txn.set()
                    if not release_txn.wait(timeout=10.0):
                        raise RuntimeError("SQLite transaction gate timed out")
                return orig_inner_execute(db, command)

            async def exercise():
                limits = httpx2.Limits(max_connections=40, max_keepalive_connections=40)
                async with httpx2.AsyncClient(base_url=srv.config.base_url, limits=limits, timeout=15.0) as client:
                    writer_tasks = [
                        asyncio.create_task(
                            client.post(
                                "/mcp",
                                content=_mcp_2026_body(
                                    i + 1,
                                    "create_plan",
                                    {"command": _create_plan_wire(epoch, f"cmp-k-{i}", f"cmp-c-{i}", f"Competing {i}")},
                                ),
                                headers=_mcp_2026_headers(srv.token, "create_plan"),
                            )
                        )
                        for i in range(num_writers)
                    ]
                    try:
                        await asyncio.to_thread(active_in_txn.wait, 5.0)
                        await asyncio.to_thread(all_writers_arrived.wait, 5.0)
                        self.assertTrue(active_in_txn.is_set())
                        self.assertTrue(all_writers_arrived.is_set())
                        # Give the queued writers a brief event-loop turn to park on the service's writer lock.
                        await asyncio.sleep(0.05)
                        # Only 1 worker token may be occupied by the active writer; the other 11 wait asynchronously!
                        self.assertEqual(srv.borrowed_worker_tokens(), 1)

                        # 10 concurrent HTTP reads + 10 concurrent MCP reads MUST finish without starving.
                        http_reads = [client.get("/api/plan-index?limit=10") for _ in range(10)]
                        mcp_reads = [
                            client.post(
                                "/mcp",
                                content=_mcp_2026_body(100 + i, "read_plan_index", {"limit": 10}),
                                headers=_mcp_2026_headers(srv.token, "read_plan_index"),
                            )
                            for i in range(10)
                        ]
                        read_responses = await asyncio.wait_for(asyncio.gather(*http_reads, *mcp_reads), timeout=5.0)
                        self.assertTrue(all(r.status_code == 200 for r in read_responses))
                        for r in read_responses[10:]:
                            self.assertFalse(r.json()["result"].get("isError"))
                        # None of the 12 competing writers has completed yet while reads already finished!
                        self.assertFalse(any(t.done() for t in writer_tasks))
                    finally:
                        release_txn.set()

                    writer_responses = await asyncio.wait_for(asyncio.gather(*writer_tasks), timeout=15.0)
                    for r in writer_responses:
                        self.assertEqual(r.status_code, 200)
                        self.assertFalse(r.json()["result"].get("isError"), r.text)

            with patch.object(svc, "_execute", side_effect=gated_inner_execute):
                asyncio.run(exercise())
            self.assertEqual(len(svc.list_plans()), 10 + num_writers)

    def test_writer_gate_cancellation_per_service_isolation_plan_actions_and_catalog_hash(self):
        # 1. Exact 32-tool MCP catalog SHA-256 unchanged when write tools are gated asynchronously.
        with make_service() as fa, make_service() as fb:
            server_a = transport.build_mcp(fa.service)
            server_b = transport.build_mcp(fb.service)
            tools = asyncio.run(server_a.list_tools())
            catalog_32 = [t.model_dump(mode="json", by_alias=True) for t in sorted(tools, key=lambda t: t.name)]
            digest_32 = hashlib.sha256(
                json.dumps(catalog_32, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            self.assertEqual(digest_32, "b08b5f7ed81c406a71f1e1b1a315240e161a6f6f0ebede672f961906ef23a7fa")

            epoch_a = fa.service.read_service_info().epoch
            epoch_b = fb.service.read_service_info().epoch

            # 2. Cancellation while queued on writer_gate leaves subsequent writers healthy + per-service isolation.
            entered_a = threading.Event()
            release_a = threading.Event()
            orig_exec_a = fa.service.execute

            def gated_exec_a(command):
                if command.key == "cancel-1":
                    entered_a.set()
                    if not release_a.wait(timeout=10.0):
                        raise RuntimeError("gate timeout")
                return orig_exec_a(command)

            async def exercise_cancel_and_isolation():
                # Distinct services on the same event loop must use distinct async locks.
                self.assertIsNot(workers_for(fa.service).writer, workers_for(fb.service).writer)

                t1 = asyncio.create_task(
                    server_a.call_tool(
                        "create_plan",
                        {"command": _create_plan_wire(epoch_a, "cancel-1", "cancel-c1", "First writer")},
                    )
                )
                await asyncio.to_thread(entered_a.wait, 5.0)
                self.assertTrue(entered_a.is_set())

                # Writer on distinct service B must complete immediately even while service A's gate is held!
                res_b = await asyncio.wait_for(
                    server_b.call_tool(
                        "create_plan",
                        {"command": _create_plan_wire(epoch_b, "iso-b-1", "iso-b-c1", "Service B writer")},
                    ),
                    timeout=5.0,
                )
                self.assertFalse(res_b.is_error, res_b.content)

                # Queue t2 and t3 behind t1 on service A, cancel t2 while waiting on writer_gate.
                t2 = asyncio.create_task(
                    server_a.call_tool(
                        "create_plan",
                        {"command": _create_plan_wire(epoch_a, "cancel-2", "cancel-c2", "Cancelled writer")},
                    )
                )
                t3 = asyncio.create_task(
                    server_a.call_tool(
                        "create_plan",
                        {"command": _create_plan_wire(epoch_a, "cancel-3", "cancel-c3", "Subsequent writer")},
                    )
                )
                await asyncio.sleep(0.03)
                t2.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await t2

                release_a.set()
                r1, r3 = await asyncio.wait_for(asyncio.gather(t1, t3), timeout=5.0)
                self.assertFalse(r1.is_error, r1.content)
                self.assertFalse(r3.is_error, r3.content)
                self.assertFalse(workers_for(fa.service).writer.locked())

            with patch.object(fa.service, "execute", side_effect=gated_exec_a):
                asyncio.run(exercise_cancel_and_isolation())
            self.assertEqual(len(fa.service.list_plans()), 2)
            self.assertEqual(len(fb.service.list_plans()), 1)

        # 3. POST /api/plan-actions shares the service's writer lock with MCP mutations, never starving reads.
        with _LiveUvicornApp(self.data_dir) as srv:
            svc = srv.app.state.service
            epoch = svc.read_service_info().epoch
            created = svc.execute(
                Command(
                    "create_plan",
                    epoch,
                    "pa-seed",
                    "owner",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    {"creation_id": "pa-cid", "draft": draft(), "new_plan_intent": None},
                )
            )
            meta = created.current_metadata
            owner_token = created.private.orchestrator_token
            action_entered = threading.Event()
            mcp_in_txn = threading.Event()
            release_mcp = threading.Event()
            orig_stack = srv.app.middleware_stack

            async def observe_plan_actions(scope, receive, send):
                if scope["type"] == "http" and scope.get("path") == "/api/plan-actions" and scope.get("method") == "POST":
                    action_entered.set()
                await orig_stack(scope, receive, send)

            srv.app.middleware_stack = observe_plan_actions
            orig_inner = svc._execute

            def hold_mcp_txn(db, command):
                if command.key == "pa-hold-mcp":
                    mcp_in_txn.set()
                    if not release_mcp.wait(timeout=10.0):
                        raise RuntimeError("MCP hold timed out")
                return orig_inner(db, command)

            async def exercise_shared_plan_actions():
                limits = httpx2.Limits(max_connections=20, max_keepalive_connections=20)
                async with httpx2.AsyncClient(base_url=srv.config.base_url, limits=limits, timeout=15.0) as client:
                    mcp_task = asyncio.create_task(
                        client.post(
                            "/mcp",
                            content=_mcp_2026_body(
                                1,
                                "create_plan",
                                {"command": _create_plan_wire(epoch, "pa-hold-mcp", "pa-hold-c", "Hold MCP")},
                            ),
                            headers=_mcp_2026_headers(srv.token, "create_plan"),
                        )
                    )
                    try:
                        await asyncio.to_thread(mcp_in_txn.wait, 5.0)
                        action_body = {
                            "action": "pause",
                            "targets": [
                                {
                                    "plan_id": meta.plan_id,
                                    "epoch": meta.epoch,
                                    "generation": meta.generation,
                                    "revision": meta.revision,
                                    "ownership_version": meta.ownership_version,
                                    "key": str(uuid.uuid4()),
                                    "orchestrator_token": owner_token,
                                }
                            ],
                        }
                        action_task = asyncio.create_task(
                            client.post(
                                "/api/plan-actions",
                                json=action_body,
                                headers={
                                    "Authorization": f"Bearer {srv.token}",
                                    "Origin": srv.config.base_url,
                                },
                            )
                        )
                        await asyncio.to_thread(action_entered.wait, 5.0)
                        await asyncio.sleep(0.05)
                        # POST /api/plan-actions waits asynchronously on the service's writer lock, NOT a 2nd worker token!
                        self.assertEqual(srv.borrowed_worker_tokens(), 1)
                        self.assertFalse(action_task.done())

                        # Concurrent reads still complete promptly!
                        reads = await asyncio.wait_for(
                            asyncio.gather(*(client.get("/api/plan-index?limit=10") for _ in range(6))),
                            timeout=5.0,
                        )
                        self.assertTrue(all(r.status_code == 200 for r in reads))
                    finally:
                        release_mcp.set()

                    mcp_resp, action_resp = await asyncio.wait_for(asyncio.gather(mcp_task, action_task), timeout=10.0)
                    self.assertEqual(mcp_resp.status_code, 200)
                    self.assertFalse(mcp_resp.json()["result"].get("isError"))
                    self.assertEqual(action_resp.status_code, 200)
                    self.assertTrue(action_resp.json()["results"][0]["ok"])

            with patch.object(svc, "_execute", side_effect=hold_mcp_txn):
                asyncio.run(exercise_shared_plan_actions())


if __name__ == "__main__":
    unittest.main()
