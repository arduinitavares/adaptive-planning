"""Parity, security, buffering, customization, and fast-path tests for MCP boot, tools/list, and GZip."""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Any
from unittest.mock import patch

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ListToolsResult
from pydantic import BaseModel, ConfigDict, Field, WithJsonSchema
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse
from starlette.routing import Route, Router

from adaptive_planning import transport
from adaptive_planning.admin import initialize_installation
from adaptive_planning.app import GZipResponseMiddleware, build_app
from adaptive_planning.config import Config
from tests.service_fixtures import make_service, step
from tests.test_service_http import bound_ephemeral_socket, call
from tests.test_service_sdk import running_service

EXPECTED_CATALOG_SHA256 = "b08b5f7ed81c406a71f1e1b1a315240e161a6f6f0ebede672f961906ef23a7fa"


class _CoreHeader(str):
    @classmethod
    def __get_pydantic_core_schema__(cls, source, handler):
        return {"type": "str", "metadata": {"pydantic_js_extra": {"x-mcp-header": "Tenant"}}}


class _HeaderMetadata:
    def __get_pydantic_json_schema__(self, schema, handler):
        return {**handler(schema), "x-mcp-header": "Tenant"}


class _HeaderProbe(BaseModel):
    tenant: Annotated[str, _HeaderMetadata()]


class _CleanProbeInput(BaseModel):
    name: str


class _ExtraFieldProbeInput(BaseModel):
    tenant: str = Field(json_schema_extra={"x-mcp-header": "Tenant"})


class _NestedExtraProbeInput(BaseModel):
    inner: _ExtraFieldProbeInput


def _modern_tools_list_body(
    req_id: Any = 1,
    *,
    extra_params: dict[str, Any] | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> bytes:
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


def _make_mcp_scope(
    headers: list[tuple[bytes, bytes]],
    *,
    path: str = "/mcp",
    query: bytes = b"",
) -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query,
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8790),
    }


async def _invoke_asgi(
    app: Any,
    scope: dict[str, Any],
    messages_in: list[dict[str, Any]],
) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
    sent: list[dict[str, Any]] = []
    idx = 0

    async def receive() -> dict[str, Any]:
        nonlocal idx
        if idx < len(messages_in):
            msg = messages_in[idx]
            idx += 1
            return msg
        return {"type": "http.disconnect"}

    async def send(msg: dict[str, Any]) -> None:
        sent.append(msg)

    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    raw = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], start["headers"], raw


class TestLazyBuildMcpAndXHeaderParity(unittest.TestCase):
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
            # Zero Pydantic JSON schemas generated at build_mcp() boot time.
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
            self.assertEqual(
                [t.model_dump(mode="json", by_alias=True) for t in tools2],
                [t.model_dump(mode="json", by_alias=True) for t in tools],
            )

    def test_core_schema_header_survives_a_cold_build(self):
        handlers = transport.registered_handlers(self.f.service)
        handlers["read_plan"].__annotations__["plan_id"] = _CoreHeader
        with patch.dict(transport._TOOL_SPECS, {}, clear=True), patch.object(
            transport, "registered_handlers", return_value=handlers
        ):
            server = transport.build_mcp(self.f.service)
            schema = server._lowlevel_server.get_tool_input_schema("read_plan")
            self.assertIsNotNone(schema)
            self.assertEqual(schema["properties"]["plan_id"]["x-mcp-header"], "Tenant")

    def test_cached_descriptions_are_local_to_the_server(self):
        servers = [transport.build_mcp(self.f.service) for _ in range(2)]
        def description(server):
            return json.loads(server._modern_tools_list_result_bytes())["tools"][0]["description"]

        for number, server in enumerate(servers):
            server._tool_manager.list_tools()[0].description = f"Server {number}"
            self.assertEqual(description(server), f"Server {number}")
        servers[0]._tool_manager.list_tools()[0].description = "Updated"
        self.assertEqual(description(servers[0]), "Updated")
        self.assertEqual(description(servers[1]), "Server 1")

    def test_cold_build_honors_custom_header_metadata(self):
        handlers = transport.registered_handlers(self.f.service)
        handlers["read_plan"].__annotations__["plan_id"] = Annotated[str, _HeaderMetadata()]
        with patch.dict(transport._TOOL_SPECS, {}, clear=True), patch.object(
            transport, "registered_handlers", return_value=handlers
        ):
            server = transport.build_mcp(self.f.service)
            schema = server._lowlevel_server.get_tool_input_schema("read_plan")
            self.assertIsNotNone(schema)
            self.assertEqual(schema["properties"]["plan_id"]["x-mcp-header"], "Tenant")
        self.assertTrue(transport._type_may_have_x_mcp_header(_HeaderProbe, set()))

    def test_x_mcp_header_static_detector_catches_annotations_models_and_field_defaults(self):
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

        def field_default_header_fn(
            tenant: str = Field(default="default-tenant", json_schema_extra={"x-mcp-header": "Tenant"}),
        ) -> dict[str, Any]:
            return {}

        self.assertFalse(transport._handler_may_have_x_mcp_header(clean_fn))
        self.assertTrue(transport._handler_may_have_x_mcp_header(annotated_extra_fn))
        self.assertTrue(transport._handler_may_have_x_mcp_header(with_json_schema_fn))
        self.assertTrue(transport._handler_may_have_x_mcp_header(nested_model_fn))
        self.assertTrue(transport._handler_may_have_x_mcp_header(field_default_header_fn))

        # Eager SDK fallback builds full schema and detects x-mcp-header on both Annotated and Field defaults.
        for fn, name in ((annotated_extra_fn, "tenant_annotated"), (field_default_header_fn, "tenant_default")):
            with self.subTest(name=name):
                tool = transport.Tool.from_function(fn, name=name)
                self.assertTrue(transport._schema_has_x_mcp_header(tool.parameters))
                self.assertEqual(tool.parameters["properties"]["tenant"]["x-mcp-header"], "Tenant")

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

        # Standalone Tool.from_function with a colliding or novel name neither reads nor pollutes _TOOL_SPECS.
        specs_before = set(transport._TOOL_SPECS)
        standalone_tool = transport.Tool.from_function(clean_fn, name="read_plan")
        self.assertIn("arg", standalone_tool.parameters["properties"])
        self.assertNotIn("plan_id", standalone_tool.parameters["properties"])
        novel_tool = transport.Tool.from_function(clean_fn, name="standalone_probe_tool")
        self.assertIn("arg", novel_tool.parameters["properties"])
        self.assertEqual(set(transport._TOOL_SPECS), specs_before)


