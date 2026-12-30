"""Stdlib-only presentation of the read-only measurement report.

Canonical lifecycle values and receipt-covered quantities remain separate. This
module does not classify plans, infer telemetry, or modify the report.
"""
from __future__ import annotations

from datetime import datetime
from functools import lru_cache
import heapq
from html import escape
import json
import math
import re
from statistics import median
from urllib.parse import quote, quote_plus, urlencode


COHORTS = {"operational": "Operational", "fixture": "Fixtures", "unknown": "Unclassified", "all": "All plans"}
TRACE_LIMIT = 20
_INLINE_RAW_LIMIT = 64 * 1024
_INF = math.inf
_SAFE_BAR_TONES = frozenset(("teal", "green", "blue", "amber", "red", "muted"))
_SAFE_STATUSES = frozenset(("draft", "planning", "running", "executing", "blocked", "stopped", "complete", "archived", "unknown"))
_UNKNOWN_VERSION_VALUES = (
    "<dt>Workflow</dt><dd>Unknown</dd>"
    "<dt>Skill</dt><dd>Unknown</dd>"
    "<dt>Model</dt><dd>Unknown</dd>"
    "<dt>Provider</dt><dd>Unknown</dd>"
    "<dt>Effort</dt><dd>Unknown</dd>"
)

_CAVEMAN_STOP = frozenset({
    "the", "a", "an", "into", "with", "for", "from", "by", "to", "and", "of", "in",
    "on", "at", "is", "are", "be", "been", "this", "that", "its", "their", "current",
    "future", "optional", "authorized", "remaining", "work", "system", "initial",
})
_CAVEMAN_WITHOUT = re.compile(r"\bwithout\b", re.IGNORECASE)
_CAVEMAN_WS = re.compile(r"\s+")
_CAVEMAN_WORD = re.compile(r"\w+")
_CAVEMAN_ING_END = re.compile(r"ing\Z", re.IGNORECASE)
_CAVEMAN_SUB_PAIRS = (
    (r"without", "no"),
    (r"architecture", "arch"),
    (r"configuration", "config"),
    (r"computer vision", "CV"),
    (r"calibration", "calib"),
    (r"continuation", "cont"),
    (r"persistence", "persist"),
    (r"acceptance", "accept"),
    (r"synchronization", "sync"),
    (r"inspection", "inspect"),
    (r"container-specific", "container"),
    (r"zero-downtime", "0-downtime"),
)
_CAVEMAN_COMBINED_RE = re.compile(
    r"\b(?:" + "|".join(f"({pat})" for pat, _ in _CAVEMAN_SUB_PAIRS) + r")\b",
    re.IGNORECASE,
)
_CAVEMAN_COMBINED_REPS = ("", *(rep for _, rep in _CAVEMAN_SUB_PAIRS))
_CAVEMAN_CACHE_MAX_LEN = 1024


def _strip_caveman_parens(text: str) -> str:
    """Linear O(L) equivalent of re.sub(r'\\s*\\([^)]*\\)', '', text)."""
    open_idx = text.find("(")
    if open_idx == -1:
        return text
    close_idx = text.find(")", open_idx + 1)
    if close_idx == -1:
        return text
    parts: list[str] = []
    pos = 0
    while True:
        ws_start = open_idx
        while ws_start > pos and text[ws_start - 1].isspace():
            ws_start -= 1
        if ws_start > pos:
            parts.append(text[pos:ws_start])
        pos = close_idx + 1
        open_idx = text.find("(", pos)
        if open_idx == -1:
            break
        close_idx = text.find(")", open_idx + 1)
        if close_idx == -1:
            break
    if pos < len(text):
        parts.append(text[pos:])
    return "".join(parts)


def _replace_without_ing(text: str) -> str:
    """Linear O(L) equivalent of re.sub(r'\\bwithout\\s+(\\w+)ing\\b', r'no-\\1', text, flags=re.IGNORECASE)."""
    emit_pos = 0
    search_pos = 0
    parts: list[str] | None = None
    while True:
        match = _CAVEMAN_WITHOUT.search(text, search_pos)
        if match is None:
            if parts is None:
                return text
            parts.append(text[emit_pos:])
            return "".join(parts)
        ws_match = _CAVEMAN_WS.match(text, match.end())
        if ws_match is None:
            search_pos = match.end()
            continue
        word_match = _CAVEMAN_WORD.match(text, ws_match.end())
        if word_match is not None:
            word = word_match.group(0)
            if len(word) > 3 and _CAVEMAN_ING_END.match(word, len(word) - 3) is not None:
                if parts is None:
                    parts = []
                parts.append(text[emit_pos:match.start()])
                parts.append("no-")
                parts.append(word[:-3])
                emit_pos = word_match.end()
                search_pos = emit_pos
                continue
            search_pos = ws_match.end() if len(word) == 7 else word_match.end()
        else:
            search_pos = ws_match.end()


def _caveman_sub_match(match: re.Match[str]) -> str:
    return _CAVEMAN_COMBINED_REPS[match.lastindex]  # type: ignore[index]


def _caveman_tokens_uncached(text: str) -> tuple[str, ...]:
    cleaned = _strip_caveman_parens(text.strip()).rstrip(".")
    cleaned = _replace_without_ing(cleaned)
    cleaned = _CAVEMAN_COMBINED_RE.sub(_caveman_sub_match, cleaned)
    words = [w.strip(",;:") for w in cleaned.split()]
    kept: list[str] = []
    seen: set[str] = set()
    stop = _CAVEMAN_STOP
    for word in words:
        if not word:
            continue
        lw = word.lower()
        if lw in stop:
            continue
        if len(lw) > 3:
            if lw in seen:
                continue
            seen.add(lw)
        kept.append(word)
    return tuple(kept if kept else words)


@lru_cache(maxsize=2048)
def _caveman_tokens_cached(text: str) -> tuple[str, ...]:
    return _caveman_tokens_uncached(text)


@lru_cache(maxsize=2048)
def _caveman_ultra_cached(text: str, max_words: int) -> str:
    kept = _caveman_tokens_cached(text)
    result = " ".join(kept[:max_words])
    return result + "…" if len(kept) > max_words else result


def _caveman_ultra(text: str, max_words: int = 7) -> str:
    s = text if type(text) is str else str(text)
    if type(max_words) is int and len(s) <= _CAVEMAN_CACHE_MAX_LEN:
        return _caveman_ultra_cached(s, max_words)
    kept = _caveman_tokens_uncached(s)
    result = " ".join(kept[:max_words])
    return result + "…" if len(kept) > max_words else result


def _e(value) -> str:
    return escape(value if type(value) is str else str(value), quote=True)


def _get(value, *path):
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _number(value) -> str:
    if value is None:
        return "Unknown"
    return f"{value:,.0f}" if value == int(value) else f"{value:,.2f}"


def _duration(value) -> str:
    if value is None:
        return "Unknown"
    if value < 60:
        return f"{_number(value)} sec"
    if value < 3600:
        return f"{_number(round(value / 60, 1))} min"
    if value < 86400:
        return f"{_number(round(value / 3600, 1))} hr"
    return f"{_number(round(value / 86400, 1))} days"


