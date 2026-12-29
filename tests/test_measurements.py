"""Decisive tests for observation accounting, independent of the service runtime."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import os
import random
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from adaptive_planning.measurements import Ledger, METRICS, validate_observation, report, timestamp, union_seconds
from adaptive_planning.types import DomainError


def observation(key="r1", kind="context", data=None, **scope):
    return {**dict(source_record_id=key, epoch="epoch-test", plan_id="p1", kind=kind,
                observed_at="2026-10-18T00:00:00Z", step_id=None, attempt_id=None,
                checkpoint_sequence=None, data=data or {"case_kind": "operational"}), **scope}


class Measurements(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = Ledger(Path(self.tmp.name) / "measurements.sqlite")

    def record(self, value):
        validate_observation(value)
        return self.ledger.record(value, "orchestrator", "2026-10-18T00:01:00Z", {"code": "test"})

    def test_exact_replay_conflicting_reuse_and_restart(self):
        value = observation()
        first = self.record(value)
        self.assertFalse(first["replayed"])
        self.assertTrue(self.record(value)["replayed"])
        with self.assertRaises(DomainError) as raised:
            self.record(observation(data={"case_kind": "fixture"}))
        self.assertEqual(raised.exception.code, "conflict")
        reopened = Ledger(self.ledger.path)
        self.assertEqual(len(reopened.rows("epoch-test", "p1")), 1)

    def test_rejects_unknown_negative_nonfinite_and_cumulative_usage(self):
        for data in ({"metrics": {"input_tokens": -1}}, {"metrics": {"input_tokens": float("nan")}},
                     {"metrics": {"magic_cost": 3}}, {"metrics": {"input_tokens": 4}, "cumulative": True}):
            with self.subTest(data=data), self.assertRaises(DomainError):
                validate_observation(observation(kind="effort", data=data))

    def test_unknown_partial_complete_and_real_zero(self):
        cases = [{"plan_id": "p1", "status": "running", "created_at": "2026-10-17T00:00:00Z", "steps": []}]
        empty = report(cases, [], {})["plans"][0]
        self.assertIsNone(empty["resources"]["input_tokens"]["known_sum"])
        self.record(observation(kind="effort", data={"activity_kind": "implement", "corrective_rework": False,
                    "metrics": {"input_tokens": 10}, "source": "provider_receipt", "evidence": "receipt-1"}))
        partial = report(cases, self.ledger.rows("epoch-test", "p1"), {})["plans"][0]
        self.assertEqual(partial["resources"]["input_tokens"], {"known_sum": 10, "coverage": "partial"})
        self.record(observation("coverage1", "coverage", {"metrics": ["input_tokens", "human_seconds"],
                    "evidence": "all receipts for p1 reconciled"}))
        complete = report(cases, self.ledger.rows("epoch-test", "p1"), {})["plans"][0]
        self.assertEqual(complete["resources"]["human_seconds"], {"known_sum": 0, "coverage": "client_attested_complete"})

    def test_rework_is_subset_and_requires_cause(self):
        data = {"activity_kind": "debug", "corrective_rework": True, "cause_id": "defect-1",
                "metrics": {"worker_seconds": 20}, "source": "client_measured", "evidence": "span-1"}
        with self.assertRaises(DomainError):
            self.record(observation(kind="effort", data=data))
        self.record(observation("d1", "defect", {"defect_id": "defect-1", "stage": "caught", "status": "open",
                    "cause": "introduced by patch abc", "evidence": "regression test fails on abc"}))
        self.record(observation("u1", "effort", data))
        self.record(observation("u2", "effort", {**data, "corrective_rework": False, "cause_id": None}))
        case = {"plan_id": "p1", "status": "running", "created_at": "2026-10-17T00:00:00Z", "steps": []}
        result = report([case], self.ledger.rows("epoch-test", "p1"), {})["plans"][0]
        self.assertEqual(result["resources"]["worker_seconds"]["known_sum"], 40)
        self.assertEqual(result["rework"]["worker_seconds"]["known_sum"], 20)
        self.assertEqual(result["regressions"]["caught"], 1)

    def test_ordinary_effort_does_not_decode_history(self):
        self.record(observation("old"))
        for flag in (False, None):
            with self.subTest(flag=flag), patch("adaptive_planning.measurements.json.loads",
                                                side_effect=AssertionError("unrelated history")):
                self.record(observation(str(flag), "effort", {"activity_kind": "implement", "corrective_rework": flag,
                    "metrics": {"worker_seconds": 1}, "source": "client_measured", "evidence": "timing"}))

    def test_defect_lookup_keeps_scope_and_immutable_fields_across_interleaved_receipts(self):
        defect = {"defect_id": "d", "stage": "caught", "status": "open", "cause": "one", "evidence": "test"}
        self.record(observation("first", "defect", defect))
        self.record(observation("other", "defect", {**defect, "cause": "two"}, plan_id="p2"))
        self.record(observation("later", "defect", {**defect, "status": "resolved"}))
        self.record(observation("unrelated"))
        for change in ({"cause": "two"}, {"stage": "escaped"}):
            with self.subTest(change=change), self.assertRaises(DomainError) as error:
                self.record(observation("bad", "defect", {**defect, **change}))
            self.assertEqual(error.exception.code, "conflict")
        with self.assertRaises(DomainError) as error:
            self.record(observation("unlinked", "effort", {"activity_kind": "debug", "corrective_rework": True,
                "cause_id": "d", "metrics": {"worker_seconds": 3}, "source": "client_measured", "evidence": "time"},
                epoch="different"))
        self.assertEqual(error.exception.code, "invalid")

    def test_report_limit_is_checked_before_decoding_and_respects_plan_scope(self):
        for i, plan in enumerate(("p1", "p2", "p1")):
            self.record(observation(str(i), plan_id=plan))
        with patch("adaptive_planning.measurements.MAX_ROWS", 2):
            self.assertEqual([r["sequence"] for r in self.ledger.rows("epoch-test", "p1")], [1, 3])
            with patch("adaptive_planning.measurements.json.loads", side_effect=AssertionError("over limit")), \
                    self.assertRaises(DomainError) as error:
                self.ledger.rows("epoch-test")
            self.assertEqual(error.exception.code, "limit_exceeded")

    def test_overlapping_active_intervals_use_union(self):
        self.assertEqual(union_seconds([("2026-10-18T00:00:00Z", "2026-10-18T00:01:00Z"),
                                        ("2026-10-18T00:00:30Z", "2026-10-18T00:01:30Z")]), 90)

    def test_unclassified_usage_does_not_assert_zero_rework(self):
        self.record(observation(kind="effort", data={"activity_kind": "implement", "corrective_rework": None,
                    "metrics": {"input_tokens": 10}, "source": "client_measured", "evidence": "native usage; allocation to rework unknown"}))
        self.record(observation("coverage", "coverage", {"metrics": ["input_tokens"], "evidence": "all token deltas reconciled"}))
        case = {"plan_id": "p1", "status": "running", "created_at": "2026-10-17T00:00:00Z", "steps": []}
        result = report([case], self.ledger.rows("epoch-test", "p1"), {})["plans"][0]
        self.assertEqual(result["resources"]["input_tokens"]["known_sum"], 10)
        self.assertEqual(result["resources"]["input_tokens"]["coverage"], "client_attested_complete")
        self.assertIsNone(result["rework"]["input_tokens"]["known_sum"])
        self.assertEqual(result["rework"]["input_tokens"]["coverage"], "none")

    def test_partial_noncorrective_and_mixed_usage_cannot_establish_zero_rework(self):
        data = {"activity_kind": "implement", "corrective_rework": False,
                "metrics": {"worker_seconds": 10}, "source": "client_measured", "evidence": "observed normal work"}
        self.record(observation("ordinary", "effort", data))
        case = {"plan_id": "p1", "status": "running", "created_at": "2026-10-17T00:00:00Z", "steps": []}
        result = lambda: report([case], self.ledger.rows("epoch-test", "p1"), {})["plans"][0]
        self.assertIsNone(result()["rework"]["worker_seconds"]["known_sum"])
        self.record(observation("complete", "coverage", {"metrics": ["worker_seconds"], "evidence": "all measured work reconciled"}))
        self.assertEqual(result()["rework"]["worker_seconds"]["known_sum"], 0)
        self.record(observation("unknown", "effort", {**data, "corrective_rework": None}))
        self.record(observation("reconcile", "coverage", {"metrics": ["worker_seconds"], "evidence": "all usage reconciled; classification unknown"}))
        self.assertIsNone(result()["rework"]["worker_seconds"]["known_sum"])
        self.assertEqual(result()["resources"]["worker_seconds"]["known_sum"], 20)

    def test_case_classification_requires_plan_scope(self):
        with self.assertRaises(DomainError):
            self.record(observation("wrong-classification", "context", {"case_kind": "fixture"}, step_id="a"))

    def test_fixtures_and_unknown_are_not_operational(self):
        cases = [{"plan_id": "p1", "status": "running", "created_at": "2026-10-17T00:00:00Z", "steps": []}]
        self.assertEqual(report(cases, [], {})["cohort"]["operational_plans"], 0)
        self.record(observation(data={"case_kind": "fixture"}))
        self.assertEqual(report(cases, self.ledger.rows("epoch-test", "p1"), {})["cohort"]["fixture_plans"], 1)

    def test_estimates_are_visible_separately_from_measured_usage(self):
        self.record(observation(kind="effort", data={"activity_kind": "plan", "corrective_rework": False,
                    "metrics": {"input_tokens": 100}, "source": "estimate", "evidence": "estimated budget"}))
        case = {"plan_id": "p1", "status": "running", "created_at": "2026-10-17T00:00:00Z", "steps": []}
        result = report([case], self.ledger.rows("epoch-test", "p1"), {})["plans"][0]
        self.assertIsNone(result["resources"]["input_tokens"]["known_sum"])
        self.assertEqual(result["estimated_resources"]["input_tokens"], 100)

    def test_rejects_estimated_actual_billing_and_huge_integer(self):
        base = {"activity_kind": "plan", "corrective_rework": False, "metrics": {}, "source": "estimate", "evidence": "budget"}
        for data in ({**base, "billing_amount": 2, "currency": "USD", "billing_scope": "isolated"},
                     {**base, "metrics": {"input_tokens": 10 ** 400}}):
            with self.subTest(data=str(data)[:100]), self.assertRaises(DomainError):
                validate_observation(observation(kind="effort", data=data))

    def test_explicit_later_failure_does_not_hide_behind_acceptance(self):
        self.record(observation("failed", "outcome", {"status": "failed", "evidence": "post-acceptance replay fails"}, step_id="a"))
        case = {"plan_id": "p1", "status": "complete", "created_at": "2026-10-17T00:00:00Z",
                "steps": [{"step_id": "a", "state": "complete", "accepted_at": "2026-10-17T12:00:00Z"}]}
        self.assertEqual(report([case], self.ledger.rows("epoch-test", "p1"), {})["plans"][0]["outcomes"]["failed"], 1)

    def test_late_old_attempt_and_worker_failure_preserve_current_owner_verification(self):
        verified = observation("verified", "outcome", {"status": "verified", "independent": True,
                    "verifier": "reviewer", "result_version": "result-2", "evidence": "independent receipt"},
                    step_id="a", attempt_id="attempt-2", checkpoint_sequence=20, observed_at="2026-10-18T12:01:00Z")
        self.record(verified)
        case = {"plan_id": "p1", "status": "complete", "created_at": "2026-10-17T00:00:00Z",
                "steps": [{"step_id": "a", "state": "complete", "accepted_at": "2026-10-18T12:00:00Z",
                           "attempt_id": "attempt-2", "result_version": "result-2"}]}
        late = observation("late", "outcome", {"status": "failed", "evidence": "delayed attempt-1 receipt"},
                           step_id="a", attempt_id="attempt-1", observed_at="2026-10-18T09:00:00Z")
        self.record(late)
        result = report([case], self.ledger.rows("epoch-test", "p1"), {})["plans"][0]
        self.assertEqual(result["outcomes"]["verified"], 1)
        worker = {**late, "source_record_id": "worker-late", "attempt_id": "attempt-2", "observed_at": "2026-10-18T13:00:00Z"}
        self.ledger.record(worker, {"role": "attempt"}, "2026-10-18T13:01:00Z", {})
        result = report([case], self.ledger.rows("epoch-test", "p1"), {})["plans"][0]
        self.assertEqual(result["outcomes"]["verified"], 1)
        self.assertEqual(len(result["time"]["creation_to_accepted_seconds"]), 1)

    def test_wal_mode_sidecar_permissions_symlinks_and_close_reopen(self):
        self.record(observation("w1"))
        with self.ledger._connect() as db:
            mode = db.execute("PRAGMA journal_mode").fetchone()[0]
            sync = db.execute("PRAGMA synchronous").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")
        self.assertEqual(sync, 1)  # NORMAL = 1
        if os.name != "nt":
            for suffix in ("", "-wal", "-shm"):
                p = Path(str(self.ledger.path) + suffix)
                if p.exists():
                    self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        self.ledger.close()
        # Reopen after close works seamlessly
        self.assertEqual(len(self.ledger.rows("epoch-test", "p1")), 1)
        # Symlink sidecar is refused
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as td:
                db_path = Path(td) / "measurements.sqlite"
                target = Path(td) / "outside"
                Path(str(db_path) + suffix).symlink_to(target)
                with self.assertRaises(DomainError) as err:
                    Ledger(db_path)
                self.assertEqual(err.exception.code, "invalid")

    def test_calls_count_o1_stats_across_inserts_bulk_and_deletes(self):
        self.assertEqual(self.ledger.calls()["count"], 0)
        for i in range(5):
            self.ledger.call(f"tool-{i}", 1.5, "ok", "code1")
        res = self.ledger.calls(limit=3)
        self.assertEqual(res["count"], 5)
        self.assertEqual(len(res["recent"]), 3)
        self.assertEqual(res["recent"][0]["tool"], "tool-4")
        # Direct SQL delete keeps trigger-maintained counter exact
        with self.ledger._connect() as db:
            db.execute("DELETE FROM calls WHERE sequence IN (1, 2)")
        self.assertEqual(self.ledger.calls()["count"], 3)
        # Pre-existing legacy DB without call_stats initializes accurately on open
        with tempfile.TemporaryDirectory() as td:
            legacy = Path(td) / "legacy.sqlite"
            conn = sqlite3.connect(legacy)
            with conn:
                conn.execute("CREATE TABLE observations(sequence INTEGER PRIMARY KEY AUTOINCREMENT, epoch TEXT NOT NULL, plan_id TEXT NOT NULL, source_record_id TEXT NOT NULL, digest TEXT NOT NULL, payload TEXT NOT NULL, UNIQUE(epoch,source_record_id))")
                conn.execute("CREATE TABLE calls(sequence INTEGER PRIMARY KEY AUTOINCREMENT, observed_at TEXT NOT NULL, tool TEXT NOT NULL, duration_ms REAL NOT NULL, outcome TEXT NOT NULL, service_code TEXT NOT NULL)")
                conn.executemany("INSERT INTO calls(observed_at,tool,duration_ms,outcome,service_code) VALUES(?,?,?,?,?)",
                                 [("2026-10-18T00:00:00Z", "t", 1.0, "ok", "c") for _ in range(17)])
                conn.execute("PRAGMA user_version=1")
            conn.close()
            with Ledger(legacy) as opened:
                self.assertEqual(opened.calls()["count"], 17)
                opened.call("t2", 2.0, "ok", "c")
                self.assertEqual(opened.calls()["count"], 18)

    def test_rollup_rebuilds_cleanly_after_raw_sql_mutation_and_handles_tail_delta(self):
        case = {"plan_id": "p1", "status": "running", "created_at": "2026-10-17T00:00:00Z", "steps": []}
        self.record(observation("e1", "effort", {"activity_kind": "implement", "corrective_rework": False,
                    "metrics": {"input_tokens": 100}, "source": "provider_receipt", "evidence": "ev1"}))
        self.record(observation("e2", "effort", {"activity_kind": "implement", "corrective_rework": False,
                    "metrics": {"input_tokens": 250}, "source": "provider_receipt", "evidence": "ev2"}))
        rep1, _, _, _ = self.ledger.aggregate_report("epoch-test", [case], {"code": "t"}, plan_id="p1")
        self.assertEqual(rep1["plans"][0]["resources"]["input_tokens"]["known_sum"], 350)
        # Raw SQL delete trips dirty trigger and triggers clean rollup rebuild
        with self.ledger._connect() as db:
            db.execute("DELETE FROM observations WHERE source_record_id='e2'")
        rep2, _, _, _ = self.ledger.aggregate_report("epoch-test", [case], {"code": "t"}, plan_id="p1")
        self.assertEqual(rep2["plans"][0]["resources"]["input_tokens"]["known_sum"], 100)
        # Exercise in-snapshot tail delta folding directly (defects + intervals + metrics)
        self.record(observation("d1", "defect", {"defect_id": "df-1", "stage": "caught", "status": "open",
                    "cause": "c", "evidence": "e"}))
        self.record(observation("i1", "effort", {"activity_kind": "implement", "corrective_rework": False,
                    "started_at": "2026-10-18T00:00:00Z", "ended_at": "2026-10-18T00:01:00Z", "time_kind": "active",
                    "source": "client_measured", "evidence": "e"}))
        self.ledger.aggregate_report("epoch-test", [case], {"code": "t"}, plan_id="p1")
        self.record(observation("d2", "defect", {"defect_id": "df-1", "stage": "caught", "status": "resolved",
                    "cause": "c", "evidence": "e"}))
        self.record(observation("i2", "effort", {"activity_kind": "implement", "corrective_rework": False,
                    "started_at": "2026-10-18T00:00:30Z", "ended_at": "2026-10-18T00:01:30Z", "time_kind": "active",
                    "source": "client_measured", "evidence": "e"}))
        with self.ledger._read_connect() as db:
            by_plan = self.ledger._load_rollups_snapshot(db, "epoch-test", "p1")
            max_seq = db.execute("SELECT MAX(sequence) FROM observations").fetchone()[0]
            w_seq = db.execute("SELECT last_sequence FROM rollup_plan WHERE epoch='epoch-test' AND plan_id='p1'").fetchone()[0]
            self.ledger._fold_tail_in_snapshot(db, "epoch-test", "p1", w_seq, max_seq, by_plan)
        from adaptive_planning.measurements import _assemble_report
        folded = _assemble_report([case], by_plan, {"code": "t"})
        expected = report([case], self.ledger.rows("epoch-test", "p1"), {"code": "t"})
        self.assertEqual(folded, expected)

    def test_randomized_differential_parity_rollups_vs_reference_report(self):
        """Fuzz all observation kinds, coverage states, rework unknowns, intervals, defects, outcomes, and multi-epoch/plan interleaving."""
        def ref_union_seconds(intervals):
            points = sorted((timestamp(a), timestamp(b)) for a, b in intervals)
            total, end = 0.0, None
            for start, stop in points:
                if end is None or start > end:
                    total += (stop - start).total_seconds()
                elif stop > end:
                    total += (stop - end).total_seconds()
                end = max(end, stop) if end is not None else stop
            return total

        def reference_report(cases, observations, service_version):
            results = []
            by_plan = defaultdict(list)
            for obs in observations:
                by_plan[obs["plan_id"]].append(obs)
            for case in cases:
                rows = by_plan[case["plan_id"]]
                contexts = [r for r in rows if r["kind"] == "context"]
                classification = next((r["data"]["case_kind"] for r in reversed(contexts) if "case_kind" in r["data"]), "unknown")
                efforts = [r for r in rows if r["kind"] == "effort"]
                covered = {}
                for r in rows:
                    if r["kind"] == "coverage":
                        for name in r["data"]["metrics"]:
                            covered[name] = r["sequence"]
                def quantities(rework=False):
                    result = {}
                    for name in METRICS:
                        items = [r for r in efforts if name in r["data"].get("metrics", {}) and r["data"]["source"] != "estimate"]
                        complete = name in covered and all(r["sequence"] < covered[name] for r in items)
                        if rework:
                            complete = complete and all(r["data"]["corrective_rework"] is not None for r in items)
                            items = [r for r in items if r["data"]["corrective_rework"] is not None]
                        chosen = [r for r in items if not rework or r["data"]["corrective_rework"]]
                        known = sum(r["data"]["metrics"][name] for r in chosen) if items or complete else None
                        if rework and known == 0 and not complete:
                            known = None
                        result[name] = {"known_sum": known, "coverage": "client_attested_complete" if complete else "partial" if items else "none"}
                    return result
                defects = {}
                outcomes = defaultdict(list)
                for r in rows:
                    if r["kind"] == "defect":
                        defects[r["data"]["defect_id"]] = r["data"]
                    elif r["kind"] == "outcome":
                        outcomes[r["step_id"]].append(r)
                counts = dict(verified=0, accepted_without_attestation=0, failed=0, blocked=0, unresolved=0)
                elapsed = []
                for step in case["steps"]:
                    eligible = []
                    for row in outcomes.get(step["step_id"], ()):
                        data = row["data"]
                        if step.get("attempt_id") and row["attempt_id"] is not None and row["attempt_id"] != step["attempt_id"]:
                            continue
                        if step["state"] == "complete":
                            prov = row.get("provenance", {})
                            role = prov.get("role") if isinstance(prov, dict) else prov
                            if role != "orchestrator":
                                continue
                            if data["status"] == "verified":
                                if data["result_version"] != step.get("result_version"):
                                    continue
                            elif step.get("accepted_at") and timestamp(row["observed_at"]) < timestamp(step["accepted_at"]):
                                continue
                            elif data.get("result_version") is not None and data["result_version"] != step.get("result_version"):
                                continue
                        elif data["status"] == "verified":
                            continue
                        eligible.append(row)
                    att = max(eligible, key=lambda r: (timestamp(r["observed_at"]), r["sequence"]), default=None)
                    valid = att and att["data"]["status"] == "verified" and step["state"] == "complete" and att["data"].get("result_version") == step.get("result_version")
                    explicit = att and att["data"]["status"] != "verified" and (not step.get("accepted_at") or timestamp(att["observed_at"]) >= timestamp(step["accepted_at"]))
                    status = "verified" if valid else att["data"]["status"] if explicit else "accepted_without_attestation" if step["state"] == "complete" else "blocked" if step["state"] == "blocked" else "unresolved"
                    counts[status] += 1
                    if valid and step.get("accepted_at"):
                        elapsed.append({"step_id": step["step_id"], "seconds": max(0, (timestamp(step["accepted_at"]) - timestamp(case["created_at"])).total_seconds())})
                money = {}
                for r in efforts:
                    d = r["data"]
                    for field in ("billing_amount", "estimated_amount"):
                        if field in d:
                            key = f'{field}:{d["currency"]}:{d["billing_scope"]}'
                            bucket = money.setdefault(key, {"known_sum": 0, "rework_known_sum": 0, "coverage": "partial"})
                            bucket["known_sum"] += d[field]
                            if d["corrective_rework"]:
                                bucket["rework_known_sum"] += d[field]
                regression_complete = "regressions" in covered and all(r["sequence"] < covered["regressions"] for r in rows if r["kind"] == "defect")
                results.append({"plan_id": case["plan_id"], "title": case.get("title", ""), "status": case["status"], "case_kind": classification,
                                "versions": [{"attempt_id": r["attempt_id"], "observed_at": r["observed_at"], **r["data"]} for r in contexts],
                                "outcomes": {**counts, "denominator_steps": len(case["steps"]), "verification_basis": "canonical acceptance plus client independent-verification attestation"},
                                "regressions": {"caught": sum(d["stage"] == "caught" for d in defects.values()) if defects or regression_complete else None,
                                                "escaped": sum(d["stage"] == "escaped" for d in defects.values()) if defects or regression_complete else None,
                                                "open": sum(d["status"] == "open" for d in defects.values()) if defects or regression_complete else None,
                                                "coverage": "client_attested_complete" if regression_complete else "partial" if defects else "none"},
                                "resources": quantities(), "rework": quantities(True), "money": money or None,
                                "estimated_resources": {name: sum(r["data"]["metrics"][name] for r in efforts if r["data"]["source"] == "estimate" and name in r["data"].get("metrics", {})) for name in METRICS if any(r["data"]["source"] == "estimate" and name in r["data"].get("metrics", {}) for r in efforts)} or None,
                                "time": {"creation_to_accepted_seconds": elapsed, "censored_steps": len(case["steps"]) - counts["verified"],
                                         "measured_wall_seconds": {kind: ref_union_seconds([(r["data"]["started_at"], r["data"]["ended_at"]) for r in efforts if r["data"].get("time_kind") == kind and r["data"]["source"] != "estimate"]) if any(r["data"].get("time_kind") == kind and r["data"]["source"] != "estimate" for r in efforts) else None for kind in ("active", "wait", "blocked")},
                                         "coverage": "reported intervals only; different time categories may overlap"},
                                "observation_count": len(rows)})
            return {"measurement_schema": 1, "service_version": service_version, "plans": results,
                    "cohort": {"total_plans": len(results), **{f"{kind}_plans": sum(r["case_kind"] == kind for r in results) for kind in ("operational", "fixture", "unknown")}},
                    "limitations": ["Missing is unknown. Partial sums are lower bounds.", "Client versions and independent verification are attestations, not server detection.",
                                    "Compare operational cases with matching scope and versions; observational comparisons do not prove causation.",
                                    "Token subsets overlap their totals; person-seconds and elapsed seconds are distinct."]}

        rng = random.Random(20261229)
        base = datetime(2026, 10, 18, 0, 0, 0, tzinfo=timezone.utc)
        epochs = ("epoch-alpha", "epoch-beta")
        plan_ids = ("p0", "p1", "p2", "p3", "p_empty")
        cases = [
            {
                "plan_id": pid, "title": f"Plan {pid}", "status": "running",
                "created_at": (base - timedelta(hours=1)).isoformat(),
                "steps": [
                    {"step_id": "s1", "state": "complete", "attempt_id": "att-1", "result_version": "rv-1",
                     "accepted_at": (base + timedelta(minutes=10)).isoformat()},
                    {"step_id": "s2", "state": "complete", "attempt_id": "att-2", "result_version": "rv-2",
                     "accepted_at": (base + timedelta(minutes=20)).isoformat()},
                    {"step_id": "s3", "state": "blocked", "attempt_id": "att-3", "result_version": None, "accepted_at": None},
                    {"step_id": "s4", "state": "pending", "attempt_id": None, "result_version": None, "accepted_at": None},
                ],
            }
            for pid in plan_ids
        ]
        known_defects: dict[tuple[str, str], dict[str, tuple[str, str]]] = defaultdict(dict)
        counter = 0
        # 6 incremental rounds with interleaved single-plan and overview rollup reads!
        for round_idx in range(6):
            for _ in range(45):
                counter += 1
                ep = rng.choice(epochs)
                pid = rng.choice(plan_ids[:-1])  # keep p_empty empty
                ts = (base + timedelta(minutes=rng.randint(0, 30), microseconds=rng.choice([0, 250000, 500000]))).isoformat()
                kind = rng.choices(["effort", "context", "defect", "coverage", "outcome"], weights=[55, 12, 12, 10, 11])[0]
                step_id = attempt_id = cp_seq = None
                prov = {"role": "orchestrator"}
                if kind == "context":
                    data = {}
                    if rng.random() < 0.7:
                        data["case_kind"] = rng.choice(["operational", "fixture", "unknown"])
                    if rng.random() < 0.6 or not data:
                        data["model_id"] = rng.choice(["m-a", "m-b"])
                    if rng.random() < 0.4:
                        data["workflow_version"] = f"wf-{round_idx}"
                    if "case_kind" not in data and rng.random() < 0.4:
                        attempt_id = rng.choice(["att-1", "att-2"])
                elif kind == "defect":
                    existing = known_defects[(ep, pid)]
                    if existing and rng.random() < 0.5:
                        did = rng.choice(list(existing))
                        stage, cause = existing[did]
                    else:
                        did = f"def-{len(existing)}"
                        stage = rng.choice(["caught", "escaped"])
                        cause = f"cause-{did}"
                        existing[did] = (stage, cause)
                    data = {"defect_id": did, "stage": stage, "status": rng.choice(["open", "resolved"]),
                            "cause": cause, "evidence": f"ev-{counter}"}
                elif kind == "coverage":
                    chosen_m = rng.sample(list(METRICS) + ["regressions"], k=rng.randint(1, 4))
                    data = {"metrics": chosen_m, "evidence": f"cov-{counter}"}
                elif kind == "outcome":
                    step_id = rng.choice(["s1", "s2", "s3", "s4"])
                    status = rng.choice(["verified", "failed", "blocked", "unresolved"])
                    if status == "verified":
                        attempt_id = rng.choice(["att-1", "att-2", "att-old"])
                        cp_seq = rng.randint(1, 5)
                        data = {"status": "verified", "independent": True, "verifier": "v-ext",
                                "result_version": rng.choice(["rv-1", "rv-2", "rv-old"]), "evidence": f"out-{counter}"}
                    else:
                        attempt_id = rng.choice([None, "att-1", "att-2", "att-3", "att-old"])
                        data = {"status": status, "evidence": f"out-{counter}"}
                        if rng.random() < 0.5:
                            data["result_version"] = rng.choice(["rv-1", "rv-2", "rv-old"])
                    prov = rng.choice([{"role": "orchestrator"}, {"role": "attempt"}, "orchestrator"])
                else:  # effort
                    existing = known_defects[(ep, pid)]
                    rw = rng.choice([False, None, True]) if existing else rng.choice([False, None])
                    source = rng.choice(["provider_receipt", "client_measured", "estimate"])
                    data = {"activity_kind": rng.choice(["plan", "implement", "verify", "review", "debug", "recover"]),
                            "corrective_rework": rw, "source": source, "evidence": f"eff-{counter}"}
                    if rw:
                        data["cause_id"] = rng.choice(list(existing))
                    metrics = {}
                    for m in rng.sample(METRICS, k=rng.randint(0, 4)):
                        if m.endswith("tokens") or m == "tool_calls":
                            metrics[m] = rng.choice([0, 1, 10, 500])
                        else:
                            metrics[m] = rng.choice([0, 0.0, 1.5, 12.25, 30])
                    if "cached_input_tokens" in metrics and "input_tokens" in metrics:
                        metrics["cached_input_tokens"] = min(metrics["cached_input_tokens"], metrics["input_tokens"])
                    if "reasoning_tokens" in metrics and "output_tokens" in metrics:
                        metrics["reasoning_tokens"] = min(metrics["reasoning_tokens"], metrics["output_tokens"])
                    if metrics:
                        data["metrics"] = metrics
                    if rng.random() < 0.45:
                        s_off = rng.randint(0, 120)
                        dur = rng.choice([0, 5, 15, 45])
                        data["started_at"] = (base + timedelta(seconds=s_off, microseconds=rng.choice([0, 250000, 500000]))).isoformat()
                        data["ended_at"] = (base + timedelta(seconds=s_off + dur, microseconds=rng.choice([0, 250000, 750000]))).isoformat()
                        if timestamp(data["ended_at"]) < timestamp(data["started_at"]):
                            data["ended_at"] = data["started_at"]
                        data["time_kind"] = rng.choice(["active", "wait", "blocked"])
                    if rng.random() < 0.35:
                        if source == "provider_receipt" and rng.random() < 0.6:
                            data["billing_amount"] = rng.choice([0, 1, 2.5])
                        else:
                            data["estimated_amount"] = rng.choice([0, 0.5, 4])
                        data["currency"] = rng.choice(["USD", "EUR"])
                        data["billing_scope"] = rng.choice(["isolated", "shared"])
                    if not metrics and "time_kind" not in data and "billing_amount" not in data and "estimated_amount" not in data:
                        data["metrics"] = {"worker_seconds": 1}

                obs = observation(f"fuzz-{counter}", kind, data, epoch=ep, plan_id=pid,
                                  observed_at=ts, step_id=step_id, attempt_id=attempt_id, checkpoint_sequence=cp_seq)
                self.ledger.record(obs, prov, ts, {"code": "fuzz"})

            # Compare single-plan rollup AND overview rollup AND report() against reference_report!
            ver = {"code": "fuzz"}
            for ep in epochs:
                # Single-plan first on a subset (tests mixed per-plan then overview catch-up!)
                for c in (cases[round_idx % len(cases)], cases[-1]):
                    raw_rows = self.ledger.rows(ep, c["plan_id"])
                    ref = reference_report([c], raw_rows, ver)
                    fast = report([c], raw_rows, ver)
                    rolled, page, nxt, _ = self.ledger.aggregate_report(ep, [c], ver, plan_id=c["plan_id"], after=0, limit=7)
                    self.assertEqual(fast, ref)
                    self.assertEqual(rolled, ref)
                    self.assertEqual(json.dumps(rolled, sort_keys=True), json.dumps(ref, sort_keys=True))
                    self.assertEqual(page, raw_rows[:7])
                    self.assertEqual(nxt, raw_rows[6]["sequence"] if len(raw_rows) > 7 else None)

                # Full overview across all plans in epoch
                all_rows = self.ledger.rows(ep)
                ref_all = reference_report(cases, all_rows, ver)
                fast_all = report(cases, all_rows, ver)
                rolled_all, page_all, nxt_all, _ = self.ledger.aggregate_report(ep, cases, ver, plan_id=None, after=0, limit=13)
                self.assertEqual(fast_all, ref_all)
                self.assertEqual(rolled_all, ref_all)
                self.assertEqual(json.dumps(rolled_all, sort_keys=True), json.dumps(ref_all, sort_keys=True))
                self.assertEqual(page_all, all_rows[:13])
                self.assertEqual(nxt_all, all_rows[12]["sequence"] if len(all_rows) > 13 else None)
                if nxt_all is not None:
                    _, page2, _, _ = self.ledger.aggregate_report(ep, cases, ver, plan_id=None, after=nxt_all, limit=13)
                    self.assertEqual(page2, all_rows[13:26])

    def test_hardlinked_sidecars_refused_without_modifying_target(self):
        for suffix in ("-shm", "-wal", "-journal"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as td:
                db_path = Path(td) / "measurements.sqlite"
                unrelated = Path(td) / "unrelated.txt"
                original_bytes = b"do-not-overwrite-27-bytes!!"
                unrelated.write_bytes(original_bytes)
                if os.name != "nt":
                    os.chmod(unrelated, 0o644)
                os.link(unrelated, Path(str(db_path) + suffix))
                with self.assertRaises(DomainError) as err:
                    Ledger(db_path)
                self.assertEqual(err.exception.code, "invalid")
                self.assertEqual(unrelated.read_bytes(), original_bytes)
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(unrelated.stat().st_mode), 0o644)
        # Permission enforcement failure fails closed instead of silently ignoring OSError
        if os.name != "nt":
            with tempfile.TemporaryDirectory() as td:
                db_path = Path(td) / "measurements.sqlite"
                db_path.write_bytes(b"")
                os.chmod(db_path, 0o644)
                with patch("adaptive_planning.measurements.os.chmod", side_effect=PermissionError("denied")):
                    with self.assertRaises(DomainError) as err:
                        Ledger(db_path)
                    self.assertEqual(err.exception.code, "invalid")

    def test_pooled_reader_open_does_not_cancel_active_writer_posix_locks(self):
        import subprocess
        import sys
        import threading
        import time

        self.assertEqual(self.record(observation("init")), {"sequence": 1, "replayed": False})
        # Ensure _read_pool is empty so _read_connect() must open a brand-new connection
        # while Process A holds an active BEGIN IMMEDIATE write transaction.
        self.assertEqual(self.ledger._read_pool, [])

        in_tx = threading.Event()
        release_tx = threading.Event()
        proc_a_result = []
        proc_a_error = []

        def pause_before_commit():
            in_tx.set()
            release_tx.wait(timeout=10.0)
            return 1

        with self.ledger._connect() as db:
            db.create_function("test_pause_before_commit", 0, pause_before_commit)
            db.execute(
                "CREATE TEMP TRIGGER pause_after_obs_insert AFTER INSERT ON observations "
                "WHEN NEW.source_record_id = 'proc-a-2' BEGIN SELECT test_pause_before_commit(); END"
            )

        def run_proc_a():
            try:
                proc_a_result.append(self.record(observation("proc-a-2")))
            except BaseException as exc:
                proc_a_error.append(exc)

        writer_thread = threading.Thread(target=run_proc_a)
        writer_thread.start()
        self.assertTrue(in_tx.wait(timeout=3.0))

        # Open a fresh pooled reader in Process A while Process A holds WAL_WRITE_LOCK.
        with self.ledger._read_connect() as rdb:
            self.assertEqual(rdb.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 1)

        # Launch an independent Process B attempting to record concurrently on the same DB.
        child_code = (
            "import json, sys\n"
            "from adaptive_planning.measurements import Ledger\n"
            "obs = {'source_record_id': 'proc-b-3', 'epoch': 'epoch-test', 'plan_id': 'p1', "
            "'kind': 'context', 'observed_at': '2026-10-18T00:00:00Z', 'step_id': None, "
            "'attempt_id': None, 'checkpoint_sequence': None, 'data': {'case_kind': 'operational'}}\n"
            "with Ledger(sys.argv[1]) as led:\n"
            "    res = led.record(obs, 'orchestrator', '2026-10-18T00:01:00Z', {'code': 'b'})\n"
            "print(json.dumps(res))\n"
        )
        proc_b = subprocess.Popen(
            [sys.executable, "-B", "-c", child_code, str(self.ledger.path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            # While Process A holds the write lock, Process B MUST remain blocked
            # (never committing a duplicate sequence=2).
            time.sleep(0.25)
            self.assertIsNone(
                proc_b.poll(),
                f"Process B bypassed Process A's active SQLite lock: out={proc_b.stdout.read() if proc_b.poll() is not None else ''}",
            )
            release_tx.set()
            writer_thread.join(timeout=5.0)
            stdout, stderr = proc_b.communicate(timeout=10.0)
        finally:
            release_tx.set()
            writer_thread.join(timeout=5.0)
            if proc_b.poll() is None:
                proc_b.kill()
                proc_b.wait()

        self.assertEqual(proc_a_error, [])
        self.assertEqual(proc_a_result, [{"sequence": 2, "replayed": False}])
        self.assertEqual(proc_b.returncode, 0, stderr)
        self.assertEqual(json.loads(stdout), {"sequence": 3, "replayed": False})
        with Ledger(self.ledger.path) as reopened:
            rows = reopened.rows("epoch-test", "p1")
            self.assertEqual([r["source_record_id"] for r in rows], ["init", "proc-a-2", "proc-b-3"])
            self.assertEqual([r["sequence"] for r in rows], [1, 2, 3])

    def test_outcome_non_string_result_version_and_large_after_pagination(self):
        case = {"plan_id": "p1", "status": "complete", "created_at": "2026-10-17T00:00:00Z",
                "steps": [{"step_id": "a", "state": "complete", "attempt_id": "att-1",
                           "result_version": "rv-1", "accepted_at": "2026-10-17T12:00:00Z"}]}
        self.record(observation(
            "out-dict-rv", "outcome",
            {"status": "failed", "result_version": {"rev": 12}, "evidence": "dict rv"},
            step_id="a", observed_at="2026-10-18T00:00:00Z",
        ))
        self.record(observation(
            "out-int-rv", "outcome",
            {"status": "blocked", "result_version": 42, "evidence": "int rv"},
            step_id="a", observed_at="2026-10-18T01:00:00Z",
        ))
        expected = report([case], self.ledger.rows("epoch-test", "p1"), {"code": "t"})
        single, page_s, nxt_s, _ = self.ledger.aggregate_report("epoch-test", [case], {"code": "t"}, plan_id="p1")
        overview, page_o, nxt_o, _ = self.ledger.aggregate_report("epoch-test", [case], {"code": "t"}, plan_id=None)
        self.assertEqual(single, expected)
        self.assertEqual(overview, expected)
        self.assertEqual(len(page_s), 2)
        self.assertIsNone(nxt_s)
        self.assertEqual(len(page_o), 2)
        self.assertIsNone(nxt_o)
        # after >= 2**63 returns an empty page instead of raising OverflowError
        for huge_after in ((1 << 63) - 1, 1 << 63, 10 ** 30):
            _, huge_page, huge_next, _ = self.ledger.aggregate_report(
                "epoch-test", [case], {"code": "t"}, plan_id="p1", after=huge_after, limit=10
            )
            self.assertEqual(huge_page, [])
            self.assertIsNone(huge_next)

    def test_duplicate_defect_json_keys_and_old_epoch_malformed_json(self):
        # 1. Duplicate JSON keys in stored defect payload must follow Python json.loads (last key wins)
        dup_payload = (
            '{"source_record_id":"dup1","epoch":"epoch-test","plan_id":"p1","kind":"defect",'
            '"observed_at":"2026-10-18T00:00:00Z","step_id":null,"attempt_id":null,"checkpoint_sequence":null,'
            '"data":{"defect_id":"ghost","defect_id":"real","cause":"ignored","cause":"actual",'
            '"stage":"escaped","stage":"caught","status":"open","evidence":"ev"},'
            '"provenance":"orchestrator","recorded_at":"2026-10-18T00:01:00Z","service_version":{"code":"t"}}'
        )
        with self.ledger._connect() as db:
            db.execute(
                "INSERT INTO observations(epoch,plan_id,source_record_id,digest,payload) VALUES('epoch-test','p1','dup1','d',?)",
                (dup_payload,),
            )
        # Rework linking the shadowed first key "ghost" must be rejected
        with self.assertRaises(DomainError) as err:
            self.record(observation("rw-ghost", "effort", {
                "activity_kind": "debug", "corrective_rework": True, "cause_id": "ghost",
                "metrics": {"worker_seconds": 5}, "source": "client_measured", "evidence": "e",
            }))
        self.assertEqual(err.exception.code, "invalid")
        # Rework linking the Python-visible last key "real" must succeed
        self.record(observation("rw-real", "effort", {
            "activity_kind": "debug", "corrective_rework": True, "cause_id": "real",
            "metrics": {"worker_seconds": 5}, "source": "client_measured", "evidence": "e",
        }))
        # Attempting to mutate "real"'s actual cause ("actual" -> "ignored") or stage ("caught" -> "escaped") conflicts
        for bad_change in ({"cause": "ignored", "stage": "caught"}, {"cause": "actual", "stage": "escaped"}):
            with self.subTest(bad_change=bad_change), self.assertRaises(DomainError) as err:
                self.record(observation("mut-bad", "defect", {
                    "defect_id": "real", "status": "resolved", "evidence": "e", **bad_change,
                }))
            self.assertEqual(err.exception.code, "conflict")
        # Keeping actual cause and stage succeeds
        self.record(observation("mut-ok", "defect", {
            "defect_id": "real", "cause": "actual", "stage": "caught", "status": "resolved", "evidence": "e",
        }))

        # 2. Pre-existing schema-1 DB with malformed JSON in an older epoch opens and serves current epoch cleanly
        with tempfile.TemporaryDirectory() as td:
            legacy = Path(td) / "legacy.sqlite"
            conn = sqlite3.connect(legacy)
            with conn:
                conn.execute("CREATE TABLE observations(sequence INTEGER PRIMARY KEY AUTOINCREMENT, epoch TEXT NOT NULL, plan_id TEXT NOT NULL, source_record_id TEXT NOT NULL, digest TEXT NOT NULL, payload TEXT NOT NULL, UNIQUE(epoch,source_record_id))")
                conn.execute("CREATE TABLE calls(sequence INTEGER PRIMARY KEY AUTOINCREMENT, observed_at TEXT NOT NULL, tool TEXT NOT NULL, duration_ms REAL NOT NULL, outcome TEXT NOT NULL, service_code TEXT NOT NULL)")
                conn.execute("INSERT INTO observations(epoch,plan_id,source_record_id,digest,payload) VALUES('old-epoch','p1','corrupt','x','{not valid json')")
                conn.execute("PRAGMA user_version=1")
            conn.close()
            with Ledger(legacy) as opened:
                opened.record(
                    observation("d-cur", "defect", {"defect_id": "d1", "stage": "caught", "status": "open", "cause": "c", "evidence": "e"}, epoch="cur-epoch"),
                    "orchestrator", "2026-10-18T00:01:00Z", {"code": "t"},
                )
                opened.record(
                    observation("rw-cur", "effort", {"activity_kind": "debug", "corrective_rework": True, "cause_id": "d1",
                                "metrics": {"worker_seconds": 3}, "source": "client_measured", "evidence": "e"}, epoch="cur-epoch"),
                    "orchestrator", "2026-10-18T00:01:00Z", {"code": "t"},
                )
                case = {"plan_id": "p1", "status": "running", "created_at": "2026-10-17T00:00:00Z", "steps": []}
                rep, _, _, _ = opened.aggregate_report("cur-epoch", [case], {"code": "t"}, plan_id="p1")
                self.assertEqual(rep["plans"][0]["rework"]["worker_seconds"]["known_sum"], 3)

    def test_dirty_snapshot_fallback_excludes_deleted_intervals(self):
        case = {"plan_id": "p1", "status": "running", "created_at": "2026-10-17T00:00:00Z", "steps": []}
        self.record(observation("i10", "effort", {
            "activity_kind": "implement", "corrective_rework": False,
            "started_at": "2026-10-18T00:00:00Z", "ended_at": "2026-10-18T00:00:10Z",
            "time_kind": "active", "source": "client_measured", "evidence": "10s",
        }))
        self.record(observation("i5", "effort", {
            "activity_kind": "implement", "corrective_rework": False,
            "started_at": "2026-10-18T00:01:00Z", "ended_at": "2026-10-18T00:01:05Z",
            "time_kind": "active", "source": "client_measured", "evidence": "5s",
        }))
        rep1, _, _, _ = self.ledger.aggregate_report("epoch-test", [case], {"code": "t"}, plan_id="p1")
        self.assertEqual(rep1["plans"][0]["time"]["measured_wall_seconds"]["active"], 15.0)
        # Simulate a deletion happening right between _catch_up and the read snapshot!
        real_catch_up = self.ledger._catch_up
        def catch_up_then_delete(epoch, plan_id=None):
            real_catch_up(epoch, plan_id)
            with self.ledger._connect() as db:
                db.execute("DELETE FROM observations WHERE source_record_id='i10'")
        # Force dirty=1 first so attempt 0 enters _catch_up, then deletes i10 before attempt 1 reads!
        with self.ledger._connect() as db:
            db.execute("UPDATE rollup_state SET dirty=1 WHERE id=1")
        with patch.object(self.ledger, "_catch_up", side_effect=catch_up_then_delete):
            rep2, _, _, _ = self.ledger.aggregate_report("epoch-test", [case], {"code": "t"}, plan_id="p1")
        self.assertEqual(rep2["plans"][0]["time"]["measured_wall_seconds"]["active"], 5.0)

    def test_sql_replace_and_historical_insert_keep_rollups_and_call_stats_exact(self):
        case = {"plan_id": "p1", "status": "running", "created_at": "2026-10-17T00:00:00Z", "steps": []}
        self.record(observation("r1", "effort", {"activity_kind": "implement", "corrective_rework": False,
                    "metrics": {"input_tokens": 100}, "source": "provider_receipt", "evidence": "e1"}))
        self.record(observation("r2", "effort", {"activity_kind": "implement", "corrective_rework": False,
                    "metrics": {"input_tokens": 200}, "source": "provider_receipt", "evidence": "e2"}))
        self.ledger.call("t1", 1.0, "ok", "c")
        self.ledger.call("t2", 1.0, "ok", "c")
        rep0, _, _, _ = self.ledger.aggregate_report("epoch-test", [case], {"code": "t"}, plan_id="p1")
        self.assertEqual(rep0["plans"][0]["resources"]["input_tokens"]["known_sum"], 300)
        self.assertEqual(self.ledger.calls()["count"], 2)

        def make_payload(key, tokens):
            obs = observation(key, "effort", {"activity_kind": "implement", "corrective_rework": False,
                              "metrics": {"input_tokens": tokens}, "source": "provider_receipt", "evidence": "rep"})
            return json.dumps({**obs, "provenance": "orchestrator", "recorded_at": "2026-10-18T00:02:00Z", "service_version": {"code": "t"}})

        # 1. INSERT OR REPLACE via Ledger._connect() (recursive_triggers=ON) on UNIQUE(epoch, source_record_id) and calls PK
        with self.ledger._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO observations(epoch,plan_id,source_record_id,digest,payload) VALUES('epoch-test','p1','r1','d-rep1',?)",
                (make_payload("r1", 50),),
            )
            db.execute("INSERT OR REPLACE INTO calls(sequence,observed_at,tool,duration_ms,outcome,service_code) VALUES(1,'2026-10-18T00:02:00Z','t1-rep',2.0,'ok','c')")
        rep1, _, _, _ = self.ledger.aggregate_report("epoch-test", [case], {"code": "t"}, plan_id="p1")
        self.assertEqual(rep1["plans"][0]["resources"]["input_tokens"]["known_sum"], 250)
        self.assertEqual(self.ledger.calls()["count"], 2)

        # 2. External sqlite3.connect() with default recursive_triggers=OFF doing INSERT OR REPLACE and historical sequence insert
        ext = sqlite3.connect(self.ledger.path)
        try:
            self.assertEqual(ext.execute("PRAGMA recursive_triggers").fetchone()[0], 0)
            with ext:
                ext.execute(
                    "INSERT OR REPLACE INTO observations(epoch,plan_id,source_record_id,digest,payload) VALUES('epoch-test','p1','r2','d-rep2',?)",
                    (make_payload("r2", 75),),
                )
                # Explicit historical sequence insert (seq 1 was freed by earlier UNIQUE replace of r1)
                ext.execute(
                    "INSERT INTO observations(sequence,epoch,plan_id,source_record_id,digest,payload) VALUES(1,'epoch-test','p1','r-hist','d-hist',?)",
                    (make_payload("r-hist", 25),),
                )
                ext.execute("INSERT OR REPLACE INTO calls(sequence,observed_at,tool,duration_ms,outcome,service_code) VALUES(2,'2026-10-18T00:03:00Z','t2-rep',3.0,'ok','c')")
        finally:
            ext.close()

        rep2, _, _, _ = self.ledger.aggregate_report("epoch-test", [case], {"code": "t"}, plan_id="p1")
        expected = report([case], self.ledger.rows("epoch-test", "p1"), {"code": "t"})
        self.assertEqual(rep2, expected)
        self.assertEqual(rep2["plans"][0]["resources"]["input_tokens"]["known_sum"], 150)
        self.assertEqual(self.ledger.calls()["count"], 2)

    @unittest.skipUnless(hasattr(os, "fork"), "POSIX fork required")
    def test_fork_uncontended_no_warnings_and_contended_no_deadlock(self):
        import gc
        import threading
        import warnings
        from adaptive_planning import measurements as mod
        self.record(observation("parent-1"))
        self.ledger.rows("epoch-test", "p1")  # populate both writer and reader pool

        # Part A: Uncontended fork -> zero inherited SQLite connections and zero ResourceWarnings in child
        r_fd, w_fd = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(r_fd)
            code = 0
            try:
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always", ResourceWarning)
                    assert len(mod._FORK_ABANDONED) == 0, f"expected 0 abandoned conns, got {len(mod._FORK_ABANDONED)}"
                    rows = self.ledger.rows("epoch-test", "p1")
                    assert len(rows) == 1
                    self.ledger.record(observation("child-a"), "orchestrator", "2026-10-18T00:02:00Z", {"code": "c"})
                    self.ledger.close()
                    gc.collect()
                    assert not caught, [str(w.message) for w in caught]
                os.write(w_fd, b"ok")
            except BaseException as exc:
                os.write(w_fd, repr(exc).encode())
                code = 1
            finally:
                os.close(w_fd)
            os._exit(code)
        os.close(w_fd)
        payload = os.read(r_fd, 4096)
        os.close(r_fd)
        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 0, payload.decode(errors="replace"))
        self.assertEqual(payload, b"ok")
        self.assertEqual(len(self.ledger.rows("epoch-test", "p1")), 2)

        # Part B: Contended fork during a REAL active Ledger.record() transaction paused before commit
        # -> child must NOT deadlock, must emit 0 ResourceWarnings, must fence both reads and writes with
        # DomainError("unsupported"), and parent must commit cleanly and stay readable & writable afterward.
        held = threading.Event()
        release = threading.Event()
        parent_res = []
        parent_err = []

        def pause_active_record():
            held.set()
            release.wait(timeout=10.0)
            return 1

        with self.ledger._connect() as db:
            db.create_function("test_pause_fork_record", 0, pause_active_record)
            db.execute(
                "CREATE TEMP TRIGGER pause_on_fork_record AFTER INSERT ON observations "
                "WHEN NEW.source_record_id = 'parent-active-tx' BEGIN SELECT test_pause_fork_record(); END"
            )

        def active_writer():
            try:
                parent_res.append(self.record(observation("parent-active-tx")))
            except BaseException as exc:
                parent_err.append(exc)

        holder = threading.Thread(target=active_writer)
        holder.start()
        self.assertTrue(held.wait(timeout=3.0))
        r2, w2 = os.pipe()
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                pid2 = os.fork()
            if pid2 == 0:
                os.close(r2)
                try:
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter("always", ResourceWarning)
                        assert len(mod._FORK_ABANDONED) >= 1
                        for label, op in (
                            ("read", lambda: self.ledger.rows("epoch-test", "p1")),
                            ("write", lambda: self.ledger.record(
                                observation("child-fenced"), "orchestrator", "2026-10-18T00:03:00Z", {"code": "c"}
                            )),
                        ):
                            try:
                                op()
                                raise AssertionError(f"Expected DomainError('unsupported') on {label}")
                            except DomainError as exc:
                                assert exc.code == "unsupported", (label, exc.code)
                        self.ledger.close()
                        gc.collect()
                        assert not caught, [str(w.message) for w in caught]
                    os.write(w2, b"contended-fenced-ok")
                    os.close(w2)
                    os._exit(0)
                except BaseException as exc:
                    os.write(w2, repr(exc).encode())
                    os.close(w2)
                    os._exit(1)
        finally:
            release.set()
            holder.join(timeout=5.0)
        os.close(w2)
        payload2 = os.read(r2, 4096)
        os.close(r2)
        _, status2 = os.waitpid(pid2, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status2), 0, payload2.decode(errors="replace"))
        self.assertEqual(payload2, b"contended-fenced-ok")
        # Parent's active transaction committed cleanly and parent stays readable and writable
        self.assertEqual(parent_err, [])
        self.assertEqual(parent_res, [{"sequence": 3, "replayed": False}])
        self.assertEqual(self.record(observation("parent-after-fork")), {"sequence": 4, "replayed": False})
        self.assertEqual(
            [r["source_record_id"] for r in self.ledger.rows("epoch-test", "p1")],
            ["parent-1", "child-a", "parent-active-tx", "parent-after-fork"],
        )

        # Part C: Contended fork during an active rows() read -> active checked-out reader handle
        # is parked in _FORK_ABANDONED (zero ResourceWarnings) and child is fenced with DomainError("unsupported").
        in_read = threading.Event()
        release_read = threading.Event()
        read_res = []
        read_err = []
        paused_once = [False]

        def pause_in_rows():
            if not paused_once[0]:
                paused_once[0] = True
                in_read.set()
                release_read.wait(timeout=10.0)
            return 0

        # Ensure a pooled reader exists and attach progress handler to pause mid-rows()
        self.ledger.rows("epoch-test", "p1")
        self.assertTrue(self.ledger._read_pool)
        pooled_reader = self.ledger._read_pool[-1]
        pooled_reader.set_progress_handler(pause_in_rows, 1)

        def active_reader():
            try:
                read_res.append(self.ledger.rows("epoch-test", "p1"))
            except BaseException as exc:
                read_err.append(exc)

        reader_thread = threading.Thread(target=active_reader)
        reader_thread.start()
        self.assertTrue(in_read.wait(timeout=3.0))
        r3, w3 = os.pipe()
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                pid3 = os.fork()
            if pid3 == 0:
                os.close(r3)
                try:
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter("always", ResourceWarning)
                        assert len(mod._FORK_ABANDONED) >= 1, "active checked-out reader must be parked"
                        assert pooled_reader in mod._FORK_ABANDONED, "exact active reader conn must be parked"
                        for label, op in (
                            ("read", lambda: self.ledger.rows("epoch-test", "p1")),
                            ("write", lambda: self.ledger.record(
                                observation("child-reader-fenced"), "orchestrator", "2026-10-18T00:04:00Z", {"code": "c"}
                            )),
                        ):
                            try:
                                op()
                                raise AssertionError(f"Expected DomainError('unsupported') on {label}")
                            except DomainError as exc:
                                assert exc.code == "unsupported", (label, exc.code)
                        self.ledger.close()
                        gc.collect()
                        assert not caught, [str(w.message) for w in caught]
                    os.write(w3, b"reader-fenced-ok")
                    os.close(w3)
                    os._exit(0)
                except BaseException as exc:
                    os.write(w3, repr(exc).encode())
                    os.close(w3)
                    os._exit(1)
        finally:
            release_read.set()
            reader_thread.join(timeout=5.0)
            try:
                pooled_reader.set_progress_handler(None, 0)
            except sqlite3.ProgrammingError:
                pass
        os.close(w3)
        payload3 = os.read(r3, 4096)
        os.close(r3)
        _, status3 = os.waitpid(pid3, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status3), 0, payload3.decode(errors="replace"))
        self.assertEqual(payload3, b"reader-fenced-ok")
        self.assertEqual(read_err, [])
        self.assertEqual(len(read_res[0]), 4)


if __name__ == "__main__":
    unittest.main()
