"""Compact MCP reads and header validation through the pinned SDK."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
import threading
import unittest
from unittest.mock import patch

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server._streamable_http_modern import _mcp_param_rejection
from mcp.shared.inbound import InboundModernRoute
from mcp.types import CallToolResult, JSONRPCRequest, TextContent
from starlette.requests import Request

from adaptive_planning import plans, transport
from adaptive_planning.app import build_app
from adaptive_planning.config import Config
from tests.service_fixtures import draft, make_service
from tests.test_service_http import SYNTHETIC_TOKEN, bound_ephemeral_socket
from tests.test_service_sdk import running_service


class TestMcpRegistration(unittest.TestCase):
    def setUp(self):
        self.f = make_service()
        self.addCleanup(self.f.cleanup)

    def create_command(self):
        return plans.to_jsonable(self.f.command("create_plan", {
            "creation_id": "wire-test", "draft": draft(), "new_plan_intent": None,
        }))

    def test_catalog_unchanged(self):
        tools = asyncio.run(transport.build_mcp(self.f.service).list_tools())
        catalog = [t.model_dump(mode="json", by_alias=True) for t in sorted(tools, key=lambda t: t.name)]
        digest = hashlib.sha256(json.dumps(catalog, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(digest, "b08b5f7ed81c406a71f1e1b1a315240e161a6f6f0ebede672f961906ef23a7fa")

    def test_tools_do_not_queue_on_the_embedding_apps_default_executor(self):
        async def exercise():
            server = transport.build_mcp(self.f.service)
            loop = asyncio.get_running_loop()
            loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
            entered, release = asyncio.Event(), threading.Event()

            def occupy():
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(5):
                    raise RuntimeError("executor hold timed out")

            busy = loop.run_in_executor(None, occupy)
            try:
                async with asyncio.timeout(3):
                    await entered.wait()
                    result = await server.call_tool("create_plan", {"command": self.create_command()})
                    self.assertFalse(result.is_error)
                    index = await server.call_tool("read_plan_index", {})
                    self.assertFalse(index.is_error)
                    self.assertEqual(json.loads(index.content[0].text), index.structured_content)
                    self.assertFalse(busy.done())
            finally:
                release.set()
                await busy

        asyncio.run(exercise())

    def test_no_x_mcp_header_installs_short_circuit_callable_and_skips_schema_walk(self):
        server = transport.build_mcp(self.f.service)
        lookup = server._lowlevel_server.get_tool_input_schema
        self.assertIsNotNone(lookup, "get_tool_input_schema must be a callable returning None, not None")
        self.assertTrue(callable(lookup))
        self.assertIsNone(lookup("create_plan"))
        self.assertIsNone(lookup("read_events"))

        req = JSONRPCRequest(
            jsonrpc="2.0",
            id=1,
            method="tools/call",
            params={"name": "create_plan", "arguments": {"command": self.create_command()}},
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

    def test_large_nested_read_events_over_both_protocols(self):
        svc = self.f.service
        plan_id = self.plan_id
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
        self.f.store.write(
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

        sock = bound_ephemeral_socket()
        self.addCleanup(sock.close)
        config = Config(self.f.directory, base_url=f"http://127.0.0.1:{sock.getsockname()[1]}")
        token_path = config.data_dir / "service-token"
        token_path.write_text(SYNTHETIC_TOKEN)
        token_path.chmod(0o600)
        app = build_app(config)
        self.addCleanup(app.state.close)

        async def verify_clients():
            async with running_service(app, sock):
                headers = {"Authorization": f"Bearer {SYNTHETIC_TOKEN}"}
                for mode in ("auto", "legacy"):
                    with self.subTest(mode=mode):
                        async with httpx2.AsyncClient(headers=headers, timeout=30.0) as http_client:
                            async with Client(
                                streamable_http_client(config.base_url + "/mcp", http_client=http_client),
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