def _svg_bar(ratio: float | None, tone: str = "teal", width: int = 200, height: int = 8) -> str:
    r = 0.0 if ratio is None or not math.isfinite(ratio) else max(0.0, min(1.0, float(ratio)))
    fill_w = max(4.0, round(width * r, 1)) if r > 0 else 0.0
    rx = height // 2
    if fill_w > 0:
        safe_tone = tone if tone in _SAFE_BAR_TONES else _e(tone)
        fill_rect = (
            f'<rect class="bar-fill bar-fill--{safe_tone}" x="0" y="0" '
            f'width="{fill_w:.1f}" height="{height}" rx="{rx}"></rect>'
        )
    else:
        fill_rect = ""
    return (f'<svg class="chart-bar" viewBox="0 0 {width} {height}" preserveAspectRatio="none" aria-hidden="true">'
            f'<rect class="bar-track" x="0" y="0" width="{width}" height="{height}" rx="{rx}"></rect>'
            f'{fill_rect}</svg>')


def _svg_donut(accepted: int | float | None, total: int | float | None, reviewed: int | float | None) -> str:
    acc_ratio = (float(accepted) / float(total)) if (accepted is not None and total) else 0.0
    rev_ratio = (float(reviewed) / float(accepted)) if (reviewed is not None and accepted) else 0.0
    acc_ratio = max(0.0, min(1.0, acc_ratio))
    rev_ratio = max(0.0, min(1.0, rev_ratio))
    c_outer = 2.0 * math.pi * 40.0
    c_inner = 2.0 * math.pi * 28.0
    dash_outer = f"{c_outer * acc_ratio:.1f} {c_outer:.1f}"
    dash_inner = f"{c_inner * rev_ratio:.1f} {c_inner:.1f}"
    pct_label = f"{acc_ratio:.0%}" if (accepted is not None and total) else "—"
    return (
        '<svg class="donut-svg" viewBox="0 0 100 100" width="96" height="96" aria-hidden="true">'
        '<circle class="donut-track" cx="50" cy="50" r="40"></circle>'
        f'<circle class="donut-ring donut-ring--outer" cx="50" cy="50" r="40" stroke-dasharray="{dash_outer}"></circle>'
        '<circle class="donut-track donut-track--inner" cx="50" cy="50" r="28"></circle>'
        f'<circle class="donut-ring donut-ring--inner" cx="50" cy="50" r="28" stroke-dasharray="{dash_inner}"></circle>'
        f'<text class="donut-text" x="50" y="54" text-anchor="middle">{_e(pct_label)}</text>'
        '</svg>'
    )


def _sum(plans, *path):
    values = [_get(plan, *path) for plan in plans]
    return sum(values) if values and all(value is not None for value in values) else None


def _quantity(plans, group, name):
    values = [_get(plan, group, name) or {} for plan in plans]
    known = [value["known_sum"] for value in values if value.get("known_sum") is not None]
    complete = bool(values) and all(value.get("coverage") == "client_attested_complete" for value in values)
    label = ("Client-attested complete" if complete else
             f"Lower bound · receipts in {len(known)} of {len(plans)} plans" if known else "No receipts")
    return sum(known) if known else None, label


def _defects(plans, name):
    values = [_get(plan, "regressions", name) for plan in plans]
    known = [value for value in values if value is not None]
    complete = bool(plans) and all(_get(plan, "regressions", "coverage") == "client_attested_complete" for plan in plans)
    note = ("Client-attested complete" if complete else
            f"Lower bound · {len(known)} of {len(plans)} plans with defect evidence" if known else "No defect receipts")
    return sum(known) if known else None, note


def _spans(plans, name):
    return [value for plan in plans for value in (_get(plan, "lifecycle", name) or [])
            if type(value) in (float, int) and math.isfinite(value) and value >= 0]


def _fast_median(values):
    ordered = sorted(values)
    n = len(ordered)
    mid = n >> 1
    if n & 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


class _CohortAggregate:
    __slots__ = (
        "count",
        "accepted_steps", "total_steps", "accepted_with_linked_review",
        "unresolved_review_bindings", "attempts", "event_count",
        "revisions", "active_holds", "invalidations",
        "cp_passed", "cp_failed", "cp_blocked",
        "reass_material", "reass_unchanged",
        "outcomes_verified",
        "cov_canonical", "cov_token", "cov_person", "cov_version",
        "with_wall", "with_est",
        "def_caught", "def_escaped",
        "rework_worker", "rework_human", "rework_reviewer",
        "res_worker", "res_input", "res_output", "res_tool_calls",
        "closed_spans", "acceptance_spans",
        "money_buckets",
        "plan_medians", "max_plan_median",
    )


def _format_quantity(vals: list, complete: bool, plan_count: int):
    known_count = len(vals)
    label = (
        "Client-attested complete" if complete else
        f"Lower bound · receipts in {known_count} of {plan_count} plans" if known_count else "No receipts"
    )
    return (sum(vals) if known_count else None), label


def _format_defect(vals: list, complete: bool, plan_count: int):
    known_count = len(vals)
    note = (
        "Client-attested complete" if complete else
        f"Lower bound · {known_count} of {plan_count} plans with defect evidence" if known_count else "No defect receipts"
    )
    return (sum(vals) if known_count else None), note


