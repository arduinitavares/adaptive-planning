"""Parity and linear-time anti-ReDoS regression tests for _caveman_ultra."""
from __future__ import annotations

import random
import re
from statistics import median
import time
import unittest

from adaptive_planning import dashboard, measurement_dashboard
from adaptive_planning.plan_tabs import TABS


_REF_STOP = {
    "the", "a", "an", "into", "with", "for", "from", "by", "to", "and", "of", "in",
    "on", "at", "is", "are", "be", "been", "this", "that", "its", "their", "current",
    "future", "optional", "authorized", "remaining", "work", "system", "initial",
}
_REF_PARENS = re.compile(r"\s*\([^)]*\)")
_REF_WITHOUT_ING = re.compile(r"\bwithout\s+(\w+)ing\b", re.IGNORECASE)
_REF_SUBS = tuple(
    (re.compile(pat, re.IGNORECASE), rep)
    for pat, rep in (
        (r"\bwithout\s+(\w+)ing\b", r"no-\1"),
        (r"\bwithout\b", "no"),
        (r"\barchitecture\b", "arch"),
        (r"\bconfiguration\b", "config"),
        (r"\bcomputer vision\b", "CV"),
        (r"\bcalibration\b", "calib"),
        (r"\bcontinuation\b", "cont"),
        (r"\bpersistence\b", "persist"),
        (r"\bacceptance\b", "accept"),
        (r"\bsynchronization\b", "sync"),
        (r"\binspection\b", "inspect"),
        (r"\bcontainer-specific\b", "container"),
        (r"\bzero-downtime\b", "0-downtime"),
    )
)


def _reference_caveman_ultra(text: str, max_words: int = 7) -> str:
    cleaned = _REF_PARENS.sub("", str(text).strip()).rstrip(".")
    for pat, rep in _REF_SUBS:
        cleaned = pat.sub(rep, cleaned)
    words = [w.strip(",;:") for w in cleaned.split()]
    kept: list[str] = []
    seen: set[str] = set()
    for word in words:
        lw = word.lower()
        if not word or lw in _REF_STOP:
            continue
        if lw in seen and len(lw) > 3:
            continue
        seen.add(lw)
        kept.append(word)
    if not kept:
        kept = words
    result = " ".join(kept[:max_words])
    return result + "…" if len(kept) > max_words else result


def _make_measurement_report(num_plans: int, title: str) -> dict:
    plans = []
    for i in range(num_plans):
        plans.append({
            "plan_id": f"plan-{i:03d}",
            "title": title,
            "status": "running",
            "case_kind": "operational",
            "lifecycle": {
                "accepted_steps": 3,
                "total_steps": 5,
                "accepted_with_linked_review": 2,
                "closed_attempt_elapsed_seconds": [12.0, 24.0],
                "trace": [
                    {
                        "sequence": i + 1,
                        "kind": "step_accepted",
                        "step_id": "s1",
                        "at": "2026-10-01T00:00:00+00:00",
                    }
                ],
            },
            "resources": {
                "input_tokens": {"known_sum": 1000, "coverage": "client_attested_complete"},
            },
            "versions": [{"model_id": "m1", "provider": "p1"}],
        })
    return {
        "measurement_schema": 1,
        "epoch": "e1",
        "canonical_store_sequence": 1,
        "plans": plans,
        "observations": [],
        "mcp_calls": {"count": 10},
    }


def _make_compact_index_page(num_plans: int, objective: str) -> dict:
    counts = {tab: 0 for tab in TABS}
    counts["open"] = num_plans
    return {
        "tab": "open",
        "plans": [
            {
                "plan_id": f"plan-{i:03d}",
                "objective": objective,
                "status": "running",
                "revision": 1,
                "published_at": "2026-10-01T00:00:00+00:00",
            }
            for i in range(num_plans)
        ],
        "counts": counts,
        "previous_cursor": None,
        "next_cursor": None,
    }