class TestToolsListAsgiParityAndRegressions(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory(prefix="10wh-b39-asgi-")
        self.addCleanup(self._tmp.cleanup)
        self.cfg = Config(Path(self._tmp.name))
        initialize_installation(self.cfg)
        self.token = (Path(self._tmp.name) / "service-token").read_text()
        self.app = build_app(self.cfg)
        self.addCleanup(self.app.state.close)

    def _app_headers(self, extra: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
        return [
            (b"host", b"127.0.0.1:8790"),
            (b"authorization", f"Bearer {self.token}".encode()),
            *extra,
        ]

    def test_modern_tools_list_byte_for_byte_identical_to_sdk_across_id_types(self):
        extra = [
            (b"content-type", b"application/json"),
            (b"accept", b"application/json, text/event-stream"),
            (b"mcp-protocol-version", b"2026-07-28"),
            (b"mcp-method", b"tools/list"),
        ]

        async def exercise():
            async with self.app.router.lifespan_context(self.app):
                for req_id in (1, 0, -42, "req-1", 'unicode-🚀-"\\'):
                    body = _modern_tools_list_body(req_id=req_id)
                    scope = _make_mcp_scope(self._app_headers(extra))
                    msgs = [{"type": "http.request", "body": body, "more_body": False}]

                    self.app.state.mcp._static_catalog_valid = True
                    fast = await _invoke_asgi(self.app, scope, msgs)
                    self.app.state.mcp._static_catalog_valid = False
                    sdk = await _invoke_asgi(self.app, scope, msgs)
                    self.app.state.mcp._static_catalog_valid = True
                    self.assertEqual(fast, sdk, f"Mismatch for req_id={req_id!r}")

                    parsed = json.loads(fast[2])
                    self.assertEqual(parsed["id"], req_id)
                    self.assertEqual(parsed["result"]["resultType"], "complete")
                    self.assertEqual(
                        parsed["result"]["_meta"]["io.modelcontextprotocol/serverInfo"],
                        {"name": "adaptive-planning", "version": ""},
                    )
                    self.assertEqual(len(parsed["result"]["tools"]), 32)

        asyncio.run(exercise())

    def test_standalone_streamable_http_default_and_custom_dns_rebinding_protection(self):
        # P1 #1 regression: transport_security=None on default localhost host MUST reject
        # unauthorized Host (421) and unauthorized Origin (403) identically to base SDK!
        with make_service() as fx:
            server = transport.build_mcp(fx.service)
            standalone = server.streamable_http_app(stateless_http=True, json_response=True)
            body = _modern_tools_list_body(req_id="dns-check")
            base_headers = [
                (b"content-type", b"application/json"),
                (b"accept", b"application/json"),
                (b"mcp-protocol-version", b"2026-07-28"),
                (b"mcp-method", b"tools/list"),
            ]

            async def exercise_default():
                async with standalone.router.lifespan_context(standalone):
                    # Valid localhost host + absent origin -> 200 (fast path)
                    ok_scope = _make_mcp_scope([(b"host", b"127.0.0.1:8790"), *base_headers])
                    msgs = [{"type": "http.request", "body": body, "more_body": False}]
                    server._static_catalog_valid = True
                    ok_fast = await _invoke_asgi(standalone, ok_scope, msgs)
                    server._static_catalog_valid = False
                    ok_sdk = await _invoke_asgi(standalone, ok_scope, msgs)
                    server._static_catalog_valid = True
                    self.assertEqual(ok_fast[0], 200)
                    self.assertEqual(ok_fast, ok_sdk)

                    # Unauthorized Host -> 421 identically to base
                    bad_host_scope = _make_mcp_scope([(b"host", b"evil.example:8790"), *base_headers])
                    server._static_catalog_valid = True
                    h_fast = await _invoke_asgi(standalone, bad_host_scope, msgs)
                    server._static_catalog_valid = False
                    h_sdk = await _invoke_asgi(standalone, bad_host_scope, msgs)
                    server._static_catalog_valid = True
                    self.assertEqual(h_fast[0], 421)
                    self.assertEqual(h_fast, h_sdk)

                    # Unauthorized Origin -> 403 identically to base
                    bad_origin_scope = _make_mcp_scope([
                        (b"host", b"127.0.0.1:8790"),
                        (b"origin", b"http://evil.example"),
                        *base_headers,
                    ])
                    server._static_catalog_valid = True
                    o_fast = await _invoke_asgi(standalone, bad_origin_scope, msgs)
                    server._static_catalog_valid = False
                    o_sdk = await _invoke_asgi(standalone, bad_origin_scope, msgs)
                    server._static_catalog_valid = True
                    self.assertEqual(o_fast[0], 403)
                    self.assertEqual(o_fast, o_sdk)

            asyncio.run(exercise_default())

            # Explicit TransportSecuritySettings override: custom allowed host/origin
            server2 = transport.build_mcp(fx.service)
            custom_sec = TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=["api.local:9000"],
                allowed_origins=["http://api.local:9000"],
            )
            custom_app = server2.streamable_http_app(
                stateless_http=True, json_response=True, transport_security=custom_sec,
            )

            async def exercise_custom():
                async with custom_app.router.lifespan_context(custom_app):
                    msgs = [{"type": "http.request", "body": body, "more_body": False}]
                    allowed_scope = _make_mcp_scope([
                        (b"host", b"api.local:9000"),
                        (b"origin", b"http://api.local:9000"),
                        *base_headers,
                    ])
                    denied_localhost_scope = _make_mcp_scope([(b"host", b"127.0.0.1:8790"), *base_headers])

                    server2._static_catalog_valid = True
                    r_ok_fast = await _invoke_asgi(custom_app, allowed_scope, msgs)
                    server2._static_catalog_valid = False
                    r_ok_sdk = await _invoke_asgi(custom_app, allowed_scope, msgs)
                    self.assertEqual(r_ok_fast[0], 200)
                    self.assertEqual(r_ok_fast, r_ok_sdk)

                    server2._static_catalog_valid = True
                    r_deny_fast = await _invoke_asgi(custom_app, denied_localhost_scope, msgs)
                    server2._static_catalog_valid = False
                    r_deny_sdk = await _invoke_asgi(custom_app, denied_localhost_scope, msgs)
                    self.assertEqual(r_deny_fast[0], 421)
                    self.assertEqual(r_deny_fast, r_deny_sdk)

            asyncio.run(exercise_custom())

            # Explicit enable_dns_rebinding_protection=False allows arbitrary Host
            server3 = transport.build_mcp(fx.service)
            disabled_app = server3.streamable_http_app(
                stateless_http=True,
                json_response=True,
                transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
            )

            async def exercise_disabled():
                async with disabled_app.router.lifespan_context(disabled_app):
                    msgs = [{"type": "http.request", "body": body, "more_body": False}]
                    any_host_scope = _make_mcp_scope([(b"host", b"any.example:1234"), *base_headers])
                    server3._static_catalog_valid = True
                    r_fast = await _invoke_asgi(disabled_app, any_host_scope, msgs)
                    server3._static_catalog_valid = False
                    r_sdk = await _invoke_asgi(disabled_app, any_host_scope, msgs)
                    self.assertEqual(r_fast[0], 200)
                    self.assertEqual(r_fast, r_sdk)

            asyncio.run(exercise_disabled())

    def test_bounded_empty_chunk_streaming_and_disconnect_before_eof(self):
        # P2 #5 regression:
        # (a) 10,000 empty chunks + valid tools/list body stays bounded (<= 16 buffered chunks)
        #     and returns exact parity with base SDK.
        # (b) http.request(body=valid_json, more_body=True) followed by http.disconnect
        #     must NOT return 200 and must match base SDK behavior.
        with make_service() as fx:
            server = transport.build_mcp(fx.service)
            standalone = server.streamable_http_app(stateless_http=True, json_response=True)
            body = _modern_tools_list_body(req_id="chunk-test")
            scope = _make_mcp_scope([
                (b"host", b"127.0.0.1:8790"),
                (b"content-type", b"application/json"),
                (b"accept", b"application/json"),
                (b"mcp-protocol-version", b"2026-07-28"),
                (b"mcp-method", b"tools/list"),
            ])

            async def exercise():
                async with standalone.router.lifespan_context(standalone):
                    # (a) 10,000 empty chunks followed by valid final chunk: verify bounded buffering
                    #     (bails out at _MAX_FAST_TOOLS_LIST_CHUNKS == 16 before delegating to SDK)
                    empty_chunks = [{"type": "http.request", "body": b"", "more_body": True} for _ in range(10_000)]
                    empty_chunks.append({"type": "http.request", "body": body, "more_body": False})

                    recv_count = 0
                    chunks_pulled_at_delegate: list[int] = []
                    orig_endpoint_call = StreamableHTTPASGIApp.__call__

                    async def observing_endpoint_call(ep_self, ep_scope, ep_recv, ep_send):
                        chunks_pulled_at_delegate.append(recv_count)
                        await orig_endpoint_call(ep_self, ep_scope, ep_recv, ep_send)

                    async def invoke_counting(fast_enabled: bool):
                        nonlocal recv_count
                        recv_count = 0
                        server._static_catalog_valid = fast_enabled
                        sent: list[dict[str, Any]] = []

                        async def recv():
                            nonlocal recv_count
                            if recv_count < len(empty_chunks):
                                m = empty_chunks[recv_count]
                                recv_count += 1
                                return m
                            return {"type": "http.disconnect"}

                        async def send(m):
                            sent.append(m)

                        await standalone(scope, recv, send)
                        start = next(m for m in sent if m["type"] == "http.response.start")
                        raw = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
                        return start["status"], start["headers"], raw

                    with patch.object(StreamableHTTPASGIApp, "__call__", observing_endpoint_call):
                        got = await invoke_counting(True)
                    expected = await invoke_counting(False)
                    server._static_catalog_valid = True
                    self.assertEqual(chunks_pulled_at_delegate, [transport._MAX_FAST_TOOLS_LIST_CHUNKS])
                    self.assertEqual(got[0], 200)
                    self.assertEqual(got, expected)

                    # (b) valid JSON chunk with more_body=True followed by http.disconnect
                    disconnected = [
                        {"type": "http.request", "body": body, "more_body": True},
                        {"type": "http.disconnect"},
                    ]

                    async def run_disconnected(fast_enabled: bool):
                        server._static_catalog_valid = fast_enabled
                        sent: list[dict[str, Any]] = []
                        idx = 0

                        async def recv():
                            nonlocal idx
                            if idx < len(disconnected):
                                m = disconnected[idx]
                                idx += 1
                                return m
                            return {"type": "http.disconnect"}

                        async def send(m):
                            sent.append(m)

                        raised: type[BaseException] | None = None
                        try:
                            await standalone(scope, recv, send)
                        except BaseException as exc:
                            raised = type(exc)
                        return raised, sent

                    fast_exc, fast_sent = await run_disconnected(True)
                    sdk_exc, sdk_sent = await run_disconnected(False)
                    server._static_catalog_valid = True
                    self.assertEqual(fast_exc, sdk_exc)
                    self.assertEqual(fast_sent, sdk_sent)
                    # Crucially: must never emit an HTTP 200 response on a disconnected request.
                    statuses = [m["status"] for m in fast_sent if m["type"] == "http.response.start"]
                    self.assertNotIn(200, statuses)
                    self.assertIn(fast_exc, (ClientDisconnect, None))

            asyncio.run(exercise())

    def test_strict_meta_allowlist_progress_token_null_matches_sdk_400_invalid_params(self):
        # P2 #6a regression: _meta with progressToken=None (or any extra key) MUST fall through
        # to the SDK; specifically _meta.progressToken=null returns 400 / -32602 identically to base.
        headers = self._app_headers([
            (b"content-type", b"application/json"),
            (b"accept", b"application/json"),
            (b"mcp-protocol-version", b"2026-07-28"),
            (b"mcp-method", b"tools/list"),
        ])
        scope = _make_mcp_scope(headers)
        extra_meta_cases = [
            ("progress_token_null", {"progressToken": None}),
            ("progress_token_str", {"progressToken": "tok-1"}),
            ("traceparent", {"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"}),
            ("client_info", {"io.modelcontextprotocol/clientInfo": {"name": "probe", "version": "1.0"}}),
        ]

        async def exercise():
            async with self.app.router.lifespan_context(self.app):
                for label, extra_meta in extra_meta_cases:
                    with self.subTest(case=label):
                        body = _modern_tools_list_body(req_id=f"meta-{label}", extra_meta=extra_meta)
                        msgs = [{"type": "http.request", "body": body, "more_body": False}]
                        self.app.state.mcp._static_catalog_valid = True
                        got = await _invoke_asgi(self.app, scope, msgs)
                        self.app.state.mcp._static_catalog_valid = False
                        expected = await _invoke_asgi(self.app, scope, msgs)
                        self.app.state.mcp._static_catalog_valid = True
                        self.assertEqual(got, expected)
                        if label == "progress_token_null":
                            self.assertEqual(got[0], 400)
                            self.assertEqual(json.loads(got[2])["error"]["code"], -32602)

        asyncio.run(exercise())

    def test_custom_route_and_mid_request_handler_replacement_are_honored(self):
        async def exercise():
            for change in ("route", "handler", "removed", "policy"):
                with self.subTest(change=change), make_service() as fx:
                    server = transport.build_mcp(fx.service)
                    app = server.streamable_http_app(stateless_http=True, json_response=True)
                    scope = _make_mcp_scope([
                        (b"host", b"127.0.0.1:8790"), (b"content-type", b"application/json"),
                        (b"accept", b"application/json"), (b"mcp-protocol-version", b"2026-07-28"),
                        (b"mcp-method", b"tools/list"),
                    ])
                    body = _modern_tools_list_body()
                    seen, sent = [], []

                    async def endpoint(request):
                        seen.append(await request.body())
                        return JSONResponse({"result": {"tools": []}})

                    async def handler(ctx, params):
                        seen.append(body)
                        return ListToolsResult(tools=[])

                    if change == "policy":
                        original = app.router.middleware_stack

                        async def policy(scope, receive, send):
                            if scope["type"] == "http":
                                await JSONResponse({"error": "denied"}, status_code=403)(scope, receive, send)
                                return
                            await original(scope, receive, send)

                        app.router.middleware_stack = policy
                    elif change == "route":
                        app.routes[:] = [Route("/mcp", endpoint, methods=["POST"])]
                    elif change == "removed":
                        app.routes.clear()

                    chunks = [body[:8], body[8:]]
                    async def receive():
                        if not chunks:
                            return {"type": "http.disconnect"}
                        if len(chunks) == 1 and change == "handler":
                            low = server._lowlevel_server
                            old = low.get_request_handler("tools/list")
                            low.add_request_handler("tools/list", old.params_type, handler)
                        data = chunks.pop(0)
                        return {"type": "http.request", "body": data, "more_body": bool(chunks)}

                    async def send(message):
                        sent.append(message)

                    async with app.router.lifespan_context(app):
                        await app(scope, receive, send)
                    if change == "policy":
                        self.assertEqual(sent[0]["status"], 403)
                        self.assertEqual(json.loads(sent[1]["body"]), {"error": "denied"})
                    elif change == "removed":
                        self.assertEqual(sent[0]["status"], 404)
                    else:
                        self.assertEqual(sent[0]["status"], 200)
                        self.assertEqual(seen, [body])
                        self.assertEqual(json.loads(sent[1]["body"])["result"]["tools"], [])

        asyncio.run(exercise())

    def test_sdk_middleware_sees_same_legacy_catalog_as_uncached_handler(self):
        async def exercise():
            seen = []

            async def inspect_result(ctx, call_next):
                result = await call_next(ctx)
                # The SDK serializes the typed handler result before middleware.
                seen.append(len(result["tools"]))
                return result

            self.app.state.mcp._lowlevel_server.middleware.append(inspect_result)
            scope = _make_mcp_scope(self._app_headers([
                (b"content-type", b"application/json"), (b"accept", b"application/json"),
                (b"mcp-protocol-version", b"2025-11-25"),
            ]))
            body = json.dumps({"jsonrpc":"2.0", "id":1, "method":"tools/list", "params":{}}).encode()
            async with self.app.router.lifespan_context(self.app):
                for cached in (True, False):
                    self.app.state.mcp._static_catalog_valid = cached
                    status, _, data = await _invoke_asgi(
                        self.app, scope.copy(), [{"type": "http.request", "body": body, "more_body": False}]
                    )
                    self.assertEqual(status, 200)
                    self.assertEqual(len(json.loads(data)["result"]["tools"]), 32)
            self.assertEqual(seen, [32, 32])

        asyncio.run(exercise())

    def test_instance_level_list_tools_and_handle_list_tools_overrides_are_honored(self):
        # P2 #6b regression: instance overrides on server.list_tools / server._handle_list_tools
        # must bypass BOTH the ASGI fast path (2026-07-28) AND cached _handle_list_tools (2025-11-25).
        async def exercise():
            async with self.app.router.lifespan_context(self.app):
                server = self.app.state.mcp
                # Prime the static catalog cache first
                modern_scope = _make_mcp_scope(self._app_headers([
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/list"),
                ]))
                legacy_scope = _make_mcp_scope(self._app_headers([
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2025-11-25"),
                ]))
                modern_msgs = [{"type": "http.request", "body": _modern_tools_list_body(req_id="ov-1"), "more_body": False}]
                legacy_msgs = [{
                    "type": "http.request",
                    "body": json.dumps({"jsonrpc": "2.0", "id": "ov-2", "method": "tools/list", "params": {}}).encode(),
                    "more_body": False,
                }]

                primed = await _invoke_asgi(self.app, modern_scope, modern_msgs)
                self.assertEqual(len(json.loads(primed[2])["result"]["tools"]), 32)

                # Override list_tools on the instance to return []
                async def empty_list_tools():
                    return []

                server.list_tools = empty_list_tools
                try:
                    mod_resp = await _invoke_asgi(self.app, modern_scope, modern_msgs)
                    self.assertEqual(mod_resp[0], 200)
                    self.assertEqual(json.loads(mod_resp[2])["result"]["tools"], [])

                    leg_resp = await _invoke_asgi(self.app, legacy_scope, legacy_msgs)
                    self.assertEqual(leg_resp[0], 200)
                    self.assertEqual(json.loads(leg_resp[2])["result"]["tools"], [])
                finally:
                    del server.list_tools

                # Instance override on _handle_list_tools disables static catalog fast path too
                async def custom_handle(ctx, params):
                    return ListToolsResult(tools=[])

                server._handle_list_tools = custom_handle
                try:
                    self.assertFalse(server._can_use_static_catalog())
                finally:
                    del server._handle_list_tools

                # Low-level request handler replacement on tools/list also bypasses fast path
                orig_entry = server._lowlevel_server.get_request_handler("tools/list")
                server._lowlevel_server.add_request_handler("tools/list", orig_entry.params_type, custom_handle)
                try:
                    low_resp = await _invoke_asgi(self.app, modern_scope, modern_msgs)
                    self.assertEqual(low_resp[0], 200)
                    self.assertEqual(json.loads(low_resp[2])["result"]["tools"], [])
                finally:
                    server._lowlevel_server.add_request_handler("tools/list", orig_entry.params_type, orig_entry.handler)

                # After removing overrides, full 32-tool catalog returns again
                restored = await _invoke_asgi(self.app, modern_scope, modern_msgs)
                self.assertEqual(len(json.loads(restored[2])["result"]["tools"]), 32)

        asyncio.run(exercise())

    def test_reregistered_tools_list_custom_params_model_enforces_validation(self):
        # P2 #6 regression: re-registering original _handle_list_tools on low-level server with a
        # custom parameter model requiring `tenant` must disable static-catalog eligibility so
        # requests missing `tenant` return 400/-32602 matching base, and requests with `tenant` return 200.
        class TenantRequiredParams(BaseModel):
            model_config = ConfigDict(extra="allow")
            tenant: str

        with make_service() as fx:
            server = transport.build_mcp(fx.service)
            app = server.streamable_http_app(stateless_http=True, json_response=True)
            low = server._lowlevel_server
            orig_entry = low.get_request_handler("tools/list")
            self.assertTrue(server._can_use_static_catalog())

            low.add_request_handler("tools/list", TenantRequiredParams, orig_entry.handler)
            self.assertFalse(server._can_use_static_catalog())

            scope = _make_mcp_scope([
                (b"host", b"127.0.0.1:8790"),
                (b"content-type", b"application/json"),
                (b"accept", b"application/json"),
                (b"mcp-protocol-version", b"2026-07-28"),
                (b"mcp-method", b"tools/list"),
            ])
            missing_tenant_msgs = [
                {"type": "http.request", "body": _modern_tools_list_body(req_id="no-tenant"), "more_body": False}
            ]
            with_tenant_msgs = [
                {
                    "type": "http.request",
                    "body": _modern_tools_list_body(req_id="has-tenant", extra_params={"tenant": "acme"}),
                    "more_body": False,
                }
            ]

            async def exercise():
                async with app.router.lifespan_context(app):
                    server._static_catalog_valid = True
                    missing_fast = await _invoke_asgi(app, scope, missing_tenant_msgs)
                    server._static_catalog_valid = False
                    missing_base = await _invoke_asgi(app, scope, missing_tenant_msgs)
                    server._static_catalog_valid = True
                    self.assertEqual(missing_fast[0], 400)
                    self.assertEqual(json.loads(missing_fast[2])["error"]["code"], -32602)
                    self.assertEqual(missing_fast, missing_base)

                    server._static_catalog_valid = True
                    ok_fast = await _invoke_asgi(app, scope, with_tenant_msgs)
                    server._static_catalog_valid = False
                    ok_base = await _invoke_asgi(app, scope, with_tenant_msgs)
                    server._static_catalog_valid = True
                    self.assertEqual(ok_fast[0], 200)
                    self.assertEqual(len(json.loads(ok_fast[2])["result"]["tools"]), 32)
                    self.assertEqual(ok_fast, ok_base)

            asyncio.run(exercise())

    def test_cross_server_catalog_isolation_under_wrapper_and_direct_mutation(self):
        # P2 #6 regression: mutating a result returned by _handle_list_tools directly OR via a
        # low-level wrapper on server A must NEVER contaminate another call or fresh server B
        # (neither legacy 2025-11-25 nor modern 2026-07-28).
        modern_scope = _make_mcp_scope([
            (b"host", b"127.0.0.1:8790"),
            (b"content-type", b"application/json"),
            (b"accept", b"application/json"),
            (b"mcp-protocol-version", b"2026-07-28"),
            (b"mcp-method", b"tools/list"),
        ])
        legacy_scope = _make_mcp_scope([
            (b"host", b"127.0.0.1:8790"),
            (b"content-type", b"application/json"),
            (b"accept", b"application/json"),
            (b"mcp-protocol-version", b"2025-11-25"),
        ])
        modern_msgs = [{"type": "http.request", "body": _modern_tools_list_body(req_id="iso-mod"), "more_body": False}]
        legacy_msgs = [{
            "type": "http.request",
            "body": json.dumps({"jsonrpc": "2.0", "id": "iso-leg", "method": "tools/list", "params": {}}).encode(),
            "more_body": False,
        }]

        with make_service() as fx:
            server_a = transport.build_mcp(fx.service)
            app_a = server_a.streamable_http_app(stateless_http=True, json_response=True)

            async def exercise():
                # 1. Direct _handle_list_tools mutation while static catalog cache is active
                self.assertTrue(server_a._can_use_static_catalog())
                direct_first = await server_a._handle_list_tools(None, None)
                self.assertIsInstance(direct_first, ListToolsResult)
                original_desc = direct_first.tools[0].description
                self.assertNotEqual(original_desc, "mutated-direct")
                direct_first.tools[0].description = "mutated-direct"
                direct_first.tools[0].input_schema.clear()

                direct_second = await server_a._handle_list_tools(None, None)
                self.assertEqual(direct_second.tools[0].description, original_desc)
                self.assertEqual(direct_second.tools[0].input_schema["type"], "object")

                # 2. Low-level wrapper on server A calling original handler and mutating tool 0
                low_a = server_a._lowlevel_server
                orig_entry = low_a.get_request_handler("tools/list")

                async def mutating_wrapper(ctx, params):
                    result = await orig_entry.handler(ctx, params)
                    if isinstance(result, dict):
                        result["tools"][0]["description"] = "mutated-for-server-a"
                    else:
                        result.tools[0].description = "mutated-for-server-a"
                    return result

                low_a.add_request_handler("tools/list", orig_entry.params_type, mutating_wrapper)
                self.assertFalse(server_a._can_use_static_catalog())

                async with app_a.router.lifespan_context(app_a):
                    a_mod = await _invoke_asgi(app_a, modern_scope, modern_msgs)
                    self.assertEqual(a_mod[0], 200)
                    self.assertEqual(json.loads(a_mod[2])["result"]["tools"][0]["description"], "mutated-for-server-a")

                    a_leg = await _invoke_asgi(app_a, legacy_scope, legacy_msgs)
                    self.assertEqual(a_leg[0], 200)
                    self.assertEqual(json.loads(a_leg[2])["result"]["tools"][0]["description"], "mutated-for-server-a")

                # 3. Fresh server B retains exact original unmutated description on BOTH 2025 & 2026
                server_b = transport.build_mcp(fx.service)
                app_b = server_b.streamable_http_app(stateless_http=True, json_response=True)
                self.assertTrue(server_b._can_use_static_catalog())
                async with app_b.router.lifespan_context(app_b):
                    b_leg = await _invoke_asgi(app_b, legacy_scope, legacy_msgs)
                    self.assertEqual(b_leg[0], 200)
                    self.assertEqual(json.loads(b_leg[2])["result"]["tools"][0]["description"], original_desc)

                    b_mod = await _invoke_asgi(app_b, modern_scope, modern_msgs)
                    self.assertEqual(b_mod[0], 200)
                    self.assertEqual(json.loads(b_mod[2])["result"]["tools"][0]["description"], original_desc)

            asyncio.run(exercise())

    def test_streamable_http_app_preserves_starlette_api_and_routes_before_fast_path(self):
        with make_service() as fx:
            server = transport.build_mcp(fx.service)
            app = server.streamable_http_app(stateless_http=True, json_response=True)

            self.assertIsInstance(app, Starlette)
            self.assertTrue(callable(app.add_middleware))
            self.assertTrue(hasattr(app, "user_middleware"))
            self.assertTrue(hasattr(app, "router"))
            self.assertTrue(hasattr(app, "state"))
            self.assertEqual([r.path for r in app.routes], ["/mcp"])

            outer_seen: list[str] = []

            class OuterProbeMiddleware:
                def __init__(self, inner):
                    self.inner = inner

                async def __call__(self, scope, receive, send):
                    if scope["type"] == "http":
                        outer_seen.append(scope["path"])
                    await self.inner(scope, receive, send)

            app.add_middleware(OuterProbeMiddleware)

            scope = _make_mcp_scope([
                (b"host", b"127.0.0.1:8790"),
                (b"content-type", b"application/json"),
                (b"accept", b"application/json"),
                (b"mcp-protocol-version", b"2026-07-28"),
                (b"mcp-method", b"tools/list"),
            ])
            msgs = [{"type": "http.request", "body": _modern_tools_list_body(req_id="starlette-1"), "more_body": False}]

            async def exercise():
                async with app.router.lifespan_context(app):
                    # Both the cached and SDK paths must pass through Starlette.
                    orig_router_call = Router.__call__
                    router_hits = 0

                    async def counting_router(r_self, s, r, se):
                        nonlocal router_hits
                        if r_self is app.router and s.get("type") == "http":
                            router_hits += 1
                        await orig_router_call(r_self, s, r, se)

                    with patch.object(Router, "__call__", counting_router):
                        server._static_catalog_valid = True
                        status, _, raw = await _invoke_asgi(app, scope, msgs)
                        self.assertEqual(status, 200)
                        self.assertEqual(router_hits, 1)
                        self.assertEqual(outer_seen, ["/mcp"])
                        self.assertEqual(len(json.loads(raw)["result"]["tools"]), 32)

                        # The uncached SDK response must still match.
                        server._static_catalog_valid = False
                        fb_status, _, fb_raw = await _invoke_asgi(app, scope, msgs)
                        server._static_catalog_valid = True
                        self.assertEqual(fb_status, 200)
                        self.assertEqual(router_hits, 2)
                        self.assertEqual(outer_seen, ["/mcp", "/mcp"])
                        self.assertEqual(fb_raw, raw)

            asyncio.run(exercise())

    def test_fast_path_fallback_matches_sdk_on_headers_errors_chunks_and_legacy(self):
        cases: list[tuple[str, list[tuple[bytes, bytes]], bytes, bytes, list[bytes] | None]] = [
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
            (
                "missing_mcp_method",
                [
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                ],
                _modern_tools_list_body(req_id=2),
                b"",
                None,
            ),
            (
                "wrong_mcp_method",
                [
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/call"),
                ],
                _modern_tools_list_body(req_id=3),
                b"",
                None,
            ),
            (
                "duplicate_mcp_method",
                [
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/list"),
                    (b"mcp-method", b"tools/list"),
                ],
                _modern_tools_list_body(req_id=4),
                b"",
                None,
            ),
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
            (
                "bool_id",
                [
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/list"),
                ],
                _modern_tools_list_body(req_id=True),
                b"",
                None,
            ),
            (
                "bad_client_capabilities",
                [
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/list"),
                ],
                json.dumps({
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/list",
                    "params": {"_meta": {
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientCapabilities": "not-an-object",
                    }},
                }).encode(),
                b"",
                None,
            ),
            (
                "missing_accept_json",
                [
                    (b"content-type", b"application/json"),
                    (b"accept", b"text/plain"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/list"),
                ],
                _modern_tools_list_body(req_id=6),
                b"",
                None,
            ),
            (
                "cursor_param_chunked",
                [
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/list"),
                ],
                _modern_tools_list_body(req_id=8, extra_params={"cursor": "opaque-cursor"}),
                b"",
                [
                    _modern_tools_list_body(req_id=8, extra_params={"cursor": "opaque-cursor"})[:30],
                    _modern_tools_list_body(req_id=8, extra_params={"cursor": "opaque-cursor"})[30:],
                ],
            ),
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
            (
                "query_string",
                [
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/list"),
                ],
                _modern_tools_list_body(req_id=9),
                b"foo=bar",
                None,
            ),
            (
                "invalid_content_type",
                [
                    (b"content-type", b"text/plain"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/list"),
                ],
                _modern_tools_list_body(req_id=10),
                b"",
                None,
            ),
        ]

        async def exercise():
            async with self.app.router.lifespan_context(self.app):
                for label, extra_headers, body, query, chunks in cases:
                    with self.subTest(case=label):
                        scope = _make_mcp_scope(self._app_headers(extra_headers), query=query)
                        if chunks is None:
                            msgs = [{"type": "http.request", "body": body, "more_body": False}]
                        else:
                            msgs = [
                                {"type": "http.request", "body": c, "more_body": i < len(chunks) - 1}
                                for i, c in enumerate(chunks)
                            ]
                        self.app.state.mcp._static_catalog_valid = True
                        got = await _invoke_asgi(self.app, scope, msgs)
                        self.app.state.mcp._static_catalog_valid = False
                        expected = await _invoke_asgi(self.app, scope, msgs)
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

                scope = _make_mcp_scope(self._app_headers([
                    (b"content-type", b"application/json"),
                    (b"accept", b"application/json"),
                    (b"mcp-protocol-version", b"2026-07-28"),
                    (b"mcp-method", b"tools/list"),
                ]))
                msgs = [{"type": "http.request", "body": _modern_tools_list_body(req_id="clean-check"), "more_body": False}]
                status, _, raw = await _invoke_asgi(self.app, scope, msgs)
                self.assertEqual(status, 200)
                parsed = json.loads(raw)
                create_tool = next(t for t in parsed["result"]["tools"] if t["name"] == "create_plan")
                self.assertIn("command", create_tool["inputSchema"]["properties"])
                self.assertEqual(create_tool["outputSchema"]["type"], "object")

        asyncio.run(exercise())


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

        # Verify build_app wires GZipResponseMiddleware with compresslevel=1
        with TemporaryDirectory(prefix="10wh-b39-gz-") as d:
            cfg = Config(Path(d))
            initialize_installation(cfg)
            app = build_app(cfg)
            self.addCleanup(app.state.close)
            self.assertIsInstance(app.middleware_stack._app, GZipResponseMiddleware)
            self.assertEqual(app.middleware_stack._app.compresslevel, 1)


if __name__ == "__main__":
    unittest.main()
