"""Read-only dashboard projections, committed freshness and HTTP safety."""
from __future__ import annotations

import dataclasses
import hashlib
import json
import unittest
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

from adaptive_planning import plans
from adaptive_planning.admin import initialize_installation, load_service_token
from adaptive_planning.app import build_app
from adaptive_planning.app import PlanningService
from adaptive_planning.config import Config, http_allowlist
from tests.service_fixtures import checkpoint, draft, make_service, step
from tests.test_service_http import call
from tests.test_service_plans import complete_all_steps, dump, insert_attempt, insert_store_hold, set_step_state


class Page(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tags = []
        self.text = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def handle_data(self, data):
        self.text.append(data)


COMPACT_PLAN_KEYS = {"plan_id", "objective", "status", "revision", "published_at", "dashboard_url"}


def root_navigation(html):
    """Plan links and relative navigation queries from root HTML, read by href and visible text only."""
    page = Page(html)
    hrefs = [attrs["href"] for tag, attrs in page.tags if tag == "a" and "href" in attrs]
    navigation = {"after": [], "before": [], "first": []}
    for tag, attrs in page.tags:
        if tag != "a" or "href" not in attrs or "data-tab" in attrs:
            continue
        href = attrs["href"]
        parts = urlsplit(href)
        if parts.path in ("", "/") and not parts.scheme and not parts.netloc and parts.query:
            query = parse_qs(parts.query, keep_blank_values=True)
            kind = "after" if "after" in query else "before" if "before" in query else "first"
            navigation[kind].append(parts.query)
    plans = [unquote(href[len("/plans/"):]) for href in hrefs if href.startswith("/plans/")]
    return {"hrefs": hrefs, "plans": plans, "text": "".join(page.text), **navigation}


class TestService(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.f = make_service(self.root)
        self.p = self.f.create()
        self.plan_id = self.p.current_metadata.plan_id
        self.config = Config(self.root)
        initialize_installation(self.config)
        self.app = build_app(self.config)
        self.host, self.origin = http_allowlist(self.config)

    def request(self, path, *, query=b"", method="GET", authenticated=False, extra=()):
        headers = [("host", self.host.encode()), *extra]
        if authenticated:
            headers.append(("authorization", ("Bearer " + load_service_token(self.config)).encode()))
        return call(self.app, method, path, headers=headers, query=query)

    def test_multiple_plans_and_committed_freshness(self):
        from adaptive_planning.dashboard import render_plan_index

        other = self.f.create(creation_id="second-plan")
        html = render_plan_index(plans=self.f.service.list_plans())
        self.assertIn("/plans/" + self.plan_id, html)
        self.assertIn("/plans/" + other.current_metadata.plan_id, html)
        self.assertEqual(self.f.service.read_plan(self.plan_id).metadata.revision,
                         self.p.current_metadata.revision)
        self.assertIn("Rev #1", html)
        self.assertIn("2026-10-06T12:00:00+00:00", html)
        self.assertFalse([attrs for _, attrs in Page(html).tags if attrs.get("class") == "workflow-info"])

        def rolled_back(db):
            row = db.execute("SELECT payload FROM plans WHERE plan_id = ?", (self.plan_id,)).fetchone()
            payload = json.loads(row[0])
            payload["draft"]["objective"] = "NEVER COMMITTED"
            db.execute("UPDATE plans SET payload = ?, revision = 77 WHERE plan_id = ?",
                       (json.dumps(payload), self.plan_id))
            raise RuntimeError("synthetic rollback")

        with self.assertRaisesRegex(RuntimeError, "synthetic rollback"):
            self.f.store.write(rolled_back)
        self.assertEqual(render_plan_index(self.f.service.list_plans()), html)
        self.assertNotIn("NEVER COMMITTED", self.request("/")[2].decode())

    def test_composed_index_is_public_html_with_stable_links(self):
        other = self.f.create(creation_id="index-second")
        before = dump(self.f.store)
        status, headers, body = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", dict(headers)["content-type"])
        page = Page(body.decode())
        body_attrs = next(attrs for tag, attrs in page.tags if tag == "body")
        self.assertEqual(body_attrs["data-mode"], "service")
        self.assertEqual(body_attrs["data-plans-url"], "/api/plan-index?tab=open")
        links = [attrs.get("href") for tag, attrs in page.tags if tag == "a"]
        self.assertIn("/plans/" + self.plan_id, links)
        self.assertIn("/plans/" + other.current_metadata.plan_id, links)
        self.assertEqual(dump(self.f.store), before)

    def test_index_escapes_public_text_and_omits_absent_workflow(self):
        from adaptive_planning.dashboard import render_plan_index

        view = self.f.service.read_plan(self.plan_id)
        unsafe = '<script>globalThis.executed = true</script> & "quoted"'
        changed = dataclasses.replace(view, draft=dataclasses.replace(
            view.draft, objective=unsafe, workflow={"name": unsafe}))
        html = render_plan_index((changed, view))
        page = Page(html)
        self.assertIn(unsafe, "".join(page.text))
        scripts = [attrs for tag, attrs in page.tags if tag == "script"]
        self.assertEqual(scripts, [{"src": "/app.js"}])
        self.assertEqual(len([attrs for _, attrs in page.tags if attrs.get("class") == "workflow-info"]), 1)
        self.assertNotIn(self.p.private.orchestrator_token, html)

    def assert_measurement_recovery(self, headers, body):
        self.assertEqual(dict(headers)["cache-control"], "no-store")
        self.assertIn("content-security-policy", dict(headers))
        html = body.decode()
        page = Page(html)
        self.assertIn(("main", {"id": "main", "class": "workspace"}), page.tags)
        self.assertIn(("a", {"class": "skip-link", "href": "#main"}), page.tags)
        self.assertIn(("a", {"href": "/measurements", "aria-current": "page"}), page.tags)
        for tab in ("open", "completed", "archived"):
            self.assertIn(f'<a href="/?tab={tab}">{tab.title()} plans</a>', html)

    def test_measurements_overview_recovers_via_paged_plans_and_scoped_report(self):
        for n in range(99):
            self.f.create(creation_id=f"report-{n}")
        status, _, body = self.request("/measurements")
        self.assertEqual(status, 200)
        self.assertIn(b"All plans \xc2\xb7 100 in report", body)
        newest = self.f.create(creation_id="report-101").current_metadata.plan_id
        for query in (b"", b"limit=1", b"cohort=operational"):
            status, headers, body = self.request("/measurements", query=query)
            self.assertEqual(status, 200)
            self.assertIn("text/html", dict(headers)["content-type"])
            self.assertIn(b'<a href="/">Choose a plan</a>', body)
            self.assert_measurement_recovery(headers, body)
            self.assertNotIn(b"in report", body)
        status, _, body = self.request("/api/measurements", query=b"limit=1")
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(body)["error"]["code"], "limit_exceeded")

        for tab in ("open", "completed", "archived"):
            status, _, listing = self.request("/", query=f"tab={tab}".encode())
            self.assertEqual(status, 200)
            self.assertIn(f'data-plan-tab="{tab}"', listing.decode())
        index = root_navigation(self.request("/")[2].decode())
        self.assertEqual(len(index["plans"]), plans.PLAN_INDEX_DEFAULT)
        self.assertTrue(index["after"])
        self.assertIn(newest, index["plans"])
        page = Page(self.request("/plans/" + newest)[2].decode())
        link, = [a["href"] for t, a in page.tags if t == "a" and a.get("id") == "measurements-link"]
        self.assertEqual(link, "/measurements?" + urlencode({"plan_id": newest}))
        status, _, body = self.request("/measurements", query=urlsplit(link).query.encode())
        self.assertEqual(status, 200)
        self.assertIn(b"Selected plan \xc2\xb7 1 in report", body)
        self.assertIn(newest.encode(), body)
        self.assertNotIn(self.plan_id.encode(), body)
        self.assertIn("receipt_contract", self.f.service.read_measurements(newest, limit=1))

    def test_single_plan_observation_limit_remains_explicit(self):
        from adaptive_planning import measurement_service, measurements
        self.assertEqual(measurements.MAX_ROWS, 20000)
        with measurement_service.ledger(self.f.service)._connect() as db:
            db.executemany("INSERT INTO observations(epoch,plan_id,source_record_id,digest,payload) "
                           "VALUES(?,?,?,'unused','{}')",
                           ((self.p.current_metadata.epoch, self.plan_id, str(n)) for n in range(20001)))
        query = urlencode({"plan_id": self.plan_id, "limit": 1}).encode()
        status, _, body = self.request("/api/measurements", query=query)
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(body)["error"]["code"], "limit_exceeded")
        status, headers, body = self.request("/measurements", query=query)
        self.assertEqual(status, 413)
        self.assertIn("text/html", dict(headers)["content-type"])
        self.assert_measurement_recovery(headers, body)
        self.assertIn(b"selected plan", body)
        self.assertNotIn(b"in report", body)

    def test_plan_page_uses_external_assets_and_public_attribute_configuration(self):
        status, headers, body = self.request("/plans/" + self.plan_id)
        self.assertEqual(status, 200)
        page = Page(body.decode())
        attrs = next(attrs for tag, attrs in page.tags if tag == "body")
        self.assertEqual(attrs["data-mode"], "service")
        self.assertEqual(attrs["data-plan-id"], self.plan_id)
        self.assertEqual(attrs["data-plan-url"], "/api/plans/" + self.plan_id + "?readiness=1")
        self.assertEqual(attrs["data-coordination-url"], "/api/plans/" + self.plan_id + "/coordination")
        self.assertEqual(attrs["data-events-url"], "/api/plans/" + self.plan_id + "/events")
        self.assertEqual(attrs["data-recovery-warnings-url"], "/api/plans/" + self.plan_id + "/recovery-warnings")
        self.assertEqual(len([attrs for _, attrs in page.tags if attrs.get("id") == "recovery-warnings"]), 1)
        self.assertEqual([a for t, a in page.tags if t == "script"], [{"defer": None, "src": "/app.js"}])
        self.assertIn("Host edits are not controlled", body.decode())
        self.assertIn("read-only", body.decode().lower())
        self.assertNotIn(self.p.private.orchestrator_token, body.decode())
        self.assertEqual(dict(headers)["cache-control"], "no-store")
        query_status, _, query_body = self.request("/plans/" + self.plan_id,
                                                  query=b"token=untrusted-query-marker&limit=malicious")
        self.assertEqual(query_status, 200)
        self.assertEqual(query_body, body)
        self.assertNotIn(b"untrusted-query-marker", query_body)

    def warning_app(self, threshold=6):
        from starlette.applications import Starlette
        from adaptive_planning.dashboard import dashboard_routes
        self.f.service = PlanningService(self.f.store, base_url="http://127.0.0.1:8790", clock=self.f.clock,
                                         stale_seconds=threshold)
        self.app = Starlette(routes=dashboard_routes(self.f.service))

    def warnings(self, method="GET"):
        return self.request("/api/plans/" + self.plan_id + "/recovery-warnings", method=method)

    def test_recovery_warnings_are_pure_custom_policy_and_time_only_observations(self):
        self.warning_app()
        assigned = self.f.assign(self.p)
        before = dump(self.f.store)
        self.f.clock.advance(5)
        status, headers, body = self.warnings()
        self.assertEqual(status, 200)
        first = json.loads(body)
        self.assertEqual(set(first), {"metadata", "store_sequence", "observed_at", "threshold_seconds", "overdue", "unassessable_activity"})
        self.assertEqual((first["threshold_seconds"], first["overdue"], first["unassessable_activity"]), (6, [], []))
        self.f.clock.advance(1)
        status, _, body = self.warnings()
        second = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(second["metadata"], first["metadata"])
        self.assertEqual(second["store_sequence"], first["store_sequence"])
        self.assertNotEqual(second["observed_at"], first["observed_at"])
        self.assertEqual(second["overdue"], [{"attempt_id": assigned.committed["attempt_id"], "version": 1,
            "state": "assigned", "last_activity": "2026-10-06T12:00:00+00:00"}])
        self.assertEqual(dict(headers)["cache-control"], "no-store")
        self.assertNotIn(self.p.private.orchestrator_token.encode(), body)
        self.assertNotIn(assigned.private.attempt_token.encode(), body)
        self.assertNotIn(b"context", body)
        status, _, body = self.warnings("HEAD")
        self.assertEqual((status, body), (200, b""))
        self.assertEqual(dump(self.f.store), before)

    def test_recovery_warnings_cover_all_current_attempts_beyond_summary(self):
        self.warning_app()
        self.p = self.f.create(steps=tuple(step(f"s{i}") for i in range(102)), creation_id="warning-pages")
        self.plan_id = self.p.current_metadata.plan_id
        for i in range(102):
            self.f.assign(self.p, f"s{i}")
        before = dump(self.f.store)
        self.f.clock.advance(6)
        status, _, body = self.warnings()
        self.assertEqual(status, 200)
        value = json.loads(body)
        self.assertEqual(len(value["overdue"]), 102)
        self.assertEqual(len({item["attempt_id"] for item in value["overdue"]}), 102)
        view = self.f.service.read_plan(self.plan_id)
        self.assertLess(len(view.coordination.attempts), 102)
        self.assertEqual(value["metadata"], plans.to_jsonable(view.metadata))
        self.assertEqual(value["store_sequence"], view.coordination.store_sequence)
        self.assertEqual(dump(self.f.store), before)

    def test_recovery_warnings_states_malformed_timestamps_and_foreign_store_watermark(self):
        self.warning_app()
        assigned = self.f.assign(self.p)
        active = self.f.start(self.p, self.f.assign(self.p, "b"))
        self.f.submit(self.p, active, checkpoint())
        self.f.clock.advance(6)
        status, _, body = self.warnings()
        value = json.loads(body)
        self.assertEqual({item["state"] for item in value["overdue"]}, {"assigned", "submitted"})
        first_sequence = value["store_sequence"]
        first_metadata = value["metadata"]
        self.f.create(creation_id="foreign-warning-watermark")
        value = json.loads(self.warnings()[2])
        self.assertEqual(value["metadata"], first_metadata)
        self.assertGreater(value["store_sequence"], first_sequence)
        def malformed(db):
            row = db.execute("SELECT payload FROM attempts WHERE plan_id=? AND attempt_id=?",
                             (self.plan_id, assigned.committed["attempt_id"])).fetchone()
            data = json.loads(row[0])
            data["last_activity"] = "2026-10-06T12:00:00"
            db.execute("UPDATE attempts SET payload=? WHERE plan_id=? AND attempt_id=?",
                       (json.dumps(data), self.plan_id, assigned.committed["attempt_id"]))
            db.execute("UPDATE attempts SET state='accepted' WHERE plan_id=? AND attempt_id=?",
                       (self.plan_id, active.committed["attempt_id"]))
        self.f.store.write(malformed)
        before = dump(self.f.store)
        value = json.loads(self.warnings()[2])
        self.assertEqual(value["overdue"], [])
        self.assertEqual([item["attempt_id"] for item in value["unassessable_activity"]], [assigned.committed["attempt_id"]])
        self.assertEqual(dump(self.f.store), before)

    def test_recovery_warning_read_never_sweeps_and_excludes_recorded_stale(self):
        self.warning_app()
        active = self.f.start(self.p, self.f.assign(self.p))
        self.f.clock.advance(6)
        self.assertEqual(json.loads(self.warnings()[2])["overdue"][0]["state"], "active")
        self.f.service.execute(self.f.command("sweep_stale", {}, receipt=self.p))
        before = dump(self.f.store)
        self.assertEqual(json.loads(self.warnings()[2])["overdue"], [])
        self.assertEqual(self.f.service.read_plan(self.plan_id).coordination.attempts[0].state, "stale")
        self.assertEqual(dump(self.f.store), before)

    def test_recovery_unassessable_activity_keeps_exact_canonical_display_tuple(self):
        self.warning_app()
        active = self.f.start(self.p, self.f.assign(self.p))
        self.f.clock.advance(6)
        for activity in (None, "", "not-a-timestamp", "2026-10-06T12:00:00", "2026-10-06T12:00:07+00:00"):
            with self.subTest(activity=activity):
                def mutate(db):
                    row = db.execute("SELECT payload FROM attempts WHERE plan_id=? AND attempt_id=?",
                                     (self.plan_id, active.committed["attempt_id"])).fetchone()
                    data = json.loads(row[0])
                    if activity is None:
                        data.pop("last_activity", None)
                    else:
                        data["last_activity"] = activity
                    db.execute("UPDATE attempts SET payload=? WHERE plan_id=? AND attempt_id=?",
                               (json.dumps(data), self.plan_id, active.committed["attempt_id"]))
                self.f.store.write(mutate)
                before = hashlib.sha256(repr(dump(self.f.store)).encode()).hexdigest()
                value = json.loads(self.warnings()[2])
                current = self.f.service.read_plan(self.plan_id).coordination.attempts[0]
                self.assertEqual(value["overdue"], [])
                self.assertEqual(value["unassessable_activity"], [{"attempt_id": current.attempt_id,
                    "version": current.version, "state": current.state, "last_activity": current.last_activity}])
                self.assertEqual(hashlib.sha256(repr(dump(self.f.store)).encode()).hexdigest(), before)

    def test_recovery_warning_endpoint_rejects_queries_and_missing_plan(self):
        self.warning_app()
        before = dump(self.f.store)
        status, _, _ = self.request("/api/plans/" + self.plan_id + "/recovery-warnings", query=b"now=1")
        self.assertEqual(status, 400)
        self.assertEqual(self.request("/api/plans/missing/recovery-warnings")[0], 404)
        self.assertEqual(dump(self.f.store), before)

    def test_public_json_matches_committed_projections_without_tokens(self):
        before = dump(self.f.store)
        endpoints = {
            "/api/plans": {"plans": plans.to_jsonable(self.f.service.list_plans(include_terminal=True))},
            "/api/plans/" + self.plan_id: plans.to_jsonable(self.f.service.read_plan(self.plan_id)),
            "/api/plans/" + self.plan_id + "/coordination":
                plans.to_jsonable(self.f.service.read_coordination(self.plan_id)),
            "/api/plans/" + self.plan_id + "/events":
                {"events": plans.to_jsonable(self.f.service.read_events(self.plan_id))},
        }
        for path, expected in endpoints.items():
            with self.subTest(path=path):
                status, headers, body = self.request(path)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body), expected)
                self.assertEqual(dict(headers)["cache-control"], "no-store")
                self.assertNotIn(self.p.private.orchestrator_token.encode(), body)
                self.assertFalse(any(k.startswith("access-control-") for k, _ in headers))
        self.assertEqual(dump(self.f.store), before)

    def test_coordination_pages_and_revision_conflicts_are_public(self):
        insert_attempt(self.f.store, self.plan_id, "att-a", "a", "active")
        insert_attempt(self.f.store, self.plan_id, "att-b", "b", "active")
        path = "/api/plans/" + self.plan_id + "/coordination"
        status, _, body = self.request(path, query=b"limit=1")
        self.assertEqual(status, 200)
        first = json.loads(body)
        self.assertEqual(len(first["items"]), 1)
        self.assertEqual(first["total_counts"]["attempts"], 2)
        from urllib.parse import urlencode
        query = urlencode({"after": first["next_cursor"], "limit": 1}).encode()
        status, _, body = self.request(path, query=query)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["items"][0]["value"]["attempt_id"], "att-b")
        self.f.service.execute(self.f.command("revise_plan", {
            "draft": self.f.service.read_plan(self.plan_id).draft,
            "reason": "committed revision", "authorization_change": None,
            "retire_steps": (),
        }, receipt=self.p))
        status, _, body = self.request(path, query=query)
        self.assertEqual(status, 409)
        error = json.loads(body)["error"]
        self.assertEqual(error["code"], "conflict")
        self.assertEqual(error["current_metadata"]["revision"], 2)

    def test_event_after_sequence_does_not_skip_backlog(self):
        path = "/api/plans/" + self.plan_id + "/events"
        published = self.f.service.read_events(self.plan_id)[0]
        self.f.service.execute(self.f.command("takeover", {
            "expected_ownership_version": 1, "reason": "synthetic second event",
        }, receipt=self.p))
        status, _, body = self.request(path, query=b"limit=1")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["events"][0]["sequence"], published.sequence)
        status, _, body = self.request(path, query=f"after={published.sequence}&limit=1".encode())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["events"][0]["kind"], "takeover")

    def test_invalid_queries_not_found_and_read_only_methods(self):
        for suffix, query in (("events", b"after=-1"), ("events", b"after=1.5"),
                              ("events", b"limit=0"), ("coordination", b"limit=501"),
                              ("coordination", b"limit=true"), ("events", b"limit=1&limit=2"),
                              ("events", b"unexpected=x")):
            with self.subTest(suffix=suffix, query=query):
                status, _, body = self.request("/api/plans/" + self.plan_id + "/" + suffix, query=query)
                self.assertEqual(status, 400)
                self.assertEqual(json.loads(body)["error"]["code"], "invalid")
        status, _, body = self.request("/api/plans/missing")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body)["error"]["code"], "not_found")
        before = dump(self.f.store)
        with self.assertLogs("adaptive_planning.http", level="WARNING"):
            self.assertEqual(self.request("/api/plans", method="POST")[0], 401)
        # The root MCP mount may answer 404 after the dashboard's GET-only route
        # declines this method. Neither response enables a mutation handler.
        self.assertIn(self.request("/api/plans", method="POST", authenticated=True)[0], (404, 405))
        self.assertEqual(dump(self.f.store), before)

    def test_dashboard_keeps_host_origin_and_mcp_request_boundaries(self):
        with self.assertLogs("adaptive_planning.http", level="WARNING"):
            for path in ("/", "/app.js", "/api/plans", "/plans/" + self.plan_id):
                self.assertEqual(call(self.app, path=path, headers=(("host", b"evil.example"),))[0], 403)
                self.assertEqual(self.request(path, extra=(("origin", b"https://evil.example"),))[0], 403)
            self.assertEqual(self.request("/mcp")[0], 401)

    def test_packaged_assets_and_csp_disallow_inline_and_framing(self):
        for path, media in (("/", "text/html"), ("/plans/" + self.plan_id, "text/html"),
                            ("/app.js", "javascript"), ("/style.css", "text/css")):
            with self.subTest(path=path):
                status, headers, body = self.request(path)
                self.assertEqual(status, 200)
                values = dict(headers)
                self.assertIn(media, values["content-type"])
                csp = values["content-security-policy"]
                self.assertIn("script-src 'self'", csp)
                self.assertIn("style-src 'self'", csp)
                self.assertIn("frame-ancestors 'none'", csp)
                self.assertIn("object-src 'none'", csp)
                self.assertNotIn("unsafe-inline", csp)
                self.assertNotIn("unsafe-eval", csp)
                self.assertEqual(values["x-content-type-options"], "nosniff")
                self.assertTrue(body)

    def test_installed_asset_lookup_precedes_checkout_fallback(self):
        installed = self.root / "synthetic-package"
        assets = installed / "assets" / "dashboard"
        assets.mkdir(parents=True)
        (assets / "style.css").write_text("/* installed stylesheet */")
        with mock.patch("adaptive_planning.dashboard.resources.files", return_value=installed):
            status, _, body = self.request("/style.css")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"/* installed stylesheet */")

    def test_aggregate_public_size_failure_is_not_truncated(self):
        self.f.create(creation_id="aggregate-second")
        one = plans.canonical_bytes(self.f.service.read_plan(self.plan_id))
        with mock.patch("adaptive_planning.plans.MAX_PAGE_BYTES", len(one) + 8):
            self.assertEqual(self.request("/api/plans/" + self.plan_id)[0], 200)
            status, _, body = self.request("/api/plans")
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(body)["error"]["code"], "limit_exceeded")
        self.assertNotIn("plans", json.loads(body))

    def test_oversized_coordination_row_is_reported_without_truncation(self):
        insert_attempt(self.f.store, self.plan_id, "large", "a", "active", {"last_activity": "X" * 2000})
        with mock.patch("adaptive_planning.plans.MAX_PAGE_BYTES", 1000):
            status, _, body = self.request("/api/plans/" + self.plan_id + "/coordination")
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(body)["error"]["code"], "limit_exceeded")

    def test_corrupt_reads_keep_constant_public_500(self):
        self.f.store.write(lambda db: db.execute("UPDATE plans SET payload = ? WHERE plan_id = ?",
                                                ('{CORRUPT PRIVATE MARKER', self.plan_id)))
        with self.assertLogs("adaptive_planning.http", level="ERROR") as logs:
            status, _, body = self.request("/api/plans/" + self.plan_id)
        self.assertEqual(status, 500)
        self.assertEqual(json.loads(body), {"error": {
            "code": "internal_error", "message": "The request could not be completed."}})
        self.assertNotIn("CORRUPT PRIVATE MARKER", body.decode() + " ".join(logs.output))

    def test_actual_aggregate_capacity_keeps_compact_index_and_root_available(self):
        created, tokens = [self.plan_id], [self.p.private.orchestrator_token]
        for n in (1, 2):
            large = dataclasses.replace(draft(), objective="Synthetic independent capacity " + str(n),
                                        facts=("x" * 10000,) * 600)
            receipt = self.f.service.execute(self.f.command("create_plan", {
                "creation_id": "independent-capacity-" + str(n), "draft": large,
                "new_plan_intent": "Synthetic independent capacity plan " + str(n) + " for the compact index"}))
            created.append(receipt.current_metadata.plan_id)
            tokens.append(receipt.private.orchestrator_token)
        self.assertEqual(len(set(created)), 3)
        for plan_id in created:
            with self.subTest(plan_id=plan_id):
                self.assertEqual(self.request("/api/plans/" + plan_id)[0], 200)
        status, _, body = self.request("/api/plans")
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(body)["error"]["code"], "limit_exceeded")
        status, _, body = self.request("/api/plan-index")
        self.assertEqual(status, 200)
        self.assertLess(len(body), 100_000)
        self.assertNotIn(b"x" * 1000, body)
        index = json.loads(body)
        self.assertEqual(len(index["plans"]), 3)
        self.assertEqual({item["plan_id"] for item in index["plans"]}, set(created))
        for item in index["plans"]:
            view = self.f.service.read_plan(item["plan_id"])
            self.assertEqual(set(item), COMPACT_PLAN_KEYS)
            self.assertEqual({key: item[key] for key in COMPACT_PLAN_KEYS - {"dashboard_url"}}, {
                "plan_id": view.plan_id, "objective": view.draft.objective, "status": view.status,
                "revision": view.metadata.revision, "published_at": view.published_at})
            url = urlsplit(item["dashboard_url"])
            self.assertTrue(url.scheme and url.netloc)
            self.assertEqual((url.path, url.query, url.fragment), ("/plans/" + quote(item["plan_id"], safe=""), "", ""))
        status, _, html = self.request("/")
        self.assertEqual(status, 200)
        self.assertNotIn(b"x" * 1000, html)
        root = root_navigation(html.decode())
        self.assertEqual(len(root["plans"]), 3)
        self.assertEqual(set(root["plans"]), set(created))
        self.assertFalse([href for href in root["hrefs"] if urlsplit(href).scheme or urlsplit(href).netloc])
        for token in tokens:
            self.assertNotIn(token.encode(), body + html)
        for plan_id in created:
            self.assertIn(plan_id, root["text"])

    def test_compact_plan_index_and_root_pages_cover_all_plans_newest_first(self):
        second = self.f.create(creation_id="index-page-second").current_metadata.plan_id
        third = self.f.create(creation_id="index-page-third").current_metadata.plan_id
        expected = [third, second, self.plan_id]
        stored = dump(self.f.store)

        def read(**query):
            status, _, body = self.request("/api/plan-index", query=urlencode(query).encode())
            self.assertEqual(status, 200)
            value = json.loads(body)
            self.assertLessEqual({"plans", "next_cursor", "previous_cursor"}, set(value))
            metadata = value["metadata"] if isinstance(value.get("metadata"), dict) else value
            self.assertLessEqual({"epoch", "collection_fence", "store_sequence"}, set(metadata))
            for item in value["plans"]:
                extras = {"generation", "ownership_version", "paused"} if "tab" in query else set()
                self.assertEqual(set(item), COMPACT_PLAN_KEYS | extras)
            return value

        def ids(value):
            return [item["plan_id"] for item in value["plans"]]

        everything = read()
        self.assertEqual(ids(everything), expected)
        self.assertEqual((everything["next_cursor"], everything["previous_cursor"]), (None, None))
        forward = [read(limit=1)]
        for _ in expected:
            if forward[-1]["next_cursor"] is None:
                break
            forward.append(read(after=forward[-1]["next_cursor"], limit=1))
        else:
            self.fail("Forward paging did not reach the final page")
        self.assertEqual([ids(page) for page in forward], [[plan_id] for plan_id in expected])
        self.assertIsNone(forward[0]["previous_cursor"])
        self.assertTrue(all(page["previous_cursor"] for page in forward[1:]))
        reverse = [forward[-1]]
        for _ in expected:
            if reverse[-1]["previous_cursor"] is None:
                break
            reverse.append(read(before=reverse[-1]["previous_cursor"], limit=1))
        else:
            self.fail("Reverse paging did not reach the newest page")
        self.assertEqual([ids(page) for page in reverse], [[plan_id] for plan_id in reversed(expected)])
        self.assertTrue(all(page["next_cursor"] for page in reverse[1:]))
        wide = read(before=forward[-1]["previous_cursor"], limit=2)
        self.assertEqual(ids(wide), [third, second])
        self.assertIsNone(wide["previous_cursor"])
        self.assertTrue(wide["next_cursor"])

        def root(query):
            status, _, body = self.request("/", query=query.encode())
            self.assertEqual(status, 200)
            view = root_navigation(body.decode())
            for key in ("after", "before", "first"):
                for link in view[key]:
                    self.assertEqual(parse_qs(link).get("limit"), ["1"])
                    self.assertEqual(parse_qs(link).get("tab"), ["open"])
            for label, key in (("Older", "after"), ("Newer", "before"), ("First", "first")):
                if view[key]:
                    self.assertIn(label, view["text"])
            return view

        filtered = [read(tab="open", limit=1)]
        for _ in expected[1:]:
            filtered.append(read(tab="open", limit=1, after=filtered[-1]["next_cursor"]))
        self.assertEqual([ids(page) for page in filtered], [[plan_id] for plan_id in expected])
        views = [root("limit=1")]
        for _ in expected:
            if not views[-1]["after"]:
                break
            link = views[-1]["after"][0]
            self.assertEqual(parse_qs(link).get("after"), [filtered[len(views) - 1]["next_cursor"]])
            views.append(root(link))
        else:
            self.fail("Root Older links did not reach the final page")
        self.assertEqual([view["plans"] for view in views], [[plan_id] for plan_id in expected])
        self.assertTrue(views[0]["after"])
        self.assertEqual(views[0]["before"], [])
        self.assertTrue(all(view["before"] and view["first"] for view in views[1:]))
        walked = [views[-1]]
        for _ in expected:
            if not walked[-1]["before"]:
                break
            link = walked[-1]["before"][0]
            self.assertEqual(parse_qs(link).get("before"), [filtered[len(expected) - len(walked)]["previous_cursor"]])
            walked.append(root(link))
        else:
            self.fail("Root Newer links did not reach the first page")
        self.assertEqual([view["plans"] for view in walked], [[plan_id] for plan_id in reversed(expected)])
        first = views[-1]["first"][0]
        self.assertEqual(parse_qs(first), {"limit": ["1"], "tab": ["open"]})
        self.assertEqual(root(first)["plans"], [third])
        self.assertEqual(dump(self.f.store), stored)

    def test_compact_plan_index_rejects_invalid_queries_and_foreign_cursors(self):
        self.f.create(creation_id="index-invalid-second")
        insert_attempt(self.f.store, self.plan_id, "cursor-a", "a", "active")
        insert_attempt(self.f.store, self.plan_id, "cursor-b", "b", "active")
        coordination_cursor = self.f.service.read_coordination(self.plan_id, limit=1).next_cursor
        self.assertTrue(coordination_cursor)
        status, _, body = self.request("/api/plan-index", query=b"limit=1")
        self.assertEqual(status, 200)
        valid = json.loads(body)["next_cursor"]
        self.assertTrue(valid)
        queries = [b"unexpected=x", b"limit=1&limit=2", b"limit=1&unexpected=x", b"limit=",
                   b"limit=0", b"limit=101", b"limit=-1", b"limit=true", b"limit=1.5",
                   urlencode([("after", valid), ("after", valid)]).encode(),
                   urlencode([("before", valid), ("before", valid)]).encode(),
                   urlencode({"after": valid, "before": valid}).encode(),
                   urlencode({"after": valid, "before": valid, "limit": 1}).encode(),
                   urlencode({"after": valid, "unexpected": "x"}).encode(),
                   urlencode({"after": valid, "limit": 0}).encode(),
                   urlencode({"before": valid, "limit": 101}).encode()]
        for name in ("after", "before"):
            for cursor in ("not-a-cursor", "!!!", "A" * 20000, coordination_cursor):
                queries.append(urlencode({name: cursor, "limit": 1}).encode())
        stored = dump(self.f.store)
        for query in queries:
            with self.subTest(query=query[:120]):
                status, _, body = self.request("/api/plan-index", query=query)
                self.assertEqual(status, 400)
                self.assertEqual(json.loads(body)["error"]["code"], "invalid")
        self.assertEqual(dump(self.f.store), stored)
        self.assertEqual(self.request("/api/plan-index", query=urlencode({"after": valid, "limit": 1}).encode())[0], 200)

    def test_plan_index_cursor_survives_existing_changes_but_not_inserts_or_epoch(self):
        other = self.f.create(creation_id="cursor-lifecycle-second").current_metadata.plan_id

        def page(**query):
            status, _, body = self.request("/api/plan-index", query=urlencode(query).encode())
            self.assertNotEqual(status, 404, "/api/plan-index endpoint is missing")
            return status, json.loads(body)

        def identities(value):
            return ([item["plan_id"] for item in value["plans"]], value["next_cursor"],
                    value["previous_cursor"], value["epoch"], value["collection_fence"])

        status, first = page(limit=1)
        self.assertEqual(status, 200)
        self.assertEqual([item["plan_id"] for item in first["plans"]], [other])
        cursor = first["next_cursor"]
        self.assertTrue(cursor)
        status, baseline = page(after=cursor, limit=1)
        self.assertEqual(status, 200)
        self.assertEqual([item["plan_id"] for item in baseline["plans"]], [self.plan_id])
        self.assertEqual(set(baseline["plans"][0]), COMPACT_PLAN_KEYS)
        sequences = [baseline["store_sequence"]]

        def assert_continuation_survives():
            status, current = page(after=cursor, limit=1)
            self.assertEqual(status, 200)
            self.assertEqual(identities(current), identities(baseline))
            self.assertGreater(current["store_sequence"], sequences[-1])
            sequences.append(current["store_sequence"])

        self.f.service.execute(self.f.command("revise_plan", {
            "draft": self.f.service.read_plan(self.plan_id).draft, "reason": "cursor-preserving revision",
            "authorization_change": None, "retire_steps": ()}, receipt=self.p))
        assert_continuation_survives()
        active = self.f.start(self.p, self.f.assign(self.p))
        assert_continuation_survives()
        heartbeat = self.f.command("report_activity", {
            "origin_worker": "worker-a", "relay": None, "observed_activity": "cursor heartbeat",
        }, receipt=self.p, attempt=active)
        self.f.service.execute(dataclasses.replace(heartbeat, expected_revision=None, ownership_version=None))
        assert_continuation_survives()
        newest = self.f.create(creation_id="cursor-lifecycle-inserted").current_metadata.plan_id
        status, error = page(after=cursor, limit=1)
        self.assertEqual(status, 409)
        self.assertEqual(error["error"]["code"], "conflict")
        status, headers, body = self.request("/", query=urlencode({"after": cursor, "limit": 1}).encode())
        self.assertIn(status, (200, 409))
        self.assertIn("text/html", dict(headers)["content-type"])
        html = body.decode()
        self.assertFalse(html.lstrip().startswith("{"))
        navigation = root_navigation(html)
        visible = navigation["text"].lower()
        self.assertTrue("changed" in visible or "restart" in visible, visible)
        self.assertIn("First", navigation["text"])
        firsts = [link for link in navigation["first"] if parse_qs(link) == {"limit": ["1"], "tab": ["open"]}]
        self.assertEqual(len(firsts), 1)
        status, _, body = self.request("/", query=firsts[0].encode())
        self.assertEqual(status, 200)
        self.assertEqual(root_navigation(body.decode())["plans"], [newest])
        status, fresh = page(limit=1)
        self.assertEqual((status, [item["plan_id"] for item in fresh["plans"]]), (200, [newest]))
        fresh_cursor = fresh["next_cursor"]
        self.assertTrue(fresh_cursor)
        self.assertEqual(page(after=fresh_cursor, limit=1)[0], 200)
        self.f.store.write(lambda db: db.execute(
            "UPDATE installation SET epoch=? WHERE id=1", ("00000000-0000-4000-8000-000000000001",)))
        status, error = page(after=fresh_cursor, limit=1)
        self.assertEqual(status, 409)
        self.assertEqual(error["error"]["code"], "conflict")

    def test_compact_and_full_status_match_canonical_authority_and_malformed_authority_fails_closed(self):
        def revised(receipt, **changes):
            base = self.f.service.read_plan(receipt.current_metadata.plan_id).draft
            self.f.service.execute(self.f.command("revise_plan", {
                "draft": dataclasses.replace(base, **changes), "reason": "synthetic canonical status",
                "authorization_change": None, "retire_steps": ()}, receipt=receipt))

        running = self.f.create(creation_id="canonical-running").current_metadata.plan_id
        set_step_state(self.f.store, running, "a", "in-progress")
        insert_attempt(self.f.store, running, "canonical-running-attempt", "a", "active")
        blocked_receipt = self.f.create(creation_id="canonical-blocked")
        revised(blocked_receipt, block_reason="needs input")
        stopped_receipt = self.f.create(creation_id="canonical-stopped")
        revised(stopped_receipt, stop_reason="user stopped")
        complete = self.f.create(creation_id="canonical-complete").current_metadata.plan_id
        complete_all_steps(self.f.store, complete)
        blocked = blocked_receipt.current_metadata.plan_id
        stopped = stopped_receipt.current_metadata.plan_id

        def assert_canonical(expected):
            for plan_id, literal in expected.items():
                with self.subTest(plan_id=plan_id, literal=literal):
                    self.assertEqual(self.f.service.read_plan(plan_id).status, literal)
                    status, _, body = self.request("/api/plans/" + plan_id)
                    self.assertEqual(status, 200)
                    self.assertEqual(json.loads(body)["status"], literal)
            status, _, body = self.request("/api/plan-index")
            self.assertEqual(status, 200)
            self.assertEqual({item["plan_id"]: item["status"] for item in json.loads(body)["plans"]}, expected)

        assert_canonical({self.plan_id: "planning", running: "running", blocked: "blocked",
                          stopped: "stopped", complete: "complete"})
        insert_store_hold(self.f.store, self.f.store.installation_epoch())
        assert_canonical({self.plan_id: "blocked", running: "blocked", blocked: "blocked",
                          stopped: "stopped", complete: "blocked"})
        for stop_reason in ("", 7, ["user stopped"]):
            def corrupt(db):
                row = db.execute("SELECT payload FROM plans WHERE plan_id = ?", (stopped,)).fetchone()
                payload = json.loads(row[0])
                payload["draft"]["stop_reason"] = stop_reason
                db.execute("UPDATE plans SET payload = ? WHERE plan_id = ?", (json.dumps(payload), stopped))
            self.f.store.write(corrupt)
            for path in ("/api/plans/" + stopped, "/api/plan-index"):
                with self.subTest(stop_reason=stop_reason, path=path):
                    status, _, body = self.request(path)
                    self.assertEqual(status, 400)
                    decoded = json.loads(body)
                    self.assertEqual(set(decoded), {"error"})
                    self.assertEqual(decoded["error"]["code"], "invalid")

    def test_plan_index_rejects_out_of_range_cursor_keys(self):
        import base64

        status, _, body = self.request("/api/plan-index")
        self.assertEqual(status, 200)
        data = json.loads(body)
        epoch = data["epoch"]
        fence = data["collection_fence"]
        count, max_rowid = fence["count"], fence["max_rowid"]

        def make_cursor(direction, key):
            raw = json.dumps({"c": count, "d": direction, "e": epoch, "k": key, "m": max_rowid,
                              "t": "plan-index", "v": 1},
                             sort_keys=True, separators=(",", ":")).encode("utf-8")
            return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

        for direction in ("after", "before"):
            for key in (2**63, 2**63 - 1):
                cursor = make_cursor(direction, key)
                status, _, body = self.request("/api/plan-index", query=urlencode({direction: cursor, "limit": 1}).encode())
                self.assertEqual(status, 400)
                decoded = json.loads(body)
                self.assertEqual(set(decoded), {"error"})
                self.assertEqual(decoded["error"]["code"], "invalid")
                self.assertNotIn("Traceback", body.decode())
                self.assertNotIn("sqlite", body.decode().lower())

    def test_plan_index_navigation_accepts_largest_stored_rowid(self):
        second = self.f.create(creation_id="largest-rowid-second").current_metadata.plan_id
        third = self.f.create(creation_id="largest-rowid-third").current_metadata.plan_id
        self.f.store.write(lambda db: db.execute(
            "UPDATE plans SET rowid = ? WHERE plan_id = ?", (9223372036854775807, self.plan_id)))
        status, _, body = self.request("/api/plan-index", query=b"limit=1")
        self.assertEqual(status, 200)
        page1 = json.loads(body)
        self.assertEqual([p["plan_id"] for p in page1["plans"]], [self.plan_id])
        next_cursor = page1["next_cursor"]
        self.assertTrue(next_cursor)
        status, _, body = self.request("/api/plan-index", query=urlencode({"after": next_cursor, "limit": 1}).encode())
        self.assertEqual(status, 200)
        page2 = json.loads(body)
        self.assertEqual([p["plan_id"] for p in page2["plans"]], [third])
        prev_cursor = page2["previous_cursor"]
        self.assertTrue(prev_cursor)
        status, _, body = self.request("/api/plan-index", query=urlencode({"before": prev_cursor, "limit": 1}).encode())
        self.assertEqual(status, 200)
        page_back = json.loads(body)
        self.assertEqual([p["plan_id"] for p in page_back["plans"]], [self.plan_id])
        import base64
        payload = {
            "c": page_back["collection_fence"]["count"],
            "d": "before",
            "e": page_back["epoch"],
            "k": 9223372036854775807,
            "m": page_back["collection_fence"]["max_rowid"],
            "t": "plan-index",
            "v": 1,
        }
        forged = base64.urlsafe_b64encode(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).decode("ascii").rstrip("=")
        status, _, body = self.request("/api/plan-index", query=urlencode({"before": forged, "limit": 1}).encode())
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"]["code"], "invalid")

    def test_default_plan_index_navigation_carries_limit(self):
        created = [self.f.create(creation_id=f"default-nav-{i}").current_metadata.plan_id for i in range(26)]
        all_expected = list(reversed(created)) + [self.plan_id]
        self.assertEqual(len(all_expected), 27)
        first_25 = all_expected[:25]
        last_2 = all_expected[25:]
        self.assertEqual(len(first_25), 25)
        self.assertEqual(len(last_2), 2)
        status, _, body = self.request("/")
        self.assertEqual(status, 200)
        page1 = root_navigation(body.decode())
        self.assertEqual(len(page1["plans"]), 25)
        self.assertEqual(page1["plans"], first_25)
        for key in ("after", "before", "first"):
            for link in page1[key]:
                self.assertEqual(parse_qs(link).get("limit"), ["25"])
        self.assertEqual(len(page1["after"]), 1)
        status, _, body = self.request("/", query=page1["after"][0].encode())
        self.assertEqual(status, 200)
        page2 = root_navigation(body.decode())
        self.assertEqual(len(page2["plans"]), 2)
        self.assertEqual(page2["plans"], last_2)
        for key in ("after", "before", "first"):
            for link in page2[key]:
                self.assertEqual(parse_qs(link).get("limit"), ["25"])
        self.assertEqual(len(page2["before"]), 1)
        self.assertEqual(len(page2["first"]), 1)
        status, _, body = self.request("/", query=page2["before"][0].encode())
        self.assertEqual(status, 200)
        newer_page = root_navigation(body.decode())
        self.assertEqual(len(newer_page["plans"]), 25)
        self.assertEqual(newer_page["plans"], first_25)
        status, _, body = self.request("/", query=page2["first"][0].encode())
        self.assertEqual(status, 200)
        first_page = root_navigation(body.decode())
        self.assertEqual(len(first_page["plans"]), 25)
        self.assertEqual(first_page["plans"], first_25)

    def test_conflicting_root_retains_failed_poll_cursor(self):
        self.f.create(creation_id="conflict-poll-second")
        status, _, body = self.request("/api/plan-index", query=b"tab=open&limit=1")
        self.assertEqual(status, 200)
        cursor = json.loads(body)["next_cursor"]
        self.assertTrue(cursor)
        self.f.create(creation_id="conflict-poll-inserted")
        status, _, body = self.request("/", query=urlencode({"after": cursor, "limit": 1}).encode())
        self.assertEqual(status, 409)
        html = body.decode()
        nav = root_navigation(html)
        self.assertIn("First", nav["text"])
        firsts = [link for link in nav["first"] if parse_qs(link) == {"limit": ["1"], "tab": ["open"]}]
        self.assertEqual(len(firsts), 1)
        page = Page(html)
        body_attrs = next(attrs for tag, attrs in page.tags if tag == "body")
        plans_url = body_attrs["data-plans-url"]
        parts = urlsplit(plans_url)
        self.assertEqual(parts.path, "/api/plan-index")
        query = parse_qs(parts.query)
        self.assertEqual(query.get("after"), [cursor])
        self.assertEqual(query.get("limit"), ["1"])

    def test_plan_index_cursors_enforce_direction_and_reject_blank_or_padded_values(self):
        self.f.create(creation_id="direction-second")

        def page(**query):
            status, _, body = self.request("/api/plan-index", query=urlencode(query).encode())
            self.assertNotEqual(status, 404, "/api/plan-index endpoint is missing")
            return status, json.loads(body)

        status, newest = page(limit=1)
        self.assertEqual(status, 200)
        status, oldest = page(after=newest["next_cursor"], limit=1)
        self.assertEqual(status, 200)
        forward, reverse = newest["next_cursor"], oldest["previous_cursor"]
        self.assertTrue(forward and reverse)
        rejected = [{"before": forward}, {"after": reverse}, {"after": ""}, {"before": ""}]
        for name, cursor in (("after", forward), ("before", reverse)):
            for variant in (" " + cursor, cursor + " ", cursor + "\n"):
                rejected.append({name: variant})
        stored = dump(self.f.store)
        for query in rejected:
            with self.subTest(query=repr(query)[:80]):
                status, error = page(limit=1, **query)
                self.assertEqual(status, 400)
                self.assertEqual(error["error"]["code"], "invalid")
        self.assertEqual(dump(self.f.store), stored)
        status, value = page(after=forward, limit=1)
        self.assertEqual((status, [item["plan_id"] for item in value["plans"]]), (200, [self.plan_id]))
        status, value = page(before=reverse, limit=1)
        self.assertEqual((status, [item["plan_id"] for item in value["plans"]]), (200, [newest["plans"][0]["plan_id"]]))

    def test_compact_reads_stay_available_when_one_plan_exceeds_the_individual_response_cap(self):
        # TEST-ONLY historical oversized-publication seed: an ordinary small plan plus one synthetic
        # oversized event row. Not state accepted by a normal oversized-draft command; real caps stay.
        plan_id = self.f.create(creation_id="oversized-individual-plan").current_metadata.plan_id
        original = self.f.service.read_plan(plan_id)
        objective, revision = original.draft.objective, original.metadata.revision
        self.assertNotEqual(plan_id, self.plan_id)

        def seed_oversized_history(db):
            db.execute("INSERT INTO events (plan_id,plan_revision,kind,actor,published_at,payload) VALUES (?,?,?,?,?,?)",
                       (plan_id, revision, "synthetic_oversized_history", "synthetic-fixture",
                        self.f.clock().isoformat(), json.dumps({"summary": "x" * 11000000})))

        self.f.store.write(seed_oversized_history)
        status, _, body = self.request("/api/plans/" + plan_id)
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(body)["error"]["code"], "limit_exceeded")
        status, _, body = self.request("/api/plan-index", query=b"limit=1")
        self.assertEqual(status, 200)
        self.assertLess(len(body), 100_000)
        self.assertNotIn(b"x" * 1000, body)
        index = json.loads(body)
        self.assertEqual([item["plan_id"] for item in index["plans"]], [plan_id])
        item = index["plans"][0]
        self.assertEqual(set(item), COMPACT_PLAN_KEYS)
        self.assertEqual((item["objective"], item["status"]), (objective, "planning"))
        status, _, html = self.request("/", query=b"limit=1")
        self.assertEqual(status, 200)
        self.assertNotIn(b"x" * 1000, html)
        self.assertEqual(root_navigation(html.decode())["plans"], [plan_id])

    def test_plan_and_index_etag_conditional_304_preserves_no_store_and_busts_on_mutations(self):
        path = "/api/plans/" + self.plan_id
        status, headers, body = self.request(path, query=b"readiness=1")
        self.assertEqual(status, 200)
        hdrs = dict(headers)
        self.assertEqual(hdrs["cache-control"], "no-store")
        etag = hdrs["etag"]
        fence = hdrs["x-plan-fence"]
        self.assertTrue(etag.startswith('W/"') and etag.endswith('"'))
        self.assertTrue(fence)

        # Matching weak, strong, quoted-comma list, and multi-tag If-None-Match return 304 with no-store.
        opaque = etag[2:]
        for inm in (etag, opaque, f'"other,with,comma", {etag}', f'"other-tag", {opaque}'):
            with self.subTest(if_none_match=inm):
                st, h304, b304 = self.request(path, query=b"readiness=1",
                                              extra=(("if-none-match", inm.encode()),))
                self.assertEqual((st, b304), (304, b""))
                hmap = dict(h304)
                self.assertEqual(hmap["cache-control"], "no-store")
                self.assertEqual(hmap["etag"], etag)
                self.assertEqual(hmap["x-plan-fence"], fence)
                self.assertIn("content-security-policy", hmap)

        # Lowercase w/ and malformed quoted tags must not falsely match.
        for bad_inm in ("w/" + opaque, f'"fake,\\{opaque}"'):
            with self.subTest(bad_if_none_match=bad_inm):
                self.assertEqual(self.request(path, query=b"readiness=1",
                                              extra=(("if-none-match", bad_inm.encode()),))[0], 200)

        # Bare /api/plans/{id} emits a strong ETag distinct from ?readiness=1.
        st_bare, h_bare, _ = self.request(path, extra=(("if-none-match", etag.encode()),))
        self.assertEqual(st_bare, 200)
        bare_etag = dict(h_bare)["etag"]
        self.assertTrue(bare_etag.startswith('"') and bare_etag.endswith('"'))
        self.assertNotEqual(bare_etag, etag)
        self.assertEqual(self.request(path, extra=(("if-none-match", bare_etag.encode()),))[0], 304)
        self.assertEqual(self.request(path, extra=(("if-none-match", ("W/" + bare_etag).encode()),))[0], 304)

        # Invalid query and missing plan still fail with 400/404 even when If-None-Match is supplied.
        self.assertEqual(self.request(path, query=b"readiness=2",
                                      extra=(("if-none-match", etag.encode()),))[0], 400)
        self.assertEqual(self.request("/api/plans/missing",
                                      extra=(("if-none-match", b"*"),))[0], 404)

        # Direct SQL mutations (step state, attempt insert, same-revision objective edit, store hold) bust ETag.
        def check_bust(label, mutate):
            nonlocal etag, fence
            mutate()
            st, h_new, b_new = self.request(path, query=b"readiness=1",
                                            extra=(("if-none-match", etag.encode()),))
            self.assertEqual(st, 200, f"ETag did not bust on {label}")
            hmap = dict(h_new)
            self.assertNotEqual(hmap["etag"], etag, f"ETag unchanged on {label}")
            self.assertNotEqual(hmap["x-plan-fence"], fence, f"Fence unchanged on {label}")
            etag, fence = hmap["etag"], hmap["x-plan-fence"]
            return json.loads(b_new)

        check_bust("set_step_state", lambda: set_step_state(self.f.store, self.plan_id, "a", "in-progress"))
        check_bust("insert_attempt", lambda: insert_attempt(self.f.store, self.plan_id, "att-direct", "a", "active"))

        def same_rev_objective(db):
            row = db.execute("SELECT payload FROM plans WHERE plan_id = ?", (self.plan_id,)).fetchone()
            payload = json.loads(row[0])
            payload["draft"]["objective"] = "Updated objective without revision bump"
            db.execute("UPDATE plans SET payload = ? WHERE plan_id = ?", (json.dumps(payload), self.plan_id))

        updated = check_bust("same-revision objective", lambda: self.f.store.write(same_rev_objective))
        self.assertEqual(updated["draft"]["objective"], "Updated objective without revision bump")
        check_bust("insert_store_hold", lambda: insert_store_hold(self.f.store, self.f.store.installation_epoch()))

        # /api/plan-index (bare and tabbed) and /api/plans also emit ETag + no-store and return 304.
        for endpoint, query in (("/api/plan-index", b""), ("/api/plan-index", b"tab=open&limit=10"), ("/api/plans", b"")):
            st, h1, _ = self.request(endpoint, query=query)
            self.assertEqual(st, 200)
            hm1 = dict(h1)
            self.assertEqual(hm1["cache-control"], "no-store")
            idx_etag = hm1["etag"]
            st304, h304, b304 = self.request(endpoint, query=query, extra=(("if-none-match", idx_etag.encode()),))
            self.assertEqual((st304, b304), (304, b""))
            self.assertEqual(dict(h304)["cache-control"], "no-store")
            self.assertEqual(dict(h304)["etag"], idx_etag)

        # Malformed plan-index cursor still returns 400 even with If-None-Match.
        self.assertEqual(self.request("/api/plan-index", query=b"after=not-a-cursor",
                                      extra=(("if-none-match", idx_etag.encode()),))[0], 400)

        # New plan creation busts /api/plan-index ETag.
        st_idx, h_idx, _ = self.request("/api/plan-index", query=b"tab=open&limit=1")
        tab_etag = dict(h_idx)["etag"]
        self.f.create(creation_id="etag-index-second")
        st_after, h_after, _ = self.request("/api/plan-index", query=b"tab=open&limit=1",
                                            extra=(("if-none-match", tab_etag.encode()),))
        self.assertEqual(st_after, 200)
        self.assertNotEqual(dict(h_after)["etag"], tab_etag)

    def test_cross_plan_writes_refresh_sequence_but_preserve_fence_and_coordination_cursor(self):
        from tests.test_service_plans import foreign_orphan_release, insert_orphan_use

        self.warning_app()
        insert_attempt(self.f.store, self.plan_id, "att-a", "a", "active")
        insert_attempt(self.f.store, self.plan_id, "att-b", "b", "active")
        plan_b = self.f.create(creation_id="unrelated-writer-plan")
        active_b = self.f.start(plan_b, self.f.assign(plan_b))

        plan_path = "/api/plans/" + self.plan_id
        coord_path = plan_path + "/coordination"
        events_path = plan_path + "/events"
        warn_path = plan_path + "/recovery-warnings"

        st1, h1, b1 = self.request(plan_path, query=b"readiness=1")
        self.assertEqual(st1, 200)
        etag_a = dict(h1)["etag"]
        fence_a = dict(h1)["x-plan-fence"]
        seq_before = json.loads(b1)["coordination"]["store_sequence"]

        st_c1, h_c1, b_c1 = self.request(coord_path, query=b"limit=1")
        self.assertEqual(st_c1, 200)
        self.assertEqual(dict(h_c1)["x-plan-fence"], fence_a)
        cursor_a = json.loads(b_c1)["next_cursor"]
        self.assertTrue(cursor_a)

        st_ev, h_ev, _ = self.request(events_path)
        self.assertEqual(st_ev, 200)
        self.assertNotIn("x-plan-fence", dict(h_ev))
        st_w, h_w, _ = self.request(warn_path)
        self.assertEqual((st_w, dict(h_w)["x-plan-fence"]), (200, fence_a))

        # Write repeatedly to unrelated Plan B and create a third Plan C.
        hb = self.f.command("report_activity", {
            "origin_worker": "worker-a", "relay": None, "observed_activity": "unrelated plan heartbeat",
        }, receipt=plan_b, attempt=active_b)
        self.f.service.execute(dataclasses.replace(hb, expected_revision=None, ownership_version=None))
        self.f.create(creation_id="unrelated-plan-c")

        # The response sequence changes, but the plan's paging fence stays valid.
        refreshed, headers, body = self.request(plan_path, query=b"readiness=1",
                                                extra=(("if-none-match", etag_a.encode()),))
        self.assertEqual(refreshed, 200)
        self.assertNotEqual(dict(headers)["etag"], etag_a)
        self.assertEqual(dict(headers)["x-plan-fence"], fence_a)
        refreshed_seq = json.loads(body)["coordination"]["store_sequence"]

        st_c2, h_c2, b_c2 = self.request(coord_path, query=urlencode({"after": cursor_a, "limit": 1}).encode())
        self.assertEqual(st_c2, 200)
        self.assertEqual(dict(h_c2)["x-plan-fence"], fence_a)
        self.assertEqual(json.loads(b_c2)["items"][0]["value"]["attempt_id"], "att-b")
        self.assertGreater(json.loads(b_c2)["store_sequence"], seq_before)
        self.assertEqual(refreshed_seq, json.loads(b_c2)["store_sequence"])

        # Recovery warnings still report global store_sequence > seq_before while keeping Plan A's X-Plan-Fence.
        st_w2, h_w2, b_w2 = self.request(warn_path)
        self.assertEqual(st_w2, 200)
        self.assertEqual(dict(h_w2)["x-plan-fence"], fence_a)
        self.assertGreater(json.loads(b_w2)["store_sequence"], seq_before)

        # A mutation to Plan A itself busts ETag, rotates X-Plan-Fence, and conflicts the dashboard cursor.
        self.f.service.execute(self.f.command("revise_plan", {
            "draft": self.f.service.read_plan(self.plan_id).draft,
            "reason": "plan A revision", "authorization_change": None, "retire_steps": (),
        }, receipt=self.p))
        st_after, h_after, _ = self.request(plan_path, query=b"readiness=1",
                                            extra=(("if-none-match", etag_a.encode()),))
        self.assertEqual(st_after, 200)
        self.assertNotEqual(dict(h_after)["etag"], etag_a)
        self.assertNotEqual(dict(h_after)["x-plan-fence"], fence_a)
        self.assertEqual(self.request(coord_path, query=urlencode({"after": cursor_a, "limit": 1}).encode())[0], 409)

        # Global orphan use / store hold changes STILL invalidate Plan A's dashboard cursor and ETag.
        insert_orphan_use(self.f.store)
        st_o1, h_o1, b_o1 = self.request(coord_path, query=b"limit=1")
        self.assertEqual(st_o1, 200)
        orphan_cursor = json.loads(b_o1)["next_cursor"]
        orphan_fence = dict(h_o1)["x-plan-fence"]
        foreign_orphan_release(self.f.store)
        self.assertEqual(self.request(coord_path, query=urlencode({"after": orphan_cursor, "limit": 1}).encode())[0], 409)
        self.assertNotEqual(dict(self.request(plan_path, query=b"readiness=1")[1])["x-plan-fence"], orphan_fence)

    def test_strong_bare_etag_vs_weak_readiness_etag_with_paged_summary_cursor(self):
        # Exceed COORDINATION_SUMMARY_LIMIT (50) so both endpoints emit non-null next_cursor.
        for i in range(51):
            insert_attempt(self.f.store, self.plan_id, f"att-{i:02d}", "a", "active")
        plan_path = "/api/plans/" + self.plan_id
        coord_path = plan_path + "/coordination"

        st_bare1, h_bare1, b_bare1 = self.request(plan_path)
        self.assertEqual(st_bare1, 200)
        bare_etag1 = dict(h_bare1)["etag"]
        self.assertTrue(bare_etag1.startswith('"') and not bare_etag1.startswith('W/'))
        bare_body1 = json.loads(b_bare1)
        bare_cursor1 = bare_body1["coordination"]["next_cursor"]
        self.assertTrue(bare_cursor1)
        self.assertIn("s", plans.decode_cursor(bare_cursor1))

        st_dash1, h_dash1, b_dash1 = self.request(plan_path, query=b"readiness=1")
        self.assertEqual(st_dash1, 200)
        dash_etag1 = dict(h_dash1)["etag"]
        self.assertTrue(dash_etag1.startswith('W/"') and dash_etag1.endswith('"'))
        dash_body1 = json.loads(b_dash1)
        dash_cursor1 = dash_body1["coordination"]["next_cursor"]
        self.assertTrue(dash_cursor1)
        self.assertIn("f", plans.decode_cursor(dash_cursor1, allow_fence=True))

        # Creating Plan B advances global store_sequence from N -> N+1.
        self.f.create(creation_id="etag-strong-vs-weak-plan-b")

        # Bare /api/plans/A MUST NOT return 304 (its strong ETag binds store_sequence & "s" cursor).
        st_bare2, h_bare2, b_bare2 = self.request(plan_path, extra=(("if-none-match", bare_etag1.encode()),))
        self.assertEqual(st_bare2, 200)
        bare_etag2 = dict(h_bare2)["etag"]
        self.assertNotEqual(bare_etag2, bare_etag1)
        bare_body2 = json.loads(b_bare2)
        self.assertGreater(bare_body2["coordination"]["store_sequence"], bare_body1["coordination"]["store_sequence"])
        bare_cursor2 = bare_body2["coordination"]["next_cursor"]
        self.assertEqual(self.request(coord_path, query=urlencode({"after": bare_cursor2}).encode())[0], 200)
        self.assertEqual(len(self.f.service.read_coordination(self.plan_id, after=bare_cursor2).items), 1)

        # The readiness representation also advances, but its "f" cursor remains valid.
        st_dash2, h_dash2, b_dash2 = self.request(plan_path, query=b"readiness=1",
                                                  extra=(("if-none-match", dash_etag1.encode()),))
        self.assertEqual(st_dash2, 200)
        self.assertNotEqual(dict(h_dash2)["etag"], dash_etag1)
        self.assertEqual(json.loads(b_dash2)["coordination"]["store_sequence"],
                         bare_body2["coordination"]["store_sequence"])
        self.assertEqual(dict(h_dash2)["cache-control"], "no-store")
        st_c, _, b_c = self.request(coord_path, query=urlencode({"after": dash_cursor1}).encode())
        self.assertEqual(st_c, 200)
        self.assertEqual(len(json.loads(b_c)["items"]), 1)

    def test_conditional_json_keeps_validator_and_vary_across_gzip_and_head(self):
        plan_path = "/api/plans/" + self.plan_id
        for route, query in (("/api/plans", b""), ("/api/plan-index", b""),
                             (plan_path, b""), (plan_path, b"readiness=1")):
            for encoding in (b"gzip", b"identity"):
                with self.subTest(route=route, query=query, encoding=encoding):
                    headers = (("accept-encoding", encoding),)
                    status, initial, _ = self.request(route, query=query, extra=headers)
                    self.assertEqual(status, 200)
                    etag = dict(initial)["etag"]
                    for method in ("GET", "HEAD"):
                        status, conditional, body = self.request(
                            route, query=query, method=method,
                            extra=headers + (("if-none-match", etag.encode()),))
                        self.assertEqual((status, body), (304, b""))
                        self.assertEqual(dict(conditional)["etag"], etag)
                        self.assertIn("accept-encoding", dict(conditional).get("vary", "").lower())

    def test_if_none_match_wildcard_returns_304_after_preserving_error_statuses(self):
        self.f.create(creation_id="wildcard-second")
        plan_path = "/api/plans/" + self.plan_id
        star = (("if-none-match", b"*"),)

        # Both GET and HEAD return 304 Not Modified with ETag, no-store, CSP (and X-Plan-Fence on plan routes).
        for endpoint, query, has_fence in (
            ("/api/plans", b"", False),
            ("/api/plan-index", b"", False),
            ("/api/plan-index", b"tab=open&limit=1", False),
            (plan_path, b"", True),
            (plan_path, b"readiness=1", True),
        ):
            for method in ("GET", "HEAD"):
                with self.subTest(endpoint=endpoint, query=query, method=method):
                    st, hdrs, body = self.request(endpoint, query=query, method=method, extra=star)
                    self.assertEqual((st, body), (304, b""))
                    hmap = dict(hdrs)
                    self.assertEqual(hmap["cache-control"], "no-store")
                    self.assertIn("content-security-policy", hmap)
                    self.assertTrue(hmap.get("etag"))
                    if has_fence:
                        self.assertTrue(hmap.get("x-plan-fence"))

        # Error statuses 400, 404, 409, and 413 are preserved even when If-None-Match: * is sent.
        self.assertEqual(self.request(plan_path, query=b"readiness=2", extra=star)[0], 400)
        self.assertEqual(self.request("/api/plan-index", query=b"after=not-a-cursor", extra=star)[0], 400)
        self.assertEqual(self.request("/api/plans/missing", extra=star)[0], 404)

        st_p1, _, b_p1 = self.request("/api/plan-index", query=b"limit=1")
        self.assertEqual(st_p1, 200)
        stale_cursor = json.loads(b_p1)["next_cursor"]
        self.f.create(creation_id="wildcard-third")
        self.assertEqual(self.request("/api/plan-index",
                                      query=urlencode({"after": stale_cursor, "limit": 1}).encode(),
                                      extra=star)[0], 409)

        one = plans.canonical_bytes(self.f.service.read_plan(self.plan_id))
        with mock.patch("adaptive_planning.plans.MAX_PAGE_BYTES", len(one) + 8):
            self.assertEqual(self.request("/api/plans", extra=star)[0], 413)

    def test_cursor_policy_enforced_between_service_and_dashboard_callers(self):
        from adaptive_planning.types import DomainError

        insert_attempt(self.f.store, self.plan_id, "att-1", "a", "active")
        insert_attempt(self.f.store, self.plan_id, "att-2", "b", "active")

        # Direct plans.dashboard_plan(db, plan_id) with default fence=None MUST emit an "f" cursor.
        with mock.patch("adaptive_planning.plans.COORDINATION_SUMMARY_LIMIT", 1):
            dash = self.f.service._run_read(lambda db: plans.dashboard_plan(db, self.plan_id))
        dash_cursor = dash["coordination"].next_cursor
        self.assertTrue(dash_cursor)
        self.assertIn("f", plans.decode_cursor(dash_cursor, allow_fence=True))
        with self.assertRaises(DomainError) as ctx:
            plans.decode_cursor(dash_cursor)
        self.assertEqual(ctx.exception.code, "invalid")

        # HTTP /coordination emits an "f" cursor accepted by HTTP /coordination, rejected by service.read_coordination.
        coord_path = "/api/plans/" + self.plan_id + "/coordination"
        st, _, body = self.request(coord_path, query=b"limit=1")
        self.assertEqual(st, 200)
        http_cursor = json.loads(body)["next_cursor"]
        self.assertIn("f", plans.decode_cursor(http_cursor, allow_fence=True))

        with self.assertRaises(DomainError) as ctx:
            self.f.service.read_coordination(self.plan_id, after=http_cursor, limit=1)
        self.assertEqual(ctx.exception.code, "invalid")
        with self.assertRaises(DomainError) as ctx:
            self.f.service.read_coordination(self.plan_id, after=dash_cursor, limit=1)
        self.assertEqual(ctx.exception.code, "invalid")

        # Unrelated Plan B write does not break HTTP /coordination with either "f" cursor.
        self.f.create(creation_id="cursor-policy-plan-b")
        self.assertEqual(self.request(coord_path, query=urlencode({"after": http_cursor, "limit": 1}).encode())[0], 200)
        self.assertEqual(self.request(coord_path, query=urlencode({"after": dash_cursor, "limit": 1}).encode())[0], 200)

    def test_scoped_resource_redirects_keep_unrelated_plan_fence_stable_and_rotate_referenced_plans(self):
        from adaptive_planning.types import ResourceClaim
        from tests.service_fixtures import context as make_context
        from tests.test_service_plans import insert_orphan_use

        # Plan A has no resource_uses; give it 2 attempts for multi-page coordination cursor testing.
        insert_attempt(self.f.store, self.plan_id, "att-a1", "a", "active")
        insert_attempt(self.f.store, self.plan_id, "att-a2", "b", "active")

        # Plan B registers and reconciles two resources belonging exclusively to Plan B.
        plan_b = self.f.create(creation_id="redirect-scope-plan-b")
        claim_b1 = ResourceClaim("synthetic-host", "workspace", None, None, "/synthetic/plan-b/ws1", False, None, None)
        claim_b2 = ResourceClaim("synthetic-host", "workspace", 7, 9001, "/synthetic/plan-b/ws2", False, None, None)
        r_b1 = self.f.register(claim_b1, plan_b)
        r_b2 = self.f.register(claim_b2, plan_b)

        plan_a_path = "/api/plans/" + self.plan_id
        coord_a_path = plan_a_path + "/coordination"
        st1, h1, _ = self.request(plan_a_path, query=b"readiness=1")
        self.assertEqual(st1, 200)
        etag_a = dict(h1)["etag"]
        fence_a = dict(h1)["x-plan-fence"]
        cursor_a = json.loads(self.request(coord_a_path, query=b"limit=1")[2])["next_cursor"]

        # Reconcile Plan B's two resources (creating a resource_redirects row).
        canon_b = ResourceClaim("synthetic-host", "workspace", 7, 9001, "/synthetic/plan-b/ws2", False, None, None)
        self.f.service.execute(self.f.command("reconcile_resources", {
            "resource_ids": (r_b1, r_b2), "canonical_claim": canon_b,
            "reason": "reconcile plan B workspaces", "device_correction": None,
        }, receipt=plan_b))

        # The response includes a fresh sequence, while A's paging fence is unchanged.
        status_a, headers_a, body_a = self.request(plan_a_path, query=b"readiness=1",
                                                   extra=(("if-none-match", etag_a.encode()),))
        self.assertEqual(status_a, 200)
        self.assertNotEqual(dict(headers_a)["etag"], etag_a)
        self.assertEqual(dict(headers_a)["x-plan-fence"], fence_a)
        self.assertEqual(json.loads(body_a)["coordination"]["store_sequence"], self.f.store.get_store_sequence())
        st_c2, h_c2, b_c2 = self.request(coord_a_path, query=urlencode({"after": cursor_a, "limit": 1}).encode())
        self.assertEqual(st_c2, 200)
        self.assertEqual(dict(h_c2)["x-plan-fence"], fence_a)
        self.assertEqual(json.loads(b_c2)["items"][0]["value"]["attempt_id"], "att-a2")

        # Now give Plan C an active write attempt referencing r_c1, and reconcile r_c1 with r_c2 via Plan B!
        plan_c = self.f.create(creation_id="redirect-scope-plan-c")
        claim_c1 = ResourceClaim("synthetic-host", "workspace", None, None, "/synthetic/plan-c/ws1", False, None, None)
        claim_c2 = ResourceClaim("synthetic-host", "workspace", 7, 9002, "/synthetic/plan-c/ws2", False, None, None)
        r_c1 = self.f.register(claim_c1, plan_c)
        r_c2 = self.f.register(claim_c2, plan_c)
        self.f.service.execute(self.f.command("assign_step", {
            "step_id": "a", "assignee": "worker-a", "context": make_context(r_c1),
        }, receipt=plan_c))
        self.f.assign(plan_c, "b")

        plan_c_path = "/api/plans/" + plan_c.current_metadata.plan_id
        coord_c_path = plan_c_path + "/coordination"
        _, hc1, _ = self.request(plan_c_path, query=b"readiness=1")
        etag_c = dict(hc1)["etag"]
        fence_c = dict(hc1)["x-plan-fence"]
        cursor_c = json.loads(self.request(coord_c_path, query=b"limit=1")[2])["next_cursor"]

        # Reconcile Plan C's resource r_c1 with r_c2 from Plan B (Plan C itself gets no events).
        self.f.service.execute(self.f.command("reconcile_resources", {
            "resource_ids": (r_c1, r_c2), "canonical_claim": claim_c2,
            "reason": "reconcile resource referenced by plan C", "device_correction": None,
        }, receipt=plan_b))

        # Plan C references r_c1, so Plan C's fence & ETag MUST rotate (200) and its cursor MUST conflict (409)!
        st_c_after, hc2, _ = self.request(plan_c_path, query=b"readiness=1",
                                          extra=(("if-none-match", etag_c.encode()),))
        self.assertEqual(st_c_after, 200)
        self.assertNotEqual(dict(hc2)["etag"], etag_c)
        self.assertNotEqual(dict(hc2)["x-plan-fence"], fence_c)
        self.assertEqual(self.request(coord_c_path, query=urlencode({"after": cursor_c, "limit": 1}).encode())[0], 409)
        # A's cursor remains valid through the additional unrelated change.
        status_a, headers_a2, _ = self.request(plan_a_path, query=b"readiness=1",
                                              extra=(("if-none-match", dict(headers_a)["etag"].encode()),))
        self.assertEqual(status_a, 200)
        self.assertEqual(dict(headers_a2)["x-plan-fence"], fence_a)
        self.assertEqual(self.request(coord_a_path, query=urlencode({"after": cursor_a}).encode())[0], 200)

        # Finally, reconciling a resource referenced by an orphan use MUST rotate Plan A's fence too!
        insert_orphan_use(self.f.store)  # references resource_id='res-1'
        _, ha_orph, _ = self.request(plan_a_path, query=b"readiness=1")
        etag_a_orph = dict(ha_orph)["etag"]
        fence_a_orph = dict(ha_orph)["x-plan-fence"]
        cursor_a_orph = json.loads(self.request(coord_a_path, query=b"limit=1")[2])["next_cursor"]
        self.f.store.write(lambda db: (
            db.execute("INSERT INTO resources (resource_id, host_id, kind, status, created_at) "
                       "VALUES ('res-1-survivor', 'synthetic-host', 'workspace', 'active', 'ts')"),
            db.execute("UPDATE resources SET status = 'retired' WHERE resource_id = 'res-1'"),
            db.execute("INSERT INTO resource_redirects (retired_id, survivor_id, created_at) "
                       "VALUES ('res-1', 'res-1-survivor', 'ts')"),
        ))
        st_orph2, ha_orph2, _ = self.request(plan_a_path, query=b"readiness=1",
                                             extra=(("if-none-match", etag_a_orph.encode()),))
        self.assertEqual(st_orph2, 200)
        self.assertNotEqual(dict(ha_orph2)["x-plan-fence"], fence_a_orph)
        self.assertEqual(self.request(coord_a_path,
                                      query=urlencode({"after": cursor_a_orph, "limit": 1}).encode())[0], 409)

    def test_event_pages_do_not_project_attempt_history(self):
        self.f.store.write(lambda db: db.executemany(
            "INSERT INTO attempts(plan_id,attempt_id,step_id,state) VALUES(?,?,'a','accepted')",
            ((self.plan_id, f"past-{i}") for i in range(5000)),
        ))
        self.f.store.write(lambda db: db.executemany(
            "INSERT INTO events(plan_id,kind,actor,published_at,payload) "
            "VALUES(?,'report_activity','worker-a','2026-10-06T12:00:00+00:00','{}')",
            [(self.plan_id,)] * 300,
        ))
        path = "/api/plans/" + self.plan_id
        sequences = []
        # The dashboard confirms the plan before publishing the assembled pages.
        # Reading immutable event rows needs no aggregate query on attempts.
        with mock.patch.object(plans, "plan_fence", wraps=plans.plan_fence) as fence:
            for _ in range(4):
                after = sequences[-1] if sequences else 0
                status, _, body = self.request(path + "/events", query=f"after={after}&limit=100".encode())
                self.assertEqual(status, 200)
                sequences.extend(item["sequence"] for item in json.loads(body)["events"])
            fence.assert_not_called()
        expected = self.f.store.read(lambda db: [
            row[0] for row in db.execute("SELECT sequence FROM events WHERE plan_id=? ORDER BY sequence",
                                         (self.plan_id,))
        ])
        self.assertEqual(sequences, expected)

    def test_tail_events_and_plan_fence_work_independent_of_older_history(self):
        from starlette.applications import Starlette
        from adaptive_planning.dashboard import dashboard_routes

        def measure_store(older_count: int):
            with make_service() as fx:
                p = fx.create(creation_id=f"tail-history-{older_count}")
                pid = p.current_metadata.plan_id
                fx.store.write(lambda db: db.executemany(
                    "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) "
                    "VALUES (?, 1, 'report_activity', 'worker-a', '2026-10-06T12:00:00+00:00', ?)",
                    [(pid, json.dumps({"observed_activity": f"hist-{i}"})) for i in range(older_count + 10)],
                ))
                seqs = fx.store.read(lambda db: [
                    row[0] for row in db.execute(
                        "SELECT sequence FROM events WHERE plan_id = ? ORDER BY sequence DESC LIMIT 11", (pid,))
                ])
                cutoff = seqs[-1]  # strictly before the 10 newest events
                expected_tail = list(reversed(seqs[:-1]))

                app = Starlette(routes=dashboard_routes(fx.service))
                ops_box = [0]
                orig_run_read = fx.service._run_read

                def counted_run_read(op):
                    def wrapped(db):
                        def handler():
                            ops_box[0] += 1
                            return 0
                        db.set_progress_handler(handler, 1)
                        try:
                            return op(db)
                        finally:
                            db.set_progress_handler(None, 0)
                    return orig_run_read(wrapped)

                fx.service._run_read = counted_run_read  # type: ignore[method-assign]

                def req(path, query=b"", extra=()):
                    ops_box[0] = 0
                    status, headers, body = call(app, "GET", path, headers=list(extra), query=query)
                    return status, dict(headers), body, ops_box[0]

                plan_path = f"/api/plans/{pid}"
                st_ev, h_ev, b_ev, ev_ops = req(
                    f"{plan_path}/events", query=f"after={cutoff}&limit=10".encode())
                self.assertEqual(st_ev, 200)
                self.assertNotIn("x-plan-fence", h_ev)
                events = json.loads(b_ev)["events"]
                self.assertEqual([ev["sequence"] for ev in events], expected_tail)
                self.assertEqual(len(events), 10)

                st_p1, h_p1, _, _ = req(plan_path, query=b"readiness=1")
                self.assertEqual(st_p1, 200)
                st_p304, _, b_p304, plan_304_ops = req(
                    plan_path, query=b"readiness=1", extra=(("if-none-match", h_p1["etag"].encode()),))
                self.assertEqual((st_p304, b_p304), (304, b""))

                # A conditional index check must also avoid scanning retained
                # non-event rows that are unrelated to the current page.
                fx.store.write(lambda db: db.executemany(
                    "INSERT INTO holds(hold_id,plan_id,reason,active) VALUES(?,?,'{}',0)",
                    ((f"past-{i}", pid) for i in range(older_count)),
                ))
                st_i1, h_i1, _, _ = req("/api/plan-index")
                self.assertEqual(st_i1, 200)
                st_i304, _, b_i304, idx_304_ops = req(
                    "/api/plan-index", extra=(("if-none-match", h_i1["etag"].encode()),))
                self.assertEqual((st_i304, b_i304), (304, b""))

                return ev_ops, plan_304_ops, idx_304_ops

        small_ev, small_plan_304, small_idx_304 = measure_store(50)
        large_ev, large_plan_304, large_idx_304 = measure_store(5000)

        # 100x older history MUST NOT cause linear growth in SQLite VM ops on tail /events or 304 checks.
        self.assertLessEqual(large_ev, int(small_ev * 1.5),
                             f"Tail /events SQLite ops grew with older history: 50->{small_ev}, 5000->{large_ev}")
        self.assertLessEqual(large_plan_304, int(small_plan_304 * 1.5),
                             f"Plan 304 SQLite ops grew with older history: 50->{small_plan_304}, 5000->{large_plan_304}")
        self.assertLessEqual(large_idx_304, int(small_idx_304 * 1.5),
                             f"Index 304 SQLite ops grew with older history: 50->{small_idx_304}, 5000->{large_idx_304}")

    def test_scoped_resource_redirects_uses_pk_indexes_without_table_scans(self):
        import sqlite3
        from adaptive_planning.schema import initialize_schema

        def build_and_measure(num_pairs: int, num_unrelated_redirects: int):
            db = sqlite3.connect(":memory:")
            try:
                initialize_schema(db)
                db.execute(
                    "INSERT INTO installation (id, epoch, schema_version, host_id, authority_kind, created_at) "
                    "VALUES (1, 'e1', 2, 'h1', 'authority', '2026-10-06T12:00:00Z')"
                )
                db.executemany(
                    "INSERT INTO resources (resource_id, host_id, kind, status, created_at) VALUES (?, 'h1', 'repository', 'active', 'ts')",
                    [(f"repo-{i}",) for i in range(num_pairs)],
                )
                db.executemany(
                    "INSERT INTO resources (resource_id, host_id, kind, repository_id, status, created_at) "
                    "VALUES (?, 'h1', 'workspace', ?, 'active', 'ts')",
                    [(f"ws-{i}", f"repo-{i}") for i in range(num_pairs)],
                )
                for i in range(num_unrelated_redirects):
                    ret, surv = f"ws-{10 + i * 2}", f"ws-{10 + i * 2 + 1}"
                    db.execute("UPDATE resources SET status='retired' WHERE resource_id=?", (ret,))
                    db.execute("INSERT INTO resource_redirects (retired_id, survivor_id, created_at) VALUES (?, ?, 'ts')", (ret, surv))
                # Connected component reachable from ws-0: ws-0 -> ws-1, repo-0, repo-1 -> repo-2.
                db.execute("UPDATE resources SET status='retired' WHERE resource_id IN ('ws-0', 'repo-1')")
                db.execute("INSERT INTO resource_redirects (retired_id, survivor_id, created_at) VALUES ('ws-0', 'ws-1', 'ts')")
                db.execute("INSERT INTO resource_redirects (retired_id, survivor_id, created_at) VALUES ('repo-1', 'repo-2', 'ts')")

                # Verify EXPLAIN QUERY PLAN uses PK indexes and never scans full tables.
                for sql in (
                    "SELECT resource_id, status, repository_id, physical_identity, canonical_path "
                    "FROM resources WHERE resource_id IN (?)",
                    "SELECT retired_id, survivor_id FROM resource_redirects WHERE retired_id IN (?)",
                ):
                    plan_text = " ".join(str(r[3]) for r in db.execute("EXPLAIN QUERY PLAN " + sql, ("ws-0",)).fetchall())
                    self.assertIn("SEARCH", plan_text)
                    self.assertNotIn("SCAN", plan_text)

                ops = 0

                def handler():
                    nonlocal ops
                    ops += 1
                    return 0

                db.set_progress_handler(handler, 1)
                result = plans._scoped_resource_redirects(db, [(1, "ws-0", "att-1", "workspace", "active")], [])
                db.set_progress_handler(None, 0)
                return result, ops
            finally:
                db.close()

        small_res, small_ops = build_and_measure(100, 20)
        large_res, large_ops = build_and_measure(1000, 200)

        self.assertEqual(small_res, large_res)
        self.assertEqual(
            small_res,
            (
                ("redirect", "repo-1", "repo-2"),
                ("redirect", "ws-0", "ws-1"),
                ("resource", "repo-0", "active", None, None, None),
                ("resource", "repo-1", "retired", None, None, None),
                ("resource", "repo-2", "active", None, None, None),
                ("resource", "ws-0", "retired", "repo-0", None, None),
                ("resource", "ws-1", "active", "repo-1", None, None),
            ),
        )
        # 10x larger resource registry must not scale linearly for a single referenced resource.
        self.assertLessEqual(large_ops, int(small_ops * 1.5),
                             f"_scoped_resource_redirects ops scaled with registry size: 200->{small_ops}, 2000->{large_ops}")

    def test_exhaustive_mutation_matrix_rotates_plan_fence_and_index_watermark(self):
        from adaptive_planning import admin, lifecycle
        from adaptive_planning.app import HANDLERS
        from adaptive_planning.config import Config
        from adaptive_planning.core import prepare_publication
        from adaptive_planning.types import Availability, DocumentRef, ResourceClaim, Review
        from tests.service_fixtures import (
            checkpoint, context as make_context, legacy_proposal, step, workspace,
        )

        tested_handlers: set[str] = set()
        tested_actions: set[str] = set()

        def read_watermarks(fx, pid):
            return fx.store.read(lambda db: (plans.plan_fence(db, pid), plans.plan_index_watermark(db)))

        def assert_mutates(kind: str, fn, *, fx=None, pid=None, check_fence=True, unrelated_pid=None, is_action=False):
            target_fx = fx or self.f
            target_pid = pid or self.plan_id
            f_before, wm_before = read_watermarks(target_fx, target_pid)
            unrel_before = target_fx.store.read(lambda db: plans.plan_fence(db, unrelated_pid)) if unrelated_pid else None
            result = fn()
            f_after, wm_after = read_watermarks(target_fx, target_pid)
            self.assertNotEqual(wm_after, wm_before, f"{kind} did not rotate plan_index_watermark")
            if check_fence:
                self.assertNotEqual(f_after, f_before, f"{kind} did not rotate plan_fence")
            if unrelated_pid:
                unrel_after = target_fx.store.read(lambda db: plans.plan_fence(db, unrelated_pid))
                self.assertEqual(unrel_after, unrel_before, f"{kind} unexpectedly rotated unrelated plan_fence")
            if is_action:
                tested_actions.add(kind)
            else:
                tested_handlers.add(kind)
            return result

        # 1. create_plan (unrelated Plan A fence stays stable!)
        plan_b = assert_mutates(
            "create_plan",
            lambda: self.f.create(steps=(step("a"), step("b"), step("c", ("a",))), creation_id="matrix-plan-b"),
            check_fence=False,
            unrelated_pid=self.plan_id,
        )
        pid_b = plan_b.current_metadata.plan_id

        # 2. import_plan (unrelated Plan A fence stays stable!)
        info = self.f.service.read_service_info()
        source = prepare_publication(
            legacy_proposal(), None, timestamp="2026-10-06T00:00:00Z",
            generation="00000000-0000-4000-8000-000000000099", expected_revision=0,
            expected_generation=None, authorization_note="synthetic matrix import",
            max_file_bytes=10 * 1024 * 1024, max_history=100,
        )
        assert_mutates(
            "import_plan",
            lambda: self.f.service.execute(self.f.command("import_plan", {
                "host_id": info.host_id, "source_directory_id": None,
                "source_directory_claim": dataclasses.replace(workspace("/synthetic/matrix-import", 9901), host_id=info.host_id),
                "original_task_id": source["taskId"], "original_snapshot": source,
                "provenance": DocumentRef("legacy.json", None, None, "v1", None),
                "writers_stopped": "confirmed synthetic handoff", "known_contexts": {},
            })),
            check_fence=False,
            unrelated_pid=self.plan_id,
        )

        # 3. revise_plan (mutating Plan B rotates Plan B fence and leaves Plan A fence stable)
        assert_mutates(
            "revise_plan",
            lambda: self.f.service.execute(self.f.command("revise_plan", {
                "draft": dataclasses.replace(self.f.service.read_plan(pid_b).draft, next_check="Matrix revised check"),
                "reason": "matrix revision", "authorization_change": None, "retire_steps": (),
            }, receipt=plan_b)),
            pid=pid_b,
            unrelated_pid=self.plan_id,
        )

        # 4. register_resource
        c1 = ResourceClaim("synthetic-host", "workspace", None, None, "/synthetic/matrix/ws1", False, None, None)
        c2 = ResourceClaim("synthetic-host", "workspace", 7, 9910, "/synthetic/matrix/ws2", False, None, None)
        c_ver = ResourceClaim("synthetic-host", "workspace", 7, 9911, "/synthetic/matrix/ws-ver", False, None, None)
        r1 = assert_mutates("register_resource", lambda: self.f.register(c1, plan_b), pid=pid_b)
        r2 = self.f.register(c2, plan_b)
        r_ver = self.f.register(c_ver, plan_b)

        # 5. reconcile_resources
        assert_mutates(
            "reconcile_resources",
            lambda: self.f.service.execute(self.f.command("reconcile_resources", {
                "resource_ids": (r1, r2), "canonical_claim": c2,
                "reason": "matrix reconcile", "device_correction": None,
            }, receipt=plan_b)),
            pid=pid_b,
        )

        # 6-12. assign_step -> start_step -> report_activity -> record_checkpoint (material) -> resolve_reassessment
        #       -> reserve_verification -> record_review -> release_resource_use -> accept_step
        att_a = assert_mutates(
            "assign_step",
            lambda: self.f.service.execute(self.f.command("assign_step", {
                "step_id": "a", "assignee": "worker-a", "context": make_context(r2),
            }, receipt=plan_b)),
            pid=pid_b,
        )
        if att_a.private and att_a.committed.get("attempt_id"):
            self.f._cached_attempt_grants[att_a.committed["attempt_id"]] = att_a.private

        att_a = assert_mutates("start_step", lambda: self.f.start(plan_b, att_a), pid=pid_b)

        assert_mutates(
            "report_activity",
            lambda: self.f.service.execute(dataclasses.replace(
                self.f.command("report_activity", {
                    "origin_worker": "worker-a", "relay": None, "observed_activity": "matrix heartbeat",
                }, receipt=plan_b, attempt=att_a),
                expected_revision=None, ownership_version=None,
            )),
            pid=pid_b,
        )

        cp_val = checkpoint(affected=("b",), artifact_version="v1")
        cp_rec = assert_mutates("record_checkpoint", lambda: self.f.submit(plan_b, att_a, cp_val), pid=pid_b)

        assert_mutates(
            "resolve_reassessment",
            lambda: self.f.service.execute(self.f.command("resolve_reassessment", {
                "checkpoint_id": cp_rec.committed["checkpoint_id"], "decision": "reject",
                "draft": None, "reason": "matrix reassessment resolved",
                "affected_steps": (), "unbounded": False,
            }, receipt=plan_b)),
            pid=pid_b,
        )

        ver = assert_mutates(
            "reserve_verification",
            lambda: self.f.service.execute(self.f.command("reserve_verification", {
                "step_id": "a", "verifier": "matrix-reviewer", "context": make_context(r_ver),
                "handoff_from": None, "stopped_reason": None,
            }, receipt=plan_b)),
            pid=pid_b,
        )
        ver_use_id = ver.committed["use_id"]

        assert_mutates(
            "record_review",
            lambda: self.f.service.execute(self.f.command("record_review", {
                "step_id": "a",
                "review": Review("matrix-reviewer", cp_val.artifact, "passed", (), cp_val.evidence, ver_use_id),
            }, receipt=plan_b)),
            pid=pid_b,
        )

        assert_mutates(
            "release_resource_use",
            lambda: self.f.service.execute(self.f.command("release_resource_use", {
                "use_id": ver_use_id, "resource_ids": (r_ver,),
                "reason": "matrix verification stopped", "stopped": True,
            }, receipt=plan_b)),
            pid=pid_b,
        )

        accepted_a = assert_mutates(
            "accept_step",
            lambda: self.f.service.execute(self.f.command("accept_step", {
                "step_id": "a", "artifact": cp_val.artifact,
                "stopped_resource_ids": (r2,), "stopped_reason": "matrix implementation stopped",
            }, receipt=plan_b, attempt=att_a)),
            pid=pid_b,
        )
        rv_a = accepted_a.committed["result_version"]

        # 13. bind_availability (on dependent step c)
        att_c = self.f.assign(plan_b, "c")
        assert_mutates(
            "bind_availability",
            lambda: self.f.service.execute(self.f.command("bind_availability", {
                "bindings": (Availability("a", rv_a, "ancestor", "matrix-consumer-base",
                                          cp_val.artifact.digest, cp_val.evidence[0]),),
                "checked_base": "matrix-consumer-base",
            }, receipt=plan_b, attempt=att_c)),
            pid=pid_b,
        )

        # 14. reopen_attempt (assign, start, submit step b, then reopen it)
        att_b = self.f.start(plan_b, self.f.assign(plan_b, "b"))
        self.f.submit(plan_b, att_b, checkpoint(artifact_version="b-v1"))
        assert_mutates(
            "reopen_attempt",
            lambda: self.f.service.execute(self.f.command("reopen_attempt", {
                "reason": "matrix reopen",
            }, receipt=plan_b, attempt=att_b)),
            pid=pid_b,
        )

        # 15-17. sweep_stale -> resolve_attempt -> append_late_evidence
        self.f.clock.advance(901)
        assert_mutates(
            "sweep_stale",
            lambda: self.f.service.execute(self.f.command("sweep_stale", {}, receipt=plan_b)),
            pid=pid_b,
        )
        assert_mutates(
            "resolve_attempt",
            lambda: self.f.service.execute(self.f.command("resolve_attempt", {
                "resolution": "release", "reason": "matrix release stale",
                "next_step_state": "pending", "stopped_resource_ids": (),
                "replacement_assignee": None, "replacement_context": None, "attached_context": None,
            }, receipt=plan_b, attempt=att_b)),
            pid=pid_b,
        )
        assert_mutates(
            "append_late_evidence",
            lambda: self.f.service.execute(self.f.command("append_late_evidence", {
                "origin_attempt_id": att_b.committed["attempt_id"],
                "evidence": cp_val.evidence, "stopped_resource_ids": (), "reason": "matrix late observation",
            }, receipt=plan_b, attempt=att_b)),
            pid=pid_b,
        )
        # Release stale att_c too so plan_b has no stale blockers for invalidation resolution.
        self.f.service.execute(self.f.command("resolve_attempt", {
            "resolution": "release", "reason": "release stale c",
            "next_step_state": "pending", "stopped_resource_ids": (),
            "replacement_assignee": None, "replacement_context": None, "attached_context": None,
        }, receipt=plan_b, attempt=att_c))

        # 18-19. invalidate_result -> resolve_invalidation
        inv = assert_mutates(
            "invalidate_result",
            lambda: self.f.service.execute(self.f.command("invalidate_result", {
                "step_id": "a", "result_version": rv_a,
                "reason": "matrix invalidation", "evidence": cp_val.evidence,
            }, receipt=plan_b)),
            pid=pid_b,
        )
        assert_mutates(
            "resolve_invalidation",
            lambda: self.f.service.execute(self.f.command("resolve_invalidation", {
                "invalidation_id": inv.committed["invalidation_id"], "affected_step_id": "a",
                "disposition": "revalidated", "corrective_step_id": None,
                "corrected_result_version": rv_a, "evidence": cp_val.evidence,
                "reason": "matrix invalidation revalidated",
            }, receipt=plan_b)),
            pid=pid_b,
        )

        # 20. takeover
        plan_b_v2 = assert_mutates(
            "takeover",
            lambda: self.f.service.execute(self.f.command("takeover", {
                "expected_ownership_version": self.f.service.read_plan(pid_b).metadata.ownership_version,
                "reason": "matrix takeover",
            }, receipt=plan_b)),
            pid=pid_b,
        )
        if plan_b_v2.private:
            self.f._cached_grants[pid_b] = plan_b_v2.private

        # 21. resolve_store_hold (on a restored store with an active store hold)
        with TemporaryDirectory() as restore_dir:
            rpath = Path(restore_dir)
            with make_service(rpath) as orig_fx:
                orig_fx.create(creation_id="hold-orig")
                backup = rpath / "backup.sqlite"
                admin.backup_database(orig_fx.store, backup)
            admin.restore_database(Config(rpath), backup, preserve_current=rpath / "preserved.sqlite")
            with make_service(rpath) as restored_fx:
                hold_owner = restored_fx.create(creation_id="hold-owner")
                hold_pid = hold_owner.current_metadata.plan_id
                assert_mutates(
                    "resolve_store_hold",
                    lambda: restored_fx.service.execute(restored_fx.command("resolve_store_hold", {
                        "backup_cutoff": restored_fx.service.read_service_info().restore_cutoff,
                        "inventory_complete": True, "absent_work_inventory": (),
                        "resource_resolutions": (), "reason": "matrix clear store hold",
                    }, receipt=hold_owner)),
                    fx=restored_fx,
                    pid=hold_pid,
                )

        # Lifecycle manage_plan actions: pause, resume, archive, restore, finish!
        def manage_target(receipt, key_suffix):
            view = self.f.service.read_plan(receipt.current_metadata.plan_id)
            return {
                "plan_id": view.plan_id, "epoch": view.metadata.epoch,
                "generation": view.metadata.generation, "revision": view.metadata.revision,
                "ownership_version": view.metadata.ownership_version,
                "orchestrator_token": self.f._cached_grants[view.plan_id].orchestrator_token,
                "key": f"matrix-manage-{key_suffix}",
            }

        life_plan = self.f.create(steps=(step("only"),), creation_id="matrix-lifecycle")
        life_pid = life_plan.current_metadata.plan_id
        assert_mutates("pause", lambda: self.f.service.manage_plan("pause", manage_target(life_plan, "pause")),
                       pid=life_pid, is_action=True)
        assert_mutates("resume", lambda: self.f.service.manage_plan("resume", manage_target(life_plan, "resume")),
                       pid=life_pid, is_action=True)
        assert_mutates("archive", lambda: self.f.service.manage_plan("archive", manage_target(life_plan, "archive")),
                       pid=life_pid, is_action=True)
        assert_mutates("restore", lambda: self.f.service.manage_plan("restore", manage_target(life_plan, "restore")),
                       pid=life_pid, is_action=True)
        # finish transitions a paused plan whose steps are complete -> status='complete'.
        from tests.service_fixtures import seed_accepted_result
        with make_service() as fin_fx:
            fin_plan = fin_fx.create(steps=(step("only"),), creation_id="matrix-finish")
            fin_pid = fin_plan.current_metadata.plan_id

            def fin_target(key_suffix):
                view = fin_fx.service.read_plan(fin_pid)
                return {
                    "plan_id": view.plan_id, "epoch": view.metadata.epoch,
                    "generation": view.metadata.generation, "revision": view.metadata.revision,
                    "ownership_version": view.metadata.ownership_version,
                    "orchestrator_token": fin_fx._cached_grants[view.plan_id].orchestrator_token,
                    "key": f"matrix-finish-{key_suffix}",
                }

            fin_fx.service.manage_plan("pause", fin_target("pause"))
            seed_accepted_result(fin_fx, fin_pid, "only", checkpoint(artifact_version="fin-v1").artifact)
            assert_mutates(
                "finish",
                lambda: fin_fx.service.manage_plan("finish", fin_target("finish")),
                fx=fin_fx, pid=fin_pid, is_action=True,
            )

        # Prove 100% coverage of EVERY mutating handler and lifecycle action!
        self.assertEqual(tested_handlers, set(HANDLERS))
        self.assertEqual(tested_actions, set(lifecycle._SUMMARIES))

    def test_gzip_negotiation_vary_threshold_and_uncompressed_size_cap(self):
        import gzip

        for path in ("/", "/plans/" + self.plan_id, "/api/plans", "/api/plans/" + self.plan_id + "?readiness=1",
                     "/measurements", "/app.js", "/style.css", "/measurements.css"):
            with self.subTest(path=path):
                plain_status, plain_headers, plain_body = self.request(path.split("?", 1)[0],
                                                                       query=path.split("?", 1)[1].encode() if "?" in path else b"")
                self.assertEqual(plain_status, 200)
                plain_map = dict(plain_headers)
                self.assertNotIn("content-encoding", plain_map)
                self.assertIn("accept-encoding", plain_map.get("vary", "").lower())

                gz_status, gz_headers, gz_body = self.request(
                    path.split("?", 1)[0],
                    query=path.split("?", 1)[1].encode() if "?" in path else b"",
                    extra=(("accept-encoding", b"gzip"),),
                )
                self.assertEqual(gz_status, 200)
                gz_map = dict(gz_headers)
                self.assertEqual(gz_map.get("content-encoding"), "gzip")
                vary_tokens = [token.strip().lower() for token in gz_map.get("vary", "").split(",") if token.strip()]
                self.assertEqual(vary_tokens.count("accept-encoding"), 1)
                self.assertEqual(gz_map.get("content-length"), str(len(gz_body)))
                self.assertLess(len(gz_body), len(plain_body))
                self.assertEqual(gzip.decompress(gz_body), plain_body)

        # Case-insensitive and weighted Accept-Encoding negotiation (RFC 9110).
        for encoding, expect_gzip in (
            (b"br, GZIP;q=0.5", True),
            (b"x-gzip", True),
            (b"gzip;q=0", False),
            (b"gzip;q=0.0, *;q=1", False),
            (b"identity", False),
            (b"notgzip", False),
        ):
            with self.subTest(encoding=encoding):
                status, headers, body = self.request("/app.js", extra=(("accept-encoding", encoding),))
                self.assertEqual(status, 200)
                hmap = dict(headers)
                self.assertIn("accept-encoding", hmap.get("vary", "").lower())
                if expect_gzip:
                    self.assertEqual(hmap.get("content-encoding"), "gzip")
                    self.assertTrue(gzip.decompress(body))
                else:
                    self.assertNotIn("content-encoding", hmap)

        # Small responses (< 512 bytes) stay uncompressed while still advertising Vary.
        status, headers, body = self.request("/api/plans/missing", extra=(("accept-encoding", b"gzip"),))
        self.assertEqual(status, 404)
        self.assertNotIn("content-encoding", dict(headers))
        self.assertIn("accept-encoding", dict(headers).get("vary", "").lower())
        self.assertEqual(json.loads(body)["error"]["code"], "not_found")

        # HEAD matches GET representation metadata on cached static assets and omits unknown gzip lengths on dynamic routes.
        _, _, plain_js = self.request("/app.js")
        _, _, gz_js = self.request("/app.js", extra=(("accept-encoding", b"gzip"),))
        status, headers, body = self.request("/app.js", method="HEAD")
        self.assertEqual((status, body), (200, b""))
        hmap = dict(headers)
        self.assertNotIn("content-encoding", hmap)
        self.assertEqual(hmap.get("content-length"), str(len(plain_js)))
        self.assertIn("accept-encoding", hmap.get("vary", "").lower())

        status, headers, body = self.request("/app.js", method="HEAD", extra=(("accept-encoding", b"gzip"),))
        self.assertEqual((status, body), (200, b""))
        hmap = dict(headers)
        self.assertEqual(hmap.get("content-encoding"), "gzip")
        self.assertEqual(hmap.get("content-length"), str(len(gz_js)))
        self.assertIn("accept-encoding", hmap.get("vary", "").lower())

        for dyn_path, dyn_query in (
            ("/", b""),
            ("/plans/" + self.plan_id, b""),
            ("/api/plans/" + self.plan_id, b"readiness=1"),
        ):
            with self.subTest(head_dynamic=dyn_path):
                status, headers, body = self.request(
                    dyn_path, query=dyn_query, method="HEAD", extra=(("accept-encoding", b"gzip"),)
                )
                self.assertEqual((status, body), (200, b""))
                hmap = dict(headers)
                self.assertNotIn("content-length", hmap)
                self.assertIn("accept-encoding", hmap.get("vary", "").lower())

        # Small HEAD (< 512 bytes) keeps exact uncompressed Content-Length even with Accept-Encoding: gzip.
        status, headers, body = self.request("/api/plans/missing", method="HEAD", extra=(("accept-encoding", b"gzip"),))
        self.assertEqual((status, body), (404, b""))
        _, _, missing_body = self.request("/api/plans/missing", extra=(("accept-encoding", b"gzip"),))
        self.assertEqual(dict(headers).get("content-length"), str(len(missing_body)))

        # MAX_PAGE_BYTES continues to evaluate against uncompressed canonical JSON even when gzip is negotiated.
        plain_one = plans.canonical_bytes(self.f.service.read_plan(self.plan_id))
        with mock.patch("adaptive_planning.plans.MAX_PAGE_BYTES", len(plain_one) - 10):
            status, headers, body = self.request("/api/plans/" + self.plan_id, extra=(("accept-encoding", b"gzip"),))
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(body)["error"]["code"], "limit_exceeded")

    def test_static_asset_etag_304_cache_invalidation_and_dynamic_no_store(self):
        for path in ("/app.js", "/style.css", "/measurements.css"):
            with self.subTest(path=path):
                status, headers, body = self.request(path)
                self.assertEqual(status, 200)
                hmap = dict(headers)
                identity_etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
                self.assertEqual(hmap.get("etag"), identity_etag)
                self.assertEqual(hmap.get("cache-control"), "no-cache")
                self.assertIn("accept-encoding", hmap.get("vary", "").lower())
                self.assertIn("content-security-policy", hmap)
                self.assertEqual(hmap.get("x-content-type-options"), "nosniff")
                self.assertEqual(hmap.get("x-frame-options"), "DENY")

                gz_status, gz_headers, gz_body = self.request(path, extra=(("accept-encoding", b"gzip"),))
                self.assertEqual(gz_status, 200)
                gz_map = dict(gz_headers)
                gzip_etag = '"' + hashlib.sha256(gz_body).hexdigest()[:32] + '"'
                self.assertEqual(gz_map.get("content-encoding"), "gzip")
                self.assertEqual(gz_map.get("etag"), gzip_etag)
                self.assertNotEqual(identity_etag, gzip_etag)

                # RFC 9110 §8.8.3.3: cross-encoding strong ETags must NOT produce 304.
                cross_gz, _, cross_gz_body = self.request(
                    path, extra=(("if-none-match", identity_etag.encode()), ("accept-encoding", b"gzip"))
                )
                self.assertEqual((cross_gz, cross_gz_body), (200, gz_body))
                cross_id, _, cross_id_body = self.request(
                    path, extra=(("if-none-match", gzip_etag.encode()),)
                )
                self.assertEqual((cross_id, cross_id_body), (200, body))

                # Same-representation exact, weak W/, comma list, quoted-comma list, and wildcard return 304.
                for extra_enc, rep_etag, expect_ce in (
                    ((), identity_etag, None),
                    ((("accept-encoding", b"gzip"),), gzip_etag, "gzip"),
                ):
                    for inm in (
                        rep_etag,
                        "W/" + rep_etag,
                        '"stale-1", W/' + rep_etag + ', "stale-2"',
                        '"has,comma", ' + rep_etag,
                        "*",
                    ):
                        s304, h304, b304 = self.request(
                            path,
                            extra=(("if-none-match", inm.encode()), *extra_enc),
                        )
                        self.assertEqual((s304, b304), (304, b""), (expect_ce, inm))
                        m304 = dict(h304)
                        self.assertEqual(m304.get("etag"), rep_etag)
                        self.assertEqual(m304.get("cache-control"), "no-cache")
                        self.assertIn("accept-encoding", m304.get("vary", "").lower())
                        self.assertIn("content-security-policy", m304)
                        self.assertEqual(m304.get("x-content-type-options"), "nosniff")
                        self.assertEqual(m304.get("x-frame-options"), "DENY")
                        self.assertEqual(m304.get("content-encoding"), expect_ce)

                # HEAD with matching If-None-Match also returns 304 for each representation.
                s_head, _, b_head = self.request(path, method="HEAD", extra=(("if-none-match", identity_etag.encode()),))
                self.assertEqual((s_head, b_head), (304, b""))
                s_head_gz, h_head_gz, b_head_gz = self.request(
                    path,
                    method="HEAD",
                    extra=(("if-none-match", gzip_etag.encode()), ("accept-encoding", b"gzip")),
                )
                self.assertEqual((s_head_gz, b_head_gz), (304, b""))
                self.assertEqual(dict(h_head_gz).get("etag"), gzip_etag)
                self.assertEqual(dict(h_head_gz).get("content-encoding"), "gzip")

                # Non-matching or malformed (lowercase w/) If-None-Match returns 200 with full body.
                for miss in ('"different"', "w/" + identity_etag, identity_etag + "garbage"):
                    s200, _, b200 = self.request(path, extra=(("if-none-match", miss.encode()),))
                    self.assertEqual((s200, b200), (200, body), miss)

        # Stat-keyed cache updates cleanly when an installed asset changes on disk.
        installed = self.root / "cached-pkg"
        assets = installed / "assets" / "dashboard"
        assets.mkdir(parents=True)
        css_file = assets / "style.css"
        css_file.write_text("/* version 1 */")
        with mock.patch("adaptive_planning.dashboard.resources.files", return_value=installed):
            s1, h1, b1 = self.request("/style.css")
            etag1 = dict(h1)["etag"]
            self.assertEqual((s1, b1), (200, b"/* version 1 */"))
            self.assertEqual(self.request("/style.css", extra=(("if-none-match", etag1.encode()),))[0], 304)
            css_file.write_text("/* version 2 - updated content */")
            s2, h2, b2 = self.request("/style.css", extra=(("if-none-match", etag1.encode()),))
            etag2 = dict(h2)["etag"]
            self.assertEqual((s2, b2), (200, b"/* version 2 - updated content */"))
            self.assertNotEqual(etag1, etag2)
            self.assertEqual(self.request("/style.css", extra=(("if-none-match", etag2.encode()),))[0], 304)

    def test_static_asset_cache_detects_same_size_same_mtime_in_place_writes(self):
        import gzip
        import os
        import time
        from adaptive_planning import dashboard

        installed = self.root / "in-place-pkg"
        assets = installed / "assets" / "dashboard"
        assets.mkdir(parents=True)
        css_file = assets / "style.css"
        v1 = b"body { color: #111111; } /* padding " + b"a" * 600 + b" */"
        v2 = b"body { color: #222222; } /* padding " + b"b" * 600 + b" */"
        v3 = b"body { color: #333333; } /* padding " + b"c" * 600 + b" */"
        self.assertEqual(len(v1), len(v2))
        self.assertEqual(len(v1), len(v3))

        def overwrite_preserving_mtime(content: bytes) -> None:
            before = css_file.stat()
            with css_file.open("r+b") as handle:
                handle.write(content)
                handle.truncate(len(content))
            os.utime(css_file, ns=(before.st_atime_ns, before.st_mtime_ns))
            after = css_file.stat()
            self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))

        # 1. Real POSIX in-place same-size + restored-mtime overwrite (settled stat-key path and racily-clean path).
        css_file.write_bytes(v1)
        with mock.patch("adaptive_planning.dashboard.resources.files", return_value=installed):
            before_ctime = css_file.stat().st_ctime_ns
            # Advance clock past the racily-clean grace window so the POSIX stat key is actively cached.
            settled_now = before_ctime + dashboard._STAT_CACHE_GRACE_NS * 10
            with mock.patch("adaptive_planning.dashboard.time.time_ns", return_value=settled_now):
                s1, h1, b1 = self.request("/style.css")
                etag1 = dict(h1)["etag"]
                self.assertEqual((s1, b1), (200, v1))
                sgz1, hgz1, bgz1 = self.request("/style.css", extra=(("accept-encoding", b"gzip"),))
                gz_etag1 = dict(hgz1)["etag"]
                self.assertEqual((sgz1, gzip.decompress(bgz1)), (200, v1))
                # Steady-state hit uses stat cache (no extra gzip recomputation).
                with mock.patch("adaptive_planning.dashboard._gzip_bytes", side_effect=AssertionError("should hit cache")):
                    s_hit, _, b_hit = self.request("/style.css", extra=(("if-none-match", etag1.encode()),))
                self.assertEqual((s_hit, b_hit), (304, b""))

                # Overwrite in place with equal-length bytes and restored mtime; ctime advances so cache invalidates.
                overwrite_preserving_mtime(v2)
                if os.name == "posix" and css_file.stat().st_ctime_ns == before_ctime:
                    time.sleep(0.015)
                    overwrite_preserving_mtime(v2)
                s2, h2, b2 = self.request("/style.css", extra=(("if-none-match", etag1.encode()),))
                etag2 = dict(h2)["etag"]
                self.assertEqual((s2, b2), (200, v2))
                self.assertNotEqual(etag1, etag2)
                self.assertEqual(self.request("/style.css", extra=(("if-none-match", etag2.encode()),))[0], 304)
                sgz2, hgz2, bgz2 = self.request(
                    "/style.css", extra=(("if-none-match", gz_etag1.encode()), ("accept-encoding", b"gzip"))
                )
                self.assertEqual((sgz2, gzip.decompress(bgz2)), (200, v2))
                self.assertNotEqual(gz_etag1, dict(hgz2)["etag"])

            # Real wall-clock back-to-back write (inside racily-clean window) also invalidates reliably.
            overwrite_preserving_mtime(v3)
            s3, h3, b3 = self.request("/style.css", extra=(("if-none-match", etag2.encode()),))
            etag3 = dict(h3)["etag"]
            self.assertEqual((s3, b3), (200, v3))
            self.assertNotEqual(etag2, etag3)
            self.assertEqual(self.request("/style.css", extra=(("if-none-match", etag3.encode()),))[0], 304)

            # 2. Non-POSIX fallback (e.g. Windows where st_ctime_ns is creation time): verifies bytes while reusing gzip/ETag.
            with mock.patch("adaptive_planning.dashboard._POSIX_CHANGE_TIME", False):
                sn1, hn1, bn1 = self.request("/style.css")
                nt_etag1 = dict(hn1)["etag"]
                self.assertEqual((sn1, bn1), (200, v3))
                with mock.patch("adaptive_planning.dashboard._gzip_bytes", side_effect=AssertionError("should reuse cached gzip")):
                    self.assertEqual(self.request("/style.css", extra=(("if-none-match", nt_etag1.encode()),))[0], 304)
                overwrite_preserving_mtime(v1)
                sn2, hn2, bn2 = self.request("/style.css", extra=(("if-none-match", nt_etag1.encode()),))
                nt_etag2 = dict(hn2)["etag"]
                self.assertEqual((sn2, bn2), (200, v1))
                self.assertNotEqual(nt_etag1, nt_etag2)
                self.assertEqual(self.request("/style.css", extra=(("if-none-match", nt_etag2.encode()),))[0], 304)

    def test_dynamic_routes_preserve_no_store(self):
        # CRITICAL INVARIANT: dynamic HTML and API routes keep Cache-Control: no-store.
        for path in (
            "/",
            "/plans/" + self.plan_id,
            "/measurements",
            "/api/plans",
            "/api/plan-index",
            "/api/plans/" + self.plan_id,
            "/api/plans/" + self.plan_id + "/coordination",
            "/api/plans/" + self.plan_id + "/events",
            "/api/plans/" + self.plan_id + "/recovery-warnings",
            "/api/measurements",
        ):
            with self.subTest(dynamic_path=path):
                status, headers, _ = self.request(path)
                self.assertEqual(status, 200)
                self.assertEqual(dict(headers).get("cache-control"), "no-store")

    def test_plan_page_shell_uses_lightweight_lookup_and_fails_closed(self):
        # Baseline HTML from normal route.
        status, headers, baseline_body = self.request("/plans/" + self.plan_id)
        self.assertEqual(status, 200)
        self.assertEqual(dict(headers)["cache-control"], "no-store")

        # Must NOT invoke full plans.project_plan projection.
        with mock.patch("adaptive_planning.plans.project_plan", side_effect=AssertionError("full projection must not run")):
            status, headers, body = self.request("/plans/" + self.plan_id)
        self.assertEqual((status, body), (200, baseline_body))
        self.assertEqual(dict(headers)["cache-control"], "no-store")

        # Missing plan preserves 404 not_found.
        status, headers, body = self.request("/plans/does-not-exist")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body)["error"]["code"], "not_found")
        self.assertEqual(dict(headers)["cache-control"], "no-store")

        # Valid roadmap plans (populated array and empty array) return 200 on the HTML shell.
        for label, roadmap_value in (
            ("populated", ({"stage_id": "stage-1", "title": "Future stage", "dependencies": ("a",), "condition": "After step a"},)),
            ("empty", ()),
        ):
            with self.subTest(valid_roadmap=label):
                roadmap_draft = {**plans.to_jsonable(draft()), "roadmap": roadmap_value}
                roadmap_receipt = self.f.service.execute(self.f.command(
                    "create_plan",
                    {"creation_id": f"shell-roadmap-{label}", "draft": roadmap_draft,
                     "new_plan_intent": f"Separate {label} roadmap plan"},
                ))
                roadmap_pid = roadmap_receipt.current_metadata.plan_id
                with mock.patch("adaptive_planning.plans.project_plan", side_effect=AssertionError("full projection must not run")):
                    s_rm, h_rm, b_rm = self.request("/plans/" + roadmap_pid)
                self.assertEqual(s_rm, 200)
                self.assertIn(roadmap_pid.encode(), b_rm)
                self.assertEqual(dict(h_rm)["cache-control"], "no-store")
                s_api, _, _ = self.request("/api/plans/" + roadmap_pid, query=b"readiness=1")
                self.assertEqual(s_api, 200)

        # Older stored drafts (e.g. pre-horizon drafts or drafts carrying a valid steps array) still return 200.
        stored_row = self.f.store.read(
            lambda db: db.execute("SELECT payload FROM plans WHERE plan_id = ?", (self.plan_id,)).fetchone()[0]
        )
        stored_obj = json.loads(stored_row)
        legacy_no_horizon = {"draft": {k: v for k, v in stored_obj["draft"].items() if k != "horizon"}}
        legacy_with_steps = {"draft": {**stored_obj["draft"], "steps": [plans.to_jsonable(step("a"))]}}
        for label, valid_payload in (("no-horizon", legacy_no_horizon), ("valid-steps", legacy_with_steps)):
            with self.subTest(legacy_draft=label):
                self.f.store.write(
                    lambda db, p=json.dumps(valid_payload): db.execute(
                        "UPDATE plans SET payload = ? WHERE plan_id = ?", (p, self.plan_id)
                    )
                )
                with mock.patch("adaptive_planning.plans.project_plan", side_effect=AssertionError("full projection must not run")):
                    s_old, h_old, b_old = self.request("/plans/" + self.plan_id)
                self.assertEqual((s_old, b_old), (200, baseline_body))
                self.assertEqual(dict(h_old)["cache-control"], "no-store")

        # Corrupt plans.payload (invalid JSON, non-dict draft, empty draft, missing objective/authorization,
        # bad roadmap, or malformed steps) fails closed with constant public 500.
        missing_objective = {"draft": {k: v for k, v in stored_obj["draft"].items() if k != "objective"}}
        missing_authorization = {"draft": {k: v for k, v in stored_obj["draft"].items() if k != "authorization"}}
        bad_roadmap_str = {"draft": {**stored_obj["draft"], "roadmap": "not-an-array"}}
        bad_roadmap_dict = {"draft": {**stored_obj["draft"], "roadmap": {}}}
        bad_roadmap_null = {"draft": {**stored_obj["draft"], "roadmap": None}}
        bad_roadmap_stage = {"draft": {**stored_obj["draft"], "roadmap": [{"stage_id": "s1"}]}}
        bad_steps_str = {"draft": {**stored_obj["draft"], "steps": "CORRUPT PRIVATE MARKER"}}
        bad_steps_null = {"draft": {**stored_obj["draft"], "steps": None}}
        bad_steps_item = {"draft": {**stored_obj["draft"], "steps": [{"step_id": "CORRUPT PRIVATE MARKER"}]}}
        for corrupt_payload in (
            "{CORRUPT PRIVATE MARKER",
            "[]",
            '{"draft": "not-an-object"}',
            '{"draft": {}}',
            json.dumps(missing_objective),
            json.dumps(missing_authorization),
            json.dumps(bad_roadmap_str),
            json.dumps(bad_roadmap_dict),
            json.dumps(bad_roadmap_null),
            json.dumps(bad_roadmap_stage),
            json.dumps(bad_steps_str),
            json.dumps(bad_steps_null),
            json.dumps(bad_steps_item),
        ):
            with self.subTest(corrupt_payload=corrupt_payload[:48]):
                self.f.store.write(
                    lambda db, p=corrupt_payload: db.execute(
                        "UPDATE plans SET payload = ? WHERE plan_id = ?", (p, self.plan_id)
                    )
                )
                with self.assertLogs("adaptive_planning.http", level="ERROR") as logs:
                    status, headers, body = self.request("/plans/" + self.plan_id)
                self.assertEqual(status, 500)
                self.assertEqual(
                    json.loads(body),
                    {"error": {"code": "internal_error", "message": "The request could not be completed."}},
                )
                self.assertNotIn("CORRUPT PRIVATE MARKER", body.decode() + " ".join(logs.output))


if __name__ == "__main__":
    unittest.main()