def _aggregate_cohort(plans) -> _CohortAggregate:
    """Single-pass cohort aggregation preserving exact _sum/_quantity/_defects/_spans/_money semantics."""
    agg = _CohortAggregate()
    count = len(plans)
    agg.count = count
    has_plans = count > 0

    acc_vals: list = []
    tot_vals: list = []
    rev_vals: list = []
    unres_vals: list = []
    att_vals: list = []
    ev_vals: list = []
    revis_vals: list = []
    hold_vals: list = []
    inv_vals: list = []
    cp_p_vals: list = []
    cp_f_vals: list = []
    cp_b_vals: list = []
    rm_vals: list = []
    ru_vals: list = []
    ver_vals: list = []

    acc_ok = tot_ok = rev_ok = unres_ok = att_ok = ev_ok = has_plans
    revis_ok = hold_ok = inv_ok = has_plans
    cp_p_ok = cp_f_ok = cp_b_ok = rm_ok = ru_ok = ver_ok = has_plans

    cov_canonical = cov_token = cov_person = cov_version = 0
    with_wall = with_est = 0

    reg_complete = has_plans
    caught_vals: list = []
    escaped_vals: list = []

    rw_w_vals: list = []
    rw_h_vals: list = []
    rw_r_vals: list = []
    rw_w_comp = rw_h_comp = rw_r_comp = has_plans

    rs_w_vals: list = []
    rs_i_vals: list = []
    rs_o_vals: list = []
    rs_t_vals: list = []
    rs_w_comp = rs_i_comp = rs_o_comp = rs_t_comp = has_plans

    closed_spans: list = []
    acceptance_spans: list = []
    money_buckets: dict = {}
    plan_medians: list[float | None] = []
    max_plan_median = 0.0
    closed_append = closed_spans.append
    acc_append = acceptance_spans.append
    med_append = plan_medians.append
    inf = _INF

    for plan in plans:
        lc = plan.get("lifecycle")
        if isinstance(lc, dict):
            if lc.get("source") == "canonical_records":
                cov_canonical += 1

            v = lc.get("accepted_steps")
            if v is None:
                acc_ok = False
            elif acc_ok:
                acc_vals.append(v)

            v = lc.get("total_steps")
            if v is None:
                tot_ok = False
            elif tot_ok:
                tot_vals.append(v)

            v = lc.get("accepted_with_linked_review")
            if v is None:
                rev_ok = False
            elif rev_ok:
                rev_vals.append(v)

            v = lc.get("unresolved_review_bindings")
            if v is None:
                unres_ok = False
            elif unres_ok:
                unres_vals.append(v)

            v = lc.get("attempts")
            if v is None:
                att_ok = False
            elif att_ok:
                att_vals.append(v)

            v = lc.get("event_count")
            if v is None:
                ev_ok = False
            elif ev_ok:
                ev_vals.append(v)

            v = lc.get("revisions")
            if v is None:
                revis_ok = False
            elif revis_ok:
                revis_vals.append(v)

            v = lc.get("active_holds")
            if v is None:
                hold_ok = False
            elif hold_ok:
                hold_vals.append(v)

            v = lc.get("invalidations")
            if v is None:
                inv_ok = False
            elif inv_ok:
                inv_vals.append(v)

            cps = lc.get("checkpoints")
            if isinstance(cps, dict):
                v = cps.get("passed")
                if v is None:
                    cp_p_ok = False
                elif cp_p_ok:
                    cp_p_vals.append(v)

                v = cps.get("failed")
                if v is None:
                    cp_f_ok = False
                elif cp_f_ok:
                    cp_f_vals.append(v)

                v = cps.get("blocked")
                if v is None:
                    cp_b_ok = False
                elif cp_b_ok:
                    cp_b_vals.append(v)
            else:
                cp_p_ok = cp_f_ok = cp_b_ok = False

            reass = lc.get("reassessments")
            if isinstance(reass, dict):
                v = reass.get("material")
                if v is None:
                    rm_ok = False
                elif rm_ok:
                    rm_vals.append(v)

                v = reass.get("unchanged")
                if v is None:
                    ru_ok = False
                elif ru_ok:
                    ru_vals.append(v)
            else:
                rm_ok = ru_ok = False

            raw_closed = lc.get("closed_attempt_elapsed_seconds")
            if raw_closed:
                med_val = _fast_median(raw_closed)
                med_append(med_val)
                if med_val > max_plan_median:
                    max_plan_median = med_val
                for val in raw_closed:
                    tv = type(val)
                    if tv is float:
                        if 0.0 <= val < inf:
                            closed_append(val)
                    elif tv is int and val >= 0:
                        closed_append(val)
            else:
                med_append(None)

            raw_acc = lc.get("acceptance_elapsed_seconds")
            if raw_acc:
                for val in raw_acc:
                    tv = type(val)
                    if tv is float:
                        if 0.0 <= val < inf:
                            acc_append(val)
                    elif tv is int and val >= 0:
                        acc_append(val)
        else:
            acc_ok = tot_ok = rev_ok = unres_ok = att_ok = ev_ok = False
            revis_ok = hold_ok = inv_ok = False
            cp_p_ok = cp_f_ok = cp_b_ok = rm_ok = ru_ok = False
            med_append(None)

        outcomes = plan.get("outcomes")
        if isinstance(outcomes, dict):
            v = outcomes.get("verified")
            if v is None:
                ver_ok = False
            elif ver_ok:
                ver_vals.append(v)
        else:
            ver_ok = False

        reg = plan.get("regressions")
        if isinstance(reg, dict):
            v = reg.get("caught")
            if v is not None:
                caught_vals.append(v)
            v = reg.get("escaped")
            if v is not None:
                escaped_vals.append(v)
            if reg.get("coverage") != "client_attested_complete":
                reg_complete = False
        else:
            reg_complete = False

        res = plan.get("resources")
        if isinstance(res, dict):
            entry = res.get("worker_seconds")
            if isinstance(entry, dict):
                ws_ks = entry.get("known_sum")
                if ws_ks is not None:
                    rs_w_vals.append(ws_ks)
                if entry.get("coverage") != "client_attested_complete":
                    rs_w_comp = False
            else:
                ws_ks = None
                rs_w_comp = False

            entry = res.get("input_tokens")
            if isinstance(entry, dict):
                it_ks = entry.get("known_sum")
                if it_ks is not None:
                    rs_i_vals.append(it_ks)
                if entry.get("coverage") != "client_attested_complete":
                    rs_i_comp = False
            else:
                it_ks = None
                rs_i_comp = False

            entry = res.get("output_tokens")
            if isinstance(entry, dict):
                ot_ks = entry.get("known_sum")
                if ot_ks is not None:
                    rs_o_vals.append(ot_ks)
                if entry.get("coverage") != "client_attested_complete":
                    rs_o_comp = False
            else:
                ot_ks = None
                rs_o_comp = False

            entry = res.get("tool_calls")
            if isinstance(entry, dict):
                tc_ks = entry.get("known_sum")
                if tc_ks is not None:
                    rs_t_vals.append(tc_ks)
                if entry.get("coverage") != "client_attested_complete":
                    rs_t_comp = False
            else:
                rs_t_comp = False

            if it_ks is not None or ot_ks is not None:
                cov_token += 1

            has_person = ws_ks is not None
            if not has_person:
                hs = res.get("human_seconds")
                if isinstance(hs, dict) and hs.get("known_sum") is not None:
                    has_person = True
                else:
                    rvs = res.get("reviewer_seconds")
                    if isinstance(rvs, dict) and rvs.get("known_sum") is not None:
                        has_person = True
            if has_person:
                cov_person += 1
        else:
            rs_w_comp = rs_i_comp = rs_o_comp = rs_t_comp = False

        rw = plan.get("rework")
        if isinstance(rw, dict):
            entry = rw.get("worker_seconds")
            if isinstance(entry, dict):
                ks = entry.get("known_sum")
                if ks is not None:
                    rw_w_vals.append(ks)
                if entry.get("coverage") != "client_attested_complete":
                    rw_w_comp = False
            else:
                rw_w_comp = False

            entry = rw.get("human_seconds")
            if isinstance(entry, dict):
                ks = entry.get("known_sum")
                if ks is not None:
                    rw_h_vals.append(ks)
                if entry.get("coverage") != "client_attested_complete":
                    rw_h_comp = False
            else:
                rw_h_comp = False

            entry = rw.get("reviewer_seconds")
            if isinstance(entry, dict):
                ks = entry.get("known_sum")
                if ks is not None:
                    rw_r_vals.append(ks)
                if entry.get("coverage") != "client_attested_complete":
                    rw_r_comp = False
            else:
                rw_r_comp = False
        else:
            rw_w_comp = rw_h_comp = rw_r_comp = False

        versions = plan.get("versions")
        if isinstance(versions, (list, tuple)):
            for row in versions:
                if isinstance(row, dict) and (
                    row.get("workflow_version") or row.get("skill_version") or row.get("model_id")
                ):
                    cov_version += 1
                    break

        time_d = plan.get("time")
        if isinstance(time_d, dict):
            wall = time_d.get("measured_wall_seconds")
            if isinstance(wall, dict) and any(val is not None for val in wall.values()):
                with_wall += 1

        if plan.get("estimated_resources"):
            with_est += 1

        money = plan.get("money")
        if isinstance(money, dict):
            for key, value in money.items():
                if isinstance(value, dict):
                    ks = value.get("known_sum")
                    if ks is not None:
                        money_buckets[key] = money_buckets.get(key, 0) + ks

    agg.accepted_steps = sum(acc_vals) if acc_ok else None
    agg.total_steps = sum(tot_vals) if tot_ok else None
    agg.accepted_with_linked_review = sum(rev_vals) if rev_ok else None
    agg.unresolved_review_bindings = sum(unres_vals) if unres_ok else None
    agg.attempts = sum(att_vals) if att_ok else None
    agg.event_count = sum(ev_vals) if ev_ok else None
    agg.revisions = sum(revis_vals) if revis_ok else None
    agg.active_holds = sum(hold_vals) if hold_ok else None
    agg.invalidations = sum(inv_vals) if inv_ok else None
    agg.cp_passed = sum(cp_p_vals) if cp_p_ok else None
    agg.cp_failed = sum(cp_f_vals) if cp_f_ok else None
    agg.cp_blocked = sum(cp_b_vals) if cp_b_ok else None
    agg.reass_material = sum(rm_vals) if rm_ok else None
    agg.reass_unchanged = sum(ru_vals) if ru_ok else None
    agg.outcomes_verified = sum(ver_vals) if ver_ok else None

    agg.cov_canonical = cov_canonical
    agg.cov_token = cov_token
    agg.cov_person = cov_person
    agg.cov_version = cov_version
    agg.with_wall = with_wall
    agg.with_est = with_est

    agg.def_caught = _format_defect(caught_vals, reg_complete, count)
    agg.def_escaped = _format_defect(escaped_vals, reg_complete, count)

    agg.rework_worker = _format_quantity(rw_w_vals, rw_w_comp, count)
    agg.rework_human = _format_quantity(rw_h_vals, rw_h_comp, count)
    agg.rework_reviewer = _format_quantity(rw_r_vals, rw_r_comp, count)
    agg.res_worker = _format_quantity(rs_w_vals, rs_w_comp, count)
    agg.res_input = _format_quantity(rs_i_vals, rs_i_comp, count)
    agg.res_output = _format_quantity(rs_o_vals, rs_o_comp, count)
    agg.res_tool_calls = _format_quantity(rs_t_vals, rs_t_comp, count)

    agg.closed_spans = closed_spans
    agg.acceptance_spans = acceptance_spans
    agg.money_buckets = money_buckets
    agg.plan_medians = plan_medians
    agg.max_plan_median = max_plan_median if max_plan_median > 0.0 else 1.0
    return agg


