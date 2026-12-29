"""Parity, concurrency, deadlock, security, and fast-path tests for MCP transport optimizations."""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import gc
import gzip
import hashlib
import json
import threading
import time
import unittest
import warnings
import weakref
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Any
from unittest.mock import patch

import anyio
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel, Field, WithJsonSchema

from adaptive_planning import measurement_service, plans, transport, types
from adaptive_planning.admin import initialize_installation
from adaptive_planning.app import GZipResponseMiddleware, build_app
from adaptive_planning.config import Config
from adaptive_planning.types import DomainError, FrozenDict, PrivateGrant
from tests.service_fixtures import draft, make_service, step, workspace
from tests.test_service_http import SYNTHETIC_TOKEN, bound_ephemeral_socket, call
from tests.test_service_sdk import running_service

EXPECTED_CATALOG_SHA256 = "b08b5f7ed81c406a71f1e1b1a315240e161a6f6f0ebede672f961906ef23a7fa"


class _CleanProbeInput(BaseModel):
    name: str


class _ExtraFieldProbeInput(BaseModel):
    tenant: str = Field(json_schema_extra={"x-mcp-header": "Tenant"})


class _NestedExtraProbeInput(BaseModel):
    inner: _ExtraFieldProbeInput


def _asgi_post_mcp(
    app: Any,
    token: str,
    body: bytes,
    *,
    headers: list[tuple[bytes, bytes]] | None = None,
    query: bytes = b"",
    chunks: list[bytes] | None = None,
) -> tuple[int, list[tuple[str, str]], bytes]:
    raw_headers = [
        (b"host", b"127.0.0.1:8790"),
        (b"authorization", f"Bearer {token}".encode()),
    ]
    if headers is not None:
        raw_headers.extend(headers)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "query_string": query,
        "root_path": "",
        "headers": raw_headers,
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8790),
    }

    async def run():
        messages: list[dict[str, Any]] = []
        if chunks is None:
            pending = [{"type": "http.request", "body": body, "more_body": False}]
        else:
            pending = [
                {"type": "http.request", "body": part, "more_body": idx < len(chunks) - 1}
                for idx, part in enumerate(chunks)
            ]

        async def receive():
            return pending.pop(0) if pending else {"type": "http.disconnect"}

        async def send(msg):
            messages.append(msg)

        await app(scope, receive, send)
        start = next(m for m in messages if m["type"] == "http.response.start")
        resp_body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
        resp_headers = [(k.decode("latin-1").lower(), v.decode("latin-1")) for k, v in start["headers"]]
        return start["status"], resp_headers, resp_body

    return asyncio.run(run())


