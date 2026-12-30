"""Dashboard projections and the localhost owner action route."""
from __future__ import annotations

import hashlib
import math
import os
import re
import threading
import time
import zlib
from collections.abc import Iterable
from datetime import datetime
from html import escape
from importlib import resources
import json
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote, urlencode

from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import BaseRoute, Route

from adaptive_planning import plans as projections, recovery
from adaptive_planning.types import DomainError, PlanView
from adaptive_planning.plan_tabs import TABS, read_tab

if TYPE_CHECKING:
    from adaptive_planning.app import PlanningService


CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
       "img-src 'self' data:; font-src 'self'; object-src 'none'; base-uri 'none'; "
       "form-action 'none'; frame-ancestors 'none'")
HEADERS = {"Cache-Control": "no-store", "Content-Security-Policy": CSP,
           "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY"}
STATIC_HEADERS = {"Cache-Control": "no-cache", "Content-Security-Policy": CSP,
                  "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
                  "Vary": "Accept-Encoding"}

_ASSET_CACHE_LOCK = threading.Lock()
_ASSET_CACHE: dict[str, tuple[tuple[str, int, int, int, int, int] | None, bytes, str, bytes | None, str | None]] = {}
_STATIC_GZIP_MIN_BYTES = 512
_STATIC_GZIP_LEVEL = 4
_STAT_CACHE_GRACE_NS = 1_000_000_000
_POSIX_CHANGE_TIME = os.name == "posix"


def accepts_gzip(header_values: Iterable[str]) -> bool:
    """RFC 9110 Accept-Encoding negotiation for gzip/x-gzip/wildcard with q-weights."""
    values = [v for v in header_values if v]
    if not values:
        return False
    gzip_q: float | None = None
    wildcard_q: float | None = None
    for item in ",".join(values).split(","):
        parts = [part.strip() for part in item.split(";")]
        coding = parts[0].lower()
        if coding not in ("gzip", "x-gzip", "*"):
            continue
        q = 1.0
        valid = True
        for param in parts[1:]:
            if not param:
                continue
            key, sep, val = param.partition("=")
            if sep and key.strip().lower() == "q":
                try:
                    q = float(val.strip())
                except ValueError:
                    valid = False
                    break
                if not (0.0 <= q <= 1.0) or math.isnan(q):
                    valid = False
                    break
        if not valid:
            continue
        if coding in ("gzip", "x-gzip"):
            gzip_q = q if gzip_q is None else max(gzip_q, q)
        else:
            wildcard_q = q if wildcard_q is None else max(wildcard_q, q)
    if gzip_q is not None:
        return gzip_q > 0.0
    return wildcard_q is not None and wildcard_q > 0.0


def _etag(data: bytes) -> str:
    return '"' + hashlib.sha256(data).hexdigest()[:32] + '"'


