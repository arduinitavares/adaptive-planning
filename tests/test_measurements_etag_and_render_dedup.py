"""Tests for conditional ETag/304 on /measurements & /api/measurements and render deduplication."""
from __future__ import annotations

import builtins
from contextlib import closing
from copy import deepcopy
import gzip
import hashlib
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from starlette.applications import Starlette
from starlette.routing import Mount

from adaptive_planning import (
    admin,
    dashboard,
    measurement_dashboard,
    measurement_service,
    measurements,
    plans as projections,
)
from adaptive_planning.app import build_app
from adaptive_planning.config import Config, http_allowlist
from adaptive_planning.types import DomainError, Review
from tests.service_fixtures import checkpoint, make_service, step
from tests.test_measurement_dashboard import example_report
from tests.test_service_http import call


def _wait_db_quiescent(db_path: Path, *, min_age_s: float = 0.13) -> None:
    """Wait until db_path's mtime/ctime are strictly past the 100 ms racy-clean grace window."""
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        st = os.lstat(db_path)
        age_ns = time.time_ns() - max(st.st_mtime_ns, st.st_ctime_ns)
        if age_ns >= int(min_age_s * 1_000_000_000):
            return
        time.sleep(0.02)
    raise AssertionError("Database mtime/ctime did not age past quiescence window")


def _build_large_report(num_plans: int = 40, versions_per_plan: int = 12) -> dict:
    base = example_report()
    template = base["plans"][0]
    large_plans = []
    for i in range(num_plans):
        p = deepcopy(template)
        p["plan_id"] = f"large-plan-{i:03d}"
        p["title"] = f"Plan {i:03d}: optimize architecture configuration without blocking persistence"
        p["versions"] = [
            {
                "attempt_id": f"att-{i}-{j}",
                "observed_at": "2026-10-01T12:00:00+00:00",
                "workflow_version": f"wf-{j}",
                "skill_version": f"sha256:skill-{i}-{j}-" + ("x" * 64),
                "model_id": "model-x",
                "provider": "prov-x",
                "effort": "high",
            }
            for j in range(versions_per_plan)
        ]
        p["lifecycle"]["closed_attempt_elapsed_seconds"] = [30.0, 90.0, 150.0] if i % 2 == 0 else []
        large_plans.append(p)
    base["plans"] = large_plans
    base["cohort"] = {
        "total_plans": num_plans,
        "operational_plans": num_plans,
        "fixture_plans": 0,
        "unknown_plans": 0,
    }
    return base


