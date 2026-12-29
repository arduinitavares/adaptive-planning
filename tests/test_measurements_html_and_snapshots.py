"""Focused parity, XSS, covering-index, and canonical snapshot tests."""
from __future__ import annotations

import asyncio
from contextlib import closing
from copy import deepcopy
from html.parser import HTMLParser
from importlib.util import find_spec
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from adaptive_planning import measurement_dashboard, measurement_lifecycle, measurement_service, measurements, schema
from adaptive_planning.store import Store
from adaptive_planning.types import DomainError, Review
from tests.service_fixtures import FakeClock, checkpoint, make_service, step
from tests.test_measurement_dashboard import example_report


class _TagCollector(HTMLParser):
    def __init__(self, html: str) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.pre_count = 0
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))
        if tag == "pre":
            self.pre_count += 1


def _build_large_report(num_plans: int = 60, versions_per_plan: int = 20) -> dict:
    base = example_report()
    template = base["plans"][0]
    plans_list = []
    for i in range(num_plans):
        plan = deepcopy(template)
        plan["plan_id"] = f'plan-{i}<script>id({i})</script>' if i == 0 else f"plan-{i:03d}"
        plan["title"] = f'Plan {i} <img src=x onerror=alert({i})> operational rollout'
        plan["case_kind"] = "operational" if i < num_plans - 2 else ("fixture" if i == num_plans - 2 else "unknown")
        plan["versions"] = [
            {
                "workflow_version": f"wf-2.{v}",
                "skill_version": f'<script>ver({i},{v})</script>' if (i == 0 and v == versions_per_plan - 1) else f"sha256:v{i:03d}-{v:02d}",
                "model_id": "gemini-4-neon",
                "provider": "google",
                "effort": "xhigh",
                "evidence": f"version context {i}-{v} " + ("z" * 40),
            }
            for v in range(versions_per_plan)
        ]
        plan["time"]["measured_wall_seconds"] = {"active": 120.0, "wait": None, "blocked": None}
        plan["resources"]["worker_seconds"] = {"known_sum": 45.0, "coverage": "partial"}
        plan["estimated_resources"] = {"input_tokens": 500} if i % 2 == 0 else None
        plan["lifecycle"]["trace"] = [
            {
                "sequence": 1000 - i,
                "kind": "<script>trace_xss</script>" if i == 0 else "record_checkpoint",
                "at": "2026-10-18T15:00:00+00:00",
                "step_id": "step-1",
                "outcome": "passed",
                "disposition": "unchanged",
            }
        ]
        plans_list.append(plan)

    obs = [
        {"sequence": k, "plan_id": f"plan-{k % num_plans:03d}", "kind": "context", "data": {"skill_version": f"v{k}"}}
        for k in range(1, 51)
    ]
    data = deepcopy(base)
    data["plans"] = plans_list
    data["cohort"] = {
        "total_plans": num_plans,
        "operational_plans": num_plans - 2,
        "fixture_plans": 1,
        "unknown_plans": 1,
    }
    data["observations"] = obs
    data["next_after"] = 50
    data["mcp_calls"] = {
        "count": 321,
        "recent": [{"sequence": k, "tool": "read_plan", "duration_ms": 2.5, "outcome": "ok"} for k in range(10)],
    }
    return data