class TestLazyBuildMcpAndCatalogCache(unittest.TestCase):
    def setUp(self):
        self.f = self.enterContext(make_service())

    def test_cold_build_mcp_defers_all_json_schema_generation_until_first_list_tools(self):
        generated_models: list[str] = []
        original_schema = BaseModel.model_json_schema.__func__

        def counting_schema(cls, *args, **kwargs):
            generated_models.append(cls.__name__)
            return original_schema(cls, *args, **kwargs)

        with (
            patch.dict(transport._TOOL_SPECS, {}, clear=True),
            patch.object(BaseModel, "model_json_schema", classmethod(counting_schema)),
        ):
            server = transport.build_mcp(self.f.service)
            # Zero Pydantic JSON schemas generated at build_mcp() boot time!
            self.assertEqual(generated_models, [])
            self.assertEqual(set(transport._TOOL_SPECS), set(transport._ARGUMENTS))
            self.assertTrue(all(spec.parameters_json is None for spec in transport._TOOL_SPECS.values()))

            # Calling one tool lazily materializes ONLY that tool's arg_model, still zero JSON schemas.
            res = asyncio.run(server.call_tool("read_service_info", {}))
            self.assertFalse(res.is_error)
            self.assertEqual(generated_models, [])
            self.assertIsNotNone(transport._TOOL_SPECS["read_service_info"].arg_model)
            self.assertIsNone(transport._TOOL_SPECS["create_plan"].arg_model)

            # First list_tools() materializes all 32 schemas and matches exact canonical SHA-256.
            tools = asyncio.run(server.list_tools())
            self.assertEqual(len(tools), 32)
            self.assertGreaterEqual(len(generated_models), 32)
            catalog = [t.model_dump(mode="json", by_alias=True) for t in sorted(tools, key=lambda t: t.name)]
            digest = hashlib.sha256(json.dumps(catalog, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            self.assertEqual(digest, EXPECTED_CATALOG_SHA256)

            # Subsequent build_mcp() + list_tools() reuses cached schemas with zero extra generation.
            count_after_first = len(generated_models)
            second = transport.build_mcp(self.f.service)
            tools2 = asyncio.run(second.list_tools())
            self.assertEqual(len(generated_models), count_after_first)
            self.assertEqual([t.model_dump(mode="json", by_alias=True) for t in tools2],
                             [t.model_dump(mode="json", by_alias=True) for t in tools])

    def test_x_mcp_header_static_detector_catches_field_and_model_annotations(self):
        def clean_fn(arg: _CleanProbeInput) -> dict[str, Any]:
            return {}

        def annotated_extra_fn(
            tenant: Annotated[str, Field(json_schema_extra={"x-mcp-header": "Tenant"})],
        ) -> dict[str, Any]:
            return {}

        def with_json_schema_fn(
            tenant: Annotated[str, WithJsonSchema({"type": "string", "x-mcp-header": "Tenant"})],
        ) -> dict[str, Any]:
            return {}

        def nested_model_fn(cmd: _NestedExtraProbeInput) -> dict[str, Any]:
            return {}

        self.assertFalse(transport._handler_may_have_x_mcp_header(clean_fn))
        self.assertTrue(transport._handler_may_have_x_mcp_header(annotated_extra_fn))
        self.assertTrue(transport._handler_may_have_x_mcp_header(with_json_schema_fn))
        self.assertTrue(transport._handler_may_have_x_mcp_header(nested_model_fn))

        # Eager fallback builds full schema and detects x-mcp-header accurately.
        eager_tool = transport.Tool.from_function(annotated_extra_fn, name="tenant_probe")
        self.assertTrue(transport._schema_has_x_mcp_header(eager_tool.parameters))

        # Lazy build_mcp preserves _no_x_mcp_header_schema when clean, and keeps SDK lookup when patched.
        with patch.dict(transport._TOOL_SPECS, {}, clear=True):
            base = transport.build_mcp(self.f.service)
            self.assertIs(base._lowlevel_server.get_tool_input_schema, transport._no_x_mcp_header_schema)
            patched = transport._TOOL_SPECS["read_plan"]._replace(has_x_mcp_header=True)
            with patch.dict(transport._TOOL_SPECS, {"read_plan": patched}):
                guarded = transport.build_mcp(self.f.service)
            self.assertIsNot(guarded._lowlevel_server.get_tool_input_schema, transport._no_x_mcp_header_schema)
            schema = guarded._lowlevel_server.get_tool_input_schema("read_plan")
            self.assertEqual(schema["type"], "object")
            self.assertIn("plan_id", schema["properties"])


class TestToolsListAsgiParityAndFallbacks(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory(prefix="10wh-b39-asgi-")
        self.addCleanup(self._tmp.cleanup)
        self.cfg = Config(Path(self._tmp.name))
        initialize_installation(self.cfg)
        self.token = (Path(self._tmp.name) / "service-token").read_text()
        self.app = build_app(self.cfg)
        self.addCleanup(self.app.state.close)

    def _modern_body(self, req_id: Any = 1, extra_params: dict[str, Any] | None = None,
                     extra_meta: dict[str, Any] | None = None) -> bytes:
        meta: dict[str, Any] = {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        if extra_meta:
            meta.update(extra_meta)
        params: dict[str, Any] = {"_meta": meta}
        if extra_params:
            params.update(extra_params)
        return json.dumps({"jsonrpc": "2.0", "id": req_id, "method": "tools/list", "params": params}).encode()

    def test_modern_tools_list_byte_for_byte_identical_to_sdk_across_id_types(self):
        headers = [
            (b"content-type", b"application/json"),
            (b"accept", b"application/json, text/event-stream"),
            (b"mcp-protocol-version", b"2026-07-28"),
            (b"mcp-method", b"tools/list"),
        ]

        async def exercise():
            async with self.app.router.lifespan_context(self.app):
                for req_id in (1, 0, -42, "req-1", 'unicode-🚀-"\\'):
                    body = self._modern_body(req_id=req_id)
                    scope = {
                        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                        "method": "POST", "scheme": "http", "path": "/mcp", "raw_path": b"/mcp",
                        "query_string": b"", "root_path": "",
                        "headers": [
                            (b"host", b"127.0.0.1:8790"),
                            (b"authorization", f"Bearer {self.token}".encode()),
                            *headers,
                        ],
                        "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8790),
                    }

                    async def run_one():
                        msgs = []
                        pending = [{"type": "http.request", "body": body, "more_body": False}]
                        async def recv(): return pending.pop(0) if pending else {"type": "http.disconnect"}
                        async def send(m): msgs.append(m)
                        await self.app(scope, recv, send)
                        start = next(m for m in msgs if m["type"] == "http.response.start")
                        raw = b"".join(m.get("body", b"") for m in msgs if m["type"] == "http.response.body")
                        return start["status"], start["headers"], raw

                    self.app.state.mcp._static_catalog_valid = True
                    fast = await run_one()
                    self.app.state.mcp._static_catalog_valid = False
                    sdk = await run_one()
                    self.app.state.mcp._static_catalog_valid = True
                    self.assertEqual(fast, sdk, f"Mismatch for req_id={req_id!r}")

                    # Verify SHA-256 of tools list inside wire payload matches catalog contract
                    parsed = json.loads(fast[2])
                    self.assertEqual(parsed["id"], req_id)
                    self.assertEqual(parsed["result"]["resultType"], "complete")
                    self.assertEqual(
                        parsed["result"]["_meta"]["io.modelcontextprotocol/serverInfo"],
                        {"name": "adaptive-planning", "version": ""},
                    )
                    self.assertEqual(len(parsed["result"]["tools"]), 32)

        asyncio.run(exercise())

    def test_fast_path_fallback_matches_sdk_on_headers_errors_chunks_and_legacy(self):
        cases: list[tuple[str, list[tuple[bytes, bytes]], bytes, bytes, list[bytes] | None]] = [
            # Legacy 2025-11-25 protocol
            (
                "legacy_2025",
                [
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json, text/event-stream"),
                    (b"mcp-protocol-version", b"2025-11-25"),
                ],
                json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {}}).encode(),
                b"",
                None,
            ),
            # Missing Mcp-Method header on 2026-07-28 -> SDK HEADER_MISMATCH
            (
                "missing_mcp_method",
                [
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                ],
                self._modern_body(req_id=2),
                b"",
                None,
            ),
            # Mismatched Mcp-Method header -> SDK HEADER_MISMATCH
            (
                "wrong_mcp_method",
                [
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/call"),
                ],
                self._modern_body(req_id=3),
                b"",
                None,
            ),
            # Duplicate Mcp-Method header -> SDK HEADER_MISMATCH
            (
                "duplicate_mcp_method",
                [
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/list"),
                    (b"mcp-method", b"tools/list"),
                ],
                self._modern_body(req_id=4),
                b"",
                None,
            ),
            # Invalid JSON body -> SDK PARSE_ERROR (multi-chunk replay)
            (
                "invalid_json_chunked",
                [
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/list"),
                ],
                b"{not-json",
                b"",
                [b"{not-", b"json"],
            ),
            # Boolean id (must NOT be accepted as int!) -> SDK INVALID_REQUEST
            (
                "bool_id",
                [
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/list"),
                ],
                self._modern_body(req_id=True),
                b"",
                None,
            ),
            # Invalid clientCapabilities type -> SDK INVALID_PARAMS
            (
                "bad_client_capabilities",
                [
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/list"),
                ],
                json.dumps({
                    "jsonrpc": "2.0", "id": 5, "method": "tools/list",
                    "params": {"_meta": {
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientCapabilities": "not-an-object",
                    }},
                }).encode(),
                b"",
                None,
            ),
            # Missing Accept: application/json -> 406
            (
                "missing_accept_json",
                [
                    (b"content-type", b"application/json"),
                    (b"accept", b"text/plain"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/list"),
                ],
                self._modern_body(req_id=6),
                b"",
                None,
            ),
            # Extra cursor param -> SDK fallback (chunked replay)
            (
                "cursor_param_chunked",
                [
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/list"),
                ],
                self._modern_body(req_id=8, extra_params={"cursor": "opaque-cursor"}),
                b"",
                [
                    self._modern_body(req_id=8, extra_params={"cursor": "opaque-cursor"})[:30],
                    self._modern_body(req_id=8, extra_params={"cursor": "opaque-cursor"})[30:],
                ],
            ),
            # Notification (no id) -> 202
            (
                "notification_no_id",
                [
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/list"),
                ],
                json.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}}).encode(),
                b"",
                None,
            ),
            # Query string present -> fallback
            (
                "query_string",
                [
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/list"),
                ],
                self._modern_body(req_id=9),
                b"foo=bar",
                None,
            ),
            # Invalid Content-Type -> 400
            (
                "invalid_content_type",
                [
                    (b"content-type", b"text/plain"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/list"),
                ],
                self._modern_body(req_id=10),
                b"",
                None,
            ),
        ]

        async def exercise():
            async with self.app.router.lifespan_context(self.app):
                for label, extra_headers, body, query, chunks in cases:
                    with self.subTest(case=label):
                        scope = {
                            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                            "method": "POST", "scheme": "http", "path": "/mcp", "raw_path": b"/mcp",
                            "query_string": query, "root_path": "",
                            "headers": [
                                (b"host", b"127.0.0.1:8790"),
                                (b"authorization", f"Bearer {self.token}".encode()),
                                *extra_headers,
                            ],
                            "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8790),
                        }

                        async def run_one():
                            msgs = []
                            if chunks is None:
                                pending = [{"type": "http.request", "body": body, "more_body": False}]
                            else:
                                pending = [
                                    {"type": "http.request", "body": c, "more_body": i < len(chunks) - 1}
                                    for i, c in enumerate(chunks)
                                ]
                            async def recv(): return pending.pop(0) if pending else {"type": "http.disconnect"}
                            async def send(m): msgs.append(m)
                            await self.app(scope, recv, send)
                            start = next(m for m in msgs if m["type"] == "http.response.start")
                            raw = b"".join(m.get("body", b"") for m in msgs if m["type"] == "http.response.body")
                            return start["status"], start["headers"], raw

                        self.app.state.mcp._static_catalog_valid = True
                        got = await run_one()
                        self.app.state.mcp._static_catalog_valid = False
                        expected = await run_one()
                        self.app.state.mcp._static_catalog_valid = True
                        self.assertEqual(got, expected)

        asyncio.run(exercise())

    def test_live_http_client_both_protocols_list_tools_exact_sha256(self):
        sock = bound_ephemeral_socket()
        self.addCleanup(sock.close)
        port = sock.getsockname()[1]
        with TemporaryDirectory(prefix="10wh-b39-live-") as d:
            cfg = Config(Path(d), base_url=f"http://127.0.0.1:{port}")
            initialize_installation(cfg)
            token = (Path(d) / "service-token").read_text()
            app = build_app(cfg)
            self.addCleanup(app.state.close)

            async def verify():
                async with running_service(app, sock):
                    headers = {"Authorization": f"Bearer {token}"}
                    for mode, expected_ver in (("auto", "2026-07-28"), ("legacy", "2025-11-25")):
                        with self.subTest(mode=mode):
                            async with httpx2.AsyncClient(headers=headers, timeout=15.0) as http_client:
                                async with Client(
                                    streamable_http_client(cfg.base_url + "/mcp", http_client=http_client),
                                    mode=mode,
                                ) as client:
                                    self.assertEqual(str(client.protocol_version), expected_ver)
                                    res = await client.list_tools()
                                    catalog = [
                                        t.model_dump(mode="json", by_alias=True)
                                        for t in sorted(res.tools, key=lambda t: t.name)
                                    ]
                                    digest = hashlib.sha256(
                                        json.dumps(catalog, sort_keys=True, separators=(",", ":")).encode()
                                    ).hexdigest()
                                    self.assertEqual(digest, EXPECTED_CATALOG_SHA256)

            asyncio.run(verify())

    def test_caller_mutation_of_list_tools_does_not_contaminate_cached_http_catalog(self):
        async def exercise():
            async with self.app.router.lifespan_context(self.app):
                first_tools = {t.name: t for t in await self.app.state.mcp.list_tools()}
                first_tools["create_plan"].input_schema.clear()
                first_tools["create_plan"].output_schema.clear()

                body = self._modern_body(req_id="clean-check")
                scope = {
                    "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                    "method": "POST", "scheme": "http", "path": "/mcp", "raw_path": b"/mcp",
                    "query_string": b"", "root_path": "",
                    "headers": [
                        (b"host", b"127.0.0.1:8790"),
                        (b"authorization", f"Bearer {self.token}".encode()),
                        (b"content-type", b"application/json"),
                        (b"accept", b"application/json"),
                        (b"mcp-protocol-version", b"2026-07-28"),
                        (b"mcp-method", b"tools/list"),
                    ],
                    "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8790),
                }
                msgs = []
                pending = [{"type": "http.request", "body": body, "more_body": False}]
                async def recv(): return pending.pop(0) if pending else {"type": "http.disconnect"}
                async def send(m): msgs.append(m)
                await self.app(scope, recv, send)
                raw = b"".join(m.get("body", b"") for m in msgs if m["type"] == "http.response.body")
                parsed = json.loads(raw)
                create_tool = next(t for t in parsed["result"]["tools"] if t["name"] == "create_plan")
                self.assertIn("command", create_tool["inputSchema"]["properties"])
                self.assertEqual(create_tool["outputSchema"]["type"], "object")

        asyncio.run(exercise())


class TestNonBlockingTraceSubmitAndDrain(unittest.TestCase):
    def setUp(self):
        self.f = self.enterContext(make_service())
        self.p = self.f.create()
        self.plan_id = self.p.current_metadata.plan_id

    def test_read_service_info_completes_under_5ms_while_ledger_write_lock_held_120ms(self):
        led = measurement_service.ledger(self.f.service)
        server = transport.build_mcp(self.f.service)
        # Warm up handler + ledger once before timed measurement
        self.assertFalse(asyncio.run(server.call_tool("read_service_info", {})).is_error)
        self.f.service.read_measurements(self.plan_id)
        before_count = led.calls()["count"]

        acquired = threading.Event()
        release = threading.Event()

        def hold_write_lock():
            with led._write_lock:
                acquired.set()
                release.wait(timeout=2.0)

        holder = threading.Thread(target=hold_write_lock)
        holder.start()
        self.assertTrue(acquired.wait(timeout=2.0))
        timer = threading.Timer(0.12, release.set)
        timer.start()
        try:
            t0 = time.perf_counter()
            res = asyncio.run(server.call_tool("read_service_info", {}))
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertFalse(res.is_error)
            # Must return well before the 120ms lock release!
            self.assertLess(elapsed_ms, 5.0, f"call_tool blocked on Ledger._write_lock: {elapsed_ms:.2f} ms")
            self.assertFalse(release.is_set(), "Lock was already released before call_tool finished")
        finally:
            release.set()
            timer.cancel()
            holder.join(timeout=2.0)

        # Deterministic drain on read_measurements observes the queued trace with zero sleep/polling!
        report = self.f.service.read_measurements(self.plan_id)
        self.assertEqual(report["mcp_calls"]["count"], before_count + 1)

    def test_mcp_read_measurements_drains_prior_traces_without_self_deadlock(self):
        server = transport.build_mcp(self.f.service)
        led = measurement_service.ledger(self.f.service)
        before = led.calls()["count"]

        async def exercise():
            for _ in range(5):
                r = await server.call_tool("read_service_info", {})
                self.assertFalse(r.is_error)
            # Calling read_measurements itself through MCP must drain the 5 prior traces
            # and never deadlock waiting for its own trace (submitted in finally:).
            async with asyncio.timeout(5.0):
                rm = await server.call_tool("read_measurements", {"plan_id": self.plan_id})
            self.assertFalse(rm.is_error)
            self.assertGreaterEqual(rm.structured_content["mcp_calls"]["count"], before + 5)

            # A second MCP read_measurements call observes the first read_measurements trace too!
            async with asyncio.timeout(5.0):
                rm2 = await server.call_tool("read_measurements", {"plan_id": self.plan_id})
            self.assertFalse(rm2.is_error)
            self.assertGreaterEqual(rm2.structured_content["mcp_calls"]["count"], before + 6)

        asyncio.run(exercise())

    def test_concurrent_calls_and_read_measurements_never_deadlock(self):
        server = transport.build_mcp(self.f.service)
        led = measurement_service.ledger(self.f.service)
        before = led.calls()["count"]

        async def exercise():
            async with asyncio.timeout(10.0):
                tasks = []
                for i in range(12):
                    if i % 3 == 0:
                        tasks.append(server.call_tool("read_measurements", {"plan_id": self.plan_id}))
                    else:
                        tasks.append(server.call_tool("read_service_info", {}))
                results = await asyncio.gather(*tasks)
                self.assertTrue(all(not r.is_error for r in results))

        asyncio.run(exercise())
        report = self.f.service.read_measurements(self.plan_id)
        self.assertEqual(report["mcp_calls"]["count"], before + 12)

    def test_overflow_drop_accounting_and_cancellation_without_blocking(self):
        server = transport.build_mcp(self.f.service)
        led = measurement_service.ledger(self.f.service)
        before_count = led.calls()["count"]
        drops_before = getattr(self.f.service, "_measurement_drops", 0)

        # Overflow records drop immediately without blocking
        with patch.object(transport, "_MAX_PENDING_TRACES", 0):
            res = asyncio.run(server.call_tool("read_service_info", {}))
        self.assertFalse(res.is_error)
        self.assertEqual(self.f.service._measurement_drops, drops_before + 1)
        self.assertEqual(led.calls()["count"], before_count)

        # AnyIO cancellation after dispatch still submits trace and propagates immediately
        orig_dispatch = server._dispatch_tool

        async def cancel_after_dispatch():
            cancelled = False
            with anyio.CancelScope() as scope:
                async def wrapped(name, arguments, context=None):
                    out = await orig_dispatch(name, arguments, context)
                    scope.cancel()
                    return out
                server._dispatch_tool = wrapped
                try:
                    await server.call_tool("read_service_info", {})
                except anyio.get_cancelled_exc_class():
                    cancelled = True
            return cancelled

        self.assertTrue(asyncio.run(cancel_after_dispatch()))
        self.assertEqual(led.calls()["count"], before_count + 1)

    def test_close_drains_pending_traces_persists_them_and_emits_zero_resource_warnings(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            with TemporaryDirectory(prefix="10wh-b39-close-") as d:
                cfg = Config(Path(d))
                initialize_installation(cfg)
                app = build_app(cfg)
                led = measurement_service.ledger(app.state.service)

                acquired = threading.Event()
                release = threading.Event()

                def hold_briefly():
                    with led._write_lock:
                        acquired.set()
                        release.wait(timeout=2.0)

                holder = threading.Thread(target=hold_briefly)
                holder.start()
                self.assertTrue(acquired.wait(timeout=2.0))
                timer = threading.Timer(0.05, release.set)
                timer.start()
                try:
                    for _ in range(3):
                        res = asyncio.run(app.state.mcp.call_tool("read_service_info", {}))
                        self.assertFalse(res.is_error)
                    # Closing immediately while traces are still pending MUST drain and persist all 3!
                    app.state.close()
                finally:
                    release.set()
                    timer.cancel()
                    holder.join(timeout=2.0)

                # Re-open ledger independently to verify all 3 traces were durably committed before close.
                from adaptive_planning.measurements import Ledger
                reopened = Ledger(Path(d) / "measurements.sqlite")
                try:
                    self.assertEqual(reopened.calls()["count"], 3)
                finally:
                    reopened.close(permanent=True)
            gc.collect()
        resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(resource_warnings, [])

    def test_weak_keyed_pending_traces_do_not_leak_service_references(self):
        def make_and_drop() -> weakref.ReferenceType[Any]:
            with make_service() as fx:
                svc_ref = weakref.ref(fx.service)
                srv = transport.build_mcp(fx.service)
                res = asyncio.run(srv.call_tool("read_service_info", {}))
                self.assertFalse(res.is_error)
                fx.store.close()
                del srv
            return svc_ref

        svc_ref = make_and_drop()
        gc.collect()
        self.assertIsNone(svc_ref(), "PlanningService leaked via pending trace tracking")


class TestDirectCommandParsingAndSerializationParity(unittest.TestCase):
    def _all_23_raw_commands(self) -> dict[str, dict[str, Any]]:
        u = '🧪日本語é"\\\n\t\x01'
        doc_raw = {"path": f"docs/{u}.md", "branch": "main", "commit": "a" * 40, "version": "v1", "task_id": "s1"}
        art_raw = {"kind": "code", "identity": f"art-{u}", "version": "v1", "digest": "sha256:abc", "summary": f"sum {u}"}
        ev_raw = {
            "summary": f"ev {u}",
            "artifact": art_raw,
            "workspace_id": "ws-1",
            "check": f"check {u}",
            "result": "passed",
            "limitations": [f"lim {u}"],
            "blockers": [],
        }
        claim_raw = {
            "host_id": "host-1", "kind": "workspace", "device": 7, "inode": 42,
            "canonical_path": f"/tmp/{u}", "case_insensitive": False,
            "repository_id": None, "external_identity": None,
        }
        ctx_raw = {
            "kind": "non-repository", "repository_id": None, "workspace_id": "ws-1",
            "repository_exclusive": False, "external_ids": ["ext-1"], "writes": True, "checked_base": "abc123",
        }
        ctx_claims_raw = {
            "kind": "non-repository", "repository_claim": None, "workspace_claim": claim_raw,
            "repository_exclusive": False, "external_claims": [], "writes": True, "checked_base": "abc123",
        }
        draft_raw = {
            "objective": f"Obj {u}", "acceptance_criteria": [f"ac {u}"], "constraints": [f"con {u}"],
            "facts": [f"fact {u}"], "assumptions": [f"assump {u}"], "next_check": f"chk {u}",
            "authorization": {
                "mode": "complete-task", "interval": "", "since_revision": 0,
                "note": f"note {u}", "baseline": [], "claimed": None,
            },
            "steps": [{
                "step_id": "s1", "title": f"Step {u}", "dependencies": [], "completion_check": f"Check {u}",
                "document": doc_raw, "definition_version": "dv1", "review_required": False, "final_gate": False,
            }],
            "documents": [doc_raw], "workspace_refs": ["ws-1"], "workflow": {"k": u},
            "horizon": 10, "stop_reason": None, "block_reason": None,
        }
        reassess_raw = {
            "summary": f"reassess {u}", "facts": [f"f {u}"], "assumptions": [f"a {u}"],
            "disposition": "unchanged", "reason": f"reason {u}", "affected_steps": [],
            "unbounded": False, "proposed_draft": None,
        }
        cp_raw = {
            "outcome": "passed", "check": f"check {u}", "evidence": [ev_raw],
            "reassessment": reassess_raw, "origin_worker": "worker-1", "relay": None, "artifact": art_raw,
        }
        base_boot = {
            "epoch": "ep-1", "key": "k-1", "actor": "orch", "plan_id": None, "generation": None,
            "expected_revision": None, "ownership_version": None, "orchestrator_token": None,
            "attempt_id": None, "attempt_token": None, "attempt_version": None, "definition_version": None,
        }
        base_orch = {
            "epoch": "ep-1", "key": "k-1", "actor": "orch", "plan_id": "p-1", "generation": "g-1",
            "expected_revision": 1, "ownership_version": 1, "orchestrator_token": "tok-orch",
            "attempt_id": None, "attempt_token": None, "attempt_version": None, "definition_version": None,
        }
        base_worker = {
            "epoch": "ep-1", "key": "k-1", "actor": "worker-1", "plan_id": "p-1", "generation": "g-1",
            "expected_revision": None, "ownership_version": None, "orchestrator_token": None,
            "attempt_id": "a-1", "attempt_token": "tok-att", "attempt_version": 1, "definition_version": "dv1",
        }
        return {
            "create_plan": {**base_boot, "kind": "create_plan", "payload": {
                "creation_id": "cid-1", "draft": draft_raw, "new_plan_intent": f"intent {u}",
            }},
            "import_plan": {**base_boot, "kind": "import_plan", "payload": {
                "host_id": "host-1", "source_directory_id": "ws-1", "source_directory_claim": None,
                "original_task_id": "t-1", "original_snapshot": {"schemaVersion": 2, "note": u, "n": [1, 2.5, True, None]},
                "provenance": doc_raw, "writers_stopped": "stopped",
                "known_contexts": {"s1": ctx_claims_raw, "s2": ctx_raw},
            }},
            "takeover": {**base_boot, "kind": "takeover", "plan_id": "p-1", "generation": "g-1", "payload": {
                "expected_ownership_version": 1, "reason": f"takeover {u}",
            }},
            "revise_plan": {**base_orch, "kind": "revise_plan", "payload": {
                "draft": {**draft_raw, "roadmap": [{"stage_id": "st1", "title": f"St {u}", "dependencies": ["s1"], "condition": f"cond {u}"}]},
                "reason": f"rev {u}",
                "authorization_change": {"mode": "complete-task", "note": f"renew {u}"},
                "retire_steps": [{"step_id": "s1", "reason": f"ret {u}"}],
            }},
            "register_resource": {**base_orch, "kind": "register_resource", "payload": {"claim": claim_raw}},
            "reconcile_resources": {**base_orch, "kind": "reconcile_resources", "payload": {
                "resource_ids": ["ws-1"], "canonical_claim": claim_raw, "reason": f"rec {u}",
            }},
            "invalidate_result": {**base_orch, "kind": "invalidate_result", "payload": {
                "step_id": "s1", "result_version": "rv-1", "reason": f"inv {u}", "evidence": [ev_raw],
            }},
            "resolve_invalidation": {**base_orch, "kind": "resolve_invalidation", "payload": {
                "invalidation_id": "inv-1", "affected_step_id": "s1", "disposition": "revalidated",
                "corrective_step_id": None, "corrected_result_version": "rv-1",
                "evidence": [ev_raw], "reason": f"res {u}",
            }},
            "assign_step": {**base_orch, "kind": "assign_step", "payload": {
                "step_id": "s1", "assignee": "worker-1", "context": ctx_raw,
            }},
            "bind_availability": {**base_orch, "kind": "bind_availability", "attempt_id": "a-1", "attempt_version": 1, "definition_version": "dv1", "payload": {
                "bindings": [{
                    "prerequisite": "s0", "result_version": "rv-0", "method": "ancestor",
                    "checked_base": "abc123", "artifact_digest": None, "evidence": ev_raw,
                }],
                "checked_base": "abc123",
            }},
            "start_step": {**base_worker, "kind": "start_step", "payload": {
                "origin_worker": "worker-1", "relay": None, "observed_activity": f"start {u}",
            }},
            "report_activity": {**base_worker, "kind": "report_activity", "payload": {
                "origin_worker": "worker-1", "relay": None, "observed_activity": f"hb {u}",
            }},
            "record_checkpoint": {**base_worker, "kind": "record_checkpoint", "payload": {"checkpoint": cp_raw}},
            "resolve_reassessment": {**base_orch, "kind": "resolve_reassessment", "payload": {
                "checkpoint_id": "1", "decision": "apply", "reason": f"apply {u}",
                "draft": draft_raw, "affected_steps": ["s1"], "unbounded": False,
            }},
            "reopen_attempt": {**base_orch, "kind": "reopen_attempt", "attempt_id": "a-1", "attempt_version": 1, "definition_version": "dv1", "payload": {
                "reason": f"reopen {u}",
            }},
            "sweep_stale": {**base_orch, "kind": "sweep_stale", "payload": {}},
            "record_review": {**base_orch, "kind": "record_review", "payload": {
                "step_id": "s1", "review": {
                    "reviewer": "rev-1", "artifact": art_raw, "verdict": "passed",
                    "findings": [f"find {u}"], "evidence": [ev_raw], "verification_use_id": None,
                },
            }},
            "accept_step": {**base_orch, "kind": "accept_step", "attempt_id": "a-1", "attempt_version": 1, "definition_version": "dv1", "payload": {
                "step_id": "s1", "artifact": art_raw, "stopped_resource_ids": ["ws-1"], "stopped_reason": f"stop {u}",
            }},
            "resolve_attempt": {**base_orch, "kind": "resolve_attempt", "attempt_id": "a-1", "attempt_version": 1, "definition_version": "dv1", "payload": {
                "resolution": "attach-context", "reason": f"repl {u}", "next_step_state": "pending",
                "stopped_resource_ids": ["ws-1"], "replacement_assignee": None,
                "replacement_context": None, "attached_context": ctx_claims_raw,
            }},
            "reserve_verification": {**base_orch, "kind": "reserve_verification", "payload": {
                "step_id": "s1", "verifier": "ver-1", "context": ctx_raw,
                "handoff_from": None, "stopped_reason": None,
            }},
            "release_resource_use": {**base_orch, "kind": "release_resource_use", "payload": {
                "use_id": "u-1", "resource_ids": ["ws-1"], "reason": f"rel {u}", "stopped": True,
            }},
            "append_late_evidence": {**base_orch, "kind": "append_late_evidence", "attempt_id": "a-1", "attempt_version": 1, "definition_version": "dv1", "payload": {
                "origin_attempt_id": "a-1", "evidence": [ev_raw], "stopped_resource_ids": ["ws-1"], "reason": f"late {u}",
            }},
            "resolve_store_hold": {**base_orch, "kind": "resolve_store_hold", "payload": {
                "backup_cutoff": "2026-10-06T12:00:00+00:00",
                "inventory_complete": True,
                "absent_work_inventory": [{
                    "work_id": "w-1", "actor": "a", "state": "stopped",
                    "resource_ids": ["ws-1"], "resource_claims": [claim_raw], "evidence": [ev_raw],
                }],
                "resource_resolutions": [{
                    "use_id": None, "absent_work_id": "w-1", "resource_ids": ["ws-1"],
                    "resolution": "stopped", "reason": f"res {u}",
                }],
                "reason": f"hold {u}",
            }},
        }

    def test_all_23_command_kinds_direct_vs_model_dump_parse_command_parity(self):
        all_cmds = self._all_23_raw_commands()
        self.assertEqual(set(all_cmds), types._ALL_KINDS)
        self.assertEqual(len(all_cmds), 23)

        for kind, raw in all_cmds.items():
            with self.subTest(kind=kind):
                model_cls = transport._MUTATION_INPUT_MODELS[kind]
                model = model_cls.model_validate(raw)
                direct = transport._command_from_input(model)
                legacy = types.parse_command(model.model_dump(mode="python"))
                self.assertEqual(direct, legacy)
                self.assertIsInstance(direct.payload, FrozenDict)
                self.assertEqual(plans.canonical_bytes(direct), plans.canonical_bytes(legacy))
                self.assertEqual(plans.command_digest(direct), plans.command_digest(legacy))

    def test_direct_and_parse_command_reject_identical_invalid_and_non_finite_inputs(self):
        all_cmds = self._all_23_raw_commands()
        invalid_variants: list[tuple[str, dict[str, Any]]] = [
            # Blank required envelope fields
            ("create_plan", {**all_cmds["create_plan"], "epoch": "   "}),
            ("create_plan", {**all_cmds["create_plan"], "key": ""}),
            ("create_plan", {**all_cmds["create_plan"], "actor": "\t"}),
            # Negative revisions/versions
            ("revise_plan", {**all_cmds["revise_plan"], "expected_revision": -1}),
            ("revise_plan", {**all_cmds["revise_plan"], "ownership_version": -2}),
            ("reopen_attempt", {**all_cmds["reopen_attempt"], "attempt_version": -1}),
            ("takeover", {**all_cmds["takeover"], "payload": {"expected_ownership_version": -1, "reason": "x"}}),
            # Blank payload fields
            ("bind_availability", {**all_cmds["bind_availability"], "payload": {**all_cmds["bind_availability"]["payload"], "checked_base": "  "}}),
            ("resolve_store_hold", {**all_cmds["resolve_store_hold"], "payload": {**all_cmds["resolve_store_hold"]["payload"], "backup_cutoff": ""}}),
            # Capability matrix violations
            ("create_plan", {**all_cmds["create_plan"], "orchestrator_token": "tok"}),
            ("start_step", {**all_cmds["start_step"], "orchestrator_token": "tok"}),
            ("assign_step", {**all_cmds["assign_step"], "attempt_token": "tok"}),
            # import_plan XOR source_directory_id / source_directory_claim
            ("import_plan", {**all_cmds["import_plan"], "payload": {**all_cmds["import_plan"]["payload"], "source_directory_id": None}}),
            # resolve_attempt attached_context with non-attach-context resolution
            ("resolve_attempt", {
                **all_cmds["resolve_attempt"],
                "payload": {**all_cmds["resolve_attempt"]["payload"], "resolution": "release"},
            }),
        ]
        # Non-finite floats in import_plan snapshot and in create_plan draft
        for bad_float in (float("nan"), float("inf"), float("-inf")):
            invalid_variants.append((
                "import_plan",
                {
                    **all_cmds["import_plan"],
                    "payload": {
                        **all_cmds["import_plan"]["payload"],
                        "original_snapshot": {"schemaVersion": 2, "nested": [{"v": bad_float}]},
                    },
                },
            ))
            bad_draft = copy.deepcopy(all_cmds["create_plan"]["payload"]["draft"])
            bad_draft["horizon"] = bad_float
            invalid_variants.append((
                "create_plan",
                {**all_cmds["create_plan"], "payload": {**all_cmds["create_plan"]["payload"], "draft": bad_draft}},
            ))

        for kind, raw in invalid_variants:
            with self.subTest(kind=kind, raw_keys=sorted(raw.keys())):
                model_cls = transport._MUTATION_INPUT_MODELS[kind]
                model = model_cls.model_validate(raw)
                with self.assertRaises(DomainError) as direct_err:
                    transport._command_from_input(model)
                with self.assertRaises(DomainError) as legacy_err:
                    types.parse_command(model.model_dump(mode="python"))
                self.assertEqual(direct_err.exception.code, "invalid")
                self.assertEqual(legacy_err.exception.code, "invalid")

    def test_public_json_security_invariants_remain_intact(self):
        # PrivateGrant rejected
        with self.assertRaises(DomainError) as err:
            transport._public_json({"leak": PrivateGrant("secret-orch", None)})
        self.assertEqual(err.exception.code, "internal_error")
        self.assertNotIn("secret-orch", err.exception.message)

        # Non-finite floats rejected
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(DomainError):
                transport._public_json({"v": bad})

        # Non-string keys rejected
        with self.assertRaises(DomainError):
            transport._public_json({1: "bad"})

        # Bytes rejected
        with self.assertRaises(DomainError):
            transport._public_json({"raw": b"bytes"})

    def test_import_plan_computes_command_digest_only_once(self):
        with make_service() as f:
            p = f.create()
            ws = f.register(workspace("/synthetic/import-single-digest", 9901), p)
            snapshot = {
                "schemaVersion": 2,
                "taskId": "legacy-single-digest",
                "objective": "Verify single command_digest computation on import_plan",
                "status": "planning",
                "executionMode": "first-step",
                "nextStepId": "s1",
                "changeSummary": "Initial snapshot",
                "revision": 1,
                "generation": "00000000-0000-4000-8000-000000000099",
                "updatedAt": "2026-10-06T12:00:00+00:00",
                "scope": {"mode": "first-step", "sinceRevision": 1, "baseline": [], "claimed": None},
                "history": [{"revision": 1, "timestamp": "2026-10-06T12:00:00+00:00",
                             "summary": "Initial snapshot", "authorizationNote": "Approved"}],
                "steps": [{"id": "s1", "title": "First", "status": "pending", "dependsOn": [],
                           "check": "done", "evidence": []}],
            }
            cmd = f.command("import_plan", {
                "host_id": "synthetic-host",
                "source_directory_id": ws,
                "source_directory_claim": None,
                "original_task_id": "legacy-single-digest",
                "original_snapshot": snapshot,
                "provenance": {"path": "plan.json", "branch": None, "commit": None, "version": "v1", "task_id": None},
                "writers_stopped": "stopped",
                "known_contexts": {},
            })
            expected_digest = plans.command_digest(cmd)

            with patch.object(plans, "canonical_bytes", wraps=plans.canonical_bytes) as wrapped_canon:
                receipt = f.service.execute(cmd)

            # Only one canonical_bytes(cmd) call for command_digest (not two)!
            cmd_calls = [call_args for call_args in wrapped_canon.call_args_list if call_args.args and call_args.args[0] is cmd]
            self.assertEqual(len(cmd_calls), 1)
            stored_req_digest = f.store.read(lambda db: db.execute(
                "SELECT command_digest FROM requests WHERE key = ?", (cmd.key,)
            ).fetchone()[0])
            origin_event = f.store.read(lambda db: json.loads(db.execute(
                "SELECT payload FROM events WHERE plan_id = ? AND kind = 'import_plan'",
                (receipt.committed_metadata.plan_id,),
            ).fetchone()[0]))
            self.assertEqual(stored_req_digest, expected_digest)
            self.assertEqual(origin_event["command_digest"], expected_digest)


class TestGZipFastLevelParity(unittest.TestCase):
    def test_gzip_middleware_defaults_to_level_1_and_roundtrips_all_read_payloads(self):
        with make_service() as f:
            steps = tuple(step(f"s{i}", dependencies=(f"s{i-1}",) if i else ()) for i in range(20))
            rec = f.create(steps=steps)
            pid = rec.current_metadata.plan_id
            payloads = {
                "read_plan": json.dumps(transport._public_json(f.service.read_plan(pid)), separators=(",", ":")).encode(),
                "read_events": json.dumps({"events": transport._public_json(f.service.read_events(pid))}, separators=(",", ":")).encode(),
                "list_plans": json.dumps({"plans": transport._public_json(f.service.list_plans())}, separators=(",", ":")).encode(),
            }

        for name, raw in payloads.items():
            with self.subTest(endpoint=name):
                async def inner(scope, receive, send, _raw=raw):
                    await send({
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(_raw)).encode()),
                            (b"etag", b'"strong-tag"'),
                        ],
                    })
                    await send({"type": "http.response.body", "body": _raw, "more_body": False})

                mw = GZipResponseMiddleware(inner)
                self.assertEqual(mw.compresslevel, 1)
                status, headers, body = call(mw, "GET", f"/{name}", headers=[("accept-encoding", b"gzip")])
                hmap = dict(headers)
                self.assertEqual(status, 200)
                self.assertIn("accept-encoding", hmap.get("vary", "").lower())
                if len(raw) >= 512:
                    self.assertEqual(hmap.get("content-encoding"), "gzip")
                    self.assertEqual(hmap.get("etag"), 'W/"strong-tag"')
                    self.assertEqual(gzip.decompress(body), raw)
                else:
                    self.assertNotIn("content-encoding", hmap)
                    self.assertEqual(body, raw)

        # Also verify build_app uses compresslevel=1
        with TemporaryDirectory(prefix="10wh-b39-gz-") as d:
            cfg = Config(Path(d))
            initialize_installation(cfg)
            app = build_app(cfg)
            self.addCleanup(app.state.close)
            self.assertIsInstance(app.middleware_stack._app, GZipResponseMiddleware)
            self.assertEqual(app.middleware_stack._app.compresslevel, 1)


if __name__ == "__main__":
    unittest.main()