def _metric(label, value, note="", tone=""):
    is_unknown = str(value).startswith("Unknown")
    classes = " ".join(part for part in ("metric", tone, "unknown" if is_unknown else "") if part)
    return (f'<div class="{classes}"><dt>{_e(label)}</dt><dd><span>{_e(value)}</span>'
            + (f'<small>{_e(note)}</small>' if note else "") + '</dd></div>')


def _group(name, description, content, note, bar_ratio: float | None = None, bar_tone: str = "teal"):
    bar_html = _svg_bar(bar_ratio, bar_tone, 240, 6) if bar_ratio is not None else ""
    return (f'<section class="kpi-group" aria-label="{_e(name)}"><div class="group-heading">'
            f'<div class="group-title-row"><h3>{_e(name)}</h3></div>{bar_html}</div><div class="group-body">'
            f'<dl class="metrics">{content}</dl>'
            f'<details class="group-note-details"><summary>Rich description</summary>'
            f'<p class="group-desc">{_e(description)}</p>'
            f'<p class="group-note">{_e(note)}</p></details></div></section>')


def _time(value):
    if not value:
        return '<span class="muted">Unknown time</span>'
    try:
        label = datetime.fromisoformat(value.replace("Z", "+00:00")).strftime("%d %b %Y, %H:%M %Z")
    except (ValueError, AttributeError):
        label = str(value)
    return f'<time datetime="{_e(value)}">{_e(label)}</time>'


def _raw(value):
    return '<pre>' + escape(json.dumps(value, ensure_ascii=False, indent=2), quote=False) + '</pre>'


def _target(path, query):
    return path + ("?" + urlencode(query) if query else "")


def _coverage(plans, agg: _CohortAggregate | None = None):
    if agg is None:
        agg = _aggregate_cohort(plans)
    count = agg.count
    canonical = agg.cov_canonical
    token = agg.cov_token
    person = agg.cov_person
    version = agg.cov_version
    rows = (("Canonical lifecycle", canonical, "Automatic from persisted records"),
            ("Token receipts", token, f"{token} of {count} plans with token receipts"),
            ("Person time", person, "Measured receipts only"),
            ("Version context", version, "Client-reported workflow, skill or model"))
    items = []
    notes = []
    for label, value, note in rows:
        ratio = (value / count) if count else 0.0
        tone = "teal" if value > 0 else "muted"
        pct = f"{ratio:.0%}" if count else "0%"
        items.append(
            f'<li data-covered="{"true" if value > 0 else "false"}">'
            f'<div class="cov-row-top"><span>{label}</span><strong>{value}<span> / {count} ({pct})</span></strong></div>'
            + _svg_bar(ratio, tone, 240, 7) + '</li>'
        )
        notes.append(f"<li><strong>{label}:</strong> {_e(note)}</li>")
    return (f'<aside class="coverage" aria-labelledby="coverage-title">'
            '<div class="card-head-row"><h2 id="coverage-title">Evidence coverage</h2>'
            f'<span class="caveman-chip">{count} plans</span></div>'
            f'<ul>{"".join(items)}</ul>'
            '<details class="caveman-details"><summary>Rich description</summary>'
            '<p>Plans with evidence in this view</p>'
            f'<ul class="cov-notes-list">{"".join(notes)}</ul>'
            '<p class="coverage-note">A receipt can cover part of a plan. Missing data remains unknown.</p>'
            '</details></aside>')


