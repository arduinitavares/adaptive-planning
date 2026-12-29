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
                                         "measured_wall_seconds": {kind: union_seconds([(r["data"]["started_at"], r["data"]["ended_at"]) for r in efforts if r["data"].get("time_kind") == kind and r["data"]["source"] != "estimate"]) if any(r["data"].get("time_kind") == kind and r["data"]["source"] != "estimate" for r in efforts) else None for kind in ("active", "wait", "blocked")},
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
                        data["started_at"] = (base + timedelta(seconds=s_off, microseconds=rng.choice([0, 100000, 300000]))).isoformat()
                        data["ended_at"] = (base + timedelta(seconds=s_off + dur, microseconds=rng.choice([0, 200000, 600000]))).isoformat()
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


if __name__ == "__main__":
    unittest.main()