class CavemanLinearParityTests(unittest.TestCase):
    def test_edge_case_exact_parity_both_modules(self):
        edge_cases = [
            "",
            "   ",
            "\t\n\r\f\v\u00a0\u2003\u3000",
            "the a an into with for from by to and of in on at",
            "Implement zero-downtime architecture (with calibration) without breaking persistence.",
            "a   (b) c",
            "a   (b",
            "a (b (c) d)",
            "a (b (c) (d) e)",
            "((a))",
            "a  (x)  (y)",
            "a  (x)  (y",
            "   (x)",
            "()",
            ") (a) )",
            "a\t\n\r\f\v (x)",
            "a\u00a0\u2003\u3000 (x) b",
            "a\u00a0(unclosed",
            "a.... (b)",
            "a. (b)   ",
            "foo...",
            "foo...\nbar",
            "a...b...c",
            "without   running",
            "WITHOUT\tTesting",
            "without\n\r\f\v\u00a0breaking",
            "without ing",
            "without without running",
            "without without withouting",
            "without withouting",
            "without architectureing",
            "without a_b_ing",
            "without a-b-ing",
            "without running-fast",
            "without caféing",
            "wıthout runnıng",
            "wİthout runnİng",
            "without",
            "without!",
            "WITHOUT.",
            "xwithout running",
            "Architecture, Configuration; Computer Vision: Calibration & Continuation!",
            "computer  vision vs computer\tvision vs computer vision",
            "Persistence acceptance synchronization inspection container-specific zero-downtime",
            ",,, ;;; ::: ,foo; :bar, a,,b",
            "repeat repeat dup dup foo foo bar bar baz baz",
            "one two three four five six seven eight nine ten",
            12345,
            None,
        ]
        for case in edge_cases:
            for max_words in (1, 3, 5, 6, 7, 8, 12):
                expected = _reference_caveman_ultra(case, max_words)
                with self.subTest(case=case, max_words=max_words):
                    self.assertEqual(dashboard._caveman_ultra(case, max_words), expected)
                    self.assertEqual(measurement_dashboard._caveman_ultra(case, max_words), expected)
            if isinstance(case, str):
                expected_parens = _REF_PARENS.sub("", case)
                expected_without = _REF_WITHOUT_ING.sub(r"no-\1", case)
                self.assertEqual(dashboard._strip_caveman_parens(case), expected_parens)
                self.assertEqual(measurement_dashboard._strip_caveman_parens(case), expected_parens)
                self.assertEqual(dashboard._replace_without_ing(case), expected_without)
                self.assertEqual(measurement_dashboard._replace_without_ing(case), expected_without)

    def test_randomized_fuzz_exact_parity(self):
        rng = random.Random(20261229)
        tokens = [
            " ", "  ", "\t", "\n", "\r", "\f", "\v", "\u00a0", "\u2003", "\u3000",
            "(", ")", "()", "(a)", " (b (c) d)", " (unclosed", "((", "))",
            "without", "WITHOUT", "Without", "wıthout", "wİthout",
            "running", "RUNNING", "runnıng", "runnİng", "ing", "a_ing", "1ing",
            "withouting", "architectureing", "caféing",
            "architecture", "configuration", "computer vision", "computer  vision",
            "calibration", "continuation", "persistence", "acceptance",
            "synchronization", "inspection", "container-specific", "zero-downtime",
            ".", "...", ",", ";", ":", ",,", ";;", "::",
            "the", "a", "work", "system", "foo", "bar", "baz", "qux", "-", "!", "ſ",
        ]
        for i in range(3000):
            sample = "".join(rng.choices(tokens, k=rng.randint(0, 22)))
            max_words = rng.choice((1, 3, 5, 6, 7, 10))
            expected = _reference_caveman_ultra(sample, max_words)
            got_dash = dashboard._caveman_ultra(sample, max_words)
            got_meas = measurement_dashboard._caveman_ultra(sample, max_words)
            if got_dash != expected or got_meas != expected:
                self.fail(f"Parity mismatch at iteration {i}: sample={sample!r} max_words={max_words} "
                          f"expected={expected!r} dash={got_dash!r} meas={got_meas!r}")
            expected_parens = _REF_PARENS.sub("", sample)
            self.assertEqual(dashboard._strip_caveman_parens(sample), expected_parens)
            self.assertEqual(measurement_dashboard._strip_caveman_parens(sample), expected_parens)
            expected_without = _REF_WITHOUT_ING.sub(r"no-\1", sample)
            self.assertEqual(dashboard._replace_without_ing(sample), expected_without)
            self.assertEqual(measurement_dashboard._replace_without_ing(sample), expected_without)


class CavemanLinearPerformanceTests(unittest.TestCase):
    def test_adversarial_10k_inputs_stay_linear(self):
        adversarial = {
            "spaces": "a" + (" " * 9996) + "b",
            "unclosed_parens": "(" * 9998,
            "mixed_spaces_unclosed_parens": (" " * 4999) + ("(" * 4999),
            "dots": "a" + ("." * 9996) + "b",
            "punct": "a" + ("," * 9996) + "b",
            "without_spaces": "without" + (" " * 9990) + "x",
            "without_words": "without " + ("a" * 9990),
            "without_ing_prefix": "without " + ("ing" * 3330) + "x",
            "repeated_without": ("without " * 1249),
            "adjacent_parens": (" (x)" * 2499),
        }
        for mod_name, fn in (
            ("dashboard", dashboard._caveman_ultra),
            ("measurement_dashboard", measurement_dashboard._caveman_ultra),
        ):
            for name, payload in adversarial.items():
                with self.subTest(module=mod_name, case=name):
                    self.assertIsInstance(fn(payload), str)  # warm up
                    samples = []
                    for _ in range(5):
                        t0 = time.perf_counter()
                        fn(payload)
                        samples.append((time.perf_counter() - t0) * 1000.0)
                    elapsed_ms = median(samples)
                    self.assertLess(
                        elapsed_ms,
                        10.0,
                        f"{mod_name}._caveman_ultra({name}) median {elapsed_ms:.2f} ms (limit 10 ms)",
                    )

    def test_ssr_measurements_and_compact_index_do_not_stall(self):
        for label, title in (
            ("spaces", "Plan " + (" " * 9982) + "end"),
            ("unclosed_parens", "Plan " + ("(" * 9982) + "end"),
        ):
            report = _make_measurement_report(100, title)
            t0 = time.perf_counter()
            html_meas = measurement_dashboard.render_measurements(report, "operational")
            meas_ms = (time.perf_counter() - t0) * 1000.0
            with self.subTest(page="measurements", label=label):
                self.assertIn("caveman-plan-title", html_meas)
                self.assertLess(meas_ms, 2000.0, f"render_measurements({label}) took {meas_ms:.1f} ms")

            page = _make_compact_index_page(25, title)
            t0 = time.perf_counter()
            html_idx = dashboard.render_compact_plan_index(page)
            idx_ms = (time.perf_counter() - t0) * 1000.0
            with self.subTest(page="compact_index", label=label):
                self.assertIn("data-caveman=", html_idx)
                self.assertLess(idx_ms, 500.0, f"render_compact_plan_index({label}) took {idx_ms:.1f} ms")


if __name__ == "__main__":
    unittest.main()