class MeasurementHtmlGatingTests(unittest.TestCase):
    def test_small_report_keeps_inline_raw_dumps_and_json_bytes_parity(self):
        data = example_report()
        encoded_len = len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        self.assertLessEqual(encoded_len, measurement_dashboard._INLINE_RAW_LIMIT)

        html_default = measurement_dashboard.render_measurements(data, cohort="operational")
        html_with_bytes = measurement_dashboard.render_measurements(
            data, cohort="operational", json_bytes=encoded_len,
        )
        self.assertEqual(html_default, html_with_bytes)
        self.assertNotIn("omitted inline to keep this page responsive", html_default)
        # 1 plan version + service fingerprint + intervals + observations + calls + collection_health + raw report = 7 <pre>
        parsed = _TagCollector(html_default)
        self.assertEqual(parsed.pre_count, 7)

    def test_exact_inline_raw_limit_boundary(self):
        data = example_report()
        at_limit = measurement_dashboard.render_measurements(
            data, cohort="operational", json_bytes=measurement_dashboard._INLINE_RAW_LIMIT,
        )
        over_limit = measurement_dashboard.render_measurements(
            data, cohort="operational", json_bytes=measurement_dashboard._INLINE_RAW_LIMIT + 1,
        )
        self.assertEqual(_TagCollector(at_limit).pre_count, 7)
        self.assertEqual(_TagCollector(over_limit).pre_count, 3)
        self.assertNotIn("omitted inline to keep this page responsive", at_limit)
        self.assertIn("omitted inline to keep this page responsive", over_limit)

    def test_large_report_gates_all_four_extra_dumps_preserves_kpis_links_and_xss(self):
        data = _build_large_report(num_plans=60, versions_per_plan=20)
        encoded_len = len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        self.assertGreater(encoded_len, measurement_dashboard._INLINE_RAW_LIMIT)

        query = {"cohort": "operational", "after": "5", "limit": "25"}
        page = measurement_dashboard.render_measurements(
            data, cohort="operational", query=query, json_bytes=encoded_len,
        )
        parsed = _TagCollector(page)

        # Only 3 small metadata <pre> blocks remain (service fingerprint, collection health, raw summary).
        self.assertEqual(parsed.pre_count, 3)
        self.assertFalse(any(tag in ("form", "script", "style") for tag, _ in parsed.tags))
        self.assertFalse(any("style" in attrs or any(k.startswith("on") for k in attrs) for _, attrs in parsed.tags))

        # Per-plan version contexts omitted inline with plan_id + active API query params (never cohort).
        self.assertIn("20 context receipts omitted inline to keep this page responsive.", page)
        self.assertIn("/api/measurements?plan_id=plan-001&amp;after=5&amp;limit=25", page)
        self.assertIn(">Open plan JSON</a>", page)
        self.assertNotIn("/api/measurements?cohort=", page)
        self.assertNotIn("&amp;cohort=operational\">Open plan JSON", page)

        # Details sections omitted inline with concise summaries + Open full JSON report + Next receipt page.
        self.assertIn("Per-plan interval details (58 plans: 58 with measured wall intervals, 58 with person time, 29 with estimates) are omitted inline", page)
        self.assertIn("50 receipt entries on this page are omitted inline", page)
        self.assertIn("321 total calls (10 recent entries) are omitted inline", page)
        self.assertIn("Next receipt page</a>", page)

        # Cohort counts, KPIs, and escaped XSS payloads remain intact.
        cohorts = {attrs.get("data-cohort"): attrs.get("data-count") for _, attrs in parsed.tags if "data-cohort" in attrs}
        self.assertEqual(cohorts, {"operational": "58", "fixture": "1", "unknown": "1", "all": "60"})
        self.assertIn("348 of 580 steps accepted", page)
        self.assertNotIn("<script>id(", page)
        self.assertNotIn("<img src=x", page)
        self.assertNotIn("<script>ver(", page)
        self.assertNotIn("<script>trace_xss</script>", page)
        self.assertIn("&lt;img src=x onerror=alert(0)&gt;", page)
        self.assertIn("&lt;script&gt;ver(0,19)&lt;/script&gt;", page)
        self.assertIn("&lt;script&gt;trace xss&lt;/script&gt;", page)

    @unittest.skipUnless(find_spec("starlette"), "Starlette unavailable")
    def test_dashboard_measurements_route_passes_json_bytes_without_redundant_full_dumps(self):
        from types import SimpleNamespace
        from starlette.applications import Starlette
        from adaptive_planning.dashboard import dashboard_routes

        data = _build_large_report(num_plans=40, versions_per_plan=15)
        expected_bytes = len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        app = Starlette(routes=dashboard_routes(SimpleNamespace(read_measurements=lambda *args: data)))
        dumped_objects = []
        render_kwargs = []
        real_dumps = json.dumps
        real_render = measurement_dashboard.render_measurements

        def spy_dumps(obj, *args, **kwargs):
            dumped_objects.append(obj)
            return real_dumps(obj, *args, **kwargs)

        def spy_render(*args, **kwargs):
            render_kwargs.append(kwargs)
            return real_render(*args, **kwargs)

        async def call_route():
            messages = []

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(msg):
                messages.append(msg)

            scope = {
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                "method": "GET", "scheme": "http", "path": "/measurements",
                "raw_path": b"/measurements", "query_string": b"cohort=operational",
                "root_path": "", "headers": [], "client": ("127.0.0.1", 50000),
                "server": ("127.0.0.1", 8790),
            }
            await app(scope, receive, send)
            start = next(m for m in messages if m["type"] == "http.response.start")
            body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
            return start["status"], body

        with (
            patch.object(json, "dumps", side_effect=spy_dumps),
            patch.object(measurement_dashboard, "render_measurements", side_effect=spy_render),
        ):
            status, body = asyncio.run(call_route())

        self.assertEqual(status, 200)
        self.assertEqual(render_kwargs, [{"json_bytes": expected_bytes, "base_path": ""}])
        # Full report dict `data` is encoded exactly ONCE (by dashboard.py), never re-serialized in render_measurements.
        self.assertEqual(sum(obj is data for obj in dumped_objects), 1)
        self.assertEqual(len(dumped_objects), 4)
        self.assertEqual(_TagCollector(body.decode("utf-8")).pre_count, 3)

    @unittest.skipUnless(find_spec("starlette"), "Starlette unavailable")
    def test_mounted_prefix_routes_return_json_and_working_large_report_links(self):
        from types import SimpleNamespace
        from starlette.applications import Starlette
        from starlette.routing import Mount
        from adaptive_planning.dashboard import dashboard_routes

        data = _build_large_report(num_plans=40, versions_per_plan=15)

        def read_meas(plan_id=None, after=0, limit=100):
            if plan_id is None:
                return data
            matched = [p for p in data["plans"] if p["plan_id"] == plan_id]
            return {**data, "plans": matched}

        routes = dashboard_routes(SimpleNamespace(read_measurements=read_meas))
        mounted_app = Starlette(routes=[Mount("/tools", routes=routes)])
        root_app = Starlette(routes=routes)

        async def asgi_get(app, path: str, query: str = "", root_path: str = ""):
            messages = []

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(msg):
                messages.append(msg)

            scope = {
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                "method": "GET", "scheme": "http", "path": unquote(path),
                "raw_path": path.encode(), "query_string": query.encode(),
                "root_path": root_path, "headers": [], "client": ("127.0.0.1", 50000),
                "server": ("127.0.0.1", 8790),
            }
            await app(scope, receive, send)
            start = next(m for m in messages if m["type"] == "http.response.start")
            headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
            body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
            return start["status"], headers, body

        # 1. Mounted /tools/api/measurements returns JSON (NOT HTML!) and rejects cohort= param.
        api_status, api_headers, api_body = asyncio.run(asgi_get(mounted_app, "/tools/api/measurements"))
        self.assertEqual(api_status, 200)
        self.assertTrue(api_headers["content-type"].startswith("application/json"))
        self.assertEqual(len(json.loads(api_body)["plans"]), 40)
        bad_api_status, _, _ = asyncio.run(asgi_get(mounted_app, "/tools/api/measurements", "cohort=operational"))
        self.assertEqual(bad_api_status, 400)

        # 2. Mounted /tools/measurements on >64 KiB report emits working /tools/api/measurements links.
        html_status, html_headers, html_body = asyncio.run(
            asgi_get(mounted_app, "/tools/measurements", "cohort=operational&after=5&limit=25")
        )
        self.assertEqual(html_status, 200)
        self.assertTrue(html_headers["content-type"].startswith("text/html"))
        html_text = html_body.decode("utf-8")
        self.assertNotIn('href="/api/measurements', html_text)
        self.assertIn('href="/tools/api/measurements?after=5&amp;limit=25"', html_text)
        self.assertIn('href="/tools/api/measurements?plan_id=plan-001&amp;after=5&amp;limit=25"', html_text)
        self.assertIn('href="/tools/measurements?after=50&amp;limit=25&amp;cohort=operational"', html_text)

        # Follow both the full JSON link and a per-plan JSON link against the mounted app.
        parsed = _TagCollector(html_text)
        api_hrefs = [
            attrs["href"] for tag, attrs in parsed.tags
            if tag == "a" and attrs.get("href") and "/api/measurements" in attrs["href"]
        ]
        self.assertGreater(len(api_hrefs), 10)
        self.assertTrue(all(h.startswith("/tools/api/measurements") for h in api_hrefs), api_hrefs[:5])
        for target_href in (api_hrefs[0], next(h for h in api_hrefs if "plan_id=plan-001" in h)):
            parts = urlsplit(target_href)
            st, hdrs, raw = asyncio.run(asgi_get(mounted_app, parts.path, parts.query))
            self.assertEqual(st, 200, target_href)
            self.assertTrue(hdrs["content-type"].startswith("application/json"), target_href)
            payload = json.loads(raw)
            if "plan_id=plan-001" in target_href:
                self.assertEqual([p["plan_id"] for p in payload["plans"]], ["plan-001"])

        # The ASGI mount is decoded, but the links must be valid URL paths.
        special = Starlette(routes=[Mount("/teams/Plan #1?50%", routes=routes)])
        encoded = "/teams/Plan%20%231%3F50%25"
        status, _, page = asyncio.run(asgi_get(special, encoded + "/measurements"))
        self.assertEqual(status, 200)
        href = next(attrs["href"] for tag, attrs in _TagCollector(page.decode()).tags
                    if tag == "a" and "/api/measurements?plan_id=plan-001" in attrs.get("href", ""))
        target = urlsplit(href)
        self.assertEqual(target.path, encoded + "/api/measurements")
        status, headers, raw = asyncio.run(asgi_get(special, target.path, target.query))
        self.assertEqual(status, 200)
        self.assertTrue(headers["content-type"].startswith("application/json"))
        self.assertEqual([p["plan_id"] for p in json.loads(raw)["plans"]], ["plan-001"])

        # 3. Direct ASGI root_path="/tools" also returns JSON on /api/measurements and prefixes HTML links.
        rp_api_st, rp_api_hdrs, _ = asyncio.run(asgi_get(root_app, "/api/measurements", root_path="/tools"))
        self.assertEqual(rp_api_st, 200)
        self.assertTrue(rp_api_hdrs["content-type"].startswith("application/json"))
        rp_html_st, _, rp_html_body = asyncio.run(asgi_get(root_app, "/measurements", root_path="/tools"))
        self.assertEqual(rp_html_st, 200)
        self.assertIn(b'href="/tools/api/measurements"', rp_html_body)
        self.assertIn(b'href="/tools/api/measurements?plan_id=plan-001"', rp_html_body)

        # 4. Protocol-relative root_path ("//evil.com") is sanitized and never emitted.
        evil_st, _, evil_body = asyncio.run(asgi_get(root_app, "/measurements", root_path="//evil.com"))
        self.assertEqual(evil_st, 200)
        self.assertNotIn(b"//evil.com", evil_body)
        self.assertIn(b'href="/api/measurements"', evil_body)

    def test_measurements_css_applies_content_visibility_auto_and_print_override(self):
        css_path = Path(__file__).resolve().parent.parent / "assets" / "dashboard" / "measurements.css"
        css = css_path.read_text(encoding="utf-8")
        # Table-row content-visibility is scoped strictly above the 720px mobile stacked-card breakpoint.
        self.assertIn(
            "@media (min-width: 721px) {\n  .plan-table tbody tr {\n    content-visibility: auto;\n    contain-intrinsic-size: auto 48px;\n  }\n}",
            css,
        )
        self.assertIn(".version-plan {\n  content-visibility: auto;\n  contain-intrinsic-size: auto 48px;\n}", css)
        self.assertIn(".activity li, .plan-table tbody tr, .version-plan { content-visibility: visible; }", css)