def _overview(plans, cohort, agg: _CohortAggregate | None = None):
    if agg is None:
        agg = _aggregate_cohort(plans)
    accepted = agg.accepted_steps
    total = agg.total_steps
    reviewed = agg.accepted_with_linked_review
    progress = ""
    if not plans:
        name = "operational" if cohort == "operational" else COHORTS[cohort].lower()
        headline = f"No {name} plans in this report"
        caption = "Classification requires an explicit context receipt. Select another cohort to inspect its evidence."
        caveman_stat = f"0 {name} plans"
    elif accepted is None or total is None:
        headline = "Acceptance is unknown"
        caption = "Canonical lifecycle evidence is not available for every plan in this view."
        caveman_stat = "Acceptance unknown"
    else:
        headline = f"{_number(accepted)} of {_number(total)} steps accepted"
        caption = f"{_number(total - accepted)} steps remain unaccepted. Acceptance describes the recorded plan state."
        caveman_stat = f"{_number(accepted)} / {_number(total)} steps accepted"
        if total:
            progress = (f'<progress max="{total}" value="{accepted}" aria-label="Accepted steps">'
                        f'{accepted} of {total}</progress><p class="progress-caption">'
                        f'{accepted / total:.0%} accepted <span>{COHORTS[cohort]} cohort</span></p>')
    review_text = (f"{_number(reviewed)} of {_number(accepted)} accepted steps have a linked review"
                   if reviewed is not None and accepted is not None else "Linked review coverage is unknown")
    rev_short = (f"{_number(reviewed)} / {_number(accepted)} reviewed"
                 if reviewed is not None and accepted is not None else "Review unknown")
    rem_short = (f"{_number(total - accepted)} remaining"
                 if accepted is not None and total is not None else "—")
    unresolved = agg.unresolved_review_bindings
    unresolved_note = (f'<p>{_number(unresolved)} accepted results have unresolved review bindings.</p>'
                       if unresolved else "")
    donut = _svg_donut(accepted, total, reviewed)
    return (f'<section id="overview" class="overview" aria-labelledby="overview-title"><div class="acceptance">'
            '<div class="card-head-row"><h2 id="overview-title">Acceptance progress</h2>'
            f'<span class="caveman-chip">{_e(COHORTS[cohort])}</span></div>'
            '<div class="donut-layout">'
            + donut
            + '<div class="donut-stats">'
            f'<p class="acceptance-value">{_e(headline)}</p>'
            f'<div class="stat-pills">'
            f'<span class="stat-pill stat-pill--teal">● {_e(caveman_stat)}</span>'
            f'<span class="stat-pill stat-pill--blue">● {_e(rev_short)}</span>'
            f'<span class="stat-pill stat-pill--neutral">○ {_e(rem_short)}</span>'
            '</div>'
            + progress + '</div></div>'
            '<details class="caveman-details"><summary>Rich description</summary>'
            f'<p class="overview-description">{_e(caption)}</p>'
            f'<div class="review-evidence"><strong>{_e(review_text)}</strong>'
            '<p>Exact accepted result and recorded review binding. Cross-family independence is unknown unless separately attested.</p>'
            + unresolved_note + '</div></details></div>' + _coverage(plans, agg) + '</section>')


def _money(plans, agg: _CohortAggregate | None = None):
    buckets = agg.money_buckets if agg is not None else _aggregate_cohort(plans).money_buckets
    if not buckets:
        return '<p class="no-billing">No billing receipts. Cost is unknown.</p>'
    rows = []
    for key, value in sorted(buckets.items()):
        field, currency, scope = key.split(":", 2)
        label = "Billed" if field == "billing_amount" else "Estimate"
        rows.append(f'<li><span>{label} · {_e(currency)} · {_e(scope)}</span>'
                    f'<strong>{_e(_number(value))} {_e(currency)}</strong><small>Partial receipts</small></li>')
    return '<ul class="billing">' + "".join(rows) + '</ul>'


def _volume(plans, agg: _CohortAggregate | None = None):
    if agg is None:
        agg = _aggregate_cohort(plans)
    passed = agg.cp_passed
    failed = agg.cp_failed
    blocked = agg.cp_blocked
    checkpoints = sum((passed, failed, blocked)) if (passed is not None and failed is not None and blocked is not None) else None
    material = agg.reass_material
    unchanged = agg.reass_unchanged
    attempts = agg.attempts
    events = agg.event_count
    revisions = agg.revisions
    holds = agg.active_holds
    entries = ((attempts, "attempts", "teal"), (checkpoints, "checkpoints", "green"),
               (events, "events", "blue"), (revisions, "revisions", "amber"),
               (holds, "active holds", "red"))
    numeric_vals = [v for v, _, _ in entries if isinstance(v, (int, float)) and v > 0]
    max_val = max(numeric_vals) if numeric_vals else 1.0
    items = []
    for value, label, tone in entries:
        ratio = (float(value) / float(max_val)) if isinstance(value, (int, float)) and max_val else 0.0
        items.append(
            f'<li><div class="vol-item-top"><strong>{_number(value)} {_e(label)}</strong></div>'
            + _svg_bar(ratio, tone, 180, 6) + '</li>'
        )
    return ('<section class="canonical-volume" aria-label="Canonical activity volume">'
            '<div class="volume-header"><h2>Canonical activity volume</h2>'
            '<details class="caveman-details"><summary>Rich description</summary>'
            '<p>Automatic counts across all recorded history in this view.</p>'
            f'<p class="volume-footnote">{_number(material)} material and {_number(unchanged)} unchanged reassessments. '
            'Counts describe activity, not efficiency.</p></details></div>'
            f'<ul>{"".join(items)}</ul></section>')


def _kpis(plans, agg: _CohortAggregate | None = None):
    if agg is None:
        agg = _aggregate_cohort(plans)
    accepted = agg.accepted_steps
    total = agg.total_steps
    reviewed = agg.accepted_with_linked_review
    acc_ratio = (float(accepted) / float(total)) if (accepted is not None and total) else 0.0
    outcomes = (_metric("Accepted steps", f"{_number(accepted)} / {_number(total)}", "Canonical plan state", "positive")
                + _metric("With a linked review", f"{_number(reviewed)} / {_number(accepted)}", "Denominator: accepted steps")
                + _metric("Client verification attestations", _number(agg.outcomes_verified),
                          "Separate receipt evidence"))
    groups = [_group("Outcomes", "What reached acceptance?", outcomes,
                     "A distinct recorded reviewer does not establish model-family independence or production correctness.",
                     acc_ratio, "teal")]
    caught, caught_note = agg.def_caught
    escaped, escaped_note = agg.def_escaped
    inv = agg.invalidations
    regressions = (_metric("Result invalidations", _number(inv), "Canonical withdrawn results")
                   + _metric("Caught defects", _number(caught), caught_note)
                   + _metric("Escaped defects", _number(escaped), escaped_note))
    failed = agg.cp_failed
    blocked = agg.cp_blocked
    passed = agg.cp_passed
    chk_total = (passed or 0) + (failed or 0) + (blocked or 0)
    pass_ratio = (float(passed or 0) / float(chk_total)) if chk_total else 0.0
    groups.append(_group("Regressions", "What evidence identifies a defect?", regressions,
                         f"{_number(failed)} failed and {_number(blocked)} blocked checkpoints. These do not automatically count as defects or wasted work.",
                         pass_ratio, "green"))
    rework = []
    has_rework = False
    for (value, coverage), label in (
        (agg.rework_worker, "Worker person time"),
        (agg.rework_human, "Human person time"),
        (agg.rework_reviewer, "Reviewer person time"),
    ):
        has_rework |= value is not None
        rework.append(_metric(label, _duration(value), coverage))
    groups.append(_group("Corrective rework", "Effort linked to a recorded defect", "".join(rework),
                         "Only explicitly attributed corrective effort is included. Person time differs from calendar time."
                         if has_rework else "No measured rework effort. Missing receipts do not establish zero rework.",
                         1.0 if has_rework else 0.0, "muted"))
    closed = agg.closed_spans
    acceptance = agg.acceptance_spans
    attempts = agg.attempts
    unclosed = max(0, attempts - len(closed)) if attempts is not None else None
    closed_ratio = (len(closed) / float(attempts)) if (attempts and attempts > 0) else 0.0
    worker, worker_coverage = agg.res_worker
    time = (_metric("Median closed attempt", _duration(median(closed) if closed else None), f"{len(closed)} closed attempt spans")
            + _metric("Median creation to acceptance", _duration(median(acceptance) if acceptance else None),
                      f"{len(acceptance)} acceptance spans")
            + _metric("Measured worker person time", _duration(worker), worker_coverage))
    groups.append(_group("Time", "Calendar spans and measured effort", time,
                         f"{_number(unclosed)} attempts without a closed span. Calendar spans include gaps and waiting. They do not measure active work.",
                         closed_ratio, "blue"))
    resource = []
    has_res = False
    for (value, coverage), label in (
        (agg.res_input, "Input tokens"),
        (agg.res_output, "Output tokens"),
        (agg.res_tool_calls, "Client tool calls"),
    ):
        has_res |= value is not None
        resource.append(_metric(label, _number(value), coverage))
    groups.append(_group("Resources", "Observed usage and billing", "".join(resource),
                         "Partial sums are lower bounds. Cached input and reasoning tokens are subsets. Estimates and shared billing stay separate.",
                         1.0 if has_res else 0.0, "muted"))
    groups.append(_money(plans, agg))
    return ('<section id="kpis" class="section" aria-labelledby="kpis-title"><div class="section-heading">'
            '<h2 id="kpis-title">The five KPI groups</h2>'
            '<details class="caveman-details"><summary>Rich description</summary>'
            '<p>Evidence first. Unknown is a useful result.</p></details></div>'
            '<div class="kpi-list">' + "".join(groups) + '</div></section>')


