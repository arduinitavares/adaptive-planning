"""Tests for Build 11 runtime concurrency, AnyIO limiter cap, MCP wire compactness, and stateless /mcp guard."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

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
from adaptive_planning.app import _ANYIO_THREAD_LIMIT, build_app
from adaptive_planning.config import Config
from adaptive_planning.types import Authorization, Command, PlanDraft, StepDefinition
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

    def test_lifespan_caps_and_restores_default_thread_limiter_across_overlap_and_failure(self):
        async def exercise():
            limiter = anyio.to_thread.current_default_thread_limiter()
            initial = limiter.total_tokens
            self.assertGreater(initial, _ANYIO_THREAD_LIMIT)

            # 1. Single lifespan caps to _ANYIO_THREAD_LIMIT and restores cleanly on exit.
            app1 = build_app(self.config)
            async with app1.router.lifespan_context(app1):
                self.assertEqual(limiter.total_tokens, _ANYIO_THREAD_LIMIT)
            self.assertEqual(limiter.total_tokens, initial)

            # 2. Overlapping lifespans keep the cap while either is alive and restore only after the last exits.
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
                self.assertEqual(limiter.total_tokens, _ANYIO_THREAD_LIMIT)
                # First exits while second is still running -> cap remains active.
                stop_a.set()
                await task_a
                self.assertEqual(limiter.total_tokens, _ANYIO_THREAD_LIMIT)
                # Second is cancelled -> cap restores cleanly.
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

            # 4. Pre-existing tighter limit (< _ANYIO_THREAD_LIMIT) is respected and untouched.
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

    def test_stateless_get_and_delete_mcp_return_405_allow_post_and_keep_task_count_flat(self):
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
                tasks_after = srv.live_task_count()
                for status, hdrs in results:
                    self.assertEqual(status, 405)
                    self.assertEqual(hdrs.get("allow"), "POST")
                    self.assertEqual(hdrs.get("cache-control"), "no-store")
                # Task count stays flat (no 8 tasks/connection leak; tolerate +-2 transient accept tasks).
                self.assertLessEqual(tasks_after - tasks_before, 2)

                # DELETE /mcp also returns 405 with Allow: POST without spawning stateless tasks.
                del_status, del_hdrs = await send_raw("DELETE")
                self.assertEqual(del_status, 405)
                self.assertEqual(del_hdrs.get("allow"), "POST")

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

            async def trickle_post() -> tuple[int, float]:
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
                    writer.write(header)
                    await writer.drain()
                    chunk_size = max(1, len(body_bytes) // 16)
                    for off in range(0, len(body_bytes), chunk_size):
                        writer.write(body_bytes[off : off + chunk_size])
                        await writer.drain()
                        await asyncio.sleep(0.025)
                    resp = await asyncio.wait_for(reader.read(4096), timeout=15.0)
                    finished = time.perf_counter()
                    return int(resp.split(b" ", 2)[1]), finished
                finally:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except Exception:
                        pass

            async def run_trickle_test():
                slow_tasks = [asyncio.create_task(trickle_post()) for _ in range(50)]
                await asyncio.sleep(0.08)  # All 50 slow POSTs are mid-body on the event loop.
                limits = httpx2.Limits(max_connections=60, max_keepalive_connections=60)
                async with httpx2.AsyncClient(base_url=srv.config.base_url, limits=limits, timeout=15.0) as client:
                    t0 = time.perf_counter()
                    responses = await asyncio.gather(*(client.get("/?limit=25") for _ in range(50)))
                    fast_done = time.perf_counter()
                slow_results = await asyncio.gather(*slow_tasks)
                self.assertTrue(all(r.status_code == 200 for r in responses))
                self.assertTrue(all(status == 200 for status, _ in slow_results))
                # Fast GETs must not wait for the 50 slow trickling POST bodies (~400ms+).
                earliest_slow_done = min(ts for _, ts in slow_results)
                self.assertLess(fast_done, earliest_slow_done, "Slow trickling POST bodies delayed fast GETs")
                self.assertLess(fast_done - t0, 5.0)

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


if __name__ == "__main__":
    unittest.main()
