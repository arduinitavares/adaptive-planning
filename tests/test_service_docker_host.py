"""Opt-in Docker host identity with the existing request and service boundaries."""
from __future__ import annotations

import asyncio
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from adaptive_planning.app import build_app
from adaptive_planning.config import Config, RequestBoundary, http_allowlist, http_allowlists, load_config
from adaptive_planning.types import DomainError, parse_command
from tests.service_fixtures import draft
from tests.test_service_http import (
    OTHER_TOKEN, SYNTHETIC_TOKEN, Recorder, bound_ephemeral_socket, call, error_code, make_scope,
)
from tests.test_service_sdk import running_service


class TestDockerHost(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data_dir = Path(directory.name)
        self.local_host = "127.0.0.1:8790"
        self.local_origin = "http://127.0.0.1:8790"
        self.lan_host = "192.168.1.10:8790"
        self.lan_origin = "http://192.168.1.10:8790"
        self.docker_host = "host.docker.internal:8790"
        self.docker_origin = "http://host.docker.internal:8790"
        self.pairs = ((self.local_host, self.local_origin), (self.lan_host, self.lan_origin),
                      (self.docker_host, self.docker_origin))
        self.bearer = (b"authorization", f"Bearer {SYNTHETIC_TOKEN}".encode())

    def config(self, docker="true", lan=None, local="http://127.0.0.1:8790"):
        environment = {
            "ADAPTIVE_PLANNING_DATA_DIR": str(self.data_dir),
            "ADAPTIVE_PLANNING_BASE_URL": local,
        }
        if docker is not None:
            environment["ADAPTIVE_PLANNING_DOCKER_HOST_ACCESS"] = docker
        if lan is not None:
            environment["ADAPTIVE_PLANNING_LAN_BASE_URL"] = lan
        return load_config(environment)

    def boundary(self, config):
        downstream = Recorder()
        return RequestBoundary(downstream, config, SYNTHETIC_TOKEN), downstream

    def assert_rejected(self, response, status, code):
        self.assertEqual((response[0], error_code(response[2])), (status, code))
        self.assertFalse([name for name, _ in response[1] if name.startswith("access-control-")])

    def test_default_and_explicit_false_deny_docker_host(self):
        for docker in (None, "false"):
            for lan in (None, self.lan_origin):
                with self.subTest(docker=docker, lan=lan):
                    app, downstream = self.boundary(self.config(docker, lan))
                    for method, path in (("GET", "/"), ("HEAD", "/"), ("POST", "/mcp")):
                        response = call(app, method, path, [(b"host", self.docker_host.encode()), self.bearer])
                        self.assert_rejected(response, 403, "invalid_host")
                    self.assertEqual(downstream.calls, [])
                    self.assertEqual(call(app, "GET", "/", [(b"host", self.local_host.encode())])[0], 200)

    def test_enabled_appends_exact_docker_pair_to_local_and_optional_lan(self):
        for lan, expected in ((None, (self.pairs[0], self.pairs[2])), (self.lan_origin, self.pairs)):
            with self.subTest(lan=lan):
                config = self.config(lan=lan)
                self.assertEqual(http_allowlist(config), self.pairs[0])
                self.assertEqual(http_allowlists(config), expected)

    def test_enabled_exact_pairs_accept_reads_and_authenticated_protected_routes(self):
        app, _ = self.boundary(self.config(lan=self.lan_origin))
        for host, origin in self.pairs:
            for supplied_origin in (None, origin):
                headers = [(b"host", host.encode())]
                if supplied_origin is not None:
                    headers.append((b"origin", supplied_origin.encode()))
                for method, path, auth in (("GET", "/", False), ("HEAD", "/", False),
                                           ("GET", "/mcp", True), ("POST", "/mcp", True),
                                           ("PATCH", "/api/plans", True)):
                    with self.subTest(host=host, origin=supplied_origin, method=method, path=path):
                        response = call(app, method, path, headers + ([self.bearer] if auth else []))
                        self.assertEqual(response[0], 200)
                        self.assertFalse([name for name, _ in response[1] if name.startswith("access-control-")])

    def test_docker_pair_uses_the_local_port_and_preserves_localhost_spelling(self):
        for port in (1, 8791, 65535):
            local = f"http://localhost:{port}"
            lan = f"http://192.168.1.10:{port}"
            docker = f"http://host.docker.internal:{port}"
            config = self.config(lan=lan, local=local)
            self.assertEqual(http_allowlists(config), ((f"localhost:{port}", local),
                                                       (f"192.168.1.10:{port}", lan),
                                                       (f"host.docker.internal:{port}", docker)))
            app, _ = self.boundary(config)
            for host, origin in ((f"LOCALHOST:{port}", local), (f"HOST.DOCKER.INTERNAL:{port}", docker)):
                self.assertEqual(call(app, "GET", "/", [(b"host", host.encode()),
                                                       (b"origin", origin.encode())])[0], 200)
            self.assert_rejected(call(app, "GET", "/", [(b"host", f"127.0.0.1:{port}".encode())]),
                                 403, "invalid_host")

    def test_malformed_unlisted_and_duplicate_hosts_are_rejected(self):
        app, downstream = self.boundary(self.config(lan=self.lan_origin))
        invalid = (b"host.docker.internal", b"host.docker.internal:8791", b"host.docker.internal:08790",
                   b"host.docker.internal:*", b"host.docker.internal:0", b"host.docker.internal:65536",
                   b"host.docker.internal.:8790", b"host.docker.internal.evil.example:8790",
                   b" host.docker.internal:8790", b"host.docker.internal:8790 ",
                   b"http://host.docker.internal:8790", b"user@host.docker.internal:8790",
                   b"host.docker.internal:8790/", b"host.docker.internal:8790,127.0.0.1:8790",
                   b"host.docker.internal:8790\0", b"\xff:8790", b"localhost:8790", b"0.0.0.0:8790")
        headers_to_deny = [[(b"host", value)] for value in invalid]
        headers_to_deny += [[], [(b"host", self.docker_host.encode())] * 2,
                           [(b"host", self.docker_host.encode()), (b"Host", self.local_host.encode())]]
        for headers in headers_to_deny:
            with self.subTest(headers=headers):
                self.assert_rejected(call(app, "GET", "/", headers), 403, "invalid_host")
        self.assertEqual(downstream.calls, [])

    def test_environment_boolean_is_exact_and_rejects_invalid_values_without_echo(self):
        for value in ("", "TRUE", "True", "FALSE", "False", " true", "true ", "false\n", "1", "0",
                      "yes", "on", "http://user:SECRET@host.docker.internal:8790"):
            with self.subTest(value=value):
                with self.assertRaises(DomainError) as caught:
                    self.config(value)
                self.assertEqual(caught.exception.code, "invalid_config")
                self.assertEqual(caught.exception.message,
                                 "ADAPTIVE_PLANNING_DOCKER_HOST_ACCESS must be true or false.")
                self.assertNotIn("SECRET", repr(caught.exception))

    def test_config_defaults_and_positional_fields_are_preserved_with_a_strict_bool(self):
        original = Config(self.data_dir, self.local_origin, 23, self.lan_origin)
        self.assertEqual((original.data_dir, original.base_url, original.stale_seconds, original.lan_base_url),
                         (self.data_dir, self.local_origin, 23, self.lan_origin))
        self.assertIs(getattr(original, "docker_host_access", None), False)
        self.assertIs(self.config(None).docker_host_access, False)
        self.assertIs(self.config("false").docker_host_access, False)
        self.assertIs(self.config("true").docker_host_access, True)
        enabled = Config(self.data_dir, self.local_origin, 23, self.lan_origin, True)
        self.assertIs(enabled.docker_host_access, True)
        self.assertEqual(http_allowlists(enabled), self.pairs)
        for value in (None, 0, 1, "true", "false", [], {}):
            with self.subTest(value=value):
                with self.assertRaises(DomainError) as caught:
                    Config(self.data_dir, docker_host_access=value)
                self.assertEqual(caught.exception.code, "invalid_config")

    def test_docker_opt_in_does_not_relax_local_or_lan_configuration_validation(self):
        for local in (self.docker_origin, "http://0.0.0.0:8790", self.local_origin + "/"):
            with self.assertRaises(DomainError):
                self.config(local=local)
        for lan in (self.docker_origin, "http://8.8.8.8:8790", "http://192.168.1.10:8791",
                    "http://192.168.001.10:8790", self.lan_origin + "/"):
            with self.assertRaises(DomainError):
                self.config(lan=lan)

    def test_origins_must_match_each_host_and_cannot_be_duplicated(self):
        app, downstream = self.boundary(self.config(lan=self.lan_origin))
        for host, origin in self.pairs:
            invalid = [other_origin for _, other_origin in self.pairs if other_origin != origin]
            invalid += ["null", "https://" + host, origin + "/", origin + " ",
                        origin.replace(":8790", ":8791"), origin.upper()]
            for value in invalid:
                with self.subTest(host=host, origin=value):
                    response = call(app, "GET", "/", [(b"host", host.encode()), (b"origin", value.encode())])
                    self.assert_rejected(response, 403, "invalid_origin")
            response = call(app, "GET", "/", [(b"host", host.encode()), (b"origin", origin.encode()),
                                              (b"Origin", origin.encode())])
            self.assert_rejected(response, 403, "invalid_origin")
        self.assertEqual(downstream.calls, [])

    def test_protected_routes_require_one_valid_bearer_for_every_identity(self):
        app, downstream = self.boundary(self.config(lan=self.lan_origin))
        protected = (("GET", "/mcp"), ("HEAD", "/mcp/"), ("GET", "/MCP/nested"),
                     ("GET", "/x/../mcp"), ("POST", "/"), ("PUT", "/api/plans"),
                     ("PATCH", "/api/plans"), ("DELETE", "/"), ("OPTIONS", "/"))
        for host, origin in self.pairs:
            for method, path in protected:
                for auth in ([], [(b"authorization", f"Bearer {OTHER_TOKEN}".encode())], [self.bearer] * 2):
                    with self.subTest(host=host, method=method, path=path, auth_count=len(auth)):
                        response = call(app, method, path, [(b"host", host.encode()),
                                                           (b"origin", origin.encode()), *auth])
                        self.assert_rejected(response, 401, "unauthorized")
                        self.assertIn(("www-authenticate", "Bearer"), response[1])
        self.assertEqual(downstream.calls, [])

    def test_forwarding_headers_remain_rejected_for_every_identity(self):
        app, downstream = self.boundary(self.config(lan=self.lan_origin))
        for host, origin in self.pairs:
            for name in (b"forwarded", b"x-forwarded-host", b"X-Forwarded-For", b"x-forwarded-proto",
                         b"x-forwarded-port", b"x-forwarded-server", b"x-original-host", b"x-host"):
                with self.subTest(host=host, header=name):
                    response = call(app, "POST", "/mcp", [(b"host", host.encode()),
                                                          (b"origin", origin.encode()), self.bearer,
                                                          (name, self.docker_host.encode())])
                    self.assert_rejected(response, 403, "forwarded_rejected")
        self.assertEqual(downstream.calls, [])

    def test_no_cors_grants_on_success_or_rejection(self):
        app, _ = self.boundary(self.config())
        headers = [(b"host", self.docker_host.encode()), (b"origin", self.docker_origin.encode())]
        for auth, expected in (([], 401), ([self.bearer], 200)):
            response = call(app, "OPTIONS", "/mcp", headers + auth + [
                (b"access-control-request-method", b"POST"),
                (b"access-control-request-headers", b"authorization"),
            ])
            self.assertEqual(response[0], expected)
            self.assertFalse([name for name, _ in response[1] if name.startswith("access-control-")])

    def test_websocket_requires_bearer_matching_origin_and_unforwarded_host(self):
        app, downstream = self.boundary(self.config(lan=self.lan_origin))

        async def handshake(headers):
            sent = []
            async def receive():
                return {"type": "websocket.connect"}
            async def send(message):
                sent.append(message)
            await app(make_scope("GET", "/", headers, scope_type="websocket"), receive, send)
            return sent

        for host, origin in self.pairs:
            headers = [(b"host", host.encode()), (b"origin", origin.encode())]
            denied = [headers + auth for auth in
                      ([], [(b"authorization", f"Bearer {OTHER_TOKEN}".encode())], [self.bearer] * 2)]
            denied += [[(b"host", host.encode()), (b"origin", other_origin.encode()), self.bearer]
                       for _, other_origin in self.pairs if other_origin != origin]
            denied += [headers + [(b"origin", origin.encode()), self.bearer],
                       headers + [(b"host", host.encode()), self.bearer],
                       headers + [(b"x-forwarded-host", host.encode()), self.bearer]]
            for request_headers in denied:
                with self.subTest(host=host, headers=request_headers):
                    self.assertEqual(asyncio.run(handshake(request_headers)),
                                     [{"type": "websocket.close", "code": 1008}])
            for request_headers in (headers + [self.bearer], [(b"host", host.encode()), self.bearer]):
                self.assertEqual(asyncio.run(handshake(request_headers)),
                                 [{"type": "websocket.close", "code": 1000}])
        self.assertEqual(len(downstream.calls), 6)

    def real_app(self, config):
        descriptor = os.open(self.data_dir / "service-token", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as token_file:
            token_file.write(SYNTHETIC_TOKEN)
        app = build_app(config)
        self.addCleanup(app.state.close)
        return app

    def assert_advertised_identity_unchanged(self, lan):
        app = self.real_app(self.config("false", lan))
        before = app.state.service.read_service_info()
        # Only disposable fixture state is created; no running service is contacted.
        receipt = app.state.service.execute(parse_command({
            "kind": "create_plan", "epoch": before.epoch, "key": "synthetic-docker-plan",
            "actor": "synthetic-orchestrator", "payload": {
                "creation_id": "synthetic-docker-plan", "draft": draft(),
                "new_plan_intent": "Synthetic plan for Docker host identity",
            },
        }))
        plan_id = receipt.current_metadata.plan_id
        metadata = app.state.service.read_plan(plan_id).metadata
        app.state.close()
        enabled = build_app(self.config("true", lan))
        self.addCleanup(enabled.state.close)
        self.assertEqual(enabled.state.service.read_service_info(), before)
        self.assertEqual(enabled.state.service.read_plan(plan_id).metadata, metadata)
        advertised = lan or self.local_origin
        self.assertEqual(before.dashboard_url, advertised + "/")
        self.assertEqual(metadata.dashboard_url, advertised + "/plans/" + plan_id)
        response = call(enabled, "GET", "/api/plan-index", [(b"host", self.docker_host.encode()),
                                                           (b"origin", self.docker_origin.encode())])
        self.assertEqual(response[0], 200)
        self.assertIn((advertised + "/plans/" + plan_id).encode(), response[2])
        self.assertNotIn(self.docker_origin.encode(), response[2])

    def test_advertised_service_and_existing_plan_stay_local_without_lan(self):
        self.assert_advertised_identity_unchanged(None)

    def test_advertised_service_and_existing_plan_stay_on_lan_when_enabled(self):
        self.assert_advertised_identity_unchanged(self.lan_origin)

    def test_real_http_sdk_accepts_docker_identity_and_keeps_advertised_url(self):
        sock = bound_ephemeral_socket()
        self.addCleanup(sock.close)
        port = sock.getsockname()[1]
        self.assertNotEqual(port, 8790)
        local_url = f"http://127.0.0.1:{port}"
        docker_url = f"http://host.docker.internal:{port}"
        app = self.real_app(self.config(local=local_url))

        async def exercise():
            async with running_service(app, sock):
                headers = {"Host": f"host.docker.internal:{port}", "Origin": docker_url,
                           "Authorization": f"Bearer {SYNTHETIC_TOKEN}"}
                # The connection uses only the owned loopback socket, never Docker or LAN.
                async with httpx2.AsyncClient(headers=headers, trust_env=False, timeout=10) as http:
                    dashboard = await http.get(local_url + "/")
                    self.assertEqual(dashboard.status_code, 200)
                    self.assertFalse(any(name.startswith("access-control-") for name in dashboard.headers))
                    async with Client(streamable_http_client(local_url + "/mcp", http_client=http),
                                      mode="legacy") as client:
                        names = {tool.name for tool in (await client.list_tools()).tools}
                        self.assertIn("read_service_info", names)
                        info = await client.call_tool("read_service_info", {})
                        self.assertFalse(info.is_error)
                        self.assertEqual(info.structured_content["dashboard_url"], local_url + "/")

        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()