def _comparison(plans, agg: _CohortAggregate | None = None):
    if agg is None:
        agg = _aggregate_cohort(plans)
    rows = []
    medians = agg.plan_medians
    max_med = agg.max_plan_median
    cohorts_get = COHORTS.get
    safe_statuses = _SAFE_STATUSES
    rows_append = rows.append

    for plan, med_val in zip(plans, medians):
        lc = plan.get("lifecycle")
        lifecycle = lc if isinstance(lc, dict) else {}
        spans = lifecycle.get("closed_attempt_elapsed_seconds") or ()
        accepted = lifecycle.get("accepted_steps")
        total = lifecycle.get("total_steps")
        reviewed = lifecycle.get("accepted_with_linked_review")
        res = plan.get("resources")
        tok_entry = res.get("input_tokens") if isinstance(res, dict) else None
        if isinstance(tok_entry, dict):
            input_tokens = tok_entry.get("known_sum")
            tok_complete = tok_entry.get("coverage") == "client_attested_complete"
        else:
            input_tokens = None
            tok_complete = False
        coverage = (
            "Client-attested complete" if tok_complete else
            "Lower bound · receipts in 1 of 1 plans" if input_tokens is not None else "No receipts"
        )
        pid = plan["plan_id"]
        href = "/plans/" + quote(pid, safe="")
        status = plan.get("status", "unknown")
        safe_status = status if status in safe_statuses else _e(status)
        cohort_label = cohorts_get(plan.get("case_kind"), "Unclassified")
        raw_title = plan.get("title") or pid
        caveman_title = _caveman_ultra(raw_title, 7)
        tok_str = _number(input_tokens)
        tok_cls = ' class="cell-unknown"' if tok_str == "Unknown" else ""
        med_str = _duration(med_val)
        med_cls = ' class="cell-unknown"' if med_str == "Unknown" else ""
        acc_ratio = (float(accepted) / float(total)) if (accepted is not None and total) else 0.0
        rev_ratio = (float(reviewed) / float(accepted)) if (reviewed is not None and accepted) else 0.0
        dur_ratio = (float(med_val) / float(max_med)) if (med_val is not None and max_med) else 0.0
        rows_append(
            f'<tr><th scope="row">'
            f'<details class="plan-row-details"><summary>'
            f'<small class="plan-status-tag" data-status="{safe_status}">{safe_status} · {cohort_label}</small>'
            f'<span class="caveman-plan-title">{_e(caveman_title)}</span>'
            f'</summary><div class="plan-rich-box">'
            f'<p>{_e(raw_title)}</p>'
            f'<a class="open-plan-link" href="{href}">Open plan DAG →</a>'
            f'</div></details></th>'
            f'<td data-label="Accepted"><div class="cell-bar-wrap"><strong>{_number(accepted)} / {_number(total)}</strong><small>steps</small>'
            + _svg_bar(acc_ratio, "teal", 120, 6) + '</div></td>'
            f'<td data-label="Linked reviews"><div class="cell-bar-wrap"><strong>{_number(reviewed)}</strong><small>accepted results</small>'
            + _svg_bar(rev_ratio, "blue", 100, 6) + '</div></td>'
            f'<td data-label="Median attempt"{med_cls}><div class="cell-bar-wrap"><strong>{med_str}</strong><small>{len(spans)} closed spans</small>'
            + (_svg_bar(dur_ratio, "amber", 120, 6) if spans else "") + '</div></td>'
            f'<td data-label="Input tokens"{tok_cls}>{tok_str}<small>{coverage}</small></td></tr>'
        )
    content = ('<div class="table-card"><table class="plan-table"><caption class="sr-only">Plan comparison for the selected cohort</caption>'
               '<thead><tr><th scope="col">Plan (click row for rich description)</th><th scope="col">Accepted</th><th scope="col">Linked reviews</th>'
               '<th scope="col">Median attempt</th><th scope="col">Input tokens</th></tr></thead>'
               '<tbody>' + "".join(rows) + '</tbody></table></div>') if rows else '<p class="empty">No plans in this cohort.</p>'
    return ('<section id="comparison" class="section" aria-labelledby="comparison-title"><div class="section-heading">'
            '<h2 id="comparison-title">Plan comparison</h2>'
            '<details class="caveman-details"><summary>Rich description</summary>'
            '<p>Current recorded state. Different scope can explain different results.</p></details></div>'
            + content + '</section>')


def _trace_heap_sort_key(item):
    return (item[0], item[1])


