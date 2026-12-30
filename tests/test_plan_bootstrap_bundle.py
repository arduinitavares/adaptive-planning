"""Tests for Build 15: single-transaction /bundle endpoint, HTML preload, and MAX_PAGE_BYTES trimming."""
from __future__ import annotations

import gzip
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock
from urllib.parse import quote, urlencode

from adaptive_planning import plans
from adaptive_planning.admin import initialize_installation, load_service_token
from adaptive_planning.app import PlanningService, build_app
from adaptive_planning.config import Config, http_allowlist
from adaptive_planning.store import Store
from adaptive_planning.types import Review
from tests.service_fixtures import checkpoint, draft, make_service, step
from tests.test_service_dashboard import Page
from tests.test_service_http import call
from tests.test_service_plans import dump


class TestPlanBootstrapBundle(unittest.TestCase):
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
        self.addCleanup(self.app.state.close)
        self.host, self.origin = http_allowlist(self.config)

    def request(self, path, *, query=b"", method="GET", authenticated=False, extra=()):
        headers = [("host", self.host.encode()), *extra]
        if authenticated:
            headers.append(("authorization", ("Bearer " + load_service_token(self.config)).encode()))
        return call(self.app, method, path, headers=headers, query=query)

    def test_plan_page_emits_head_defer_script_preload_and_bundle_attr(self):
        status, headers, body = self.request("/plans/" + self.plan_id)
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertEqual(dict(headers)["cache-control"], "no-store")
        expected_bundle_url = "/api/plans/" + quote(self.plan_id, safe="") + "/bundle"
        expected_preload_url = expected_bundle_url + "?events_mode=tail&include_warnings=1"

        head_section, body_section = html.split("</head>", 1)
        self.assertIn('<script defer src="/app.js"></script>', head_section)
        self.assertNotIn("<script", body_section)
        self.assertIn(
            f'<link rel="preload" as="fetch" href="{expected_bundle_url}?events_mode=tail&amp;include_warnings=1" crossorigin="anonymous">',
            head_section,
        )

        page = Page(html)
        preload_attrs = next(
            attrs for tag, attrs in page.tags if tag == "link" and attrs.get("rel") == "preload"
        )
        self.assertEqual(preload_attrs["href"], expected_preload_url)
        body_attrs = next(attrs for tag, attrs in page.tags if tag == "body")
        self.assertEqual(body_attrs["data-bundle-url"], expected_bundle_url)
        self.assertEqual(body_attrs["data-plan-url"], "/api/plans/" + self.plan_id + "?readiness=1")
        self.assertEqual(body_attrs["data-coordination-url"], "/api/plans/" + self.plan_id + "/coordination")
        self.assertEqual(body_attrs["data-events-url"], "/api/plans/" + self.plan_id + "/events")
        self.assertEqual(body_attrs["data-recovery-warnings-url"], "/api/plans/" + self.plan_id + "/recovery-warnings")

    def test_bundle_single_transaction_parity_headers_gzip_and_head(self):
        assigned = self.f.assign(self.p, "a")
        started = self.f.start(self.p, assigned)
        cp = checkpoint()
        submitted = self.f.submit(started, started, cp)
        review = Review("reviewer-1", cp.artifact, "passed", ("ok",), cp.evidence, None)
        self.f.service.execute(self.f.command("record_review", {"step_id": "a", "review": review}, receipt=submitted))

        before_db = dump(self.f.store)
        read_calls = 0
        orig_read = Store.read

        def counting_read(store_self, operation):
            nonlocal read_calls
            read_calls += 1
            return orig_read(store_self, operation)

        with mock.patch.object(Store, "read", autospec=True, side_effect=counting_read):
            status, headers, body = self.request("/api/plans/" + self.plan_id + "/bundle")
        self.assertEqual(status, 200)
        self.assertEqual(read_calls, 1, "Bundle must assemble all 4 sections inside ONE Store.read transaction")
        header_map = dict(headers)
        self.assertEqual(header_map["cache-control"], "no-store")
        self.assertEqual(header_map["x-content-type-options"], "nosniff")
        self.assertEqual(header_map["x-frame-options"], "DENY")
        self.assertIn("connect-src 'self'", header_map["content-security-policy"])

        bundle = json.loads(body)
        self.assertEqual(set(bundle), {"plan", "coordination", "events", "recovery_warnings"})

        # Parity with individual endpoints
        _, _, plan_body = self.request("/api/plans/" + self.plan_id, query=b"readiness=1")
        _, _, coord_body = self.request("/api/plans/" + self.plan_id + "/coordination", query=b"limit=500")
        _, _, events_body = self.request("/api/plans/" + self.plan_id + "/events", query=b"after=0&limit=1000")
        _, _, warn_body = self.request("/api/plans/" + self.plan_id + "/recovery-warnings")
        indiv_plan = json.loads(plan_body)
        indiv_coord = json.loads(coord_body)
        indiv_events = json.loads(events_body)["events"]
        indiv_warn = json.loads(warn_body)

        # Plan fields match dashboard_plan except legacy_publication=None and empty summary preview arrays
        self.assertIsNone(bundle["plan"]["legacy_publication"])
        self.assertEqual(bundle["plan"]["plan_id"], indiv_plan["plan_id"])
        self.assertEqual(bundle["plan"]["metadata"], indiv_plan["metadata"])
        self.assertEqual(bundle["plan"]["draft"], indiv_plan["draft"])
        self.assertEqual(bundle["plan"]["legacy_snapshot"], indiv_plan["legacy_snapshot"])
        self.assertEqual(bundle["plan"]["status"], indiv_plan["status"])
        self.assertEqual(bundle["plan"]["published_at"], indiv_plan["published_at"])
        self.assertEqual(bundle["plan"]["ready_step_ids"], indiv_plan["ready_step_ids"])
        self.assertEqual(bundle["plan"]["coordination"]["attempts"], [])
        self.assertEqual(bundle["plan"]["coordination"]["reviews"], [])
        self.assertEqual(bundle["plan"]["coordination"]["store_sequence"], indiv_plan["coordination"]["store_sequence"])
        self.assertEqual(bundle["plan"]["coordination"]["total_counts"], indiv_plan["coordination"]["total_counts"])

        # Coordination, events, and recovery warnings match identically at same snapshot
        self.assertEqual(bundle["coordination"], indiv_coord)
        self.assertEqual(bundle["events"]["events"], indiv_events)
        self.assertFalse(bundle["events"]["has_more"])
        self.assertEqual(bundle["events"]["next_after"], indiv_events[-1]["sequence"])
        self.assertEqual(bundle["recovery_warnings"]["metadata"], indiv_warn["metadata"])
        self.assertEqual(bundle["recovery_warnings"]["store_sequence"], indiv_warn["store_sequence"])
        self.assertEqual(bundle["recovery_warnings"]["threshold_seconds"], indiv_warn["threshold_seconds"])
        self.assertEqual(bundle["recovery_warnings"]["overdue"], indiv_warn["overdue"])
        self.assertEqual(bundle["recovery_warnings"]["unassessable_activity"], indiv_warn["unassessable_activity"])

        # No private credentials leak
        raw_text = body.decode("utf-8")
        self.assertNotIn(self.p.private.orchestrator_token, raw_text)
        self.assertNotIn(assigned.private.attempt_token, raw_text)
        self.assertNotIn(load_service_token(self.config), raw_text)

        # HEAD returns 200 with empty body and matching headers
        h_status, h_headers, h_body = self.request("/api/plans/" + self.plan_id + "/bundle", method="HEAD")
        self.assertEqual((h_status, h_body), (200, b""))
        self.assertEqual(dict(h_headers)["cache-control"], "no-store")
        self.assertEqual(int(dict(h_headers)["content-length"]), len(body))

        # GZip compression works cleanly
        gz_status, gz_headers, gz_body = self.request(
            "/api/plans/" + self.plan_id + "/bundle",
            extra=(("accept-encoding", b"gzip"),),
        )
        self.assertEqual(gz_status, 200)
        self.assertEqual(dict(gz_headers).get("content-encoding"), "gzip")
        self.assertIn("accept-encoding", dict(gz_headers).get("vary", "").lower())
        gz_bundle = json.loads(gzip.decompress(gz_body))
        self.assertEqual(gz_bundle["plan"], bundle["plan"])
        self.assertEqual(gz_bundle["coordination"], bundle["coordination"])
        self.assertEqual(gz_bundle["events"], bundle["events"])
        self.assertEqual(
            {k: v for k, v in gz_bundle["recovery_warnings"].items() if k != "observed_at"},
            {k: v for k, v in bundle["recovery_warnings"].items() if k != "observed_at"},
        )
        self.assertEqual(dump(self.f.store), before_db)

    def test_incremental_event_watermark_resets_on_identity_change(self):
        path = f"/api/plans/{self.plan_id}/bundle"
        self.f.store.write(lambda db: db.executemany(
            "INSERT INTO events(plan_id,kind,actor,published_at,payload) "
            "VALUES (?, 'report_activity', 'worker', '2026-10-06T12:00:00+00:00', '{}')",
            [(self.plan_id,)] * 999))
        status, headers, body = self.request(path)
        self.assertEqual(status, 200)
        full = json.loads(body)
        self.assertEqual(len(full["events"]["events"]), 1000)
        meta = full["plan"]["metadata"]
        after = full["events"]["next_after"]
        params = dict(after=after, epoch=meta["epoch"], generation=meta["generation"])

        def poll(**kwargs):
            status, _, raw = self.request(path, query=urlencode({**params, **kwargs}).encode())
            self.assertEqual(status, 200)
            return json.loads(raw)

        empty = {"events": [], "next_after": after, "has_more": False}
        self.assertEqual(poll()["events"], empty)
        for stale in ({"epoch": "old"}, {"generation": "old"}, {"after": after + 1}):
            with self.subTest(stale=stale):
                self.assertEqual(poll(**stale)["events"], full["events"])

        fence = dict(headers)["x-plan-fence"]
        quiet = urlencode({**params, "known_fence": fence, "known_sequence": after}).encode()
        for method in ("GET", "HEAD"):
            status, quiet_headers, data = self.request(path, query=quiet, method=method)
            self.assertEqual((status, data), (204, b""))
            self.assertEqual(dict(quiet_headers)["x-plan-fence"], fence)
            self.assertEqual(dict(quiet_headers)["cache-control"], "no-store")
            self.assertNotIn("content-length", dict(quiet_headers))
        # A matching fence alone does not mean the client consumed all pages.
        partial = poll(known_fence=fence, after=after - 1)
        self.assertEqual(partial["events"]["events"], full["events"]["events"][-1:])
        # A quiet poll skips the plan projection, even when a different plan advanced the store.
        self.f.create(creation_id="other-plan")
        with mock.patch.object(plans, "_load_plan", side_effect=AssertionError("unnecessary projection")):
            cached = poll(known_fence=fence, known_sequence=after)
        self.assertEqual(cached, {"unchanged": fence, "store_sequence": after + 1})
        self.assertEqual(poll()["events"], empty)
        assigned = self.f.assign(self.p, "a")
        self.f.start(self.p, assigned)
        changed = poll(known_fence=fence, events_limit=1)
        self.assertEqual([e["sequence"] for e in changed["events"]["events"]], [after + 2])
        self.assertEqual(changed["events"]["next_after"], after + 2)
        self.assertTrue(changed["events"]["has_more"])
        self.assertEqual([e["sequence"] for e in poll(after=after + 2)["events"]["events"]], [after + 3])

    def test_bundle_continuation_is_scoped_to_one_plan(self):
        assigned = self.f.assign(self.p, "a")
        self.f.assign(self.p, "b")
        path = f"/api/plans/{self.plan_id}"
        status, headers, body = self.request(path + "/bundle", query=b"coordination_limit=1")
        self.assertEqual(status, 200)
        cursor = json.loads(body)["coordination"]["next_cursor"]
        query = urlencode({"after": cursor}).encode()
        self.f.create(creation_id="unrelated-writer")
        status, continuation, _ = self.request(path + "/coordination", query=query)
        self.assertEqual(status, 200)
        status, check, _ = self.request(path + "/bundle", query=b"fence=1")
        self.assertEqual(status, 200)
        for page in (continuation, check):
            self.assertEqual(dict(page)["x-plan-fence"], dict(headers)["x-plan-fence"])
        self.f.start(self.p, assigned)
        self.assertEqual(self.request(path + "/coordination", query=query)[0], 409)

    def test_bundle_archived_plan_has_empty_ready_step_ids(self):
        self.f.service.manage_plan(
            "archive",
            {
                "plan_id": self.plan_id,
                "epoch": self.p.current_metadata.epoch,
                "generation": self.p.current_metadata.generation,
                "revision": self.p.current_metadata.revision,
                "ownership_version": self.p.current_metadata.ownership_version,
                "orchestrator_token": self.p.private.orchestrator_token,
                "key": "archive-bundle-check",
            },
        )
        status, _, body = self.request("/api/plans/" + self.plan_id + "/bundle")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["plan"]["ready_step_ids"], [])

    def test_bundle_validation_errors_boundary_and_corrupt_plan(self):
        # Missing plan -> 404 not_found
        status, headers, body = self.request("/api/plans/does-not-exist/bundle")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body)["error"]["code"], "not_found")
        self.assertEqual(dict(headers)["cache-control"], "no-store")

        # Invalid query parameters -> 400 invalid
        for bad_query in (
            b"unknown=1",
            b"coordination_limit=0",
            b"coordination_limit=-1",
            b"coordination_limit=501",
            b"coordination_limit=abc",
            b"events_limit=0",
            b"events_limit=-5",
            b"events_limit=1001",
            b"events_limit=xyz",
            b"events_limit=10&events_limit=20",
            b"after=100",
            b"known_fence=abc",
            b"known_sequence=1",
            b"after=1&epoch=e&generation=g&known_sequence=2",
            b"epoch=e&generation=g",
            b"after=-1&epoch=e&generation=g",
            b"after=9223372036854775808&epoch=e&generation=g",
            b"after=1&epoch=e&generation=",
        ):
            with self.subTest(query=bad_query):
                s, _, b = self.request("/api/plans/" + self.plan_id + "/bundle", query=bad_query)
                self.assertEqual(s, 400)
                self.assertEqual(json.loads(b)["error"]["code"], "invalid")

        # RequestBoundary checks: bad Host, bad Origin, X-Forwarded-For, POST auth
        s_host, _, b_host = call(
            self.app, "GET", "/api/plans/" + self.plan_id + "/bundle", headers=[("host", b"evil.invalid")]
        )
        self.assertEqual((s_host, json.loads(b_host)["error"]["code"]), (403, "invalid_host"))
        s_orig, _, b_orig = self.request(
            "/api/plans/" + self.plan_id + "/bundle", extra=(("origin", b"http://evil.invalid"),)
        )
        self.assertEqual((s_orig, json.loads(b_orig)["error"]["code"]), (403, "invalid_origin"))
        s_fwd, _, b_fwd = self.request(
            "/api/plans/" + self.plan_id + "/bundle", extra=(("x-forwarded-for", b"1.2.3.4"),)
        )
        self.assertEqual((s_fwd, json.loads(b_fwd)["error"]["code"]), (403, "forwarded_rejected"))
        # Same-origin Origin header (sent by Chrome <link rel="preload" crossorigin="anonymous">) succeeds
        s_same, _, _ = self.request(
            "/api/plans/" + self.plan_id + "/bundle", extra=(("origin", self.origin.encode()),)
        )
        self.assertEqual(s_same, 200)
        # Non-read method requires bearer (401), and even with bearer is not accepted on this read-only route
        self.assertEqual(self.request("/api/plans/" + self.plan_id + "/bundle", method="POST")[0], 401)
        self.assertIn(
            self.request("/api/plans/" + self.plan_id + "/bundle", method="POST", authenticated=True)[0],
            {404, 405},
        )

        # Corrupt payload fails closed with constant 500
        self.f.store.write(
            lambda db: db.execute(
                "UPDATE plans SET payload = ? WHERE plan_id = ?", ("{CORRUPT SECRET MARKER", self.plan_id)
            )
        )
        with self.assertLogs("adaptive_planning.http", level="ERROR") as logs:
            s_err, _, b_err = self.request("/api/plans/" + self.plan_id + "/bundle")
        self.assertEqual(s_err, 500)
        self.assertEqual(
            json.loads(b_err),
            {"error": {"code": "internal_error", "message": "The request could not be completed."}},
        )
        self.assertNotIn("CORRUPT SECRET MARKER", b_err.decode() + " ".join(logs.output))

    def test_bundle_pagination_flags_and_exact_multiples(self):
        # Create 4 coordination items and 7 events total
        a1 = self.f.assign(self.p, "a")
        s1 = self.f.start(self.p, a1)
        cp = checkpoint()
        sub1 = self.f.submit(s1, s1, cp)
        rev = Review("rev", cp.artifact, "passed", (), cp.evidence, None)
        r1 = self.f.service.execute(self.f.command("record_review", {"step_id": "a", "review": rev}, receipt=sub1))
        r2 = self.f.service.execute(self.f.command("record_review", {"step_id": "a", "review": rev}, receipt=r1))
        self.f.assign(r2, "b")
        # 1 create + 1 assign(a) + 1 start(a) + 1 submit(a) + 2 reviews + 1 assign(b) = 7 events, 4 coord items

        # Exact multiple for events (events_limit=7): has_more MUST be False!
        status, _, body = self.request(
            "/api/plans/" + self.plan_id + "/bundle",
            query=urlencode({"coordination_limit": 2, "events_limit": 7}).encode(),
        )
        self.assertEqual(status, 200)
        bundle = json.loads(body)
        self.assertEqual(len(bundle["events"]["events"]), 7)
        self.assertFalse(bundle["events"]["has_more"])
        self.assertEqual(bundle["events"]["next_after"], bundle["events"]["events"][-1]["sequence"])
        self.assertEqual(len(bundle["coordination"]["items"]), 2)
        self.assertIsNotNone(bundle["coordination"]["next_cursor"])

        # Drain remaining coordination using next_cursor
        c2_status, _, c2_body = self.request(
            "/api/plans/" + self.plan_id + "/coordination",
            query=urlencode({"after": bundle["coordination"]["next_cursor"], "limit": 500}).encode(),
        )
        self.assertEqual(c2_status, 200)
        c2 = json.loads(c2_body)
        self.assertEqual(len(c2["items"]), 2)
        self.assertIsNone(c2["next_cursor"])
        all_from_bundle = bundle["coordination"]["items"] + c2["items"]
        full_coord = json.loads(self.request("/api/plans/" + self.plan_id + "/coordination", query=b"limit=500")[2])
        self.assertEqual(all_from_bundle, full_coord["items"])

        # Overflow events (events_limit=4): has_more MUST be True and drain seamlessly
        status, _, body = self.request(
            "/api/plans/" + self.plan_id + "/bundle",
            query=urlencode({"events_limit": 4}).encode(),
        )
        self.assertEqual(status, 200)
        bundle_ev = json.loads(body)
        self.assertEqual(len(bundle_ev["events"]["events"]), 4)
        self.assertTrue(bundle_ev["events"]["has_more"])
        self.assertEqual(bundle_ev["events"]["next_after"], bundle_ev["events"]["events"][-1]["sequence"])
        e2 = json.loads(
            self.request(
                "/api/plans/" + self.plan_id + "/events",
                query=urlencode({"after": bundle_ev["events"]["next_after"], "limit": 1000}).encode(),
            )[2]
        )["events"]
        self.assertEqual(len(e2), 3)
        full_events = json.loads(self.request("/api/plans/" + self.plan_id + "/events", query=b"after=0&limit=1000")[2])["events"]
        self.assertEqual(bundle_ev["events"]["events"] + e2, full_events)

    def test_bundle_gracefully_trims_under_max_page_bytes_and_preserves_413_for_oversized_plan(self):
        # Populate multiple attempts, reviews, and events so combined bundle is substantial
        p = self.f.create(steps=tuple(step(f"s{i}") for i in range(6)), creation_id="trim-plan")
        pid = p.current_metadata.plan_id
        cp = checkpoint()
        latest = p
        for i in range(6):
            a = self.f.assign(latest, f"s{i}")
            st = self.f.start(latest, a)
            latest = self.f.submit(st, st, cp)
            rev = Review(f"rev-{i}", cp.artifact, "passed", (f"Finding detail {'X' * 200}",), cp.evidence, None)
            latest = self.f.service.execute(self.f.command("record_review", {"step_id": f"s{i}", "review": rev}, receipt=latest))

        # Measure full unconstrained bundle, plan+warnings+empty, and plan+coord+empty sizes
        full_status, headers, full_body = self.request("/api/plans/" + pid + "/bundle")
        self.assertEqual(full_status, 200)
        full_bundle = json.loads(full_body)
        full_size = len(full_body)
        full_coord_items = full_bundle["coordination"]["items"]
        full_events = full_bundle["events"]["events"]
        self.assertEqual(len(full_coord_items), 12)
        self.assertEqual(len(full_events), 25)

        empty_coord = {**full_bundle["coordination"], "items": [], "next_cursor": None}
        empty_events = {"events": [], "has_more": True, "next_after": 0}
        meta = full_bundle["plan"]["metadata"]
        start_cursor = plans.encode_cursor(
            meta["epoch"], pid, meta["revision"], empty_coord["store_sequence"],
            plans._START_KEY, fence=dict(headers)["x-plan-fence"],
        )
        cursor_growth = len(json.dumps(start_cursor)) - len("null")
        plan_and_warn_size = len(
            json.dumps(
                {
                    "plan": full_bundle["plan"],
                    "coordination": empty_coord,
                    "events": empty_events,
                    "recovery_warnings": full_bundle["recovery_warnings"],
                },
                separators=(",", ":"),
            ).encode("utf-8")
        )
        plan_only_size = len(
            json.dumps(
                {
                    "plan": full_bundle["plan"],
                    "coordination": empty_coord,
                    "events": empty_events,
                    "recovery_warnings": None,
                },
                separators=(",", ":"),
            ).encode("utf-8")
        )
        plan_coord_size = len(
            json.dumps(
                {
                    "plan": full_bundle["plan"],
                    "coordination": full_bundle["coordination"],
                    "events": empty_events,
                    "recovery_warnings": full_bundle["recovery_warnings"],
                },
                separators=(",", ":"),
            ).encode("utf-8")
        )

        # Case 1: Budget fits plan + warnings + all coordination + PARTIAL events -> trims events cleanly (HTTP 200!)
        budget_trim_events = plan_coord_size + (full_size - plan_coord_size) // 2
        with mock.patch.object(plans, "MAX_PAGE_BYTES", budget_trim_events):
            s1, _, b1 = self.request("/api/plans/" + pid + "/bundle")
        self.assertEqual(s1, 200)
        self.assertLessEqual(len(b1), budget_trim_events)
        d1 = json.loads(b1)
        self.assertIsNone(d1["coordination"]["next_cursor"])
        self.assertEqual(len(d1["coordination"]["items"]), len(full_coord_items))
        self.assertTrue(d1["events"]["has_more"])
        self.assertGreater(len(d1["events"]["events"]), 0)
        self.assertLess(len(d1["events"]["events"]), len(full_events))
        # Drain remaining events and confirm exact equality
        rem_events = json.loads(
            self.request(
                "/api/plans/" + pid + "/events",
                query=urlencode({"after": d1["events"]["next_after"], "limit": 1000}).encode(),
            )[2]
        )["events"]
        self.assertEqual(d1["events"]["events"] + rem_events, full_events)

        # Case 2: Budget fits plan + warnings + PARTIAL coordination + 0/few events -> trims both cleanly (HTTP 200!)
        budget_trim_coord = plan_and_warn_size + (plan_coord_size - plan_and_warn_size) // 2
        with mock.patch.object(plans, "MAX_PAGE_BYTES", budget_trim_coord):
            s2, _, b2 = self.request("/api/plans/" + pid + "/bundle")
        self.assertEqual(s2, 200)
        self.assertLessEqual(len(b2), budget_trim_coord)
        d2 = json.loads(b2)
        self.assertIsNotNone(d2["coordination"]["next_cursor"])
        self.assertGreater(len(d2["coordination"]["items"]), 0)
        self.assertLess(len(d2["coordination"]["items"]), len(full_coord_items))
        self.assertTrue(d2["events"]["has_more"])
        # Drain remaining coordination and events
        c_rest = json.loads(
            self.request(
                "/api/plans/" + pid + "/coordination",
                query=urlencode({"after": d2["coordination"]["next_cursor"], "limit": 500}).encode(),
            )[2]
        )
        self.assertIsNone(c_rest["next_cursor"])
        self.assertEqual(d2["coordination"]["items"] + c_rest["items"], full_coord_items)
        e_rest = json.loads(
            self.request(
                "/api/plans/" + pid + "/events",
                query=urlencode({"after": d2["events"]["next_after"], "limit": 1000}).encode(),
            )[2]
        )["events"]
        self.assertEqual(d2["events"]["events"] + e_rest, full_events)

        # Case 3: Budget fits plan + warnings + start cursor, but NOT even 1 coordination item -> returns empty items + valid start cursor!
        budget_zero_items = plan_and_warn_size + cursor_growth
        with mock.patch.object(plans, "MAX_PAGE_BYTES", budget_zero_items):
            s3, _, b3 = self.request("/api/plans/" + pid + "/bundle")
        self.assertEqual(s3, 200)
        self.assertLessEqual(len(b3), budget_zero_items)
        d3 = json.loads(b3)
        self.assertEqual(d3["coordination"]["items"], [])
        self.assertIsNotNone(d3["coordination"]["next_cursor"])
        self.assertEqual(d3["events"]["events"], [])
        self.assertTrue(d3["events"]["has_more"])
        self.assertEqual(d3["events"]["next_after"], 0)
        c_all = json.loads(
            self.request(
                "/api/plans/" + pid + "/coordination",
                query=urlencode({"after": d3["coordination"]["next_cursor"], "limit": 500}).encode(),
            )[2]
        )
        self.assertEqual(c_all["items"], full_coord_items)

        # Case 4: Budget fits bare plan + start cursor, NOT plan + recovery_warnings -> defers warnings (None) instead of 413!
        budget_defer_warnings = plan_only_size + cursor_growth
        self.assertLess(budget_defer_warnings, plan_and_warn_size)
        with mock.patch.object(plans, "MAX_PAGE_BYTES", budget_defer_warnings):
            s4, _, b4 = self.request("/api/plans/" + pid + "/bundle")
        self.assertEqual(s4, 200)
        self.assertLessEqual(len(b4), budget_defer_warnings)
        d4 = json.loads(b4)
        self.assertIsNone(d4["recovery_warnings"])
        self.assertIsNotNone(d4["coordination"]["next_cursor"])
        self.assertTrue(d4["events"]["has_more"])

        # Case 5: Even bare plan exceeds MAX_PAGE_BYTES -> returns 413 limit_exceeded
        budget_too_small = plan_only_size - 10
        with mock.patch.object(plans, "MAX_PAGE_BYTES", budget_too_small):
            s5, _, b5 = self.request("/api/plans/" + pid + "/bundle")
        self.assertEqual(s5, 413)
        self.assertEqual(json.loads(b5)["error"]["code"], "limit_exceeded")

    def test_bundle_exact_max_page_bytes_continuation_and_event_streaming(self):
        # Populate a plan with coordination items + 25 events.
        p = self.f.create(steps=tuple(step(f"e{i}") for i in range(6)), creation_id="exact-fit-plan")
        pid = p.current_metadata.plan_id
        cp = checkpoint()
        latest = p
        for i in range(6):
            a = self.f.assign(latest, f"e{i}")
            st = self.f.start(latest, a)
            latest = self.f.submit(st, st, cp)
            rev = Review(f"rev-{i}", cp.artifact, "passed", (f"Detail {'Y' * 200}",), cp.evidence, None)
            latest = self.f.service.execute(
                self.f.command("record_review", {"step_id": f"e{i}", "review": rev}, receipt=latest)
            )

        _, headers, body = self.request("/api/plans/" + pid + "/bundle")
        full = json.loads(body)
        start_cursor = plans.encode_cursor(
            full["plan"]["metadata"]["epoch"],
            pid,
            full["plan"]["metadata"]["revision"],
            full["plan"]["coordination"]["store_sequence"],
            plans._START_KEY,
            fence=dict(headers)["x-plan-fence"],
        )
        exact_min_envelope = {
            "plan": full["plan"],
            "coordination": {**full["coordination"], "items": [], "next_cursor": start_cursor},
            "events": {"events": [], "has_more": True, "next_after": 0},
            "recovery_warnings": None,
        }
        exact_min_bytes = len(
            json.dumps(exact_min_envelope, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
        )

        # At EXACT MAX_PAGE_BYTES (including _START_KEY cursor + has_more:true + warnings:None),
        # the bundle MUST succeed with HTTP 200 and exact byte length (never falsely 413!).
        with mock.patch.object(plans, "MAX_PAGE_BYTES", exact_min_bytes):
            s_exact, _, b_exact = self.request("/api/plans/" + pid + "/bundle")
        self.assertEqual(s_exact, 200)
        self.assertEqual(len(b_exact), exact_min_bytes)
        d_exact = json.loads(b_exact)
        self.assertEqual(d_exact["coordination"]["items"], [])
        self.assertEqual(d_exact["coordination"]["next_cursor"], start_cursor)
        self.assertEqual(d_exact["events"], {"events": [], "has_more": True, "next_after": 0})
        self.assertIsNone(d_exact["recovery_warnings"])

        # Draining both overflow streams from the exact-fit bundle recovers 100% of items and events.
        drained_coord = json.loads(
            self.request(
                "/api/plans/" + pid + "/coordination",
                query=urlencode({"after": d_exact["coordination"]["next_cursor"], "limit": 500}).encode(),
            )[2]
        )["items"]
        drained_events = json.loads(
            self.request("/api/plans/" + pid + "/events", query=b"after=0&limit=1000")[2]
        )["events"]
        self.assertEqual(drained_coord, full["coordination"]["items"])
        self.assertEqual(drained_events, full["events"]["events"])

        # 1 byte smaller genuinely cannot fit the minimal continuation envelope -> HTTP 413.
        with mock.patch.object(plans, "MAX_PAGE_BYTES", exact_min_bytes - 1):
            s_under, _, b_under = self.request("/api/plans/" + pid + "/bundle")
        self.assertEqual(s_under, 413)
        self.assertEqual(json.loads(b_under)["error"]["code"], "limit_exceeded")

        # When a plan has 0 coordination rows, recovery_warnings is preserved down to exact MAX_PAGE_BYTES.
        no_coord_bundle = json.loads(self.request("/api/plans/" + self.plan_id + "/bundle")[2])
        self.assertEqual(no_coord_bundle["coordination"]["items"], [])
        exact_no_coord_envelope = {
            "plan": no_coord_bundle["plan"],
            "coordination": {**no_coord_bundle["coordination"], "items": [], "next_cursor": None},
            "events": {"events": [], "has_more": True, "next_after": 0},
            "recovery_warnings": no_coord_bundle["recovery_warnings"],
        }
        exact_no_coord_bytes = len(
            json.dumps(exact_no_coord_envelope, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode(
                "utf-8"
            )
        )
        with mock.patch.object(plans, "MAX_PAGE_BYTES", exact_no_coord_bytes):
            s_nc, _, b_nc = self.request("/api/plans/" + self.plan_id + "/bundle")
        self.assertEqual(s_nc, 200)
        self.assertEqual(len(b_nc), exact_no_coord_bytes)
        d_nc = json.loads(b_nc)
        self.assertIsNotNone(d_nc["recovery_warnings"])
        self.assertIsNone(d_nc["coordination"]["next_cursor"])
        self.assertEqual(d_nc["events"], {"events": [], "has_more": True, "next_after": 0})

        # Verify event streaming stops immediately at the byte ceiling instead of decoding all 25 rows.
        first_two_events_bytes = len(
            json.dumps(full["events"]["events"][:2], separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode(
                "utf-8"
            )
        )
        plan_coord_envelope = {
            "plan": full["plan"],
            "coordination": full["coordination"],
            "events": {"events": [], "has_more": True, "next_after": full["events"]["events"][1]["sequence"]},
            "recovery_warnings": full["recovery_warnings"],
        }
        budget_two_events = (
            len(
                json.dumps(plan_coord_envelope, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode(
                    "utf-8"
                )
            )
            + first_two_events_bytes
            - 2  # replace empty [] inside wrapper
        )
        decoded_event_payloads = 0
        real_loads = json.loads

        def counting_loads(text, *args, **kwargs):
            nonlocal decoded_event_payloads
            obj = real_loads(text, *args, **kwargs)
            if isinstance(obj, dict) and ("checkpoint" in obj or "review_id" in obj or "summary" in obj):
                decoded_event_payloads += 1
            return obj

        with (
            mock.patch.object(plans, "MAX_PAGE_BYTES", budget_two_events),
            mock.patch.object(plans.json, "loads", side_effect=counting_loads),
        ):
            s_stream, _, b_stream = self.request("/api/plans/" + pid + "/bundle")
        self.assertEqual(s_stream, 200)
        d_stream = json.loads(b_stream)
        self.assertEqual(len(d_stream["events"]["events"]), 2)
        self.assertTrue(d_stream["events"]["has_more"])
        # _history() decodes 25 rows for snapshot history; the bundle event stream should only decode
        # 3 rows (the 2 included + 1 over-budget boundary row), far fewer than 25 + 25 = 50.
        self.assertLess(decoded_event_payloads, 35)

    def test_bundle_fence_endpoint_validation_single_read_and_large_plan_safety(self):
        assigned = self.f.assign(self.p, "a")
        self.f.start(self.p, assigned)

        read_calls = 0
        orig_read = Store.read

        def counting_read(store_self, operation):
            nonlocal read_calls
            read_calls += 1
            return orig_read(store_self, operation)

        with mock.patch.object(Store, "read", autospec=True, side_effect=counting_read):
            status, headers, body = self.request("/api/plans/" + self.plan_id + "/bundle", query=b"fence=1")
        self.assertEqual(status, 200)
        self.assertEqual(read_calls, 1)
        self.assertLess(len(body), 512)
        header_map = dict(headers)
        self.assertEqual(header_map["cache-control"], "no-store")
        self.assertEqual(header_map["x-content-type-options"], "nosniff")
        self.assertEqual(header_map["x-frame-options"], "DENY")

        fence = json.loads(body)
        bundle = json.loads(self.request("/api/plans/" + self.plan_id + "/bundle")[2])
        self.assertEqual(
            fence,
            {
                "epoch": bundle["plan"]["metadata"]["epoch"],
                "plan_id": self.plan_id,
                "generation": bundle["plan"]["metadata"]["generation"],
                "revision": bundle["plan"]["metadata"]["revision"],
                "ownership_version": bundle["plan"]["metadata"]["ownership_version"],
                "updated_at": bundle["plan"]["published_at"],
                "store_sequence": bundle["plan"]["coordination"]["store_sequence"],
            },
        )

        # HEAD ?fence=1 returns 200 empty body with matching Content-Length
        h_status, h_headers, h_body = self.request(
            "/api/plans/" + self.plan_id + "/bundle", query=b"fence=1", method="HEAD"
        )
        self.assertEqual((h_status, h_body), (200, b""))
        self.assertEqual(int(dict(h_headers)["content-length"]), len(body))

        # Invalid fence query parameters -> 400 invalid; missing plan -> 404 not_found
        for bad_q in (b"fence=0", b"fence=2", b"fence=true", b"fence=1&events_limit=10", b"fence=1&coordination_limit=10"):
            with self.subTest(query=bad_q):
                s_bad, _, b_bad = self.request("/api/plans/" + self.plan_id + "/bundle", query=bad_q)
                self.assertEqual(s_bad, 400)
                self.assertEqual(json.loads(b_bad)["error"]["code"], "invalid")
        s_miss, _, b_miss = self.request("/api/plans/missing-plan/bundle", query=b"fence=1")
        self.assertEqual(s_miss, 404)
        self.assertEqual(json.loads(b_miss)["error"]["code"], "not_found")

        # Large-plan safety: when ?readiness=1 exceeds MAX_PAGE_BYTES due to legacy_publication duplication,
        # BOTH /bundle AND /bundle?fence=1 still succeed cleanly with HTTP 200!
        # Use a clean planning-state plan where legacy_publication is a full duplicate of legacy_snapshot.
        clean = self.f.create(steps=tuple(step(f"p{i}") for i in range(15)), creation_id="large-fence-plan")
        cpid = clean.current_metadata.plan_id
        readiness_bytes = len(self.request("/api/plans/" + cpid, query=b"readiness=1")[2])
        bundle_bytes = len(self.request("/api/plans/" + cpid + "/bundle")[2])
        self.assertLess(bundle_bytes, readiness_bytes)
        between_limit = (bundle_bytes + readiness_bytes) // 2
        with mock.patch.object(plans, "MAX_PAGE_BYTES", between_limit):
            s_readiness, _, b_readiness = self.request("/api/plans/" + cpid, query=b"readiness=1")
            s_bundle, _, _ = self.request("/api/plans/" + cpid + "/bundle")
            s_fence, _, b_fence = self.request("/api/plans/" + cpid + "/bundle", query=b"fence=1")
        self.assertEqual((s_readiness, json.loads(b_readiness)["error"]["code"]), (413, "limit_exceeded"))
        self.assertEqual(s_bundle, 200)
        self.assertEqual(s_fence, 200)
        self.assertEqual(json.loads(b_fence)["plan_id"], cpid)


if __name__ == "__main__":
    unittest.main()
