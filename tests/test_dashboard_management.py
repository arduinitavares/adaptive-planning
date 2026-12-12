"""Synthetic ASGI tests for the dashboard plan action handler."""
from __future__ import annotations

import json
import threading
import unittest
from unittest.mock import Mock, call

from starlette.applications import Starlette
from starlette.routing import Route

from adaptive_planning.lifecycle import OutstandingRequirements
from adaptive_planning.management import _MAX_BODY_BYTES, action_endpoint
from adaptive_planning.types import DomainError


def target(number=1, **overrides):
    return {"plan_id": f"plan-{number}", "epoch": "synthetic-epoch", "generation": "synthetic-generation",
            "revision": 2, "ownership_version": 1, "key": f"00000000-0000-4000-8000-{number:012x}",
            "orchestrator_token": f"synthetic-owner-grant-{number}", **overrides}


def receipt(action, item, **overrides):
    return {"plan_id": item["plan_id"], "ok": True, "action": action, "status": "stopped",
            "archived": action == "archive", "revision": 3, "replayed": False, **overrides}


class TestDashboardManagement(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = Mock(spec=["manage_plan"])
        self.service.manage_plan.side_effect = receipt
        self.path = "/api/plan-actions"
        self.app = Starlette(routes=[Route(self.path, action_endpoint(self.service), methods=["POST"])])

    async def request(self, payload=None, *, owner=True, query=b"", content_types=(b"application/json",),
                      messages=None):
        if messages is None:
            body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            messages = [{"type": "http.request", "body": body, "more_body": False}]
        pending = iter(messages)
        sent = []
        self.receive_count = 0

        async def receive():
            self.receive_count += 1
            return next(pending)

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "method": "POST", "path": self.path, "query_string": query,
                 "headers": [(b"content-type", content_type) for content_type in content_types]}
        if owner is not None:
            scope["owner_controls"] = owner
        await self.app(scope, receive, send)
        start, response = sent
        self.assertEqual(dict(start["headers"])[b"cache-control"], b"no-store")
        self.assertEqual(dict(start["headers"])[b"content-type"], b"application/json")
        return start["status"], json.loads(response["body"])

    async def test_checks_boundary_query_and_media_type_before_reading_body(self):
        for kwargs, expected in (
            ({"owner": None}, (403, "forbidden")),
            ({"owner": False}, (403, "forbidden")),
            ({"owner": 1}, (403, "forbidden")),
            ({"query": b"ignored=synthetic-grant"}, (400, "invalid")),
            ({"query": b"&"}, (400, "invalid")),
            ({"content_types": ()}, (415, "unsupported_media_type")),
            ({"content_types": (b"text/plain",)}, (415, "unsupported_media_type")),
            ({"content_types": (b"application/json", b"application/json")}, (415, "unsupported_media_type")),
        ):
            with self.subTest(kwargs=kwargs):
                status, payload = await self.request(messages=[], **kwargs)
                self.assertEqual((status, payload["error"]["code"]), expected)
                self.assertEqual(set(payload["error"]), {"code", "message"})
                self.assertEqual(self.receive_count, 0)
                self.assertNotIn("synthetic-grant", str(payload))
        self.service.manage_plan.assert_not_called()

    async def test_stream_limit_and_disconnect_do_not_mutate(self):
        part = b" " * (_MAX_BODY_BYTES // 2)
        status, payload = await self.request(messages=[
            {"type": "http.request", "body": part, "more_body": True},
            {"type": "http.request", "body": part + b" ", "more_body": True},
        ])
        self.assertEqual((status, payload["error"]["code"]), (413, "limit_exceeded"))
        self.assertEqual(self.receive_count, 2)
        status, payload = await self.request(messages=[
            {"type": "http.request", "body": b'{"action":', "more_body": True},
            {"type": "http.disconnect"},
        ])
        self.assertEqual((status, payload["error"]["code"]), (400, "invalid"))
        self.service.manage_plan.assert_not_called()

    async def test_rejects_malformed_and_duplicate_json(self):
        valid = json.dumps({"action": "archive", "targets": [target()]}).encode()
        for body in (b"", b"\xff", valid + b"{}", b"[" * 2000,
                     b'{"action":"finish",' + valid[1:],
                     valid.replace(b'"revision": 2', b'"revision": 1, "revi\\u0073ion": 2'),
                     valid.replace(b'"revision": 2', b'"revision": NaN')):
            with self.subTest(body=body[:80]):
                status, payload = await self.request(body)
                self.assertEqual((status, payload["error"]["code"]), (400, "invalid"))
        self.service.manage_plan.assert_not_called()

    async def test_requires_strict_unique_target_fields_and_archive_is_only_bulk_action(self):
        invalid = [
            {"action": [], "targets": [target()]},
            {"action": "delete", "targets": [target()]},
            {"action": "archive", "targets": []},
            {"action": "archive", "targets": [target(n) for n in range(101)]},
            {"action": "archive", "targets": [target()], "extra": True},
            {"action": "archive", "targets": [target(), target(2, plan_id="plan-1")]},
            {"action": "archive", "targets": [target(), target(2, key=target()["key"])]},
        ]
        invalid.extend({"action": action, "targets": [target(), target(2)]}
                       for action in ("finish", "pause", "resume", "restore"))
        invalid.extend({"action": "archive", "targets": [target(), target(2, **fields)]} for fields in (
            {"plan_id": " "}, {"epoch": "x" * 129}, {"generation": "\ud800"}, {"generation": "a\0b"},
            {"revision": True}, {"revision": 2.0}, {"ownership_version": 0}, {"ownership_version": "1"},
            {"orchestrator_token": 1}, {"orchestrator_token": None}, {"orchestrator_token": "x" * 257},
            {"key": "00000000-0000-1000-8000-000000000002"}, {"extra": "remove"},
        ))
        missing_field = target(2)
        del missing_field["revision"]
        invalid.append({"action": "archive", "targets": [target(), missing_field]})
        for index, request in enumerate(invalid):
            with self.subTest(index=index):
                status, payload = await self.request(request)
                self.assertEqual((status, payload["error"]["code"]), (400, "invalid"))
        self.service.manage_plan.assert_not_called()

    async def test_bulk_results_are_independent_ordered_and_run_off_the_event_loop(self):
        items = [target(n) for n in range(1, 8)]
        del items[2]["orchestrator_token"]
        items[3]["orchestrator_token"] = ""
        worker_threads = []

        def manage(action, item):
            worker_threads.append(threading.get_ident())
            if item == items[1]:
                raise OutstandingRequirements("held", "Cannot archive. Resolve",
                                              [(1, "live attempt"), (2, "active reservation")])
            if item == items[4]:
                raise RuntimeError(item["orchestrator_token"])
            if item == items[5]:
                return receipt(action, item, status=item["orchestrator_token"])
            return receipt(action, item, replayed=True, unexpected=item["orchestrator_token"])

        self.service.manage_plan.side_effect = manage
        status, payload = await self.request({"action": "archive", "targets": items},
                                             content_types=(b"Application/JSON; charset=UTF-8",))
        self.assertEqual(status, 200)
        results = payload["results"]
        self.assertEqual([row["plan_id"] for row in results], [item["plan_id"] for item in items])
        self.assertEqual(results[0], receipt("archive", items[0], replayed=True))
        self.assertEqual(results[-1], receipt("archive", items[-1], replayed=True))
        self.assertEqual([row["code"] for row in results[1:-1]],
                         ["held", "forbidden", "forbidden", "internal_error", "internal_error"])
        self.assertEqual(results[1]["message"], "Resolve active worker attempts. Release active reservations.")
        self.assertTrue(all(set(row) == {"plan_id", "ok", "code", "message"} and row["ok"] is False
                            for row in results[1:-1]))
        self.assertEqual(self.service.manage_plan.call_args_list,
                         [call("archive", items[i]) for i in (0, 1, 4, 5, 6)])
        self.assertNotIn(threading.get_ident(), worker_threads)
        self.assertNotIn("synthetic-owner-grant", str(payload))

    async def test_finish_reports_only_allowlisted_completion_requirements(self):
        item = target()
        self.service.manage_plan.side_effect = OutstandingRequirements(
            "conflict", "Cannot finish", [(2, "unfinished step"), (1, "unresolved resource use")],
        )
        status, payload = await self.request({"action": "finish", "targets": [item]})
        self.assertEqual((status, payload), (200, {"results": [{
            "plan_id": item["plan_id"], "ok": False, "code": "conflict",
            "message": "Complete or retire the remaining steps. Resolve outstanding resource use.",
        }]}))
        self.service.manage_plan.side_effect = DomainError(
            "conflict", f"Cannot finish. Outstanding requirements: 2 unfinished steps, 1 {item['orchestrator_token']}.",
        )
        status, payload = await self.request({"action": "finish", "targets": [item]})
        self.assertEqual((status, payload["results"][0]["code"]), (200, "conflict"))
        self.assertEqual(payload["results"][0]["message"],
                         "The action conflicts with the current plan state. Refresh the plan and try again.")
        self.assertNotIn(item["orchestrator_token"], str(payload))
        self.service.manage_plan.side_effect = DomainError(item["orchestrator_token"], "private diagnostic")
        status, payload = await self.request({"action": "finish", "targets": [item]})
        self.assertEqual((status, payload["results"][0]["code"]), (200, "internal_error"))
        self.assertNotIn(item["orchestrator_token"], str(payload))

    async def test_archive_accepts_one_hundred_targets_from_a_split_body(self):
        items = [target(n) for n in range(100)]
        body = json.dumps({"action": "archive", "targets": items}).encode()
        status, payload = await self.request(messages=[
            {"type": "http.request", "body": body[:512], "more_body": True},
            {"type": "http.request", "body": body[512:], "more_body": False},
        ])
        self.assertEqual((status, payload), (200, {"results": [receipt("archive", item) for item in items]}))

    async def test_each_single_action_is_forwarded(self):
        for action in ("finish", "pause", "resume", "restore"):
            with self.subTest(action=action):
                item = target()
                status, payload = await self.request({"action": action, "targets": [item]})
                self.assertEqual((status, payload), (200, {"results": [receipt(action, item)]}))
                self.service.manage_plan.assert_called_with(action, item)