def _trace(plans):
    # Top-TRACE_LIMIT selection via bounded min-heap (equivalent to heapq.nlargest(TRACE_LIMIT, ...)
    # with exact stable descending-sequence tie-break order: earlier input index wins ties).
    heap: list[tuple] = []
    heap_len = 0
    idx = 0
    limit = TRACE_LIMIT
    heappush = heapq.heappush
    heapreplace = heapq.heapreplace
    min_seq = None
    for plan in plans:
        lifecycle = plan.get("lifecycle")
        if not isinstance(lifecycle, dict):
            continue
        trace = lifecycle.get("trace")
        if not trace:
            continue
        for event in trace:
            seq = event.get("sequence", 0)
            if heap_len < limit:
                heappush(heap, (seq, -idx, event, plan))
                heap_len += 1
                if heap_len == limit:
                    min_seq = heap[0][0]
            elif seq > min_seq:
                heapreplace(heap, (seq, -idx, event, plan))
                min_seq = heap[0][0]
            idx += 1
    heap.sort(key=_trace_heap_sort_key, reverse=True)
    events = [(item[2], item[3]) for item in heap]
    rows = []
    for event, plan in events:
        outcome = event.get("outcome") or event.get("disposition")
        tone = "warning" if outcome in ("failed", "blocked", "rejected") else "neutral"
        title = str(event.get("kind", "unknown")).replace("_", " ")
        plan_title = plan.get("title") or plan["plan_id"]
        caveman_plan = _caveman_ultra(plan_title, 5)
        step_id = event.get("step_id")
        full_label = f"{plan_title} · {step_id}" if step_id else str(plan_title)
        rows.append(
            f'<li><details class="event-details"><summary>'
            f'<div class="event-heading"><strong>{_e(title)}</strong>'
            + (f'<span class="badge {tone}">{_e(outcome)}</span>' if outcome else "")
            + (f'<code class="step-chip">{_e(step_id)}</code>' if step_id else "")
            + f'<span class="event-caveman-plan">{_e(caveman_plan)}</span></div>'
            + f'<div class="event-meta">{_time(event.get("at"))}<span>Event #{_e(event.get("sequence", "unknown"))}</span></div>'
            + f'</summary><div class="event-rich-body">'
            + f'<p class="event-plan" title="{_e(full_label)}">{_e(plan_title)}'
            + (f' · {_e(step_id)}' if step_id else "")
            + '</p></div></details></li>'
        )
    content = '<ol class="activity">' + "".join(rows) + '</ol>' if rows else '<p class="empty">No canonical activity is available for this view.</p>'
    return ('<section id="activity" class="activity-section" aria-labelledby="activity-title"><div class="column-card-header"><h2 id="activity-title">Recorded activity</h2>'
            f'<p class="muted">Latest {len(events)} canonical events · at most {TRACE_LIMIT} shown</p></div>'
            + content + '<details class="caveman-details"><summary>Rich description</summary>'
            '<p class="footnote">Actual persisted activity. Event volume does not show improvement.</p></details></section>')


def _prefix_path(base_path: str, path: str) -> str:
    prefix = base_path.rstrip("/") if base_path else ""
    if prefix and prefix.startswith("/") and not prefix.startswith("//"):
        return quote(prefix, safe="/") + path
    return path


def _versions(plans, data, query=None, *, inline_raw: bool = True, base_path: str = ""):
    query = query or {}
    base_api_query = {key: value for key, value in query.items() if key in ("after", "limit")}
    api_path = _prefix_path(base_path, "/api/measurements")
    base_api_suffix = ("&" + urlencode(base_api_query)) if base_api_query else ""
    rows = []
    missing = 0
    for plan in plans:
        raw_versions = plan.get("versions")
        versions = raw_versions if isinstance(raw_versions, (list, tuple)) else ()
        latest = {}
        for row in versions:
            if not isinstance(row, dict):
                continue
            for key in ("workflow_version", "skill_version", "model_id", "provider", "effort"):
                val = row.get(key)
                if val:
                    latest[key] = val
        if not latest:
            missing += 1
            values = _UNKNOWN_VERSION_VALUES
        else:
            wf = latest.get("workflow_version")
            sk = latest.get("skill_version")
            md = latest.get("model_id")
            pv = latest.get("provider")
            ef = latest.get("effort")
            values = (
                f'<dt>Workflow</dt><dd>{_e(wf) if wf is not None else "Unknown"}</dd>'
                f'<dt>Skill</dt><dd>{_e(sk) if sk is not None else "Unknown"}</dd>'
                f'<dt>Model</dt><dd>{_e(md) if md is not None else "Unknown"}</dd>'
                f'<dt>Provider</dt><dd>{_e(pv) if pv is not None else "Unknown"}</dd>'
                f'<dt>Effort</dt><dd>{_e(ef) if ef is not None else "Unknown"}</dd>'
            )
        raw_title = plan.get("title") or plan["plan_id"]
        caveman_title = _caveman_ultra(raw_title, 6)
        if inline_raw:
            contexts_body = _raw(versions)
        else:
            plan_href = f'{api_path}?plan_id={quote_plus(str(plan["plan_id"]))}{base_api_suffix}'
            count = len(versions)
            noun = "context receipt" if count == 1 else "context receipts"
            contexts_body = (
                f'<p>{_number(count)} {noun} omitted inline to keep this page responsive. '
                f'<a href="{_e(plan_href)}">Open plan JSON</a>.</p>'
            )
        rows.append(f'<details class="version-plan"><summary><span class="caveman-version-title">{_e(caveman_title)}</span></summary>'
                    f'<p class="version-full-title">{_e(raw_title)}</p>'
                    f'<dl class="version-values">{values}</dl><details><summary>All reported contexts</summary>'
                    + contexts_body + '</details></details>')
    version = data.get("service_version") or {}
    return ('<section id="versions" class="version-section" aria-labelledby="versions-title">'
            '<div class="column-card-header"><h2 id="versions-title">Version evidence</h2>'
            '<details class="caveman-details"><summary>Rich description</summary>'
            '<p class="muted">Latest reported values per field. A plan can use multiple versions.</p>'
            + (f'<p class="evidence-notice">{missing} of {len(plans)} plans lack version context. Version comparisons have incomplete coverage.</p>'
               if missing else '<p class="evidence-notice">Version context is descriptive. It does not establish which version caused an outcome.</p>')
            + '</details></div>'
            + "".join(rows) + '<details class="service-version"><summary>Service fingerprint</summary>'
            + _raw(version) + '</details></section>')


