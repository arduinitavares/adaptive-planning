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

        head_section, body_section = html.split("</head>", 1)
        self.assertIn('<script defer src="/app.js"></script>', head_section)
        self.assertNotIn("<script", body_section)
        self.assertIn(
            f'<link rel="preload" as="fetch" href="{expected_bundle_url}" crossorigin="anonymous">',
            head_section,
        )

        page = Page(html)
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
        full_status, _, full_body = self.request("/api/plans/" + pid + "/bundle")
        self.assertEqual(full_status, 200)
        full_bundle = json.loads(full_body)
        full_size = len(full_body)
        full_coord_items = full_bundle["coordination"]["items"]
        full_events = full_bundle["events"]["events"]
        self.assertEqual(len(full_coord_items), 12)
        self.assertEqual(len(full_events), 25)

        empty_coord = {**full_bundle["coordination"], "items": [], "next_cursor": None}
        empty_events = {"events": [], "has_more": False, "next_after": 0}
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
        budget_zero_items = plan_and_warn_size + 180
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
        budget_defer_warnings = plan_only_size + 220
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


if __name__ == "__main__":
    unittest.main()
