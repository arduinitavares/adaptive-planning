"""Comprehensive tests for Wave-4 Build 33: tail-250 event bootstrap, ?before= paging,
quiet single-request warnings, GET / ETag, reservation projection skip, and SQLite EQP.
"""
from __future__ import annotations

import dataclasses
import json
import sqlite3
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock
from urllib.parse import urlencode

from starlette.applications import Starlette
from starlette.routing import Mount

from adaptive_planning import admin, dashboard, plans, recovery, resources, schema
from adaptive_planning.app import PlanningService, build_app
from adaptive_planning.config import Config, http_allowlist
from adaptive_planning.store import Store
from adaptive_planning.types import (
    Checkpoint,
    DomainError,
    Reassessment,
    ResourceClaim,
    Review,
    RoadmapStage,
)
from tests.service_fixtures import (
    FakeClock,
    checkpoint,
    context,
    draft,
    make_service,
    step,
    workspace,
)
from tests.test_service_http import call as http_call


def _eqp_lines(db: sqlite3.Connection, sql: str, params=()) -> list[str]:
    return [row[3] for row in db.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]


class TestDashboardTailEventsAndPolling(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.clock = FakeClock()
        self.f = make_service(self.root, clock=self.clock)
        self.p = self.f.create()
        self.plan_id = self.p.current_metadata.plan_id
        self.config = Config(self.root)
        admin.initialize_installation(self.config)
        self.app = build_app(self.config)
        self.addCleanup(self.app.state.close)
        # Align app service clock to controllable FakeClock for deterministic warning transitions.
        self.app.state.service._clock = self.clock
        self.app.state.service._store._clock = self.clock
        self.host, self.origin = http_allowlist(self.config)

    def request(self, path, *, query=b"", method="GET", extra=()):
        headers = [("host", self.host.encode()), *extra]
        return http_call(self.app, method, path, headers=headers, query=query)

    def _insert_bulk_events(self, plan_id: str, count: int, *, pad: str = "") -> None:
        def write(db: sqlite3.Connection) -> None:
            payload_base = {"note": "bulk"}
            if pad:
                payload_base["pad"] = pad
            rows = [
                (
                    plan_id,
                    None,
                    "report_activity",
                    "worker-1",
                    "2026-10-06T12:00:05+00:00",
                    json.dumps({**payload_base, "index": i}),
                )
                for i in range(count)
            ]
            db.executemany(
                "INSERT INTO events(plan_id, plan_revision, kind, actor, published_at, payload) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )

        self.f.store.write(write)

    # ------------------------------------------------------------------
    # 1. Tail-250 event bootstrap & backward compatibility
    # ------------------------------------------------------------------
    def test_tail_250_bundle_bootstrap_exact_boundaries_and_backward_compat(self):
        # 1 create_plan + 599 bulk = 600 total events.
        self._insert_bulk_events(self.plan_id, 599)

        # Default (no events_mode) remains ascending 1,000 with exact 4 top-level keys & 3 event keys.
        st_def, _, body_def = self.request(f"/api/plans/{self.plan_id}/bundle")
        self.assertEqual(st_def, 200)
        def_bundle = json.loads(body_def)
        self.assertEqual(set(def_bundle), {"plan", "coordination", "events", "recovery_warnings"})
        self.assertEqual(set(def_bundle["events"]), {"events", "has_more", "next_after"})
        self.assertEqual(len(def_bundle["events"]["events"]), 600)
        self.assertEqual(def_bundle["events"]["events"][0]["sequence"], 1)
        self.assertEqual(def_bundle["events"]["events"][-1]["sequence"], 600)
        self.assertFalse(def_bundle["events"]["has_more"])

        # Tail mode fetches newest 250 ascending inside ONE Store.read() transaction.
        read_calls = 0
        orig_read = Store.read

        def counting_read(store_self, op):
            nonlocal read_calls
            read_calls += 1
            return orig_read(store_self, op)

        with mock.patch.object(Store, "read", autospec=True, side_effect=counting_read):
            st_tail, hdrs_tail, body_tail = self.request(
                f"/api/plans/{self.plan_id}/bundle", query=b"events_mode=tail"
            )
        self.assertEqual(st_tail, 200)
        self.assertEqual(read_calls, 1)
        tail = json.loads(body_tail)
        ev = tail["events"]
        self.assertEqual(ev["mode"], "tail")
        self.assertEqual(len(ev["events"]), 250)
        self.assertEqual([e["sequence"] for e in ev["events"]], list(range(351, 601)))
        self.assertFalse(ev["has_more"])
        self.assertTrue(ev["has_older"])
        self.assertEqual(ev["oldest_sequence"], 351)
        self.assertEqual(ev["next_before"], 351)
        self.assertEqual(ev["next_after"], 600)
        self.assertEqual(ev["total_count"], 600)
        self.assertIsNone(ev["latest_roadmap_revision_event"])

        # Incremental poll after tail bootstrap only sends newly arrived events.
        meta = tail["plan"]["metadata"]
        fence = dict(hdrs_tail)["x-plan-fence"]
        self._insert_bulk_events(self.plan_id, 3)
        q_inc = urlencode({
            "after": 600,
            "epoch": meta["epoch"],
            "generation": meta["generation"],
            "known_fence": fence,
            "known_sequence": 600,
            "events_mode": "tail",
        }).encode()
        st_inc, _, body_inc = self.request(f"/api/plans/{self.plan_id}/bundle", query=q_inc)
        self.assertEqual(st_inc, 200)
        inc = json.loads(body_inc)["events"]
        self.assertEqual(inc["mode"], "incremental")
        self.assertEqual([e["sequence"] for e in inc["events"]], [601, 602, 603])
        self.assertFalse(inc["has_more"])
        self.assertEqual(inc["next_after"], 603)

        # Identity reset (stale epoch) with events_mode=tail returns tail-250, never drains from 0.
        q_reset = urlencode({
            "after": 603,
            "epoch": "stale-epoch",
            "generation": meta["generation"],
            "events_mode": "tail",
        }).encode()
        st_rst, _, body_rst = self.request(f"/api/plans/{self.plan_id}/bundle", query=q_reset)
        self.assertEqual(st_rst, 200)
        rst = json.loads(body_rst)["events"]
        self.assertEqual(rst["mode"], "tail")
        self.assertEqual(len(rst["events"]), 250)
        self.assertEqual(rst["oldest_sequence"], 354)
        self.assertEqual(rst["next_after"], 603)
        self.assertEqual(rst["total_count"], 603)

        # Exact 250 vs 251 boundary on a fresh plan.
        p2 = self.f.create(creation_id="boundary-250")
        pid2 = p2.current_metadata.plan_id
        self._insert_bulk_events(pid2, 249)  # total = 250
        s250, _, b250 = self.request(f"/api/plans/{pid2}/bundle", query=b"events_mode=tail")
        self.assertEqual(s250, 200)
        ev250 = json.loads(b250)["events"]
        self.assertEqual(len(ev250["events"]), 250)
        self.assertFalse(ev250["has_older"])
        self.assertIsNone(ev250["next_before"])
        self.assertEqual(ev250["total_count"], 250)

        self._insert_bulk_events(pid2, 1)  # total = 251
        s251, _, b251 = self.request(f"/api/plans/{pid2}/bundle", query=b"events_mode=tail")
        self.assertEqual(s251, 200)
        ev251 = json.loads(b251)["events"]
        self.assertEqual(len(ev251["events"]), 250)
        self.assertTrue(ev251["has_older"])
        self.assertEqual(ev251["oldest_sequence"], ev251["events"][0]["sequence"])
        self.assertEqual(ev251["next_before"], ev251["oldest_sequence"])
        self.assertEqual(ev251["total_count"], 251)

        # Tail ceiling: events_mode=tail&events_limit=1000 clamps strictly to 250!
        st_clamp, _, body_clamp = self.request(
            f"/api/plans/{self.plan_id}/bundle", query=b"events_mode=tail&events_limit=1000"
        )
        self.assertEqual(st_clamp, 200)
        clamp_ev = json.loads(body_clamp)["events"]
        self.assertEqual(clamp_ev["mode"], "tail")
        self.assertEqual(len(clamp_ev["events"]), 250)
        self.assertEqual([e["sequence"] for e in clamp_ev["events"]], list(range(354, 604)))
        self.assertTrue(clamp_ev["has_older"])
        self.assertEqual(clamp_ev["total_count"], 603)

        # Custom smaller limit (e.g., 40) is respected in tail mode.
        st_40, _, body_40 = self.request(
            f"/api/plans/{self.plan_id}/bundle", query=b"events_mode=tail&events_limit=40"
        )
        self.assertEqual(st_40, 200)
        self.assertEqual(len(json.loads(body_40)["events"]["events"]), 40)

        # Invalid events_mode fails with 400 invalid.
        for bad in (b"events_mode=bogus", b"events_mode="):
            s_bad, _, b_bad = self.request(f"/api/plans/{self.plan_id}/bundle", query=bad)
            self.assertEqual((s_bad, json.loads(b_bad)["error"]["code"]), (400, "invalid"))

    def test_tail_bundle_max_page_bytes_trimming_partial_and_zero_events(self):
        self._insert_bulk_events(self.plan_id, 40, pad="X" * 400)
        st_full, _, full_body = self.request(f"/api/plans/{self.plan_id}/bundle", query=b"events_mode=tail")
        self.assertEqual(st_full, 200)
        full = json.loads(full_body)
        full_events = full["events"]["events"]
        latest_seq = full_events[-1]["sequence"]

        empty_tail = {
            **full["events"],
            "events": [],
            "has_older": True,
            "oldest_sequence": None,
            "next_before": latest_seq + 1,
        }
        base_size = len(
            json.dumps({**full, "events": empty_tail}, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        )

        # Budget fits ~half the tail events -> trims cleanly to newest subset with valid next_before.
        mid_budget = base_size + (len(full_body) - base_size) // 2
        with mock.patch.object(plans, "MAX_PAGE_BYTES", mid_budget):
            s_mid, _, b_mid = self.request(f"/api/plans/{self.plan_id}/bundle", query=b"events_mode=tail")
        self.assertEqual(s_mid, 200)
        self.assertLessEqual(len(b_mid), mid_budget)
        mid_ev = json.loads(b_mid)["events"]
        self.assertGreater(len(mid_ev["events"]), 0)
        self.assertLess(len(mid_ev["events"]), len(full_events))
        self.assertTrue(mid_ev["has_older"])
        self.assertEqual(mid_ev["events"][-1]["sequence"], latest_seq)
        self.assertEqual(mid_ev["next_before"], mid_ev["events"][0]["sequence"])
        self.assertEqual(mid_ev["total_count"], 41)

        # Stepping backward via ?before= recovers every omitted event identically.
        st_older, _, b_older = self.request(
            f"/api/plans/{self.plan_id}/events",
            query=f"before={mid_ev['next_before']}&limit=100".encode(),
        )
        self.assertEqual(st_older, 200)
        older = json.loads(b_older)
        self.assertFalse(older["has_more"])
        self.assertEqual(older["events"] + mid_ev["events"], full_events)

        # Budget fits base envelope + 10 bytes (0 tail events fit) -> HTTP 200 with next_before = latest_seq + 1.
        tight_budget = base_size + 10
        with mock.patch.object(plans, "MAX_PAGE_BYTES", tight_budget):
            s_zero, _, b_zero = self.request(f"/api/plans/{self.plan_id}/bundle", query=b"events_mode=tail")
        self.assertEqual(s_zero, 200)
        self.assertLessEqual(len(b_zero), tight_budget)
        zero_ev = json.loads(b_zero)["events"]
        self.assertEqual(zero_ev["events"], [])
        self.assertTrue(zero_ev["has_older"])
        self.assertIsNone(zero_ev["oldest_sequence"])
        self.assertEqual(zero_ev["next_before"], latest_seq + 1)
        self.assertEqual(zero_ev["next_after"], latest_seq)

        # Fetching ?before=(latest_seq + 1)&limit=1 retrieves the newest event!
        st_one, _, b_one = self.request(
            f"/api/plans/{self.plan_id}/events",
            query=f"before={zero_ev['next_before']}&limit=1".encode(),
        )
        self.assertEqual(st_one, 200)
        one = json.loads(b_one)
        self.assertEqual([e["sequence"] for e in one["events"]], [latest_seq])
        self.assertTrue(one["has_more"])
        self.assertEqual(one["next_before"], latest_seq)

    # ------------------------------------------------------------------
    # 2. latest_roadmap_revision_event parity (>250 events ago, reject vs apply)
    # ------------------------------------------------------------------
    def test_latest_roadmap_revision_event_banner_parity_beyond_tail_250(self):
        # Revise the plan (event seq 2), then add 300 activity events so seq 2 is outside tail-250.
        current_draft = self.f.service.read_plan(self.plan_id).draft
        revised_draft = dataclasses.replace(current_draft, steps=(*current_draft.steps, step("d", ("b",))))
        rev1 = self.f.service.execute(
            self.f.command(
                "revise_plan",
                {
                    "draft": plans.to_jsonable(revised_draft),
                    "reason": "Added stage d for validation",
                    "authorization_change": None,
                },
                receipt=self.p,
            )
        )
        self._insert_bulk_events(self.plan_id, 300)

        st1, _, b1 = self.request(f"/api/plans/{self.plan_id}/bundle", query=b"events_mode=tail")
        self.assertEqual(st1, 200)
        ev1 = json.loads(b1)["events"]
        self.assertEqual(len(ev1["events"]), 250)
        self.assertNotIn(2, [e["sequence"] for e in ev1["events"]])
        rev_ev1 = ev1["latest_roadmap_revision_event"]
        self.assertIsNotNone(rev_ev1)
        self.assertEqual(rev_ev1["kind"], "revise_plan")
        self.assertEqual(rev_ev1["plan_revision"], rev1.current_metadata.revision)
        self.assertEqual(rev_ev1["payload"]["summary"], "Added stage d for validation")

        # Mandatory roadmap revision banner: NEVER silently omit latest_roadmap_revision_event on 200!
        # First verify compaction preserves the banner when full payload exceeds budget.
        big_rev_bundle = json.loads(b1)
        empty_ev_with_compact = {
            **big_rev_bundle["events"],
            "events": [],
            "has_older": True,
            "oldest_sequence": None,
            "next_before": big_rev_bundle["events"]["next_after"] + 1,
            "latest_roadmap_revision_event": plans._compact_roadmap_revision_event(rev_ev1),
        }
        empty_ev_without_rev = {
            **empty_ev_with_compact,
            "latest_roadmap_revision_event": None,
        }
        empty_coord = {**big_rev_bundle["coordination"], "items": [], "next_cursor": None}
        size_with_rev = len(
            json.dumps(
                {
                    "plan": big_rev_bundle["plan"],
                    "coordination": empty_coord,
                    "events": empty_ev_with_compact,
                    "recovery_warnings": None,
                },
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        )
        size_without_rev = len(
            json.dumps(
                {
                    "plan": big_rev_bundle["plan"],
                    "coordination": empty_coord,
                    "events": empty_ev_without_rev,
                    "recovery_warnings": None,
                },
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        )
        self.assertGreater(size_with_rev, size_without_rev)
        # Budget strictly between size_without_rev and size_with_rev MUST return 413, never 200 with null!
        constrained_budget = size_with_rev - 1
        self.assertGreater(constrained_budget, size_without_rev)
        with mock.patch.object(plans, "MAX_PAGE_BYTES", constrained_budget):
            st_413_rev, _, body_413_rev = self.request(
                f"/api/plans/{self.plan_id}/bundle", query=b"events_mode=tail"
            )
        self.assertEqual((st_413_rev, json.loads(body_413_rev)["error"]["code"]), (413, "limit_exceeded"))

        # Exact size_with_rev returns 200 and retains latest_roadmap_revision_event intact!
        with mock.patch.object(plans, "MAX_PAGE_BYTES", size_with_rev):
            st_fit_rev, _, body_fit_rev = self.request(
                f"/api/plans/{self.plan_id}/bundle", query=b"events_mode=tail"
            )
        self.assertEqual(st_fit_rev, 200)
        self.assertLessEqual(len(body_fit_rev), size_with_rev)
        fit_rev = json.loads(body_fit_rev)["events"]["latest_roadmap_revision_event"]
        self.assertIsNotNone(fit_rev)
        self.assertEqual(fit_rev["kind"], "revise_plan")
        self.assertEqual(fit_rev["payload"]["summary"], "Added stage d for validation")

        # Insert a non-apply resolve_reassessment (decision='reject') after seq 302 -> MUST NOT shadow revise_plan!
        def insert_reject(db: sqlite3.Connection) -> None:
            db.execute(
                "INSERT INTO events(plan_id, plan_revision, kind, actor, published_at, payload) "
                "VALUES (?, ?, 'resolve_reassessment', 'owner', '2026-10-06T12:01:00+00:00', ?)",
                (
                    self.plan_id,
                    rev1.current_metadata.revision,
                    json.dumps({"decision": "reject", "reason": "Keep existing plan", "summary": "Rejected"}),
                ),
            )

        self.f.store.write(insert_reject)
        st2, _, b2 = self.request(f"/api/plans/{self.plan_id}/bundle", query=b"events_mode=tail")
        self.assertEqual(st2, 200)
        rev_ev2 = json.loads(b2)["events"]["latest_roadmap_revision_event"]
        self.assertEqual(rev_ev2["kind"], "revise_plan")
        self.assertEqual(rev_ev2["sequence"], rev_ev1["sequence"])

        # Insert an applied resolve_reassessment (decision='apply') + 300 more events -> wins over revise_plan!
        def insert_apply(db: sqlite3.Connection) -> None:
            db.execute(
                "INSERT INTO events(plan_id, plan_revision, kind, actor, published_at, payload) "
                "VALUES (?, ?, 'resolve_reassessment', 'owner', '2026-10-06T12:02:00+00:00', ?)",
                (
                    self.plan_id,
                    rev1.current_metadata.revision,
                    json.dumps({"decision": "apply", "reason": "Split work after discovery", "summary": "Applied split"}),
                ),
            )

        self.f.store.write(insert_apply)
        self._insert_bulk_events(self.plan_id, 300)

        st3, _, b3 = self.request(f"/api/plans/{self.plan_id}/bundle", query=b"events_mode=tail")
        self.assertEqual(st3, 200)
        ev3 = json.loads(b3)["events"]
        rev_ev3 = ev3["latest_roadmap_revision_event"]
        self.assertEqual(rev_ev3["kind"], "resolve_reassessment")
        self.assertEqual(rev_ev3["payload"]["decision"], "apply")
        self.assertEqual(rev_ev3["payload"]["summary"], "Applied split")
        self.assertNotIn(rev_ev3["sequence"], [e["sequence"] for e in ev3["events"]])

    # ------------------------------------------------------------------
    # 3. /api/plans/{id}/events?before= paging, validation, 413, parity
    # ------------------------------------------------------------------
    def test_older_events_reject_a_restored_publication_with_the_same_plan_id(self):
        self._insert_bulk_events(self.plan_id, 5)
        endpoint = f"/api/plans/{self.plan_id}/events"
        query = {"before": 5, "limit": 2, "epoch": self.f.epoch, "generation": self.p.current_metadata.generation}
        def status(**overrides):
            return self.request(endpoint, query=urlencode({**query, **overrides}).encode())[0]

        self.assertEqual(status(), 200)
        self.assertEqual(status(generation="other"), 409)
        self.assertEqual(status(epoch="other"), 409)
        self.assertEqual(self.request(endpoint, query=b"before=5&epoch=only")[0], 400)

        backup = self.root / "history-backup.sqlite"
        admin.backup_database(self.f.store, backup)
        self.app.state.close()
        self.f.store.close()
        admin.restore_database(self.config, backup, preserve_current=self.root / "history-original.sqlite")
        self.app = build_app(self.config)
        self.addCleanup(self.app.state.close)
        self.assertEqual(status(), 409)
        # The plan is still present and clients without a retained snapshot can page it.
        self.assertEqual(self.request(endpoint, query=b"before=5&limit=2")[0], 200)

    def test_events_before_paging_validation_413_and_direct_json_parity(self):
        self._insert_bulk_events(self.plan_id, 540)  # total = 541 events (seq 1..541)

        # Full ascending baseline via ?after=0
        all_asc = []
        cursor_after = 0
        while True:
            st, _, raw = self.request(
                f"/api/plans/{self.plan_id}/events", query=f"after={cursor_after}&limit=200".encode()
            )
            self.assertEqual(st, 200)
            chunk = json.loads(raw)["events"]
            if not chunk:
                break
            all_asc.extend(chunk)
            cursor_after = chunk[-1]["sequence"]
        self.assertEqual(len(all_asc), 541)

        # Verify byte-for-byte parity with to_jsonable(plans.read_events(...))
        expected_first_10 = self.f.store.read(
            lambda db: plans.to_jsonable(plans.read_events(db, self.plan_id, after=0, limit=10))
        )
        st_10, h_10, b_10 = self.request(f"/api/plans/{self.plan_id}/events", query=b"after=0&limit=10")
        self.assertEqual(st_10, 200)
        self.assertEqual(json.loads(b_10)["events"], expected_first_10)
        st_head, h_head, b_head = self.request(
            f"/api/plans/{self.plan_id}/events", query=b"after=0&limit=10", method="HEAD"
        )
        self.assertEqual((st_head, b_head), (200, b""))
        self.assertEqual(int(dict(h_head)["content-length"]), len(b_10))

        # Backward paging via ?before= from seq 542 with limit=250 covers every event without gap or duplicate.
        pages = []
        before_cursor = 542
        while before_cursor is not None:
            st, _, raw = self.request(
                f"/api/plans/{self.plan_id}/events", query=f"before={before_cursor}&limit=250".encode()
            )
            self.assertEqual(st, 200)
            page = json.loads(raw)
            pages.append(page["events"])
            if page["has_more"]:
                self.assertEqual(page["oldest_sequence"], page["events"][0]["sequence"])
                self.assertEqual(page["next_before"], page["oldest_sequence"])
                before_cursor = page["next_before"]
            else:
                self.assertIsNone(page["next_before"])
                before_cursor = None
        self.assertEqual([len(p) for p in pages], [250, 250, 41])
        reconstructed = []
        for p in reversed(pages):
            reconstructed.extend(p)
        self.assertEqual(reconstructed, all_asc)

        # Direct plans.read_events(..., before=...) returns ascending tuple[Event, ...].
        direct = self.f.store.read(lambda db: plans.read_events(db, self.plan_id, limit=5, before=10))
        self.assertEqual([e.sequence for e in direct], [5, 6, 7, 8, 9])

        # Empty before slice (?before=1)
        st_empty, _, b_empty = self.request(f"/api/plans/{self.plan_id}/events", query=b"before=1&limit=10")
        self.assertEqual(st_empty, 200)
        self.assertEqual(
            json.loads(b_empty),
            {"events": [], "has_more": False, "oldest_sequence": None, "next_before": None},
        )

        # Strict validation errors
        for bad_q in (
            b"after=1&before=5",
            b"after=0&before=5",
            b"before=0",
            b"before=-5",
            b"before=abc",
            b"before=9223372036854775808",
            b"before=10&limit=0",
            b"before=10&limit=1001",
            b"unknown=1",
        ):
            with self.subTest(bad_query=bad_q):
                s_bad, _, b_bad = self.request(f"/api/plans/{self.plan_id}/events", query=bad_q)
                self.assertEqual((s_bad, json.loads(b_bad)["error"]["code"]), (400, "invalid"))
        self.assertEqual(self.request("/api/plans/no-such-plan/events", query=b"before=10")[0], 404)

        # Exact MAX_PAGE_BYTES boundary on ?before= (including single-digit cursor 65-byte wrapper!)
        for q_exact in (b"before=3&limit=1", b"before=2&limit=1"):
            with self.subTest(exact_before_query=q_exact):
                st_ref, _, body_ref = self.request(f"/api/plans/{self.plan_id}/events", query=q_exact)
                self.assertEqual(st_ref, 200)
                exact_bytes = len(body_ref)
                with mock.patch.object(plans, "MAX_PAGE_BYTES", exact_bytes):
                    s_eq, _, b_eq = self.request(f"/api/plans/{self.plan_id}/events", query=q_exact)
                    self.assertEqual(s_eq, 200)
                    self.assertEqual(len(b_eq), exact_bytes)
                with mock.patch.object(plans, "MAX_PAGE_BYTES", exact_bytes - 1):
                    s_over, _, b_over = self.request(f"/api/plans/{self.plan_id}/events", query=q_exact)
                    self.assertEqual((s_over, json.loads(b_over)["error"]["code"]), (413, "limit_exceeded"))

        # MAX_PAGE_BYTES 413 enforcement on ?before= (halving limit succeeds cleanly)
        st_10b, _, b_10b = self.request(f"/api/plans/{self.plan_id}/events", query=b"before=20&limit=10")
        st_5b, _, b_5b = self.request(f"/api/plans/{self.plan_id}/events", query=b"before=20&limit=5")
        self.assertEqual((st_10b, st_5b), (200, 200))
        budget = len(b_5b) + (len(b_10b) - len(b_5b)) // 2
        with mock.patch.object(plans, "MAX_PAGE_BYTES", budget):
            s_413, _, body_413 = self.request(f"/api/plans/{self.plan_id}/events", query=b"before=20&limit=10")
            self.assertEqual((s_413, json.loads(body_413)["error"]["code"]), (413, "limit_exceeded"))
            s_ok, _, body_ok = self.request(f"/api/plans/{self.plan_id}/events", query=b"before=20&limit=5")
            self.assertEqual(s_ok, 200)
            self.assertLessEqual(len(body_ok), budget)

    # ------------------------------------------------------------------
    # 4. Single-request quiet warnings (healthy 204 -> overdue 200 -> 204)
    # ------------------------------------------------------------------
    def test_quiet_single_request_warnings_healthy_to_overdue_transition(self):
        assigned = self.f.assign(self.p, "a")
        self.f.start(self.p, assigned)

        st0, h0, b0 = self.request(
            f"/api/plans/{self.plan_id}/bundle", query=b"events_mode=tail&include_warnings=1"
        )
        self.assertEqual(st0, 200)
        d0 = json.loads(b0)
        h0_map = dict(h0)
        fence = h0_map["x-plan-fence"]
        wkey_healthy = d0["warnings_key"]
        self.assertEqual(h0_map["x-warnings-key"], wkey_healthy)
        self.assertEqual(d0["recovery_warnings"]["overdue"], [])

        meta = d0["plan"]["metadata"]
        seq = d0["plan"]["coordination"]["store_sequence"]
        after = d0["events"]["next_after"]
        base_q = {
            "after": after,
            "epoch": meta["epoch"],
            "generation": meta["generation"],
            "known_fence": fence,
            "known_sequence": seq,
            "include_warnings": "1",
            "warnings_key": wkey_healthy,
        }

        # Advance 30s (still healthy < 900s): single Store.read + single plan_fence -> 204!
        self.clock.advance(seconds=30)
        read_count = 0
        orig_read = Store.read

        def count_read(store_self, op):
            nonlocal read_count
            read_count += 1
            return orig_read(store_self, op)

        with (
            mock.patch.object(Store, "read", autospec=True, side_effect=count_read),
            mock.patch.object(plans, "plan_fence", wraps=plans.plan_fence) as pf_spy,
            mock.patch.object(plans, "_load_plan", side_effect=AssertionError("must not project plan")),
        ):
            st1, h1, b1 = self.request(f"/api/plans/{self.plan_id}/bundle", query=urlencode(base_q).encode())
        self.assertEqual((st1, b1), (204, b""))
        self.assertEqual(read_count, 1)
        self.assertEqual(pf_spy.call_count, 1)
        self.assertEqual(dict(h1)["x-plan-fence"], fence)
        self.assertEqual(dict(h1)["x-warnings-key"], wkey_healthy)
        self.assertEqual(dict(h1)["cache-control"], "no-store")

        # Advance past 900s threshold without writing to SQLite -> healthy transitions to overdue!
        self.clock.advance(seconds=900)
        read_count = 0
        with (
            mock.patch.object(Store, "read", autospec=True, side_effect=count_read),
            mock.patch.object(plans, "plan_fence", wraps=plans.plan_fence) as pf_spy2,
            mock.patch.object(plans, "_load_plan", side_effect=AssertionError("must not project plan")),
        ):
            st2, h2, b2 = self.request(f"/api/plans/{self.plan_id}/bundle", query=urlencode(base_q).encode())
        self.assertEqual(st2, 200)
        self.assertEqual(read_count, 1)
        self.assertEqual(pf_spy2.call_count, 1)
        d2 = json.loads(b2)
        self.assertTrue(d2["unchanged"])
        self.assertEqual(d2["fence"], fence)
        self.assertEqual(d2["store_sequence"], seq)
        self.assertEqual(len(d2["recovery_warnings"]["overdue"]), 1)
        self.assertEqual(d2["recovery_warnings"]["overdue"][0]["attempt_id"], assigned.committed["attempt_id"])
        wkey_overdue = d2["warnings_key"]
        self.assertNotEqual(wkey_overdue, wkey_healthy)
        self.assertEqual(dict(h2)["x-warnings-key"], wkey_overdue)

        # Next poll with updated wkey_overdue returns 204 again!
        st3, h3, b3 = self.request(
            f"/api/plans/{self.plan_id}/bundle",
            query=urlencode({**base_q, "warnings_key": wkey_overdue}).encode(),
        )
        self.assertEqual((st3, b3), (204, b""))
        self.assertEqual(dict(h3)["x-warnings-key"], wkey_overdue)

        # Cross-plan write advances store_sequence while plan fence & warnings stay unchanged -> 200 with updated seq.
        self.f.create(creation_id="unrelated-quiet-writer")
        st4, _, b4 = self.request(
            f"/api/plans/{self.plan_id}/bundle",
            query=urlencode({**base_q, "warnings_key": wkey_overdue}).encode(),
        )
        self.assertEqual(st4, 200)
        d4 = json.loads(b4)
        self.assertTrue(d4["unchanged"])
        self.assertEqual(d4["store_sequence"], seq + 1)
        self.assertEqual(d4["warnings_key"], wkey_overdue)

        # Standalone /recovery-warnings remains 100% intact and matches.
        st_rw, _, b_rw = self.request(f"/api/plans/{self.plan_id}/recovery-warnings")
        self.assertEqual(st_rw, 200)
        self.assertEqual(json.loads(b_rw)["overdue"], d2["recovery_warnings"]["overdue"])

        # Invalid include_warnings / warnings_key params rejected with 400 invalid.
        for bad_q in (
            b"include_warnings=2",
            b"warnings_key=abc",
            urlencode({**base_q, "warnings_key": ""}).encode(),
            urlencode({**base_q, "warnings_key": "has space"}).encode(),
        ):
            with self.subTest(bad_q=bad_q):
                s_bad, _, b_bad = self.request(f"/api/plans/{self.plan_id}/bundle", query=bad_q)
                self.assertEqual((s_bad, json.loads(b_bad)["error"]["code"]), (400, "invalid"))

    # ------------------------------------------------------------------
    # 5. GET / ETag / 304 + mounted /tools ASGI prefix
    # ------------------------------------------------------------------
    def test_root_index_etag_304_head_conflicts_and_mounted_tools_prefix(self):
        st1, h1, b1 = self.request("/")
        self.assertEqual(st1, 200)
        hm1 = dict(h1)
        self.assertEqual(hm1["cache-control"], "no-store")
        self.assertIn("accept-encoding", hm1.get("vary", "").lower())
        etag1 = hm1["etag"]
        self.assertTrue(etag1.startswith('"') and etag1.endswith('"'))

        # Matching If-None-Match (exact, weak, multi-tag) skips read_tab and returns 304.
        for inm in (etag1, "W/" + etag1, f'"other", {etag1}'):
            with mock.patch("adaptive_planning.dashboard.read_tab", side_effect=AssertionError("should short-circuit")):
                st304, h304, b304 = self.request("/", extra=(("if-none-match", inm.encode()),))
            self.assertEqual((st304, b304), (304, b""))
            hm304 = dict(h304)
            self.assertEqual(hm304["etag"], etag1)
            self.assertEqual(hm304["cache-control"], "no-store")
            self.assertIn("accept-encoding", hm304.get("vary", "").lower())

        # HEAD / returns 200 with ETag & Content-Length, and 304 with If-None-Match.
        st_h, h_h, b_h = self.request("/", method="HEAD")
        self.assertEqual((st_h, b_h), (200, b""))
        self.assertEqual(dict(h_h)["etag"], etag1)
        self.assertEqual(int(dict(h_h)["content-length"]), len(b1))
        st_h304, _, b_h304 = self.request("/", method="HEAD", extra=(("if-none-match", etag1.encode()),))
        self.assertEqual((st_h304, b_h304), (304, b""))

        # Creating a plan busts GET / ETag.
        self.f.create(creation_id="root-etag-second")
        st2, h2, _ = self.request("/", extra=(("if-none-match", etag1.encode()),))
        self.assertEqual(st2, 200)
        etag2 = dict(h2)["etag"]
        self.assertNotEqual(etag2, etag1)

        # Invalid tab/cursor still returns 400 even with If-None-Match: *.
        self.assertEqual(self.request("/", query=b"tab=unknown", extra=(("if-none-match", b"*"),))[0], 400)
        self.assertEqual(self.request("/", query=b"after=bad-cursor", extra=(("if-none-match", b"*"),))[0], 400)

        # Stale cursor still returns 409 restart HTML even with If-None-Match: *.
        _, _, idx_raw = self.request("/api/plan-index", query=b"tab=open&limit=1")
        cursor_older = json.loads(idx_raw)["next_cursor"]
        self.assertIsNotNone(cursor_older)
        self.f.create(creation_id="root-etag-third")
        st_409, _, b_409 = self.request(
            "/",
            query=urlencode({"tab": "open", "limit": 1, "after": cursor_older}).encode(),
            extra=(("if-none-match", b"*"),),
        )
        self.assertEqual(st_409, 409)
        self.assertIn(b"plan list changed", b_409)

        # Mounted /tools prefix ASGI app works cleanly for GET /tools/ ETag/304, /tools/plans/{id} preload,
        # /tools/api/plans/{id}/bundle?events_mode=tail, and /tools/api/plans/{id}/events?before=.
        mounted_app = Starlette(routes=[Mount("/tools", routes=dashboard.dashboard_routes(self.f.service))])
        ms1, mh1, _ = http_call(mounted_app, "GET", "/tools/", headers=[])
        self.assertEqual(ms1, 200)
        m_etag = dict(mh1)["etag"]
        ms304, _, mb304 = http_call(mounted_app, "GET", "/tools/", headers=[("if-none-match", m_etag.encode())])
        self.assertEqual((ms304, mb304), (304, b""))
        ms_page, _, mb_page = http_call(mounted_app, "GET", f"/tools/plans/{self.plan_id}", headers=[])
        self.assertEqual(ms_page, 200)
        m_html = mb_page.decode("utf-8")
        expected_m_bundle = f"/tools/api/plans/{self.plan_id}/bundle"
        self.assertIn(
            f'<link rel="preload" as="fetch" href="{expected_m_bundle}?events_mode=tail&amp;include_warnings=1" crossorigin="anonymous">',
            m_html,
        )
        self.assertIn(f'data-bundle-url="{expected_m_bundle}"', m_html)
        self.assertIn('src="/tools/app.js"', m_html)
        self.assertIn('href="/tools/style.css"', m_html)
        self.assertIn('href="/tools/"', m_html)
        self.assertIn(f'href="/tools/measurements?plan_id={self.plan_id}"', m_html)
        ms_b, _, mb_b = http_call(
            mounted_app, "GET", f"/tools/api/plans/{self.plan_id}/bundle", query=b"events_mode=tail&include_warnings=1"
        )
        self.assertEqual(ms_b, 200)
        self.assertEqual(json.loads(mb_b)["events"]["mode"], "tail")
        ms_e, _, mb_e = http_call(
            mounted_app, "GET", f"/tools/api/plans/{self.plan_id}/events", query=b"before=100&limit=10"
        )
        self.assertEqual(ms_e, 200)
        self.assertIn("has_more", json.loads(mb_e))

        # Nested valid mount prefix (/a/b-1) renders clean prefixed URLs.
        nested_app = Starlette(routes=[Mount("/a/b-1", routes=dashboard.dashboard_routes(self.f.service))])
        ns_page, _, nb_page = http_call(nested_app, "GET", f"/a/b-1/plans/{self.plan_id}", headers=[])
        self.assertEqual(ns_page, 200)
        n_html = nb_page.decode("utf-8")
        self.assertIn(f'data-bundle-url="/a/b-1/api/plans/{self.plan_id}/bundle"', n_html)
        self.assertIn('src="/a/b-1/app.js"', n_html)

        # Unsafe mount prefixes (backslash, double-slash, scheme, traversal, query/fragment, whitespace/controls)
        # MUST be rejected and fall back cleanly to '' (never emitted in HTML/preload/asset URLs!).
        direct_app = Starlette(routes=dashboard.dashboard_routes(self.f.service))
        for bad_prefix in (
            "/\\example.invalid",
            "//evil.example",
            "http://evil.example",
            "/http://evil.example",
            "/tools/../etc",
            "/tools/.",
            "/tools?x=1",
            "/tools#frag",
            "/tools/ bad",
            "/tools\r\n",
        ):
            with self.subTest(bad_prefix=bad_prefix):
                self.assertEqual(dashboard._safe_mount_prefix(bad_prefix), "")
                scope_events = []

                async def run_asgi(rp=bad_prefix):
                    scope = {
                        "type": "http",
                        "asgi": {"version": "3.0"},
                        "http_version": "1.1",
                        "method": "GET",
                        "scheme": "http",
                        "path": f"/plans/{self.plan_id}",
                        "raw_path": f"/plans/{self.plan_id}".encode(),
                        "query_string": b"",
                        "root_path": rp,
                        "headers": [],
                    }
                    async def recv():
                        return {"type": "http.request", "body": b"", "more_body": False}
                    async def send(msg):
                        scope_events.append(msg)
                    await direct_app(scope, recv, send)

                import asyncio
                asyncio.run(run_asgi())
                status_code = next(m["status"] for m in scope_events if m["type"] == "http.response.start")
                raw_html = b"".join(m.get("body", b"") for m in scope_events if m["type"] == "http.response.body").decode("utf-8")
                self.assertEqual(status_code, 200)
                self.assertNotIn(bad_prefix, raw_html)
                self.assertIn(f'data-bundle-url="/api/plans/{self.plan_id}/bundle"', raw_html)
                self.assertIn(
                    f'<link rel="preload" as="fetch" href="/api/plans/{self.plan_id}/bundle?events_mode=tail&amp;include_warnings=1" crossorigin="anonymous">',
                    raw_html,
                )
                self.assertIn('src="/app.js"', raw_html)

    # ------------------------------------------------------------------
    # 6. read_coordination_page preserves full owned & orphan validation parity
    # ------------------------------------------------------------------
    def test_read_coordination_page_preserves_owned_and_orphan_validation_parity(self):
        host_id = self.f.store.read(lambda db: db.execute("SELECT host_id FROM installation WHERE id=1").fetchone()[0])
        ts = "2026-10-06T12:00:01+00:00"

        def seed(db: sqlite3.Connection) -> None:
            db.executemany(
                "INSERT INTO attempts(plan_id, attempt_id, step_id, assignee, state, version, "
                "definition_version, started_at, stopped_at, payload) VALUES (?, ?, 'a', 'w', 'active', 1, 'v1', ?, NULL, ?)",
                [(self.plan_id, f"att-{i}", ts, json.dumps({"last_activity": ts})) for i in range(5)],
            )
            db.execute(
                "INSERT INTO resources(resource_id, host_id, kind, status, created_at) VALUES (?, ?, 'external', 'active', ?)",
                ("ext-parity-1", host_id, ts),
            )
            db.execute(
                "INSERT INTO resource_uses(use_id, resource_id, plan_id, attempt_id, scope, status, created_at) "
                "VALUES ('use-parity-1', 'ext-parity-1', ?, 'att-0', 'external', 'active', ?)",
                (self.plan_id, ts),
            )

        self.f.store.write(seed)

        # Healthy attempt-only page succeeds with exact counts.
        page1 = self.f.store.read(lambda db: plans.read_coordination_page(db, self.plan_id, None, 2))
        self.assertEqual([item.kind for item in page1.items], ["attempt", "attempt"])
        self.assertEqual(page1.total_counts["reservations"], 1)

        # Inconsistent owned-resource retirement metadata (retired without redirect) MUST raise 'held'
        # even on an attempt-only coordination page!
        self.f.store.write(
            lambda db: db.execute("UPDATE resources SET status = 'retired' WHERE resource_id = 'ext-parity-1'")
        )
        with self.assertRaises(DomainError) as held_ctx:
            self.f.store.read(lambda db: plans.read_coordination_page(db, self.plan_id, None, 2))
        self.assertEqual(held_ctx.exception.code, "held")

        # Restore owned resource, then add a malformed orphan declaration -> MUST raise 'invalid'
        # even on an attempt-only coordination page!
        def seed_malformed_orphan(db: sqlite3.Connection) -> None:
            db.execute("UPDATE resources SET status = 'active' WHERE resource_id = 'ext-parity-1'")
            db.execute(
                "INSERT INTO resources(resource_id, host_id, kind, status, created_at) "
                "VALUES ('orphan-res-1', ?, 'external', 'active', ?)",
                (host_id, ts),
            )
            db.execute(
                "INSERT INTO absent_host_work(absent_work_id, host_id, resource_id, scope, declared_identity, status, created_at, anchor_use_id, producer_id) "
                "VALUES ('aw-1', ?, 'orphan-res-1', 'external', 'worker-old', 'unresolved', ?, 'orphan-use-1', 'missing-producer')",
                (host_id, ts),
            )
            db.execute(
                "INSERT INTO absent_host_work_members(absent_work_id, resource_id, scope) "
                "VALUES ('aw-1', 'orphan-res-1', 'external')"
            )
            db.execute(
                "INSERT INTO resource_uses(use_id, resource_id, plan_id, attempt_id, absent_work_id, scope, status, created_at) "
                "VALUES ('orphan-use-1', 'orphan-res-1', NULL, NULL, 'aw-1', 'external', 'unresolved', ?)",
                (ts,),
            )

        self.f.store.write(seed_malformed_orphan)
        with self.assertRaises(DomainError) as inv_ctx:
            self.f.store.read(lambda db: plans.read_coordination_page(db, self.plan_id, None, 2))
        self.assertEqual(inv_ctx.exception.code, "invalid")

        # When a plan HAS verifier reservation groups (2 physical uses collapsing into 1 anchor),
        # even an attempt-only page preserves the exact anchor count (not physical row count).
        with make_service() as fx:
            p_ver = fx.create(
                steps=(step("a", review_required=True), step("b")),
                creation_id="verifier-group-parity",
            )
            pid_v = p_ver.current_metadata.plan_id
            ws_rid = fx.register(workspace("/synthetic/verifier-parity", 401), p_ver)
            ext_rid = fx.register(
                ResourceClaim("synthetic-host", "external", None, None, None, False, None, "ver-ext-1"),
                p_ver,
            )
            ver_ctx = context(ws_rid, external_ids=(ext_rid,))
            a_v = fx.assign(p_ver, "a")
            s_v = fx.start(p_ver, a_v)
            fx.submit(p_ver, s_v, checkpoint())
            fx.service.execute(
                fx.command(
                    "reserve_verification",
                    {
                        "step_id": "a",
                        "verifier": "verifier-1",
                        "context": ver_ctx,
                        "handoff_from": None,
                        "stopped_reason": None,
                    },
                    receipt=p_ver,
                )
            )
            # Add another attempt so page limit=1 is attempt-only.
            fx.assign(p_ver, "b")
            expected_v_counts = fx.store.read(
                lambda db: dict(plans._aggregates(db, plans._load_plan(db, pid_v)).counts)
            )
            # 2 physical rows belonging to one 2-member verifier group collapse into 1 public anchor!
            phys_count = fx.store.read(
                lambda db: db.execute("SELECT COUNT(*) FROM resource_uses WHERE plan_id = ?", (pid_v,)).fetchone()[0]
            )
            self.assertEqual(phys_count, 2)
            self.assertEqual(expected_v_counts["reservations"], 1)
            v_page1 = fx.store.read(lambda db: plans.read_coordination_page(db, pid_v, None, 1))
            self.assertEqual([i.kind for i in v_page1.items], ["attempt"])
            self.assertEqual(v_page1.total_counts, expected_v_counts)

    # ------------------------------------------------------------------
    # 7. Pre- and post-ANALYZE SQLite EXPLAIN QUERY PLAN guarantees
    # ------------------------------------------------------------------
    def test_covering_index_and_tail_event_eqp_before_and_after_analyze(self):
        ts = "2026-10-06T12:00:01+00:00"
        pad = "A" * 4000

        # Seed multiple plans so ANALYZE reflects realistic multi-plan selectivity.
        other_plan = self.f.create(creation_id="eqp-other-plan").current_metadata.plan_id

        def populate(db: sqlite3.Connection) -> None:
            for target_pid in (self.plan_id, other_plan):
                db.executemany(
                    "INSERT INTO attempts(plan_id, attempt_id, step_id, assignee, state, version, "
                    "definition_version, started_at, stopped_at, payload) VALUES (?, ?, 'a', 'w', 'accepted', 2, 'v1', ?, ?, ?)",
                    [(target_pid, f"h-{i}", ts, ts, json.dumps({"p": pad})) for i in range(300)],
                )
                db.executemany(
                    "INSERT INTO attempts(plan_id, attempt_id, step_id, assignee, state, version, "
                    "definition_version, started_at, stopped_at, payload) VALUES (?, ?, 'b', 'w', 'active', 1, 'v1', ?, NULL, ?)",
                    [(target_pid, f"l-{i}", ts, json.dumps({"last_activity": ts, "p": pad})) for i in range(10)],
                )
                db.executemany(
                    "INSERT INTO events(plan_id, plan_revision, kind, actor, published_at, payload) "
                    "VALUES (?, 1, 'report_activity', 'w', ?, '{}')",
                    [(target_pid, ts)] * 500,
                )

        self.f.store.write(populate)

        def check_eqp(db: sqlite3.Connection, phase: str) -> None:
            fence_sql = (
                f"SELECT COUNT(*), COALESCE(MAX(rowid), 0), COALESCE(SUM(version), 0), "
                f"COALESCE(SUM(length(payload)), 0), COALESCE(SUM(state IN ({plans._LIVE_SQL})), 0), "
                "COALESCE(SUM(started_at IS NOT NULL), 0) FROM attempts WHERE plan_id = ?"
            )
            fence_plan = "\n".join(_eqp_lines(db, fence_sql, (self.plan_id,)))
            self.assertIn("COVERING INDEX idx_attempts_fence_cover", fence_plan, f"{phase}: {fence_plan}")

            facts_sql = "SELECT COUNT(*), COALESCE(SUM(started_at IS NOT NULL), 0) FROM attempts WHERE plan_id = ?"
            facts_plan = "\n".join(_eqp_lines(db, facts_sql, (self.plan_id,)))
            self.assertIn("COVERING INDEX idx_attempts_fence_cover", facts_plan, f"{phase}: {facts_plan}")

            live_sql = f"SELECT 1 FROM attempts WHERE plan_id = ? AND state IN ({plans._LIVE_SQL})"
            live_plan = "\n".join(_eqp_lines(db, live_sql, (self.plan_id,)))
            self.assertIn("idx_attempts_live_plan", live_plan, f"{phase}: {live_plan}")

            step_hist_sql = "SELECT attempt_id, state FROM attempts WHERE plan_id = ? AND step_id = ?"
            step_hist_plan = "\n".join(_eqp_lines(db, step_hist_sql, (self.plan_id, "a")))
            self.assertIn("idx_attempts_step_history", step_hist_plan, f"{phase}: {step_hist_plan}")

            tail_sql = (
                "SELECT sequence, payload FROM events WHERE plan_id = ? "
                "ORDER BY sequence DESC LIMIT 251"
            )
            tail_plan = "\n".join(_eqp_lines(db, tail_sql, (self.plan_id,)))
            self.assertIn("idx_events_plan", tail_plan, f"{phase}: {tail_plan}")
            self.assertNotIn("TEMP B-TREE", tail_plan, f"{phase}: {tail_plan}")

            before_sql = (
                "SELECT sequence, payload FROM events WHERE plan_id = ? AND sequence < ? "
                "ORDER BY sequence DESC LIMIT 251"
            )
            before_plan = "\n".join(_eqp_lines(db, before_sql, (self.plan_id, 250)))
            self.assertIn("idx_events_plan", before_plan, f"{phase}: {before_plan}")
            self.assertNotIn("TEMP B-TREE", before_plan, f"{phase}: {before_plan}")

            count_plan = "\n".join(
                _eqp_lines(db, "SELECT COUNT(*) FROM events WHERE plan_id = ?", (self.plan_id,))
            )
            self.assertIn("COVERING INDEX idx_events_plan", count_plan, f"{phase}: {count_plan}")

            rev_plan = "\n".join(
                _eqp_lines(
                    db,
                    "SELECT sequence, payload FROM events WHERE plan_id = ? AND kind = 'revise_plan' "
                    "ORDER BY sequence DESC LIMIT 1",
                    (self.plan_id,),
                )
            )
            self.assertIn("idx_events_plan_kind_seq", rev_plan, f"{phase}: {rev_plan}")
            self.assertNotIn("TEMP B-TREE", rev_plan, f"{phase}: {rev_plan}")

        self.f.store.read(lambda db: check_eqp(db, "before ANALYZE"))
        self.f.store.write(lambda db: db.execute("ANALYZE"))
        self.f.store.read(lambda db: check_eqp(db, "after ANALYZE"))

    def test_upgrade_from_analyzed_base_db_uses_covering_index_immediately(self):
        # Reproduce Astra Round 1 Finding #2: analyzed base DB (24 plans x 2 assigned attempts each)
        # missing idx_attempts_fence_cover — both immediately after ANALYZE and after subsequent
        # table growth — reopening Store must create the index AND run ANALYZE "attempts" so all
        # indexes on attempts stay consistent and both fence aggregates pick idx_attempts_fence_cover.
        for with_growth in (False, True):
            with self.subTest(with_growth=with_growth), TemporaryDirectory() as tmp:
                db_path = Path(tmp) / "planning.sqlite"
                clock = FakeClock()
                plan_ids = []
                with make_service(Path(tmp), clock=clock) as fx:
                    for i in range(24):
                        rec = fx.create(creation_id=f"analyzed-upgrade-{with_growth}-{i}")
                        pid = rec.current_metadata.plan_id
                        plan_ids.append(pid)

                    def seed_assigned(db: sqlite3.Connection) -> None:
                        rows = [
                            (pid, f"att-{pid}-{k}", "a", "worker", "assigned", 1, "v1", None, None, "{}")
                            for pid in plan_ids
                            for k in range(2)
                        ]
                        db.executemany(
                            "INSERT INTO attempts(plan_id, attempt_id, step_id, assignee, state, version, "
                            "definition_version, started_at, stopped_at, payload) VALUES (?,?,?,?,?,?,?,?,?,?)",
                            rows,
                        )

                    fx.store.write(seed_assigned)

                # Simulate an analyzed pre-Build-33 v2 database missing idx_attempts_fence_cover.
                raw = sqlite3.connect(db_path)
                try:
                    raw.execute("DROP INDEX idx_attempts_fence_cover")
                    raw.execute("ANALYZE")
                    if with_growth:
                        growth_rows = [
                            (
                                pid, f"growth-{pid}-{k}", "a", "worker", "accepted", 2, "v1",
                                "2026-10-06T12:00:00+00:00", "2026-10-06T12:01:00+00:00", "{}",
                            )
                            for pid in plan_ids
                            for k in range(20)
                        ]
                        raw.executemany(
                            "INSERT INTO attempts(plan_id, attempt_id, step_id, assignee, state, version, "
                            "definition_version, started_at, stopped_at, payload) VALUES (?,?,?,?,?,?,?,?,?,?)",
                            growth_rows,
                        )
                    raw.commit()
                finally:
                    raw.close()

                expected_rows = 24 * (22 if with_growth else 2)
                target_pid = plan_ids[0]
                agg_sql = (
                    f"SELECT COUNT(*), COALESCE(MAX(rowid), 0), COALESCE(SUM(version), 0), "
                    f"COALESCE(SUM(length(payload)), 0), COALESCE(SUM(state IN ({plans._LIVE_SQL})), 0), "
                    "COALESCE(SUM(started_at IS NOT NULL), 0) FROM attempts WHERE plan_id = ?"
                )
                facts_sql = "SELECT COUNT(*), COALESCE(SUM(started_at IS NOT NULL), 0) FROM attempts WHERE plan_id = ?"
                live_sql = f"SELECT 1 FROM attempts WHERE plan_id = ? AND state IN ({plans._LIVE_SQL})"
                step_sql = "SELECT attempt_id, state FROM attempts WHERE plan_id = ? AND step_id = ?"

                with Store(db_path, clock, host_id="synthetic-host") as upgraded:
                    def verify_plans(db: sqlite3.Connection) -> None:
                        self.assertIn("COVERING INDEX idx_attempts_fence_cover", "\n".join(_eqp_lines(db, agg_sql, (target_pid,))))
                        self.assertIn("COVERING INDEX idx_attempts_fence_cover", "\n".join(_eqp_lines(db, facts_sql, (target_pid,))))
                        self.assertIn("idx_attempts_live_plan", "\n".join(_eqp_lines(db, live_sql, (target_pid,))))
                        self.assertIn("idx_attempts_step_history", "\n".join(_eqp_lines(db, step_sql, (target_pid, "a"))))
                        stat_rows = dict(
                            db.execute(
                                "SELECT idx, CAST(substr(stat, 1, instr(stat || ' ', ' ') - 1) AS INTEGER) "
                                "FROM sqlite_stat1 WHERE tbl = 'attempts' AND idx IS NOT NULL"
                            ).fetchall()
                        )
                        self.assertEqual(stat_rows["idx_attempts_fence_cover"], expected_rows)
                        self.assertEqual(stat_rows["idx_attempts_step_history"], expected_rows)
                        # Subsequent ensure_indexes() is a zero-DDL no-op.
                        self.assertEqual(schema.ensure_indexes(db), ())

                    upgraded.read(verify_plans)

                # Two steady-state reopens MUST execute zero CREATE INDEX / ANALYZE statements and
                # leave PRAGMA data_version untouched on an independent observer connection!
                observer = sqlite3.connect(db_path)
                try:
                    ver_before = observer.execute("PRAGMA data_version").fetchone()[0]
                    for _ in range(2):
                        traced: list[str] = []
                        probe = sqlite3.connect(db_path, isolation_level=None)
                        try:
                            probe.set_trace_callback(traced.append)
                            self.assertEqual(schema.ensure_indexes(probe), ())
                        finally:
                            probe.set_trace_callback(None)
                            probe.close()
                        self.assertFalse(
                            any(sql.lstrip().upper().startswith(("ANALYZE", "CREATE INDEX")) for sql in traced),
                            f"Unexpected DDL/ANALYZE on steady-state ensure_indexes: {traced}",
                        )
                        with Store(db_path, clock, host_id="synthetic-host") as reopened:
                            reopened.read(
                                lambda db: self.assertIn(
                                    "COVERING INDEX idx_attempts_fence_cover",
                                    "\n".join(_eqp_lines(db, agg_sql, (target_pid,))),
                                )
                            )
                        self.assertEqual(observer.execute("PRAGMA data_version").fetchone()[0], ver_before)
                finally:
                    observer.close()

        # Also verify a 1-plan analyzed fixture with empty attempts/resources/resource_uses executes
        # zero ANALYZE / CREATE INDEX and keeps PRAGMA data_version unchanged across 2 steady-state reopens.
        with TemporaryDirectory() as tmp_empty:
            db_path = Path(tmp_empty) / "planning.sqlite"
            clock = FakeClock()
            with make_service(Path(tmp_empty), clock=clock) as fx:
                fx.create(creation_id="analyzed-empty-tables-1")
                fx.store.write(lambda db: db.execute("ANALYZE"))

            observer = sqlite3.connect(db_path)
            try:
                ver_before = observer.execute("PRAGMA data_version").fetchone()[0]
                for _ in range(2):
                    traced_empty: list[str] = []
                    probe = sqlite3.connect(db_path, isolation_level=None)
                    try:
                        probe.set_trace_callback(traced_empty.append)
                        self.assertEqual(schema.ensure_indexes(probe), ())
                    finally:
                        probe.set_trace_callback(None)
                        probe.close()
                    self.assertFalse(
                        any(sql.lstrip().upper().startswith(("ANALYZE", "CREATE INDEX")) for sql in traced_empty),
                        f"Unexpected DDL/ANALYZE on empty-table steady-state ensure_indexes: {traced_empty}",
                    )
                    with Store(db_path, clock, host_id="synthetic-host"):
                        pass
                    self.assertEqual(observer.execute("PRAGMA data_version").fetchone()[0], ver_before)
            finally:
                observer.close()


if __name__ == "__main__":
    unittest.main()
