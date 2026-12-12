"""Dashboard tab membership, owner controls and cross-client persistence."""
import json
import unittest
import uuid
from dataclasses import replace
from urllib.parse import urlencode

from adaptive_planning.admin import initialize_installation, load_service_token
from adaptive_planning.app import build_app
from adaptive_planning.config import Config, LAN_CONTAINER_PORT
from tests.service_fixtures import make_service
from tests.test_service_dashboard import Page, root_navigation
from tests.test_service_http import call
from tests.test_service_plans import complete_all_steps, insert_attempt, insert_store_hold


class TestPlanTabs(unittest.TestCase):
    def setUp(self):
        self.fixture = self.enterContext(make_service())
        self.config = Config(self.fixture.directory, lan_base_url="http://192.168.1.12:8790")
        initialize_installation(self.config)
        self.app = self.client(self.config)
        self.host = ("host", b"127.0.0.1:8790")
        self.origin = ("origin", b"http://127.0.0.1:8790")
        self.authority = ("authorization", ("Bearer " + load_service_token(self.config)).encode())
        self.content_type = ("content-type", b"application/json")

    def client(self, config):
        app = build_app(config)
        self.addCleanup(app.state.close)
        return app

    def read(self, tab, *, app=None, **params):
        status, _, body = call(app or self.app, "GET", "/api/plan-index", [self.host],
                               urlencode(dict(tab=tab, **params)).encode())
        self.assertEqual(status, 200)
        page = json.loads(body)
        self.assertEqual(page["tab"], tab)
        return page

    def target(self, receipt, tab="open"):
        page = self.read(tab)
        item = next(row for row in page["plans"] if row["plan_id"] == receipt.current_metadata.plan_id)
        return {field: item[field] for field in ("plan_id", "generation", "revision", "ownership_version")} | {
            "epoch": page["epoch"], "key": str(uuid.uuid4()),
            "orchestrator_token": receipt.private.orchestrator_token,
        }

    def act(self, action, *targets):
        status, headers, body = call(self.app, "POST", "/api/plan-actions",
                                     [self.host, self.origin, self.authority, self.content_type],
                                     body=json.dumps(dict(action=action, targets=targets)).encode())
        self.assertEqual(status, 200)
        self.assertEqual(dict(headers)["cache-control"], "no-store")
        for target in targets:
            self.assertNotIn(target["orchestrator_token"].encode(), body)
        return json.loads(body)["results"]

    def test_global_counts_and_membership_follow_canonical_completion(self):
        owners = [self.fixture.create(creation_id=f"tabs-{i}") for i in range(4)]
        ids = [owner.current_metadata.plan_id for owner in owners]
        self.act("archive", self.target(owners[1]))
        complete_all_steps(self.fixture.store, ids[2])
        page = self.read("open", limit=1)
        self.assertEqual(page["counts"], dict(open=2, completed=1, archived=1))
        self.assertEqual([p["plan_id"] for p in page["plans"]], [ids[3]])
        self.assertEqual(self.read("open", limit=1, after=page["next_cursor"])["plans"][0]["plan_id"], ids[0])
        for tab, index in (("completed", 2), ("archived", 1)):
            with self.subTest(tab=tab):
                status, _, body = call(self.app, "GET", "/", [self.host], f"tab={tab}".encode())
                self.assertEqual(status, 200)
                self.assertEqual(root_navigation(body.decode())["plans"], [ids[index]])
                selected = [a["data-tab"] for _, a in Page(body.decode()).tags
                            if "data-tab" in a and a.get("aria-current") == "page"]
                self.assertEqual(selected, [tab])
                query = urlencode(dict(tab=tab, after=page["next_cursor"])).encode()
                self.assertEqual(call(self.app, "GET", "/api/plan-index", [self.host], query)[0], 409)
        complete_all_steps(self.fixture.store, ids[0])
        query = urlencode(dict(tab="open", after=page["next_cursor"])).encode()
        self.assertEqual(call(self.app, "GET", "/api/plan-index", [self.host], query)[0], 409)
        self.assertEqual(self.read("completed")["counts"], dict(open=1, completed=2, archived=1))
        insert_store_hold(self.fixture.store, self.fixture.epoch)
        self.assertEqual(self.read("open")["counts"], dict(open=3, completed=0, archived=1))
        for path in ("/", "/api/plan-index"):
            for query in (b"tab=other", b"tab=open&tab=archived", b"tab="):
                self.assertEqual(call(self.app, "GET", path, [self.host], query)[0], 400)

    def test_partial_archive_and_restore_are_visible_to_other_clients(self):
        first = self.fixture.create()
        second = self.fixture.create(creation_id="busy")
        third = self.fixture.create(creation_id="done")
        insert_attempt(self.fixture.store, second.current_metadata.plan_id, "attempt", "a", "active")
        complete_all_steps(self.fixture.store, third.current_metadata.plan_id)
        targets = [self.target(first), self.target(second), self.target(third, "completed")]
        results = self.act("archive", *targets)
        self.assertEqual([item["ok"] for item in results], [True, False, True])
        self.assertIn("worker", results[1]["message"])
        self.assertTrue(self.act("archive", *targets)[0]["replayed"])
        other = self.client(self.config)
        self.assertEqual(self.read("archived", app=other)["counts"], dict(open=1, completed=0, archived=2))
        self.assertEqual(call(other, "GET", "/plans/" + targets[0]["plan_id"], [self.host])[0], 200)
        self.assertTrue(self.act("restore", self.target(first, "archived"))[0]["ok"])
        self.assertTrue(self.act("restore", self.target(third, "archived"))[0]["ok"])
        self.assertEqual(self.read("completed", app=other)["plans"][0]["plan_id"], targets[2]["plan_id"])
        self.assertTrue(self.read("open", app=other)["plans"][-1]["paused"])
        self.assertFalse(self.act("resume", {**targets[0], "key": str(uuid.uuid4())})[0]["ok"])
        self.assertTrue(self.act("resume", self.target(first))[0]["ok"])
        self.assertIn("remaining steps", self.act("finish", self.target(first))[0]["message"])
        self.assertTrue(self.act("pause", self.target(first))[0]["ok"])
        complete_all_steps(self.fixture.store, targets[0]["plan_id"])
        self.assertEqual(self.act("finish", self.target(first))[0]["status"], "complete")
        self.assertEqual(self.read("completed", app=other)["counts"], dict(open=1, completed=2, archived=0))

    def test_controls_require_matched_origin_credentials_and_local_listener(self):
        published = self.client(replace(self.config, loopback_published=True))
        path = "/api/plan-actions"
        local = [self.host, self.origin, self.authority, self.content_type]
        self.assertEqual(call(self.app, "POST", path, [self.host, self.origin])[0], 401)
        self.assertEqual(call(self.app, "POST", path, [self.host, self.authority])[0], 403)
        lan = [("host", b"192.168.1.12:8790"), ("origin", b"http://192.168.1.12:8790")]
        self.assertEqual(call(published, "POST", path, [*lan, self.authority])[0], 403)
        self.assertIn(b'data-owner-controls="false"', call(published, "GET", "/", lan)[2])
        for service, port, allowed in ((self.app, 8790, False), (published, LAN_CONTAINER_PORT, False),
                                       (published, 8790, True)):
            async def listener(scope, receive, send):
                scope["client"] = ("192.168.1.70", 54321)
                scope["server"] = ("172.18.0.4", port)
                await service(scope, receive, send)

            status, _, body = call(listener, "GET", "/", [self.host])
            self.assertEqual(status, 200)
            self.assertIn(f'data-owner-controls="{str(allowed).lower()}"'.encode(), body)
            # Only a permitted origin and socket may reach JSON validation.
            self.assertEqual(call(listener, "POST", path, local, body=b"{}")[0], 400 if allowed else 403)