def _gzip_bytes(data: bytes) -> bytes | None:
    if len(data) < _STATIC_GZIP_MIN_BYTES:
        return None
    comp = zlib.compressobj(_STATIC_GZIP_LEVEL, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    compressed = comp.compress(data) + comp.flush()
    return compressed if len(compressed) < len(data) else None


def _stat_cache_key(resolved: Path, st: os.stat_result) -> tuple[str, int, int, int, int, int] | None:
    """Return a stat cache key only when the platform provides a reliable POSIX change timestamp."""
    if not _POSIX_CHANGE_TIME:
        return None
    # Coarse kernel clocks (e.g. Linux jiffies) can share a ctime across back-to-back writes;
    # fall back to byte verification until the change timestamp is outside the racily-clean window.
    if abs(time.time_ns() - st.st_ctime_ns) < _STAT_CACHE_GRACE_NS:
        return None
    return (str(resolved), st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def _asset_entry(name: str) -> tuple[bytes, str, bytes | None, str | None]:
    """Task 9 includes these same assets in the package; source checkouts reuse the original tree."""
    installed = resources.files("adaptive_planning").joinpath("assets", "dashboard", name)
    target = installed if installed.is_file() else (Path(__file__).resolve().parent.parent / "assets" / "dashboard" / name)
    resolved: Path | None = None
    cache_key: tuple[str, int, int, int, int, int] | None = None
    try:
        resolved = Path(os.fspath(target)).resolve()
        cache_key = _stat_cache_key(resolved, resolved.stat())
    except (TypeError, OSError):
        resolved = None
        cache_key = None

    with _ASSET_CACHE_LOCK:
        cached = _ASSET_CACHE.get(name)
    if cache_key is not None and cached is not None and cached[0] == cache_key:
        return cached[1], cached[2], cached[3], cached[4]

    data = target.read_bytes()
    if cached is not None and cached[1] == data:
        etag, gz_data, gz_etag = cached[2], cached[3], cached[4]
    else:
        etag = _etag(data)
        gz_data = _gzip_bytes(data)
        gz_etag = _etag(gz_data) if gz_data is not None else None

    stored_key: tuple[str, int, int, int, int, int] | None = None
    if resolved is not None and cache_key is not None:
        try:
            if _stat_cache_key(resolved, resolved.stat()) == cache_key:
                stored_key = cache_key
        except OSError:
            pass
    with _ASSET_CACHE_LOCK:
        _ASSET_CACHE[name] = (stored_key, data, etag, gz_data, gz_etag)
    return data, etag, gz_data, gz_etag


def _asset(name: str) -> bytes:
    return _asset_entry(name)[0]


def _if_none_match(header_values: list[str], etag: str) -> bool:
    """RFC 9110 weak comparison for If-None-Match (handles *, W/ weak tags, and comma lists)."""
    raw = ",".join(header_values).strip()
    if not raw:
        return False
    if raw == "*":
        return True
    pos = 0
    length = len(raw)
    while pos < length:
        while pos < length and raw[pos] in " \t,":
            pos += 1
        if pos >= length:
            break
        if raw.startswith("W/", pos):
            pos += 2
        if pos >= length or raw[pos] != '"':
            comma = raw.find(",", pos)
            if comma == -1:
                break
            pos = comma + 1
            continue
        end = raw.find('"', pos + 1)
        if end == -1:
            break
        candidate = raw[pos : end + 1]
        pos = end + 1
        while pos < length and raw[pos] in " \t":
            pos += 1
        if pos < length and raw[pos] != ",":
            comma = raw.find(",", pos)
            if comma == -1:
                break
            pos = comma + 1
            continue
        if candidate == etag:
            return True
    return False


def _static_response(request, name: str, media_type: str) -> Response:
    raw_data, raw_etag, gz_data, gz_etag = _asset_entry(name)
    use_gzip = gz_data is not None and gz_etag is not None and accepts_gzip(request.headers.getlist("accept-encoding"))
    body = gz_data if use_gzip else raw_data
    etag = gz_etag if use_gzip else raw_etag
    headers = {**STATIC_HEADERS, "ETag": etag}
    if use_gzip:
        headers["Content-Encoding"] = "gzip"
    if _if_none_match(request.headers.getlist("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    if request.method == "HEAD":
        return Response(media_type=media_type, headers={**headers, "Content-Length": str(len(body))})
    return Response(body, media_type=media_type, headers=headers)


_CAVEMAN_STOP = {
    "the", "a", "an", "into", "with", "for", "from", "by", "to", "and", "of", "in",
    "on", "at", "is", "are", "be", "been", "this", "that", "its", "their", "current",
    "future", "optional", "authorized", "remaining", "work", "system", "initial",
}
_CAVEMAN_WITHOUT = re.compile(r"\bwithout\b", re.IGNORECASE)
_CAVEMAN_WS = re.compile(r"\s+")
_CAVEMAN_WORD = re.compile(r"\w+")
_CAVEMAN_ING_END = re.compile(r"ing\Z", re.IGNORECASE)
_CAVEMAN_SUBS = tuple(
    (re.compile(pat, re.IGNORECASE), rep)
    for pat, rep in (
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


def _caveman_ultra(text: str, max_words: int = 7) -> str:
    cleaned = _strip_caveman_parens(str(text).strip()).rstrip(".")
    cleaned = _replace_without_ing(cleaned)
    for pat, rep in _CAVEMAN_SUBS:
        cleaned = pat.sub(rep, cleaned)
    words = [w.strip(",;:") for w in cleaned.split()]
    kept: list[str] = []
    seen: set[str] = set()
    for word in words:
        lw = word.lower()
        if not word or lw in _CAVEMAN_STOP:
            continue
        if lw in seen and len(lw) > 3:
            continue
        seen.add(lw)
        kept.append(word)
    if not kept:
        kept = words
    result = " ".join(kept[:max_words])
    return result + "…" if len(kept) > max_words else result


def _format_time(value: str) -> str:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).strftime("%d %b %Y, %H:%M %Z")
    except (ValueError, AttributeError):
        return value


def _short_id(plan_id: str) -> str:
    return f"{plan_id[:8]}…{plan_id[-4:]}" if len(plan_id) > 16 else plan_id


def _plan_link(plan_id: str) -> str:
    return "/plans/" + quote(plan_id, safe="")


def _status_chart(statuses: list[str]) -> str:
    total = len(statuses)
    if not total:
        return ""
    order = (("complete", "Complete"), ("running", "Running"), ("planning", "Planning"),
             ("blocked", "Blocked"), ("stopped", "Stopped"))
    counts = {k: sum(1 for s in statuses if s == k) for k, _ in order}
    pills = []
    rects = []
    x = 0.0
    width_total = 1000.0
    for key, label in order:
        c = counts[key]
        if not c:
            continue
        pct = round(c * 100 / total)
        w = max(12.0, round(width_total * (c / total), 1))
        if x + w > width_total:
            w = max(4.0, width_total - x)
        rects.append(f'<rect class="chart-seg chart-seg--{key}" x="{x:.1f}" y="0" width="{w:.1f}" height="10" rx="4"></rect>')
        x += w + 4.0
        pills.append(f'<span class="chart-chip chart-chip--{key}"><b>{c}</b> {label} <small>{pct}%</small></span>')
    svg = (f'<svg class="status-bar-svg" viewBox="0 0 1000 10" preserveAspectRatio="none" aria-hidden="true">'
           + "".join(rects) + "</svg>")
    return f'<div class="index-chart-strip"><div class="chart-chips">{"".join(pills)}</div>{svg}</div>'


def _plan_card(plan_id: str, objective: str, status: str, revision: int, published_at: str,
               workflow: str = "", attributes: str = "") -> str:
    pretty_time = _format_time(published_at)
    short_id = _short_id(plan_id)
    caveman = _caveman_ultra(objective)
    return (
        '<article class="plan-card" data-status="' + escape(status, quote=True)
        + '" data-full-objective="' + escape(objective, quote=True) + '"' + attributes
        + '><h2><a href="' + escape(_plan_link(plan_id), quote=True)
        + '" data-caveman="' + escape(caveman, quote=True) + '">'
        + escape(objective) + '</a></h2><p class="plan-card-meta" data-status="' + escape(status, quote=True) + '">'
        + escape(status) + " · Rev #" + str(revision) + '</p><p class="plan-card-published">Published: <time datetime="'
        + escape(published_at, quote=True) + '" data-pretty="' + escape(pretty_time, quote=True) + '">'
        + escape(published_at) + '</time></p><code class="task-id-code" title="' + escape(plan_id, quote=True)
        + '" data-short-id="' + escape(short_id, quote=True) + '">' + escape(plan_id)
        + "</code>" + workflow + "</article>")


def render_plan_index(plans: tuple[PlanView, ...]) -> str:
    cards = []
    for view in plans:
        workflow = ""
        if view.draft.workflow is not None:
            workflow = '<p class="workflow-info">Workflow: ' + escape(
                "; ".join(f"{key}: {value}" for key, value in view.draft.workflow.items())) + "</p>"
        cards.append(_plan_card(
            view.plan_id, view.draft.objective, view.status, view.metadata.revision, view.published_at, workflow))
    content = "".join(cards) or '<p class="empty-message">No committed plans.</p>'
    return _index_document(content, "/api/plans", chart=_status_chart([v.status for v in plans]))


def _index_document(content: str, plans_url: str, navigation: str | None = None, chart: str = "",
                    *, tab=None, counts=None, owner_controls=False, limit=None) -> str:
    extra = tabs = ""
    if tab:
        extra = f' data-plan-tab="{tab}" data-owner-controls="{str(owner_controls).lower()}"'
        links = []
        for name in TABS:
            href = escape(_index_target("/", limit, tab=name), quote=True)
            current = ' aria-current="page"' if name == tab else ""
            count = counts[name] if counts is not None else "–"
            links.append(f'<a data-tab="{name}" href="{href}"{current}>{name.title()} '
                         f'<span data-count="{name}">{count}</span></a>')
        tabs = ('<nav id="plan-tabs" aria-label="Plan views">' + "".join(links) + '</nav>'
                '<div id="plan-actions"></div>')
    info = ("Only authenticated plan owners can make changes here." if owner_controls else
            "This view is read-only. Owners can manage plans on the local dashboard.")
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1.0">'
        '<title>Shared plans | Adaptive planning</title><link rel="stylesheet" href="/style.css"></head>'
        '<body data-mode="service"' + extra + ' data-plans-url="' + escape(plans_url, quote=True)
        + '"><header class="site-header"><div class="header-inner">'
        '<a class="brand" href="/">Adaptive planning</a>'
        '<nav aria-label="Main navigation"><a href="/" aria-current="page">Plans</a>'
        '<a href="/measurements">Measurements</a></nav>'
        '<div id="conn-pill" class="status-pill status-pill--connecting" role="status">'
        '<span class="pill-dot" aria-hidden="true"></span>'
        '<span id="conn-label">Connecting…</span></div></div></header>'
        '<div class="app-container">'
        '<header class="app-header app-header--index"><div class="header-top"><div class="index-heading">'
        '<h1>Shared plans</h1>'
        '<details class="caveman-details"><summary>About these plans</summary>'
        '<p class="header-subtitle">' + info + ' Host edits are not controlled by this service.</p>'
        '</details></div></div>' + chart
        + '<div id="reconnect-banner" class="banner banner--warning" hidden role="alert">'
        '<span id="reconnect-text"></span></div></header>' + tabs +
        '<main id="plan-list" class="plan-list" aria-label="Committed plans">' + content + '</main>'
        + (navigation or "") + '</div><script src="/app.js"></script></body></html>')


def _index_query(limit: int | None, cursor: tuple[str, str] | None = None) -> str:
    pairs = ([cursor] if cursor is not None else []) + ([("limit", str(limit))] if limit is not None else [])
    return urlencode(pairs)


def _index_target(path: str, limit: int | None, cursor: tuple[str, str] | None = None, tab=None) -> str:
    query = _index_query(limit, cursor)
    if tab:
        query = urlencode({"tab": tab}) + ("&" + query if query else "")
    return path + "?" + query if query else path


def _index_navigation(links: list[tuple[str, str, str]]) -> str:
    anchors = "".join('<a id="plan-index-' + key + '" href="' + escape(href, quote=True) + '">' + label + "</a>"
                      for key, label, href in links)
    return '<nav id="plan-index-nav" class="plan-index-nav" aria-label="Plan pages">' + anchors + "</nav>"


def render_compact_plan_index(page: dict, limit: int | None = None, cursor: tuple[str, str] | None = None,
                              *, owner_controls=False) -> str:
    """Root page over one compact index page; navigation sits outside the replaced plan-list region."""
    cards = "".join(
        _plan_card(item["plan_id"], item["objective"], item["status"], item["revision"], item["published_at"],
                   attributes=' data-plan-id="' + escape(item["plan_id"], quote=True) + '"')
        for item in page["plans"])
    tab = page["tab"]
    if not cards:
        cards = f'<p class="empty-message">No {tab} plans.</p>'
    nav_limit = projections.PLAN_INDEX_DEFAULT if limit is None else limit
    links = []
    if page["previous_cursor"] is not None:
        links.append(("first", "First", _index_target("/", nav_limit, tab=tab)))
        links.append(("newer", "Newer", _index_target("/", nav_limit, ("before", page["previous_cursor"]), tab)))
    if page["next_cursor"] is not None:
        links.append(("older", "Older", _index_target("/", nav_limit, ("after", page["next_cursor"]), tab)))
    chart = _status_chart([item["status"] for item in page["plans"]])
    return _index_document(cards, _index_target("/api/plan-index", limit, cursor, tab), _index_navigation(links),
                           chart=chart, tab=tab, counts=page["counts"], owner_controls=owner_controls, limit=limit)


def render_plan_index_restart(tab: str, limit: int | None = None, cursor: tuple[str, str] | None = None) -> str:
    """Readable root page for a continuation that no longer matches the plan collection."""
    notice = ('<p class="index-notice" role="alert">The plan list changed since this page was opened. '
              "Restart from the first page to continue.</p>")
    plans_url = _index_target("/api/plan-index", limit, cursor, tab)
    limit = projections.PLAN_INDEX_DEFAULT if limit is None else limit
    return _index_document(notice, plans_url,
                           _index_navigation([("first", "First", _index_target("/", limit, tab=tab))]), tab=tab, limit=limit)


def _bounded_json(value, *, extra_headers: dict[str, str] | None = None) -> JSONResponse:
    headers = HEADERS if not extra_headers else {**HEADERS, **extra_headers}
    response = JSONResponse(projections.to_jsonable(value), headers=headers)
    if len(response.body) > projections.MAX_PAGE_BYTES:
        raise DomainError("limit_exceeded", "The public result exceeds the response limit")
    return response


_ETAG_TOKEN = re.compile(r'\s*(?:W/)?("(?:[\x21\x23-\x7e\x80-\xff]*)")\s*(?:,|$)')
_SAFE_MOUNT_SEGMENT = re.compile(r"^[A-Za-z0-9._~-]+$")


def _safe_mount_prefix(raw: object) -> str:
    """Validate an ASGI root_path prefix as clean /segment(/segment)*, falling back to ''."""
    if not isinstance(raw, str) or not raw:
        return ""
    trimmed = raw.rstrip("/")
    if not trimmed or not trimmed.startswith("/") or "//" in trimmed or "\\" in trimmed:
        return ""
    segments = trimmed[1:].split("/")
    if not segments or any(seg in ("", ".", "..") or _SAFE_MOUNT_SEGMENT.fullmatch(seg) is None for seg in segments):
        return ""
    return trimmed


def _make_etag(request, *parts, weak: bool = False) -> str:
    # Use the same validator on a 304 or HEAD as on a gzip-capable GET,
    # before we know whether compressing the body will save bytes.
    weak = weak or accepts_gzip(request.headers.getlist("accept-encoding"))
    digest = hashlib.sha256(repr(parts).encode("utf-8", "surrogatepass")).hexdigest()[:32]
    return f'W/"{digest}"' if weak else f'"{digest}"'


def _parse_if_none_match(request) -> tuple[bool, tuple[str, ...]]:
    """Parse RFC 9110 §13.1.2 If-None-Match headers without splitting inside quoted entity-tags."""
    wildcard = False
    tags: list[str] = []
    for header in request.headers.getlist("if-none-match"):
        if header.strip() == "*":
            wildcard = True
            continue
        pos = 0
        length = len(header)
        while pos < length:
            while pos < length and header[pos] in " \t,":
                pos += 1
            if pos >= length:
                break
            match = _ETAG_TOKEN.match(header, pos)
            if match is None:
                break
            tags.append(match.group(1))
            pos = match.end()
    return wildcard, tuple(tags)


def _concrete_etag_matches(tags: tuple[str, ...], etag: str) -> bool:
    """RFC 9110 §8.8.3.2 weak comparison over normalized opaque-tag strings."""
    opaque = etag[2:] if etag.startswith("W/") else etag
    return opaque in tags


def _not_modified(etag: str, *, extra_headers: dict[str, str] | None = None) -> Response:
    headers = {**HEADERS, "ETag": etag, "Vary": "Accept-Encoding", **(extra_headers or {})}
    return Response(status_code=304, headers=headers)


def _public_read(operation):
    try:
        return operation()
    except DomainError as error:
        # Use the transport's existing typed, constant-message projection. Never expose exception text.
        from adaptive_planning.transport import _error_payload
        payload = _error_payload(error.code, error.current_metadata)
        code = payload["error"]["code"]
        if code == "internal_error":
            payload = {"error": {"code": code, "message": "The request could not be completed."}}
        status = {"not_found": 404, "conflict": 409, "stale": 409, "stale_epoch": 409,
                  "busy": 503, "limit_exceeded": 413, "internal_error": 500}.get(code, 400)
        return JSONResponse(payload, status_code=status, headers=HEADERS)


def _query(request, allowed: set[str]) -> dict[str, str]:
    items = list(request.query_params.multi_items())
    values = dict(items)
    if len(values) != len(items) or set(values) - allowed:
        raise DomainError("invalid", "Query parameters must be unique and supported")
    return values


def _integer(values: dict[str, str], name: str, default: int) -> int:
    if name not in values:
        return default
    value = values[name]
    if not re.fullmatch(r"-?[0-9]+", value):
        raise DomainError("invalid", "Query parameters must be integers")
    try:
        return int(value)
    except ValueError:
        raise DomainError("invalid", "Query integer is too large") from None


def _plan_index_arguments(values: dict[str, str]) -> tuple[str | None, str | None, int]:
    if "after" in values and "before" in values:
        raise DomainError("invalid", "after and before are mutually exclusive")
    return values.get("after"), values.get("before"), _integer(values, "limit", projections.PLAN_INDEX_DEFAULT)


def dashboard_routes(service: PlanningService) -> list[BaseRoute]:
    from adaptive_planning.management import action_endpoint

    def tab_page(tab, after, before, limit):
        return service._run_read(lambda db: read_tab(db, tab, after, before, limit))

    def _measurements_response(request, *, is_api: bool):
        def read():
            from adaptive_planning.measurement_dashboard import COHORTS, render_measurement_limit, render_measurements
            allowed = {"plan_id", "after", "limit"} | (set() if is_api else {"cohort"})
            values = _query(request, allowed)
            cohort = values.get("cohort", "all" if values.get("plan_id") else "operational")
            if cohort not in COHORTS:
                raise DomainError("invalid", "Unsupported measurement cohort")
            plan_id = values.get("plan_id")
            try:
                data = service.read_measurements(plan_id, _integer(values, "after", 0), _integer(values, "limit", 100))
                try:
                    encoded = json.dumps(
                        data, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                    ).encode("utf-8")
                except TypeError:
                    encoded = json.dumps(
                        projections.to_jsonable(data), ensure_ascii=False, allow_nan=False, separators=(",", ":")
                    ).encode("utf-8")
                if len(encoded) > projections.MAX_PAGE_BYTES:
                    raise DomainError("limit_exceeded", "The public result exceeds the response limit")
            except DomainError as error:
                if is_api or error.code != "limit_exceeded":
                    raise
                return HTMLResponse(render_measurement_limit(bool(plan_id), TABS),
                                    status_code=413 if plan_id else 200, headers=HEADERS)
            if is_api:
                return Response(content=encoded, media_type="application/json", headers=HEADERS)
            raw_root = str(request.scope.get("root_path") or "").rstrip("/")
            base_path = raw_root if (raw_root.startswith("/") and not raw_root.startswith("//")) else ""
            return HTMLResponse(
                render_measurements(data, cohort, values, json_bytes=len(encoded), base_path=base_path),
                headers=HEADERS,
            )
        return _public_read(read)

    def measurements_page(request):
        return _measurements_response(request, is_api=False)

    def measurements_api(request):
        return _measurements_response(request, is_api=True)

    def index(request):
        def read():
            values = _query(request, {"limit", "after", "before", "tab"})
            tab = values.get("tab", "open")
            after, before, limit = _plan_index_arguments(values)
            if tab not in TABS:
                raise DomainError("invalid", "Unknown plan tab or invalid page size")
            if type(limit) is not int or not 1 <= limit <= projections.PLAN_INDEX_MAX:
                raise DomainError("invalid", f"limit must be an integer between 1 and {projections.PLAN_INDEX_MAX}")
            if after is not None:
                projections._decode_plan_index_cursor(after, "after")
            elif before is not None:
                projections._decode_plan_index_cursor(before, "before")
            chosen = limit if "limit" in values else None
            cursor = ("after", after) if after is not None else ("before", before) if before is not None else None
            owner_controls = bool(request.scope.get("owner_controls", False))
            root_path = request.scope.get("root_path", "")
            wildcard, tags = _parse_if_none_match(request)

            def run(db):
                wm = projections.plan_index_watermark(db)
                etag = _make_etag(
                    request, "index-html", tab, after, before, limit, chosen, owner_controls, root_path,
                    wm, service._base_url, projections.MAX_PAGE_BYTES,
                )
                if _concrete_etag_matches(tags, etag):
                    return None, etag
                return read_tab(db, tab, after, before, limit), etag

            try:
                page, etag = service._run_read(run)
            except DomainError as error:
                if error.code != "conflict":
                    raise
                return HTMLResponse(render_plan_index_restart(tab, chosen, cursor), status_code=409, headers=HEADERS)
            if page is None:
                return _not_modified(etag)
            _bounded_json(page)  # Preserve the public response limit before rendering any subset.
            if wildcard:
                return _not_modified(etag)
            response = HTMLResponse(
                render_compact_plan_index(page, chosen, cursor, owner_controls=owner_controls),
                headers={**HEADERS, "ETag": etag, "Vary": "Accept-Encoding"},
            )
            if request.method == "HEAD":
                return Response(headers=dict(response.headers))
            return response
        return _public_read(read)

    def plan_page(request):
        def read():
            plan_id = service.check_plan_shell(request.path_params["plan_id"])
            prefix = _safe_mount_prefix(request.scope.get("root_path"))
            base = prefix + "/api/plans/" + quote(plan_id, safe="")
            bundle_url = base + "/bundle"
            bundle_bootstrap_url = bundle_url + "?events_mode=tail&include_warnings=1"
            attrs = {"mode": "service", "plan-id": plan_id, "plan-url": base + "?readiness=1",
                     "bundle-url": bundle_url,
                     "coordination-url": base + "/coordination", "events-url": base + "/events",
                     "recovery-warnings-url": base + "/recovery-warnings"}
            body = "<body " + " ".join(f'data-{key}="{escape(value, quote=True)}"'
                                          for key, value in attrs.items()) + ">"
            template = _asset("index.html").decode("utf-8")
            report = prefix + "/measurements?" + urlencode({"plan_id": plan_id})
            template = template.replace('href="/measurements"', f'href="{escape(report, quote=True)}"', 1)
            if prefix:
                template = template.replace('href="/style.css"', f'href="{escape(prefix + "/style.css", quote=True)}"', 1)
                template = template.replace('src="/app.js"', f'src="{escape(prefix + "/app.js", quote=True)}"', 1)
                template = template.replace('href="/"', f'href="{escape(prefix + "/", quote=True)}"', 1)
            if "</head>" not in template:
                raise RuntimeError("Packaged dashboard head marker is missing")
            preload = (
                f'  <link rel="preload" as="fetch" href="{escape(bundle_bootstrap_url, quote=True)}" '
                'crossorigin="anonymous">\n</head>'
            )
            template = template.replace("</head>", preload, 1)
            if '<body data-mode="legacy">' not in template:
                raise RuntimeError("Packaged dashboard body marker is missing")
            marker = '<p id="recovery-state"></p>'
            if template.count(marker) != 1:
                raise RuntimeError("Packaged dashboard recovery marker is missing or ambiguous")
            template = template.replace(marker, marker + '\n        <p id="recovery-warnings" role="status">'
                                        'Recorded inactivity warnings unavailable.</p>', 1)
            return HTMLResponse(template.replace('<body data-mode="legacy">', body, 1), headers=HEADERS)
        return _public_read(read)

    def api_plans(request):
        def read():
            _query(request, set())
            wildcard, tags = _parse_if_none_match(request)
            def run(db):
                wm = projections.plan_index_watermark(db)
                etag = _make_etag(request, "plans", wm, service._base_url, projections.MAX_PAGE_BYTES)
                if _concrete_etag_matches(tags, etag):
                    return None, etag
                page = projections.list_plans(db, include_terminal=True, max_bytes=projections.MAX_PAGE_BYTES)
                return {"plans": page}, etag
            data, etag = service._run_read(run)
            if data is None:
                return _not_modified(etag)
            response = _bounded_json(data, extra_headers={"ETag": etag})
            if wildcard:
                return _not_modified(etag)
            if request.method == "HEAD":
                return Response(headers=dict(response.headers))
            return response
        return _public_read(read)

    def api_plan_index(request):
        def read():
            values = _query(request, {"limit", "after", "before", "tab"})
            after, before, limit = _plan_index_arguments(values)
            has_tab = "tab" in values
            tab = values.get("tab")
            if has_tab and tab not in TABS:
                raise DomainError("invalid", "Unknown plan tab or invalid page size")
            if type(limit) is not int or not 1 <= limit <= projections.PLAN_INDEX_MAX:
                raise DomainError("invalid", f"limit must be an integer between 1 and {projections.PLAN_INDEX_MAX}")
            if after is not None:
                projections._decode_plan_index_cursor(after, "after")
            elif before is not None:
                projections._decode_plan_index_cursor(before, "before")
            wildcard, tags = _parse_if_none_match(request)
            def run(db):
                wm = projections.plan_index_watermark(db)
                etag = _make_etag(request, "plan-index", tab if has_tab else None, after, before, limit, wm,
                                  service._base_url, projections.MAX_PAGE_BYTES)
                if _concrete_etag_matches(tags, etag):
                    return None, etag
                page = (read_tab(db, tab, after, before, limit) if has_tab
                        else projections.read_plan_index(db, after, before, limit))
                return page, etag
            data, etag = service._run_read(run)
            if data is None:
                return _not_modified(etag)
            response = _bounded_json(data, extra_headers={"ETag": etag})
            if wildcard:
                return _not_modified(etag)
            if request.method == "HEAD":
                return Response(headers=dict(response.headers))
            return response
        return _public_read(read)

    def api_plan(request):
        def read():
            plan_id = request.path_params["plan_id"]
            values = _query(request, {"readiness"})
            readiness = False
            if values:
                if values["readiness"] != "1":
                    raise DomainError("invalid", "Unknown readiness option")
                readiness = True
            wildcard, tags = _parse_if_none_match(request)
            def run(db):
                fence = projections.plan_fence(db, plan_id)
                # The JSON includes the global sequence. Only the paging fence
                # remains stable when an unrelated plan publishes an event.
                etag = _make_etag(request, "plan", plan_id, readiness, fence, projections._store_sequence(db),
                                  service._base_url, projections.MAX_PAGE_BYTES,
                                  projections.COORDINATION_SUMMARY_LIMIT, weak=readiness)
                if _concrete_etag_matches(tags, etag):
                    return None, etag, fence
                data = (projections.dashboard_plan(db, plan_id, fence=fence) if readiness
                        else projections.project_plan(db, plan_id))
                return data, etag, fence
            data, etag, fence = service._run_read(run)
            headers = {"X-Plan-Fence": fence}
            if data is None:
                return _not_modified(etag, extra_headers=headers)
            response = _bounded_json(data, extra_headers={"ETag": etag, **headers})
            if wildcard:
                return _not_modified(etag, extra_headers=headers)
            if request.method == "HEAD":
                return Response(headers=dict(response.headers))
            return response
        return _public_read(read)

    def api_plan_bundle(request):
        def read():
            plan_id = request.path_params["plan_id"]
            poll_fields = {"after", "epoch", "generation"}
            validators = {"known_fence", "known_sequence", "warnings_key"}
            values = _query(
                request,
                poll_fields | validators | {"coordination_limit", "events_limit", "events_mode", "include_warnings", "fence"},
            )
            if "fence" in values and values != {"fence": "1"}:
                raise DomainError("invalid", "Unknown fence option")
            if "events_mode" in values and values["events_mode"] not in ("ascending", "tail"):
                raise DomainError("invalid", "Unknown events_mode option")
            if "include_warnings" in values and values["include_warnings"] != "1":
                raise DomainError("invalid", "Unknown include_warnings option")
            if (poll_fields | validators) & values.keys() and not all(values.get(k) for k in poll_fields):
                raise DomainError("invalid", "An event watermark requires an epoch and generation")
            after = _integer(values, "after", 0)
            if not 0 <= after <= 2**63 - 1:
                raise DomainError("invalid", "Invalid event watermark")
            known_sequence = _integer(values, "known_sequence", -1)
            if "known_sequence" in values and (not values.get("known_fence") or not after <= known_sequence <= 2**63 - 1):
                raise DomainError("invalid", "Invalid cached publication")
            warnings_key = values.get("warnings_key")
            if "warnings_key" in values:
                if not values.get("known_fence") or not re.fullmatch(r"[\x21-\x7e]{1,128}", warnings_key or ""):
                    raise DomainError("invalid", "Invalid warnings validator")
            include_warnings = (values.get("include_warnings") == "1") or ("warnings_key" in values)
            events_mode = values.get("events_mode", "ascending")
            coord_limit = _integer(values, "coordination_limit", projections.COORDINATION_PAGE_MAX)
            events_limit = _integer(values, "events_limit", -1) if "events_limit" in values else None

            def run(db):
                fence = projections.plan_fence(db, plan_id)
                if "fence" in values:
                    return projections.dashboard_plan_fence(db, plan_id), fence
                return projections.dashboard_plan_bundle(
                    db, plan_id, fence=fence, coordination_limit=coord_limit, events_limit=events_limit,
                    events_mode=events_mode, include_warnings=include_warnings,
                    stale_seconds=service._stale_seconds, after=after, epoch=values.get("epoch"),
                    generation=values.get("generation"), known_fence=values.get("known_fence"),
                ), fence

            data, fence = service._run_read(run)
            headers = {**HEADERS, "X-Plan-Fence": fence}
            if data.get("unchanged"):
                if include_warnings:
                    current_wkey = data["warnings_key"]
                    headers["X-Warnings-Key"] = current_wkey
                    if data["store_sequence"] == known_sequence and warnings_key is not None and warnings_key == current_wkey:
                        return Response(status_code=204, headers=headers)
                    encoded = json.dumps(
                        data, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                    ).encode("utf-8")
                    if len(encoded) > projections.MAX_PAGE_BYTES:
                        # Defer oversized warnings cleanly so the client can fall back to /recovery-warnings.
                        fallback_data = {
                            "unchanged": True,
                            "fence": fence,
                            "store_sequence": data["store_sequence"],
                            "recovery_warnings": None,
                        }
                        headers.pop("X-Warnings-Key", None)
                        encoded = json.dumps(
                            fallback_data, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                        ).encode("utf-8")
                    if request.method == "HEAD":
                        return Response(
                            media_type="application/json",
                            headers={**headers, "Content-Length": str(len(encoded))},
                        )
                    return Response(content=encoded, media_type="application/json", headers=headers)
                if data["store_sequence"] == known_sequence:
                    return Response(status_code=204, headers=headers)
            elif isinstance(data.get("recovery_warnings"), dict):
                wkey = data.get("warnings_key")
                headers["X-Warnings-Key"] = (
                    wkey if isinstance(wkey, str) else projections.recovery_warnings_key(data["recovery_warnings"])
                )
            encoded = json.dumps(
                data, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            ).encode("utf-8")
            if len(encoded) > projections.MAX_PAGE_BYTES:
                raise DomainError("limit_exceeded", "The public result exceeds the response limit")
            if request.method == "HEAD":
                return Response(
                    media_type="application/json",
                    headers={**headers, "Content-Length": str(len(encoded))},
                )
            return Response(content=encoded, media_type="application/json", headers=headers)
        return _public_read(read)

    def api_coordination(request):
        def read():
            plan_id = request.path_params["plan_id"]
            values = _query(request, {"after", "limit"})
            after = values.get("after")
            limit = _integer(values, "limit", 100)
            def run(db):
                if type(limit) is not int or not 1 <= limit <= projections.COORDINATION_PAGE_MAX:
                    raise DomainError("invalid", f"limit must be an integer between 1 and {projections.COORDINATION_PAGE_MAX}")
                if after is not None:
                    projections.decode_cursor(after, allow_fence=True)
                fence = projections.plan_fence(db, plan_id)
                page = projections.read_coordination_page(db, plan_id, after, limit, plan_scoped_fence=True, fence=fence)
                return page, fence
            page, fence = service._run_read(run)
            return _bounded_json(page, extra_headers={"X-Plan-Fence": fence})
        return _public_read(read)

    def api_events(request):
        def read():
            values = _query(request, {"after", "before", "limit", "epoch", "generation"})
            if "epoch" in values or "generation" in values:
                if "before" not in values or not values.get("epoch") or not values.get("generation"):
                    raise DomainError("invalid", "Older event pages require both epoch and generation when supplied")
            if "after" in values and "before" in values:
                raise DomainError("invalid", "after and before are mutually exclusive")
            after = _integer(values, "after", 0) if "after" in values else None
            before = _integer(values, "before", 0) if "before" in values else None
            limit = _integer(values, "limit", 100)
            plan_id = request.path_params["plan_id"]
            data = service._run_read(
                lambda db: projections.read_events_page(
                    db, plan_id, after=after, before=before, limit=limit, max_bytes=projections.MAX_PAGE_BYTES,
                    epoch=values.get("epoch"), generation=values.get("generation"),
                )
            )
            encoded = json.dumps(
                data, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            ).encode("utf-8")
            if len(encoded) > projections.MAX_PAGE_BYTES:
                raise DomainError("limit_exceeded", "The public result exceeds the response limit")
            if request.method == "HEAD":
                return Response(
                    media_type="application/json",
                    headers={**HEADERS, "Content-Length": str(len(encoded))},
                )
            return Response(content=encoded, media_type="application/json", headers=HEADERS)
        return _public_read(read)

    def api_recovery_warnings(request):
        def read():
            plan_id = request.path_params["plan_id"]
            _query(request, set())
            def run(db):
                data = recovery.recovery_warnings(db, plan_id, service._clock(), service._stale_seconds)
                fence = projections.plan_fence(db, plan_id)
                return data, fence
            data, fence = service._run_read(run)
            response = _bounded_json(data, extra_headers={"X-Plan-Fence": fence})
            if request.method == "HEAD":
                return Response(headers=dict(response.headers))
            return response
        return _public_read(read)

    def script(request):
        return _static_response(request, "app.js", "text/javascript")

    def stylesheet(request):
        return _static_response(request, "style.css", "text/css")

    def measurements_stylesheet(request):
        return _static_response(request, "measurements.css", "text/css")

    return [Route("/", index, methods=["GET", "HEAD"]),
            Route("/api/plan-actions", action_endpoint(service), methods=["POST"]),
            Route("/measurements", measurements_page, methods=["GET", "HEAD"]),
            Route("/api/measurements", measurements_api, methods=["GET", "HEAD"]),
            Route("/plans/{plan_id}", plan_page, methods=["GET", "HEAD"]),
            Route("/api/plans", api_plans, methods=["GET", "HEAD"]),
            Route("/api/plan-index", api_plan_index, methods=["GET", "HEAD"]),
            Route("/api/plans/{plan_id}", api_plan, methods=["GET", "HEAD"]),
            Route("/api/plans/{plan_id}/bundle", api_plan_bundle, methods=["GET", "HEAD"]),
            Route("/api/plans/{plan_id}/coordination", api_coordination, methods=["GET", "HEAD"]),
            Route("/api/plans/{plan_id}/events", api_events, methods=["GET", "HEAD"]),
            Route("/api/plans/{plan_id}/recovery-warnings", api_recovery_warnings, methods=["GET", "HEAD"]),
            Route("/app.js", script, methods=["GET", "HEAD"]),
            Route("/measurements.css", measurements_stylesheet, methods=["GET", "HEAD"]),
            Route("/style.css", stylesheet, methods=["GET", "HEAD"])]