class MeasurementsEtagConditionalTests(unittest.TestCase):
    def setUp(self):
        self.f = self.enterContext(make_service())
        self.root = self.f.directory
        self.p = self.f.create(creation_id="etag-main")
        self.plan_id = self.p.current_metadata.plan_id
        self.config = Config(self.root)
        admin.initialize_installation(self.config)
        self.app = build_app(self.config)
        self.addCleanup(self.app.state.close)
        self.host, _ = http_allowlist(self.config)

    def request(self, path: str, *, query: bytes = b"", method: str = "GET", extra=()):
        headers = [("host", self.host.encode()), *extra]
        return call(self.app, method, path, headers=headers, query=query)

    def _complete_reviewed_plan(self, tag: str) -> str:
        rec = self.f.create(steps=(step("a", review_required=True),), creation_id=f"reviewed-{tag}")
        attempt = self.f.start(rec, self.f.assign(rec))
        cp = checkpoint(artifact_version=f"v-{tag}")
        self.f.submit(rec, attempt, cp)
        review = Review("distinct-rev", cp.artifact, "passed", (), cp.evidence, None)
        self.f.service.execute(self.f.command("record_review", {"step_id": "a", "review": review}, receipt=rec))
        self.f.accept(rec, attempt, cp)
        return rec.current_metadata.plan_id

    def test_strong_weak_if_none_match_head_gzip_and_non_collision(self):
        _wait_db_quiescent(self.f.store.path)

        # 1. Both HTML and API emit ETags, Vary: Accept-Encoding, no-store, and CSP.
        etags = {}
        for route in ("/measurements", "/api/measurements"):
            for encoding in (b"identity", b"gzip"):
                with self.subTest(route=route, encoding=encoding):
                    enc_hdr = (("accept-encoding", encoding),)
                    st, hdrs, body = self.request(route, extra=enc_hdr)
                    self.assertEqual(st, 200)
                    hmap = dict(hdrs)
                    etag = hmap.get("etag")
                    self.assertIsNotNone(etag)
                    self.assertEqual(hmap.get("cache-control"), "no-store")
                    self.assertIn("content-security-policy", hmap)
                    self.assertEqual(hmap.get("x-content-type-options"), "nosniff")
                    self.assertEqual(hmap.get("x-frame-options"), "DENY")
                    vary_tokens = [t.strip().lower() for t in hmap.get("vary", "").split(",") if t.strip()]
                    self.assertEqual(vary_tokens.count("accept-encoding"), 1)
                    if encoding == b"gzip":
                        self.assertTrue(etag.startswith('W/"'), etag)
                        self.assertEqual(hmap.get("content-encoding"), "gzip")
                        self.assertTrue(gzip.decompress(body))
                    else:
                        self.assertTrue(etag.startswith('"'), etag)
                        self.assertNotIn("content-encoding", hmap)
                    etags[(route, encoding)] = etag

                    # Matching GET & HEAD return fast 304 without running service.read_measurements or render_measurements!
                    opaque = etag[2:] if etag.startswith("W/") else etag
                    for inm in (
                        etag,
                        opaque,
                        "W/" + opaque,
                        '"stale-a", W/' + opaque + ', "stale-b"',
                        '"has,comma", ' + opaque,
                    ):
                        for method in ("GET", "HEAD"):
                            with (
                                patch.object(
                                    self.app.state.service,
                                    "read_measurements",
                                    side_effect=AssertionError("fast 304 must skip read_measurements"),
                                ),
                                patch.object(
                                    measurement_dashboard,
                                    "render_measurements",
                                    side_effect=AssertionError("fast 304 must skip render_measurements"),
                                ),
                            ):
                                s304, h304, b304 = self.request(
                                    route,
                                    method=method,
                                    extra=enc_hdr + (("if-none-match", inm.encode()),),
                                )
                            self.assertEqual((s304, b304), (304, b""), (route, encoding, method, inm))
                            m304 = dict(h304)
                            self.assertEqual(m304.get("etag"), etag)
                            self.assertEqual(m304.get("cache-control"), "no-store")
                            self.assertIn("content-security-policy", m304)
                            self.assertIn("accept-encoding", m304.get("vary", "").lower())

                    # Unconditional HEAD returns 200 with empty body and matching ETag.
                    sh, hh, bh = self.request(route, method="HEAD", extra=enc_hdr)
                    self.assertEqual((sh, bh), (200, b""))
                    self.assertEqual(dict(hh).get("etag"), etag)

                    # Malformed lowercase w/ or trailing garbage does NOT match -> returns 200.
                    for bad in ('"different"', "w/" + opaque, opaque + "junk"):
                        sb, _, bb = self.request(route, extra=enc_hdr + (("if-none-match", bad.encode()),))
                        self.assertEqual(sb, 200, bad)
                        self.assertTrue(bb)

        # 2. HTML /measurements and JSON /api/measurements NEVER collide on ETags.
        self.assertNotEqual(etags[("/measurements", b"identity")], etags[("/api/measurements", b"identity")])
        st_cross, _, _ = self.request(
            "/measurements", extra=(("if-none-match", etags[("/api/measurements", b"identity")].encode()),)
        )
        self.assertEqual(st_cross, 200)
        st_cross_api, _, _ = self.request(
            "/api/measurements", extra=(("if-none-match", etags[("/measurements", b"identity")].encode()),)
        )
        self.assertEqual(st_cross_api, 200)

        # 3. Different cohorts, query params, and explicit default params produce distinct HTML ETags.
        s_all, h_all, _ = self.request("/measurements", query=b"cohort=all")
        s_fix, h_fix, _ = self.request("/measurements", query=b"cohort=fixture")
        s_lim, h_lim, _ = self.request("/measurements", query=b"limit=100")
        self.assertEqual((s_all, s_fix, s_lim), (200, 200, 200))
        html_etags = {
            etags[("/measurements", b"identity")],
            dict(h_all)["etag"],
            dict(h_fix)["etag"],
            dict(h_lim)["etag"],
        }
        self.assertEqual(len(html_etags), 4)

    def test_wildcard_if_none_match_returns_304_only_after_preserving_400_404_413(self):
        _wait_db_quiescent(self.f.store.path)
        star = (("if-none-match", b"*"),)

        # Valid requests return 304 for both GET and HEAD on HTML & API.
        for route, query in (
            ("/measurements", b""),
            ("/measurements", b"cohort=all"),
            ("/measurements", urlencode({"plan_id": self.plan_id}).encode()),
            ("/api/measurements", b""),
            ("/api/measurements", urlencode({"plan_id": self.plan_id}).encode()),
        ):
            for method in ("GET", "HEAD"):
                st, hdrs, body = self.request(route, query=query, method=method, extra=star)
                self.assertEqual((st, body), (304, b""), (route, query, method))
                hmap = dict(hdrs)
                self.assertTrue(hmap.get("etag"))
                self.assertEqual(hmap.get("cache-control"), "no-store")
                self.assertIn("accept-encoding", hmap.get("vary", "").lower())

        # 400 invalid queries/cohorts/bounds are NEVER 304.
        for route, query in (
            ("/measurements", b"cohort=bogus"),
            ("/measurements", b"after=-1"),
            ("/measurements", b"limit=0"),
            ("/measurements", b"limit=101"),
            ("/measurements", b"limit=1&limit=2"),
            ("/api/measurements", b"cohort=operational"),
            ("/api/measurements", b"plan_id="),
            ("/api/measurements", b"unknown=1"),
        ):
            st, _, body = self.request(route, query=query, extra=star)
            self.assertEqual(st, 400, (route, query))
            self.assertEqual(json.loads(body)["error"]["code"], "invalid")

        # 404 missing plan_id is NEVER 304.
        for route in ("/measurements", "/api/measurements"):
            st, _, body = self.request(route, query=b"plan_id=missing-plan", extra=star)
            self.assertEqual(st, 404, route)
            self.assertEqual(json.loads(body)["error"]["code"], "not_found")

        # 413 MAX_PAGE_BYTES exceeded is NEVER 304 (API returns 413, HTML returns recovery page).
        with patch.object(projections, "MAX_PAGE_BYTES", 64):
            st_api, _, body_api = self.request("/api/measurements", extra=star)
            self.assertEqual(st_api, 413)
            self.assertEqual(json.loads(body_api)["error"]["code"], "limit_exceeded")

            st_html_all, _, body_html_all = self.request("/measurements", extra=star)
            self.assertEqual(st_html_all, 200)
            self.assertIn(b"Choose a plan", body_html_all)

            st_html_one, _, body_html_one = self.request(
                "/measurements", query=urlencode({"plan_id": self.plan_id}).encode(), extra=star
            )
            self.assertEqual(st_html_one, 413)
            self.assertIn(b"selected plan", body_html_one)

        # 413 MAX_ROWS exceeded is NEVER 304 (neither with * nor with a previously valid ETag!).
        st_valid, h_valid, _ = self.request("/api/measurements")
        self.assertEqual(st_valid, 200)
        valid_etag = dict(h_valid)["etag"]
        with measurement_service.ledger(self.app.state.service)._connect() as db:
            db.executemany(
                "INSERT INTO observations(epoch,plan_id,source_record_id,digest,payload) VALUES(?,?,?,'d','{}')",
                ((self.f.epoch, self.plan_id, f"cap-{i}") for i in range(5)),
            )
        with patch.object(measurements, "MAX_ROWS", 3):
            for inm in (b"*", valid_etag.encode()):
                st_cap, _, body_cap = self.request("/api/measurements", extra=(("if-none-match", inm),))
                self.assertEqual(st_cap, 413)
                self.assertEqual(json.loads(body_cap)["error"]["code"], "limit_exceeded")
                st_cap_html, _, body_cap_html = self.request(
                    "/measurements",
                    query=urlencode({"plan_id": self.plan_id}).encode(),
                    extra=(("if-none-match", inm),),
                )
                self.assertEqual(st_cap_html, 413)
                self.assertIn(b"selected plan", body_cap_html)

    def test_invalidation_on_in_process_writes_observations_calls_and_drops(self):
        pid = self._complete_reviewed_plan("inproc-inv")
        _wait_db_quiescent(self.f.store.path)
        query = urlencode({"plan_id": pid}).encode()

        # Baseline quiescent 200 + fast 304.
        st1, h1, b1 = self.request("/api/measurements", query=query)
        self.assertEqual(st1, 200)
        etag1 = dict(h1)["etag"]
        self.assertEqual(json.loads(b1)["plans"][0]["lifecycle"]["accepted_with_linked_review"], 1)
        self.assertEqual(self.request("/api/measurements", query=query, extra=(("if-none-match", etag1.encode()),))[0], 304)

        # 1. In-process Store.write() mutating reviews in place (no event sequence change!) invalidates ETag.
        assignee = self.f.store.read(
            lambda db: db.execute("SELECT assignee FROM attempts WHERE plan_id=?", (pid,)).fetchone()[0]
        )
        self.app.state.service._store.write(
            lambda db: db.execute("UPDATE reviews SET reviewer=? WHERE plan_id=?", (assignee, pid))
        )
        st2, h2, b2 = self.request("/api/measurements", query=query, extra=(("if-none-match", etag1.encode()),))
        self.assertEqual(st2, 200)
        self.assertEqual(json.loads(b2)["plans"][0]["lifecycle"]["accepted_with_linked_review"], 0)
        self.assertEqual(json.loads(b2)["plans"][0]["lifecycle"]["unresolved_review_bindings"], 1)

        # Restore distinct reviewer and settle.
        self.app.state.service._store.write(
            lambda db: db.execute("UPDATE reviews SET reviewer='distinct-reviewer' WHERE plan_id=?", (pid,))
        )
        _wait_db_quiescent(self.f.store.path)
        st3, h3, b3 = self.request("/api/measurements", query=query)
        self.assertEqual(st3, 200)
        etag3 = dict(h3)["etag"]
        self.assertEqual(json.loads(b3)["plans"][0]["lifecycle"]["accepted_with_linked_review"], 1)
        self.assertEqual(self.request("/api/measurements", query=query, extra=(("if-none-match", etag3.encode()),))[0], 304)

        # 2. Recording a new measurement observation invalidates ETag immediately.
        obs = {
            "source_record_id": "ctx-inv-1",
            "epoch": self.f.epoch,
            "plan_id": pid,
            "kind": "context",
            "step_id": None,
            "attempt_id": None,
            "checkpoint_sequence": None,
            "observed_at": self.f.clock().isoformat(),
            "data": {"case_kind": "operational", "model_id": "test-model"},
        }
        self.app.state.service.record_measurement(obs)
        st4, h4, b4 = self.request("/api/measurements", query=query, extra=(("if-none-match", etag3.encode()),))
        self.assertEqual(st4, 200)
        etag4 = dict(h4)["etag"]
        self.assertEqual(json.loads(b4)["plans"][0]["case_kind"], "operational")
        self.assertNotEqual(etag4, etag3)
        # Very next conditional request with etag4 MUST hit fast 304 even after rollup catch-up!
        with patch.object(self.app.state.service, "read_measurements", side_effect=AssertionError("should 304")):
            self.assertEqual(
                self.request("/api/measurements", query=query, extra=(("if-none-match", etag4.encode()),))[0], 304
            )

        # 3. New MCP call trace invalidates ETag immediately.
        self.app.state.service.trace_measurement_call("read_service_info", 1.2, "ok")
        st5, h5, b5 = self.request("/api/measurements", query=query, extra=(("if-none-match", etag4.encode()),))
        self.assertEqual(st5, 200)
        etag5 = dict(h5)["etag"]
        self.assertGreaterEqual(json.loads(b5)["mcp_calls"]["count"], 1)
        self.assertEqual(self.request("/api/measurements", query=query, extra=(("if-none-match", etag5.encode()),))[0], 304)

        # 4. Recording a dropped call trace invalidates ETag immediately.
        with self.assertLogs("adaptive_planning.measurement_service", level="WARNING"):
            measurement_service.record_drop(self.app.state.service)
        st6, h6, b6 = self.request("/api/measurements", query=query, extra=(("if-none-match", etag5.encode()),))
        self.assertEqual(st6, 200)
        etag6 = dict(h6)["etag"]
        self.assertEqual(json.loads(b6)["collection_health"]["dropped_call_traces_since_process_start"], 1)
        self.assertEqual(self.request("/api/measurements", query=query, extra=(("if-none-match", etag6.encode()),))[0], 304)

        # 5. External SQLite mutation on measurements.sqlite (UPDATE calls with no trigger!) invalidates ETag.
        led_path = measurement_service.ledger(self.app.state.service).path
        with closing(sqlite3.connect(led_path)) as ext_led:
            ext_led.execute("UPDATE calls SET outcome='mutated-externally'")
            ext_led.commit()
            st7, h7, b7 = self.request("/api/measurements", query=query, extra=(("if-none-match", etag6.encode()),))
            self.assertEqual(st7, 200)
            self.assertEqual(json.loads(b7)["mcp_calls"]["recent"][0]["outcome"], "mutated-externally")

    def test_external_wal_active_and_checkpointed_review_update_never_returns_stale_304(self):
        pid = self._complete_reviewed_plan("ext-reviews")
        query = urlencode({"plan_id": pid}).encode()
        assignee = self.f.store.read(
            lambda db: db.execute("SELECT assignee FROM attempts WHERE plan_id=?", (pid,)).fetchone()[0]
        )

        # 1. External WAL-active connection mutates reviews while kept OPEN.
        _wait_db_quiescent(self.f.store.path)
        st1, h1, b1 = self.request("/api/measurements", query=query)
        self.assertEqual(st1, 200)
        etag1 = dict(h1)["etag"]
        self.assertEqual(json.loads(b1)["plans"][0]["lifecycle"]["accepted_with_linked_review"], 1)
        # Confirm steady-state fast 304 before external write.
        with patch.object(self.app.state.service, "read_measurements", side_effect=AssertionError("should 304")):
            self.assertEqual(self.request("/api/measurements", query=query, extra=(("if-none-match", etag1.encode()),))[0], 304)

        with closing(sqlite3.connect(self.f.store.path)) as ext:
            ext.execute("UPDATE reviews SET reviewer=? WHERE plan_id=?", (assignee, pid))
            ext.commit()
            # WAL is non-empty -> MUST NOT return stale 304!
            st_wal, h_wal, b_wal = self.request("/api/measurements", query=query, extra=(("if-none-match", etag1.encode()),))
            self.assertEqual(st_wal, 200)
            self.assertEqual(json.loads(b_wal)["plans"][0]["lifecycle"]["accepted_with_linked_review"], 0)
            self.assertEqual(json.loads(b_wal)["plans"][0]["lifecycle"]["unresolved_review_bindings"], 1)
            wal_etag = dict(h_wal)["etag"]

            # Second write on the SAME open WAL connection -> MUST NOT return stale 304 against wal_etag!
            ext.execute("UPDATE reviews SET reviewer='distinct-ext-rev' WHERE plan_id=?", (pid,))
            ext.commit()
            st_wal2, _, b_wal2 = self.request("/api/measurements", query=query, extra=(("if-none-match", wal_etag.encode()),))
            self.assertEqual(st_wal2, 200)
            self.assertEqual(json.loads(b_wal2)["plans"][0]["lifecycle"]["accepted_with_linked_review"], 1)

        # 2. External SUBPROCESS writes, checkpoints with TRUNCATE, and exits!
        _wait_db_quiescent(self.f.store.path)
        st_q, h_q, b_q = self.request("/api/measurements", query=query)
        self.assertEqual(st_q, 200)
        etag_q = dict(h_q)["etag"]
        self.assertEqual(json.loads(b_q)["plans"][0]["lifecycle"]["accepted_with_linked_review"], 1)
        with patch.object(self.app.state.service, "read_measurements", side_effect=AssertionError("should 304")):
            self.assertEqual(self.request("/api/measurements", query=query, extra=(("if-none-match", etag_q.encode()),))[0], 304)

        script = (
            "import sqlite3, sys; "
            "c = sqlite3.connect(sys.argv[1]); "
            "c.execute('UPDATE reviews SET reviewer=? WHERE plan_id=?', (sys.argv[2], sys.argv[3])); "
            "c.commit(); "
            "c.execute('PRAGMA wal_checkpoint(TRUNCATE)'); "
            "c.close()"
        )
        subprocess.run([sys.executable, "-c", script, str(self.f.store.path), assignee, pid], check=True)

        # Immediately after external checkpoint (inside 100 ms grace window): never stale 304.
        st_cp1, h_cp1, b_cp1 = self.request("/api/measurements", query=query, extra=(("if-none-match", etag_q.encode()),))
        self.assertEqual(st_cp1, 200)
        self.assertEqual(json.loads(b_cp1)["plans"][0]["lifecycle"]["accepted_with_linked_review"], 0)
        self.assertEqual(json.loads(b_cp1)["plans"][0]["lifecycle"]["unresolved_review_bindings"], 1)

        # Even AFTER waiting past 100 ms, sending the old etag_q MUST STILL return 200 because lstat advanced!
        _wait_db_quiescent(self.f.store.path)
        st_cp2, h_cp2, b_cp2 = self.request("/api/measurements", query=query, extra=(("if-none-match", etag_q.encode()),))
        self.assertEqual(st_cp2, 200)
        self.assertEqual(json.loads(b_cp2)["plans"][0]["lifecycle"]["accepted_with_linked_review"], 0)
        etag_cp2 = dict(h_cp2)["etag"]
        with patch.object(self.app.state.service, "read_measurements", side_effect=AssertionError("should 304")):
            self.assertEqual(self.request("/api/measurements", query=query, extra=(("if-none-match", etag_cp2.encode()),))[0], 304)

    def test_zero_python_open_or_os_open_on_sqlite_and_sidecar_files(self):
        # Prime ledger creation once before monitoring runtime reads & conditional 304s.
        measurement_service.ledger(self.app.state.service)
        _wait_db_quiescent(self.f.store.path)

        opened_paths: list[str] = []
        real_open = builtins.open
        real_os_open = os.open

        def is_db_file(target) -> bool:
            s = os.fspath(target) if isinstance(target, (str, bytes, os.PathLike)) else ""
            if isinstance(s, bytes):
                s = s.decode("utf-8", "replace")
            return any(s.endswith(suffix) for suffix in (".sqlite", "-wal", "-shm", "-journal"))

        def tracked_open(file, *args, **kwargs):
            if is_db_file(file):
                opened_paths.append(f"open:{file}")
            return real_open(file, *args, **kwargs)

        def tracked_os_open(path, *args, **kwargs):
            if is_db_file(path):
                opened_paths.append(f"os.open:{path}")
            return real_os_open(path, *args, **kwargs)

        with patch("builtins.open", side_effect=tracked_open), patch("os.open", side_effect=tracked_os_open):
            st1, h1, _ = self.request("/measurements")
            self.assertEqual(st1, 200)
            etag_html = dict(h1)["etag"]
            st2, _, _ = self.request("/measurements", extra=(("if-none-match", etag_html.encode()),))
            self.assertEqual(st2, 304)

            st3, h3, _ = self.request("/api/measurements")
            self.assertEqual(st3, 200)
            etag_api = dict(h3)["etag"]
            st4, _, _ = self.request("/api/measurements", extra=(("if-none-match", etag_api.encode()),))
            self.assertEqual(st4, 304)

            wm = measurement_service.measurement_watermark(self.app.state.service, None, 0, 100)
            self.assertIsNotNone(wm)

        self.assertEqual(opened_paths, [], f"Unexpected Python FD opens on SQLite files: {opened_paths}")

    def test_mounted_tools_prefix_route_identity_and_etag_parity(self):
        _wait_db_quiescent(self.f.store.path)
        routes = dashboard.dashboard_routes(self.f.service)
        mounted_app = Starlette(routes=[Mount("/tools", routes=routes)])
        root_app = Starlette(routes=routes)

        # 1. Mounted /tools/api/measurements returns JSON (NOT HTML!) and rejects cohort=.
        st_api, h_api, b_api = call(mounted_app, "GET", "/tools/api/measurements")
        self.assertEqual(st_api, 200)
        hmap_api = dict(h_api)
        self.assertTrue(hmap_api["content-type"].startswith("application/json"))
        self.assertTrue(hmap_api.get("etag"))
        self.assertEqual(len(json.loads(b_api)["plans"]), 1)

        st_bad, _, _ = call(mounted_app, "GET", "/tools/api/measurements", query=b"cohort=operational")
        self.assertEqual(st_bad, 400)

        # Fast 304 works on mounted /tools/api/measurements.
        with patch.object(self.f.service, "read_measurements", side_effect=AssertionError("should 304")):
            st_api_304, h_api_304, b_api_304 = call(
                mounted_app, "GET", "/tools/api/measurements",
                headers=[("if-none-match", hmap_api["etag"].encode())],
            )
        self.assertEqual((st_api_304, b_api_304), (304, b""))
        self.assertEqual(dict(h_api_304)["etag"], hmap_api["etag"])

        # 2. Mounted /tools/measurements returns HTML with its own distinct ETag and fast 304.
        st_html, h_html, b_html = call(mounted_app, "GET", "/tools/measurements")
        self.assertEqual(st_html, 200)
        hmap_html = dict(h_html)
        self.assertTrue(hmap_html["content-type"].startswith("text/html"))
        self.assertNotEqual(hmap_html["etag"], hmap_api["etag"])
        self.assertIn(b"Planning measurements", b_html)

        with patch.object(self.f.service, "read_measurements", side_effect=AssertionError("should 304")):
            st_html_304, _, b_html_304 = call(
                mounted_app, "GET", "/tools/measurements",
                headers=[("if-none-match", hmap_html["etag"].encode())],
            )
        self.assertEqual((st_html_304, b_html_304), (304, b""))

        # 3. Mounted /tools ETag differs from unmounted / ETag because base_path is part of the watermark.
        st_root, h_root, _ = call(root_app, "GET", "/measurements")
        self.assertEqual(st_root, 200)
        self.assertNotEqual(dict(h_root)["etag"], hmap_html["etag"])

    def test_concurrent_conditional_reads_and_writes_never_serve_stale_304(self):
        _wait_db_quiescent(self.f.store.path)
        st0, h0, _ = self.request("/api/measurements")
        self.assertEqual(st0, 200)
        initial_etag = dict(h0)["etag"]
        errors: list[Exception] = []
        stop = threading.Event()

        def reader(idx: int):
            etag = initial_etag
            try:
                for _ in range(15):
                    st, hdrs, body = self.request(
                        "/api/measurements" if idx % 2 == 0 else "/measurements",
                        extra=(("if-none-match", etag.encode()),),
                    )
                    if st not in (200, 304):
                        raise AssertionError(f"Unexpected status {st}")
                    if st == 200 and idx % 2 == 0:
                        etag = dict(hdrs)["etag"]
                        json.loads(body)
            except Exception as exc:
                errors.append(exc)

        def writer():
            try:
                for i in range(5):
                    self.app.state.service.trace_measurement_call(f"tool-{i}", 1.0, "ok")
                    time.sleep(0.005)
            except Exception as exc:
                errors.append(exc)
            finally:
                stop.set()

        threads = [threading.Thread(target=reader, args=(i,)) for i in range(6)]
        wt = threading.Thread(target=writer)
        for t in threads:
            t.start()
        wt.start()
        wt.join()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        # After all 5 calls committed, sending initial_etag MUST return 200 with count >= 5!
        st_final, _, b_final = self.request("/api/measurements", extra=(("if-none-match", initial_etag.encode()),))
        self.assertEqual(st_final, 200)
        self.assertGreaterEqual(json.loads(b_final)["mcp_calls"]["count"], 5)

    def test_watermark_helper_enforces_errors_and_racy_clean_window(self):
        svc = self.app.state.service
        # Validation errors mirror read() before any ETag emission.
        for args in (("", 0, 100), ("   ", 0, 100), (None, -1, 100), (None, 0, 0), (None, 0, 101)):
            with self.assertRaises(DomainError) as err:
                measurement_service.measurement_watermark(svc, *args)
            self.assertEqual(err.exception.code, "invalid")
        with self.assertRaises(DomainError) as nf:
            measurement_service.measurement_watermark(svc, "does-not-exist", 0, 100)
        self.assertEqual(nf.exception.code, "not_found")

        # Inside the 100 ms grace window (or future mtime), measurement_watermark returns None (skips 304 shortcut),
        # while the HTTP route still falls back cleanly to a content-hash ETag.
        _wait_db_quiescent(self.f.store.path)
        self.assertIsNotNone(measurement_service.measurement_watermark(svc, None, 0, 100))

        st_now = os.lstat(self.f.store.path)
        # Simulate fresh write within 100 ms (or future mtime) via patched time_ns.
        with patch.object(measurement_service.time, "time_ns", return_value=max(st_now.st_mtime_ns, st_now.st_ctime_ns) + 10_000_000):
            self.assertIsNone(measurement_service.measurement_watermark(svc, None, 0, 100))
            st_a, h_a, _ = self.request("/api/measurements")
            self.assertEqual(st_a, 200)
            body_etag = dict(h_a)["etag"]
            # Even with matching body ETag during racy window, read_measurements MUST still run (no shortcut).
            with patch.object(svc, "read_measurements", wraps=svc.read_measurements) as spy:
                st_b, h_b, b_b = self.request("/api/measurements", extra=(("if-none-match", body_etag.encode()),))
            self.assertEqual((st_b, b_b), (304, b""))
            self.assertEqual(dict(h_b)["etag"], body_etag)
            self.assertEqual(spy.call_count, 1)

        with patch.object(measurement_service.time, "time_ns", return_value=st_now.st_mtime_ns - 5_000_000):
            self.assertIsNone(measurement_service.measurement_watermark(svc, None, 0, 100))

        # >100 plans fails with limit_exceeded even when watermark helper is called directly or with If-None-Match: *.
        for i in range(100):
            self.f.create(creation_id=f"overflow-{i:03d}")
        with self.assertRaises(DomainError) as lim:
            measurement_service.measurement_watermark(svc, None, 0, 100)
        self.assertEqual(lim.exception.code, "limit_exceeded")
        st_api_ov, _, b_api_ov = self.request("/api/measurements", extra=(("if-none-match", b"*"),))
        self.assertEqual(st_api_ov, 413)
        self.assertEqual(json.loads(b_api_ov)["error"]["code"], "limit_exceeded")
        st_html_ov, _, b_html_ov = self.request("/measurements", extra=(("if-none-match", b"*"),))
        self.assertEqual(st_html_ov, 200)
        self.assertIn(b"Choose a plan", b_html_ov)
        self.assertNotIn(b"in report", b_html_ov)

    def _build_restored_ledger_db(self, dest: Path, rows: list[dict]) -> Path:
        """Create a clean, checkpointed, sidecar-free Ledger DB at dest with the given observations."""
        with measurements.Ledger(dest) as tmp_led:
            ver = self.app.state.service._measurement_version
            recorded_at = self.f.clock().isoformat()
            with tmp_led._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                for obs in rows:
                    payload = {
                        **obs,
                        "provenance": {"role": "service_bearer_context", "checked_plan_revision": 1},
                        "recorded_at": recorded_at,
                        "service_version": ver,
                    }
                    encoded = json.dumps(obs, sort_keys=True, separators=(",", ":"), allow_nan=False)
                    digest = hashlib.sha256(encoded.encode()).hexdigest()
                    db.execute(
                        "INSERT INTO observations(epoch,plan_id,source_record_id,digest,payload) VALUES(?,?,?,?,?)",
                        (obs["epoch"], obs["plan_id"], obs["source_record_id"], digest, json.dumps(payload, allow_nan=False)),
                    )
        with closing(sqlite3.connect(dest)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(dest) + suffix)
            if sidecar.exists():
                sidecar.unlink()
        os.chmod(dest, 0o600)
        return dest

    @staticmethod
    def _checkpoint_and_replace_ledger(live_path: Path, restored_path: Path, *, connect_fn=sqlite3.connect) -> None:
        with closing(connect_fn(live_path)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(live_path) + suffix)
            if sidecar.exists():
                sidecar.unlink()
        os.replace(restored_path, live_path)

    def test_same_path_replacement_during_sqlite_connect_never_serves_stale_304_over_10mb_report(self):
        svc = self.app.state.service
        led = measurement_service.ledger(svc)
        _wait_db_quiescent(self.f.store.path)

        # Prime baseline ETags on the original small ledger (inode A) and verify steady-state 304.
        st_api0, h_api0, _ = self.request("/api/measurements")
        st_html0, h_html0, _ = self.request("/measurements", query=urlencode({"plan_id": self.plan_id}).encode())
        self.assertEqual((st_api0, st_html0), (200, 200))
        etag_api_small = dict(h_api0)["etag"]
        etag_html_small = dict(h_html0)["etag"]
        self.assertEqual(
            self.request("/api/measurements", extra=(("if-none-match", etag_api_small.encode()),))[0], 304
        )

        # Build a restored ledger DB (inode B) whose real JSON report genuinely exceeds 10 MiB (MAX_PAGE_BYTES),
        # while staying well below MAX_ROWS (20,000).
        big_text = "x" * 9500
        big_rows = [
            {
                "source_record_id": f"big-ctx-{i:04d}",
                "epoch": self.f.epoch,
                "plan_id": self.plan_id,
                "kind": "context",
                "step_id": None,
                "attempt_id": None,
                "checkpoint_sequence": None,
                "observed_at": self.f.clock().isoformat(),
                "data": {"case_kind": "operational", "skill_version": f"v-{i:04d}", "evidence": big_text},
            }
            for i in range(1200)
        ]
        restored_path = self.root / "restored-over-10mb.sqlite"
        self._build_restored_ledger_db(restored_path, big_rows)
        self.assertGreater(restored_path.stat().st_size, projections.MAX_PAGE_BYTES)

        # Force the next read to open a fresh reader connection, then replace led.path RIGHT BETWEEN
        # sqlite3.connect(led.path) returning inode A and the post-open os.lstat() verification!
        led.close(permanent=False)
        self.assertEqual(led._read_pool, [])

        real_connect = sqlite3.connect
        replaced = [False]

        def racing_connect(database, *args, **kwargs):
            conn = real_connect(database, *args, **kwargs)
            if not replaced[0] and Path(os.fspath(database)) == led.path:
                replaced[0] = True
                self._checkpoint_and_replace_ledger(led.path, restored_path, connect_fn=real_connect)
            return conn

        with patch.object(measurements.sqlite3, "connect", side_effect=racing_connect):
            # Concrete If-None-Match from small inode A MUST return 413 (never stale 304)!
            st_concrete, _, b_concrete = self.request(
                "/api/measurements", extra=(("if-none-match", etag_api_small.encode()),)
            )
        self.assertTrue(replaced[0], "Expected racing_connect hook to fire")
        self.assertEqual(st_concrete, 413)
        self.assertEqual(json.loads(b_concrete)["error"]["code"], "limit_exceeded")

        # Subsequent concrete AND wildcard If-None-Match requests on BOTH API and HTML MUST also return 413!
        for inm in (etag_api_small.encode(), b"*"):
            st_api, _, b_api = self.request("/api/measurements", extra=(("if-none-match", inm),))
            self.assertEqual(st_api, 413, inm)
            self.assertEqual(json.loads(b_api)["error"]["code"], "limit_exceeded")

        plan_q = urlencode({"plan_id": self.plan_id}).encode()
        for inm in (etag_html_small.encode(), b"*"):
            st_html, _, b_html = self.request("/measurements", query=plan_q, extra=(("if-none-match", inm),))
            self.assertEqual(st_html, 413, inm)
            self.assertIn(b"selected plan", b_html)

        # Every pooled reader must match the restored inode (zero stale handles left in pool).
        restored_st = os.lstat(led.path)
        restored_ident = (restored_st.st_dev, restored_st.st_ino)
        for pooled in led._read_pool:
            self.assertEqual(led._conn_inode.get(pooled), restored_ident)

        # Persistent path churn across all retries fails closed with 503 (never pools a stale handle).
        led.close(permanent=False)
        churn_idx = [0]

        def always_mismatch():
            churn_idx[0] += 1
            return (1, churn_idx[0])

        with patch.object(led, "_path_identity", side_effect=always_mismatch):
            st_churn, _, b_churn = self.request(
                "/api/measurements", extra=(("if-none-match", etag_api_small.encode()),)
            )
        self.assertEqual(st_churn, 503)
        self.assertEqual(json.loads(b_churn)["error"]["code"], "busy")
        self.assertEqual(led._read_pool, [])

    @unittest.skipUnless(hasattr(os, "fork"), "Requires POSIX fork")
    def test_inherited_store_is_fenced_before_generation_lock(self):
        svc = self.app.state.service
        ready, release = threading.Event(), threading.Event()

        def hold_listener_lock():
            with svc._store._lock:
                ready.set()
                release.wait(8)

        holder = threading.Thread(target=hold_listener_lock)
        holder.start()
        try:
            self.assertTrue(ready.wait(2))
            pid = os.fork()
            if pid == 0:
                signal.alarm(3)
                try:
                    measurement_service.measurement_watermark(svc)
                except DomainError as exc:
                    os._exit(0 if exc.code == "fenced" else 2)
                except BaseException:
                    os._exit(3)
                os._exit(4)
            _, status = os.waitpid(pid, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)
        finally:
            release.set()
            holder.join()

    def test_replacement_waits_for_retiring_reader_close(self):
        svc = self.app.state.service
        led = measurement_service.ledger(svc)
        replacement = self._build_restored_ledger_db(self.root / "next.sqlite", [])
        closing_reader, release = threading.Event(), threading.Event()
        old_reader = []
        errors = []

        class PausedReader(sqlite3.Connection):
            def close(self):
                if self in old_reader:
                    closing_reader.set()
                    release.wait(5)
                super().close()

        connect = sqlite3.connect

        def retire():
            try:
                with led._read_connect() as reader:
                    old_reader.append(reader)
                    self._checkpoint_and_replace_ledger(led.path, replacement, connect_fn=connect)
            except BaseException as exc:
                errors.append(exc)

        def instrumented_connect(path, *args, **kwargs):
            if path == led.path:
                kwargs["factory"] = PausedReader
            return connect(path, *args, **kwargs)

        with patch.object(measurements.sqlite3, "connect", side_effect=instrumented_connect):
            t = threading.Thread(target=retire)
            t.start()
            observation = dict(source_record_id="after-close", epoch=self.f.epoch, plan_id=self.plan_id,
                               kind="context", step_id=None, attempt_id=None, checkpoint_sequence=None,
                               observed_at=self.f.clock().isoformat(), data={"case_kind": "operational"})
            try:
                self.assertTrue(closing_reader.wait(3), errors)
                with self.assertRaises(DomainError) as caught:
                    svc.record_measurement(observation)
                self.assertEqual(caught.exception.code, "busy")
            finally:
                release.set()
                t.join(5)
            self.assertFalse(t.is_alive())
            self.assertFalse(errors)
        self.assertFalse(svc.record_measurement(observation)["replayed"])
        led.close()
        with closing(connect(led.path)) as db:
            self.assertEqual(db.execute("SELECT source_record_id FROM observations").fetchall(), [("after-close",)])

    def test_replacement_with_old_reader_and_live_wal_refuses_new_opens(self):
        svc = self.app.state.service
        led = measurement_service.ledger(svc)

        def observation(key):
            return dict(source_record_id=key, epoch=self.f.epoch, plan_id=self.plan_id,
                        kind="context", step_id=None, attempt_id=None, checkpoint_sequence=None,
                        observed_at=self.f.clock().isoformat(),
                        data={"case_kind": "operational", "model_id": key})

        replacement = self._build_restored_ledger_db(self.root / "clean.sqlite", [observation("new")])
        expected = replacement.read_bytes()
        original = self.root / "original.sqlite"
        svc.record_measurement(observation("old"))
        with led._read_connect() as reader:
            self.assertEqual(reader.execute("SELECT source_record_id FROM observations").fetchone()[0], "old")
            self.assertGreater(Path(str(led.path) + "-wal").stat().st_size, 0)
            os.replace(led.path, original)
            os.replace(replacement, led.path)
            # A second service can create a fresh pool for the same path.
            # Merely connecting SQLite would replay the old WAL here.
            alias = self.root / "ledger-parent"
            alias.symlink_to(led.path.parent, target_is_directory=True)
            with patch.object(measurements.sqlite3, "connect", wraps=sqlite3.connect) as connect:
                with self.assertRaises(DomainError) as caught:
                    measurements.Ledger(alias / led.path.name)
                self.assertEqual(caught.exception.code, "busy")
                connect.assert_not_called()
            for action in (lambda: svc.record_measurement(observation("late")), svc.read_measurements):
                with self.assertRaises(DomainError) as caught:
                    action()
                self.assertEqual(caught.exception.code, "busy")
        led.close()
        # No connection to the replacement can be opened while the old WAL
        # remains. Opening it directly with SQLite would itself replay that WAL.
        if Path(str(led.path) + "-wal").exists():
            with self.assertRaises(DomainError) as caught:
                svc.record_measurement(observation("retry"))
            self.assertEqual(caught.exception.code, "busy")
        self.assertEqual(led.path.read_bytes(), expected)
        # Reunite the saved original with its WAL and checkpoint it separately.
        os.replace(led.path, replacement)
        os.replace(original, led.path)
        with closing(sqlite3.connect(led.path)) as db:
            self.assertEqual(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT source_record_id FROM observations").fetchall(), [("old",)])
        os.replace(replacement, led.path)
        with measurements.Ledger(led.path) as second, second._read_connect() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT source_record_id FROM observations")], ["new"])
        self.assertEqual([o["source_record_id"] for o in svc.read_measurements()["observations"]], ["new"])

    def test_checkpoint_and_same_path_ledger_replacement_preserves_acknowledged_writes_across_shutdown(self):
        svc = self.app.state.service
        led = measurement_service.ledger(svc)
        _wait_db_quiescent(self.f.store.path)

        def make_ctx(record_id: str, model_id: str) -> dict:
            return {
                "source_record_id": record_id,
                "epoch": self.f.epoch,
                "plan_id": self.plan_id,
                "kind": "context",
                "step_id": None,
                "attempt_id": None,
                "checkpoint_sequence": None,
                "observed_at": self.f.clock().isoformat(),
                "data": {"case_kind": "operational", "model_id": model_id},
            }

        # 1. Seed original ledger (inode A) so BOTH cached writer and pooled reader hold inode A.
        svc.record_measurement(make_ctx("orig-a-1", "model-orig-a"))
        st_a, h_a, b_a = self.request("/api/measurements")
        self.assertEqual(st_a, 200)
        etag_a = dict(h_a)["etag"]
        self.assertEqual(
            [o["source_record_id"] for o in json.loads(b_a)["observations"]],
            ["orig-a-1"],
        )
        self.assertIsNotNone(led._write_conn)
        self.assertTrue(led._read_pool)

        # Prepare both clean restored databases before monitoring live Python open()/os.open() calls.
        restored_b = self._build_restored_ledger_db(
            self.root / "restored-b.sqlite",
            [make_ctx("restored-b-base", "model-b-base")],
        )
        restored_c = self._build_restored_ledger_db(
            self.root / "restored-c.sqlite",
            [make_ctx("restored-c-base", "model-c-base")],
        )

        # 2. Sub-case A: Checkpoint + retire sidecars + replace with restored DB (inode B),
        #    read first (switching readers to B), then record_measurement().
        self._checkpoint_and_replace_ledger(led.path, restored_b)

        opened_db_paths: list[str] = []
        real_open = builtins.open
        real_os_open = os.open

        def is_db_file(target) -> bool:
            s = os.fspath(target) if isinstance(target, (str, bytes, os.PathLike)) else ""
            if isinstance(s, bytes):
                s = s.decode("utf-8", "replace")
            return any(s.endswith(suffix) for suffix in (".sqlite", "-wal", "-shm", "-journal"))

        with (
            patch("builtins.open", side_effect=lambda f, *a, **kw: (opened_db_paths.append(str(f)) if is_db_file(f) else None, real_open(f, *a, **kw))[1]),
            patch("os.open", side_effect=lambda p, *a, **kw: (opened_db_paths.append(str(p)) if is_db_file(p) else None, real_os_open(p, *a, **kw))[1]),
        ):
            st_b1, h_b1, b_b1 = self.request("/api/measurements", extra=(("if-none-match", etag_a.encode()),))
            self.assertEqual(st_b1, 200)
            etag_b1 = dict(h_b1)["etag"]
            self.assertEqual(
                [o["source_record_id"] for o in json.loads(b_b1)["observations"]],
                ["restored-b-base"],
            )

            ack_b = svc.record_measurement(make_ctx("after-replace-b", "model-b-new"))
            self.assertFalse(ack_b["replayed"])
            replay_b = svc.record_measurement(make_ctx("after-replace-b", "model-b-new"))
            self.assertTrue(replay_b["replayed"])
            self.assertEqual(replay_b["sequence"], ack_b["sequence"])

            st_b2, h_b2, b_b2 = self.request("/api/measurements", extra=(("if-none-match", etag_b1.encode()),))
            self.assertEqual(st_b2, 200)
            etag_b2 = dict(h_b2)["etag"]
            self.assertEqual(
                [o["source_record_id"] for o in json.loads(b_b2)["observations"]],
                ["restored-b-base", "after-replace-b"],
            )

            # 3. Sub-case B: Second checkpoint + retire sidecars + replace with restored DB (inode C),
            #    followed IMMEDIATELY by record_measurement() with NO intervening reader!
            self._checkpoint_and_replace_ledger(led.path, restored_c)

            ack_c = svc.record_measurement(make_ctx("direct-write-c", "model-c-new"))
            self.assertFalse(ack_c["replayed"])
            st_c, _, b_c = self.request("/api/measurements", extra=(("if-none-match", etag_b2.encode()),))
            self.assertEqual(st_c, 200)
            self.assertEqual(
                [o["source_record_id"] for o in json.loads(b_c)["observations"]],
                ["restored-c-base", "direct-write-c"],
            )

        self.assertEqual(opened_db_paths, [], f"Unexpected Python FD opens on SQLite files: {opened_db_paths}")

        # 4. After clean ledger shutdown, the acknowledged observation MUST remain present in restored DB on disk.
        self.app.state.close()
        with closing(sqlite3.connect(led.path)) as fresh:
            persisted_ids = [
                row[0] for row in fresh.execute("SELECT source_record_id FROM observations ORDER BY sequence")
            ]
        self.assertEqual(persisted_ids, ["restored-c-base", "direct-write-c"])

    def test_commit_window_same_path_replacement_fails_closed_fences_writer_and_recovers(self):
        svc = self.app.state.service
        led = measurement_service.ledger(svc)
        _wait_db_quiescent(self.f.store.path)

        def make_ctx(record_id: str, model_id: str) -> dict:
            return {
                "source_record_id": record_id,
                "epoch": self.f.epoch,
                "plan_id": self.plan_id,
                "kind": "context",
                "step_id": None,
                "attempt_id": None,
                "checkpoint_sequence": None,
                "observed_at": self.f.clock().isoformat(),
                "data": {"case_kind": "operational", "model_id": model_id},
            }

        # Seed initial ledger (inode A) with cached writer + pooled reader + ETag.
        svc.record_measurement(make_ctx("orig-cw-1", "model-a"))
        st0, h0, _ = self.request("/api/measurements")
        self.assertEqual(st0, 200)
        etag_a = dict(h0)["etag"]
        old_writer = led._write_conn
        self.assertIsNotNone(old_writer)
        self.assertTrue(led._read_pool)

        # Build clean restored ledger DB (inode B) ready to swap in during the commit window.
        restored_b = self._build_restored_ledger_db(
            self.root / "restored-commit-window.sqlite",
            [make_ctx("restored-cw-base", "model-b-base")],
        )

        # Inject same-path ledger replacement RIGHT AFTER the pre-commit _path_identity() check
        # succeeds (call #2: call #1 is _ensure_writer, call #2 is pre-commit check) and BEFORE
        # conn.commit() runs, while monitoring zero Python open()/os.open() on live SQLite files.
        real_path_identity = led._path_identity
        ident_calls = [0]
        replaced = [False]

        def racing_path_identity():
            ident_calls[0] += 1
            ident = real_path_identity()
            if ident_calls[0] == 2 and not replaced[0]:
                replaced[0] = True
                self._checkpoint_and_replace_ledger(led.path, restored_b)
                return ident  # Pre-commit check sees old inode A; conn.commit() hits unlinked A!
            return ident

        opened_db_paths: list[str] = []
        real_open = builtins.open
        real_os_open = os.open

        def is_db_file(target) -> bool:
            s = os.fspath(target) if isinstance(target, (str, bytes, os.PathLike)) else ""
            if isinstance(s, bytes):
                s = s.decode("utf-8", "replace")
            return any(s.endswith(suffix) for suffix in (".sqlite", "-wal", "-shm", "-journal"))

        with (
            patch("builtins.open", side_effect=lambda f, *a, **kw: (opened_db_paths.append(str(f)) if is_db_file(f) else None, real_open(f, *a, **kw))[1]),
            patch("os.open", side_effect=lambda p, *a, **kw: (opened_db_paths.append(str(p)) if is_db_file(p) else None, real_os_open(p, *a, **kw))[1]),
        ):
            with patch.object(led, "_path_identity", side_effect=racing_path_identity):
                with self.assertRaises(DomainError) as err:
                    svc.record_measurement(make_ctx("commit-window-obs", "model-race"))
            self.assertEqual(err.exception.code, "busy")
            self.assertTrue(replaced[0])
            self.assertGreaterEqual(ident_calls[0], 3)

            # Stale writer handle and stale pooled readers MUST be fenced and closed immediately.
            self.assertIsNone(led._write_conn)
            self.assertIsNone(led._writer_inode)
            self.assertEqual(led._read_pool, [])
            with self.assertRaises(sqlite3.ProgrammingError):
                old_writer.execute("SELECT 1")

            # Stale ETag from inode A MUST NOT return 304; restored DB omits the unacknowledged write.
            st_after_fail, _, b_after_fail = self.request(
                "/api/measurements", extra=(("if-none-match", etag_a.encode()),)
            )
            self.assertEqual(st_after_fail, 200)
            self.assertEqual(
                [o["source_record_id"] for o in json.loads(b_after_fail)["observations"]],
                ["restored-cw-base"],
            )

            # Subsequent record_measurement() cleanly opens the restored DB and persists durably!
            ack = svc.record_measurement(make_ctx("commit-window-obs", "model-recovered"))
            self.assertFalse(ack["replayed"])
            st_after_retry, _, b_after_retry = self.request("/api/measurements")
            self.assertEqual(st_after_retry, 200)
            self.assertEqual(
                [o["source_record_id"] for o in json.loads(b_after_retry)["observations"]],
                ["restored-cw-base", "commit-window-obs"],
            )

        self.assertEqual(opened_db_paths, [], f"Unexpected Python FD opens on SQLite files: {opened_db_paths}")

        # Survives clean shutdown on disk in the restored SQLite database.
        self.app.state.close()
        with closing(sqlite3.connect(led.path)) as fresh:
            persisted_ids = [
                row[0] for row in fresh.execute("SELECT source_record_id FROM observations ORDER BY sequence")
            ]
        self.assertEqual(persisted_ids, ["restored-cw-base", "commit-window-obs"])


class RenderDeduplicationTests(unittest.TestCase):
    def test_json_bytes_passthrough_is_byte_for_byte_identical_and_single_json_dumps(self):
        small = example_report()
        large = _build_large_report(num_plans=45, versions_per_plan=14)
        self.assertGreater(
            len(json.dumps(large, ensure_ascii=False, separators=(",", ":")).encode("utf-8")),
            measurement_dashboard._INLINE_RAW_LIMIT,
        )

        # 1. Byte-for-byte HTML parity on both small and large reports.
        for label, data in (("small", small), ("large", large)):
            expected = measurement_dashboard.render_measurements(data, "operational", {"limit": "25"})
            exact_bytes = len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            with_raw = measurement_dashboard.render_measurements(
                data, "operational", {"limit": "25"}, json_bytes=exact_bytes
            )
            self.assertEqual(with_raw, expected, label)

        # 2. Full GET /measurements route serializes `large` dict EXACTLY ONCE via json.dumps!
        routes = dashboard.dashboard_routes(SimpleNamespace(read_measurements=lambda *args: large))
        app = Starlette(routes=routes)
        real_dumps = json.dumps
        dumped_objects: list[object] = []

        def spy_dumps(obj, *args, **kwargs):
            dumped_objects.append(obj)
            return real_dumps(obj, *args, **kwargs)

        with patch.object(dashboard.json, "dumps", side_effect=spy_dumps), patch.object(
            measurement_dashboard.json, "dumps", side_effect=spy_dumps
        ):
            status, hdrs, body = call(app, "GET", "/measurements")

        self.assertEqual(status, 200)
        self.assertTrue(dict(hdrs).get("etag"))
        self.assertEqual(
            sum(obj is large for obj in dumped_objects),
            1,
            f"Expected full report dict to be json.dumps'd exactly once, got {sum(obj is large for obj in dumped_objects)}",
        )
        # Verify HTML parity with direct render_measurements(large, "operational", {}).
        self.assertEqual(
            body.decode("utf-8"),
            measurement_dashboard.render_measurements(large, "operational", {}),
        )


if __name__ == "__main__":
    unittest.main()