def _details(
    data,
    query,
    cohort,
    plans,
    *,
    compact_bytes: int | None = None,
    inline_raw: bool | None = None,
    base_path: str = "",
    agg: _CohortAggregate | None = None,
):
    api_query = {key: value for key, value in query.items() if key in ("plan_id", "after", "limit")}
    measurements_path = _prefix_path(base_path, "/measurements")
    api_path = _prefix_path(base_path, "/api/measurements")
    next_link = ""
    if data.get("next_after") is not None:
        next_query = {**api_query, "after": str(data["next_after"]), "cohort": cohort}
        next_link = f'<a href="{_e(_target(measurements_path, next_query))}">Next receipt page</a>'
    calls = data.get("mcp_calls") or {}
    observations = data.get("observations") or []
    api_href = _target(api_path, api_query)
    if compact_bytes is None:
        compact_bytes = len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    if inline_raw is None:
        inline_raw = compact_bytes <= _INLINE_RAW_LIMIT
    if inline_raw:
        intervals = [{"plan_id": plan["plan_id"], "measured_wall_seconds": _get(plan, "time", "measured_wall_seconds"),
                      "person_time": {key: _get(plan, "resources", key) for key in ("worker_seconds", "human_seconds", "reviewer_seconds")},
                      "estimated_resources": plan.get("estimated_resources")} for plan in plans]
        intervals_body = _raw(intervals)
        observations_body = _raw(observations)
        calls_body = _raw(calls)
        raw_section = _raw(data)
    else:
        if agg is None:
            agg = _aggregate_cohort(plans)
        intervals_body = (
            f'<p>Per-plan interval details ({_number(len(plans))} plans: '
            f'{_number(agg.with_wall)} with measured wall intervals, '
            f'{_number(agg.cov_person)} with person time, '
            f'{_number(agg.with_est)} with estimates) are omitted inline to keep this page responsive. '
            f'<a href="{_e(api_href)}">Open full JSON report</a>.</p>'
        )
        observations_body = (
            f'<p>{_number(len(observations))} receipt entries on this page are omitted inline '
            f'to keep this page responsive. <a href="{_e(api_href)}">Open full JSON report</a>.</p>'
        )
        recent_calls = calls.get("recent") or []
        calls_body = (
            f'<p>{_number(calls.get("count"))} total calls ({_number(len(recent_calls))} recent entries) '
            f'are omitted inline to keep this page responsive. '
            f'<a href="{_e(api_href)}">Open full JSON report</a>.</p>'
        )
        summary = {
            "measurement_schema": data.get("measurement_schema"),
            "epoch": data.get("epoch"),
            "canonical_store_sequence": data.get("canonical_store_sequence"),
            "cohort": data.get("cohort"),
            "service_version": data.get("service_version"),
            "plans_in_scope": len(data.get("plans", [])),
            "json_bytes": compact_bytes,
        }
        raw_section = (
            f'<p>Full JSON report ({_number(compact_bytes)} bytes across '
            f'{_number(len(data.get("plans", [])))} plans) is omitted inline to keep this page responsive. '
            f'<a href="{_e(api_href)}">Open full JSON report</a>.</p>' + _raw(summary)
        )
    return ('<section id="evidence" class="section evidence-section" aria-labelledby="evidence-title">'
            '<div class="section-heading"><h2 id="evidence-title">Source details</h2>'
            f'<a class="text-link" href="{_e(api_href)}">Open full JSON report</a></div>'
            '<details><summary>Measured intervals, person time and estimates</summary>'
            '<p>Reported interval categories can overlap. Person time is distinct from calendar time.</p>' + intervals_body + '</details>'
            f'<details><summary>Receipt trace · {len(observations)} on this page</summary>'
            '<p>Receipt pagination does not change the all-history KPI totals.</p>'
            + observations_body + next_link + '</details>'
            f'<details><summary>Global server MCP calls · {_number(calls.get("count"))}</summary>'
            '<p>Global across this server. Calls are not attributed to the selected cohort or plan.</p>' + calls_body + '</details>'
            '<details><summary>Collection health and interpretation</summary>'
            + _raw({"collection_health": data.get("collection_health"), "limitations": data.get("limitations")}) + '</details>'
            '<details><summary>Raw report · all cohorts in the report scope</summary>' + raw_section + '</details></section>')


_PAGE_START = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width,initial-scale=1">'
    '<title>Measurements | Adaptive planning</title><link rel="stylesheet" href="/measurements.css">'
    '</head><body><a class="skip-link" href="#main">Skip to measurements</a>'
    '<header class="site-header"><div class="header-inner"><a class="brand" href="/">Adaptive planning</a>'
    '<nav aria-label="Main navigation"><a href="/">Plans</a><a href="/measurements" aria-current="page">Measurements</a></nav>'
    '</div></header><main id="main" class="workspace">'
)


def render_measurement_limit(selected: bool, tabs: tuple[str, ...]) -> str:
    """Offer the paginated plan lists without reporting a partial aggregate."""
    message = ("The selected plan exceeds the report limit. No measurements are shown." if selected else
               "The overview exceeds the report limit.")
    links = "".join(f'<a href="/?tab={quote(tab, safe="")}">{_e(tab.title())} plans</a>' for tab in tabs)
    return (_PAGE_START +
            '<div class="page-heading"><div><h1>Planning measurements</h1>'
            f'<p>{message}</p><p><a href="/">Choose a plan</a>, then select Measurements on its page.</p>'
            '</div></div>'
            f'<nav class="cohorts" aria-label="Plan views">{links}</nav></main></body></html>')


def render_measurements(
    data: dict,
    cohort: str = "operational",
    query: dict[str, str] | None = None,
    *,
    json_bytes: int | None = None,
    base_path: str = "",
) -> str:
    """Render an existing report. Only an explicit case_kind selects a cohort."""
    if cohort not in COHORTS:
        raise ValueError("Unknown cohort")
    query = query or {}
    compact_bytes = (
        json_bytes
        if json_bytes is not None
        else len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    )
    inline_raw = compact_bytes <= _INLINE_RAW_LIMIT
    measurements_path = _prefix_path(base_path, "/measurements")
    api_path = _prefix_path(base_path, "/api/measurements")
    all_plans = data.get("plans", [])
    counts = {"operational": 0, "fixture": 0, "unknown": 0}
    select_all = cohort == "all"
    plans = []
    for plan in all_plans:
        kind = plan.get("case_kind", "unknown")
        if kind in counts:
            counts[kind] += 1
        if select_all or kind == cohort:
            plans.append(plan)
    counts["all"] = len(all_plans)
    agg = _aggregate_cohort(plans)
    cohort_links = []
    for key, label in COHORTS.items():
        values = {name: value for name, value in query.items() if name in ("plan_id", "limit")}
        href = _target(measurements_path, {**values, "cohort": key})
        current = ' aria-current="page"' if cohort == key else ""
        cohort_links.append(f'<a href="{_e(href)}" data-cohort="{key}" data-count="{counts[key]}"{current}>'
                            f'{label}<span class="cohort-count">{counts[key]}</span></a>')
    api_query = {key: value for key, value in query.items() if key in ("plan_id", "after", "limit")}
    scope = 'Selected plan' if query.get("plan_id") else 'All plans'
    scope_link = f'<a href="{_e(measurements_path)}">Clear plan selection</a>' if query.get("plan_id") else ""
    return (_PAGE_START +
            '<div class="top-command-bar">'
            '<div class="page-heading"><div><h1>Planning measurements</h1>'
            '<details class="caveman-details"><summary>Rich description</summary>'
            '<p>A clear view of progress, effort and the evidence behind them.</p></details></div>'
            f'<a class="export-link" href="{_e(_target(api_path, api_query))}">JSON report</a></div>'
            '<div class="scope-bar"><p><strong>All recorded history</strong><span>No date filter applied</span></p>'
            f'<p>{scope} · {len(all_plans)} in report {scope_link}</p>'
            f'<p>Canonical snapshot <strong>#{_e(data.get("canonical_store_sequence", "unknown"))}</strong></p></div>'
            '<nav class="cohorts" aria-label="Measurement cohorts">' + "".join(cohort_links) + '</nav>'
            '</div>'
            + _overview(plans, cohort, agg) + _volume(plans, agg) + _comparison(plans, agg) + _kpis(plans, agg)
            + '<div class="evidence-columns">' + _trace(plans) + _versions(plans, data, query, inline_raw=inline_raw, base_path=base_path) + '</div>'
            + _details(data, query, cohort, plans, compact_bytes=compact_bytes, inline_raw=inline_raw, base_path=base_path, agg=agg)
            + '<footer>Read-only measurements · Missing means unknown · Partial sums are lower bounds</footer>'
            '</main></body></html>')