class CoveringIndexTests(unittest.TestCase):
    def test_events_plan_kind_published_covering_index_and_existing_index_plans(self):
        with make_service() as f:
            p1 = f.create(creation_id="idx-p1").current_metadata.plan_id
            p2 = f.create(creation_id="idx-p2").current_metadata.plan_id

            def check(db: sqlite3.Connection):
                existing = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                self.assertIn("idx_events_plan_kind_published", existing)

                eqp_group = [
                    r[3] for r in db.execute(
                        "EXPLAIN QUERY PLAN SELECT plan_id,kind,count(*),min(published_at),max(published_at) "
                        "FROM events WHERE plan_id IN (?,?) GROUP BY plan_id, kind",
                        (p1, p2),
                    )
                ]
                self.assertTrue(
                    any("COVERING INDEX idx_events_plan_kind_published" in line for line in eqp_group),
                    eqp_group,
                )

                # Existing narrower indexes stay selected for their targeted queries.
                eqp_inv = "\n".join(
                    r[3] for r in db.execute(
                        "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM events WHERE plan_id=? AND kind='invalidate_result'",
                        (p1,),
                    )
                )
                self.assertIn("idx_events_plan_kind_seq", eqp_inv)

            f.store.read(check)

    def test_ensure_indexes_adds_events_plan_kind_published_to_existing_v2_db(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "planning.sqlite"
            clock = FakeClock()
            with Store(db_path, clock, host_id="h-idx") as store:
                store.write(lambda db: db.execute("DROP INDEX idx_events_plan_kind_published"))
            with Store(db_path, clock, host_id="h-idx") as upgraded:
                indexes = upgraded.read(
                    lambda db: {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                )
                self.assertIn("idx_events_plan_kind_published", indexes)


class CanonicalSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.f = self.enterContext(make_service())

    def _complete_reviewed(self, creation_id: str = "report-plan") -> str:
        plan = self.f.create(steps=(step("a", review_required=True),), creation_id=creation_id)
        attempt = self.f.start(plan, self.f.assign(plan))
        cp = checkpoint()
        self.f.submit(plan, attempt, cp)
        review = Review("distinct-rev", cp.artifact, "passed", (), cp.evidence, None)
        self.f.service.execute(self.f.command("record_review", {"step_id": "a", "review": review}, receipt=plan))
        self.f.accept(plan, attempt, cp)
        return plan.current_metadata.plan_id

    def test_checkpointed_review_change_with_unchanged_file_timestamps(self):
        from types import SimpleNamespace

        pid = self._complete_reviewed("external-coarse")
        target = self.f.store.path
        real_lstat = os.lstat
        stamp = (time.time_ns() // 10**9 - 1) * 10**9

        def coarse_lstat(path, *args, **kwargs):
            info = real_lstat(path, *args, **kwargs)
            if path != target:
                return info
            return SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino, st_mode=info.st_mode,
                                   st_size=info.st_size, st_mtime_ns=stamp, st_ctime_ns=stamp)

        with patch.object(os, "lstat", side_effect=coarse_lstat):
            before = self.f.service.read_measurements(pid)
            size = target.stat().st_size
            with closing(sqlite3.connect(target)) as db:
                changed = db.execute("UPDATE reviews SET verdict='failed' WHERE plan_id=? AND verdict='passed'", (pid,))
                self.assertEqual(changed.rowcount, 1)
                db.commit()
                self.assertEqual(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0)
            after = self.f.service.read_measurements(pid)
            self.assertEqual(target.stat().st_size, size)
            self.assertEqual(before["canonical_store_sequence"], after["canonical_store_sequence"])
            self.assertEqual(before["plans"][0]["lifecycle"]["accepted_with_linked_review"], 1)
            self.assertEqual(after["plans"][0]["lifecycle"]["accepted_with_linked_review"], 0)

    def test_read_stays_on_its_own_snapshot_during_wal_commit(self):
        pid = self._complete_reviewed("ext-overlap-wal")
        assignee = self.f.store.read(lambda db: db.execute("SELECT assignee FROM attempts WHERE plan_id=?", (pid,)).fetchone()[0])
        real_derive_batch = measurement_lifecycle.derive_batch
        ext_holder: list[sqlite3.Connection] = []

        def commit_mid_read(db, *args, **kwargs):
            # Simulate an external SQLite writer committing UPDATE reviews SET reviewer=assignee
            # AFTER this reader acquired its pre-commit snapshot and BEFORE it finishes derive_batch.
            result = real_derive_batch(db, *args, **kwargs)
            if not ext_holder:
                ext = sqlite3.connect(self.f.store.path)
                ext.execute("UPDATE reviews SET reviewer=? WHERE plan_id=?", (assignee, pid))
                ext.commit()
                ext_holder.append(ext)
            return result

        try:
            with patch.object(measurement_lifecycle, "derive_batch", side_effect=commit_mid_read):
                in_flight = self.f.service.read_measurements(pid)
            # In-flight read should see its pre-commit snapshot.
            self.assertEqual(in_flight["plans"][0]["lifecycle"]["accepted_with_linked_review"], 1)

            # Every subsequent read immediately sees accepted_with_linked_review=0 while WAL is active.
            for _ in range(3):
                after = self.f.service.read_measurements(pid)
                self.assertEqual(after["plans"][0]["lifecycle"]["accepted_with_linked_review"], 0)
                self.assertEqual(after["plans"][0]["lifecycle"]["unresolved_review_bindings"], 1)
        finally:
            for conn in ext_holder:
                conn.close()

        # Even after the external connection closes and checkpoints into planning.sqlite, reads stay accurate.
        after_close = self.f.service.read_measurements(pid)
        self.assertEqual(after_close["plans"][0]["lifecycle"]["accepted_with_linked_review"], 0)
        self.assertEqual(after_close["plans"][0]["lifecycle"]["unresolved_review_bindings"], 1)

    def test_single_plan_read_does_not_scan_unrelated_plans_steps_or_attempts(self):
        target_pid = self._complete_reviewed("single-target")
        other_pid = self.f.create(creation_id="single-other").current_metadata.plan_id

        # Bulk-insert unrelated steps and attempts on other_pid.
        def seed_unrelated(db: sqlite3.Connection):
            db.executemany(
                "INSERT INTO steps(plan_id,step_id,title,state,definition_version,payload) VALUES(?,?,?,'pending','v1','{}')",
                ((other_pid, f"u-step-{i}", f"Unrelated {i}") for i in range(500)),
            )
            db.executemany(
                "INSERT INTO attempts(plan_id,attempt_id,step_id,assignee,state,version,definition_version,payload) "
                "VALUES(?,?,?,'w','cancelled',1,'v1','{}')",
                ((other_pid, f"u-att-{i}", f"u-step-{i}") for i in range(500)),
            )

        self.f.store.write(seed_unrelated)

        # A single-plan report should only query rows from the selected plan.
        cold_sql: list[str] = []
        orig_connect = self.f.store._connect

        def traced_connect(log: list[str]):
            def _open(**kwargs):
                conn = orig_connect(**kwargs)
                conn.set_trace_callback(log.append)
                return conn
            return _open

        with patch.object(self.f.store, "_connect", traced_connect(cold_sql)):
            first = self.f.service.read_measurements(target_pid)
        self.assertEqual(first["plans"][0]["lifecycle"]["accepted_with_linked_review"], 1)
        for sql in cold_sql:
            low = sql.lower()
            if "from steps" in low or "from attempts" in low or "from reviews" in low or "from checkpoints" in low:
                self.assertIn("where ", low, f"Unscoped table scan in cold single-plan read: {sql}")

    def test_thread_safe_concurrent_reads_and_writes(self):
        self._complete_reviewed("conc-1")
        self._complete_reviewed("conc-2")
        baseline = self.f.service.read_measurements(None)

        # 12 concurrent readers must all observe valid, independent reports.
        barrier = threading.Barrier(12)
        results = []
        errors = []
        lock = threading.Lock()

        def reader(idx: int):
            try:
                barrier.wait(timeout=5.0)
                rep = self.f.service.read_measurements(None)
                # Mutate own copy to prove per-thread isolation.
                rep["plans"][0]["lifecycle"]["accepted_steps"] = -idx
                rep2 = self.f.service.read_measurements(None)
                with lock:
                    results.append(rep2)
            except BaseException as exc:
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=reader, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 12)
        for rep in results:
            self.assertEqual(rep, baseline)

        # Concurrent reads interleaved with a canonical write must not affect later snapshots.
        stop_reading = threading.Event()
        read_errors = []

        def loop_reader():
            try:
                while not stop_reading.is_set():
                    self.f.service.read_measurements(None)
            except BaseException as exc:
                read_errors.append(exc)

        rt = threading.Thread(target=loop_reader)
        rt.start()
        try:
            self._complete_reviewed("conc-3")
        finally:
            stop_reading.set()
            rt.join(timeout=5.0)
        self.assertEqual(read_errors, [])
        final = self.f.service.read_measurements(None)
        self.assertEqual(len(final["plans"]), 3)

    def test_snapshot_enforces_max_rows_limit_and_not_found(self):
        pid = self._complete_reviewed("report-limit")
        with measurement_service.ledger(self.f.service)._connect() as db:
            db.executemany(
                "INSERT INTO observations(epoch,plan_id,source_record_id,digest,payload) VALUES(?,?,?,'d','{}')",
                ((self.f.epoch, pid, f"lim-{i}") for i in range(4)),
            )
        with patch.object(measurements, "MAX_ROWS", 2):
            with self.assertRaises(DomainError) as missing:
                self.f.service.read_measurements("does-not-exist")
            self.assertEqual(missing.exception.code, "not_found")
            with self.assertRaises(DomainError) as limited:
                self.f.service.read_measurements(None)
            self.assertEqual(limited.exception.code, "limit_exceeded")


if __name__ == "__main__":
    unittest.main()
