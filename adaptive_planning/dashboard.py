"""Dashboard projections and the localhost owner action route."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from html import escape
from importlib import resources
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


def _asset(name: str) -> bytes:
    """Task 9 includes these same assets in the package; source checkouts reuse the original tree."""
    installed = resources.files("adaptive_planning").joinpath("assets", "dashboard", name)
    if installed.is_file():
        return installed.read_bytes()
    return (Path(__file__).resolve().parent.parent / "assets" / "dashboard" / name).read_bytes()


_CAVEMAN_STOP = {
    "the", "a", "an", "into", "with", "for", "from", "by", "to", "and", "of", "in",
    "on", "at", "is", "are", "be", "been", "this", "that", "its", "their", "current",
    "future", "optional", "authorized", "remaining", "work", "system", "initial",
}
_CAVEMAN_SUBS = (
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


def _caveman_ultra(text: str, max_words: int = 7) -> str:
    cleaned = re.sub(r"\s*\([^)]*\)", "", str(text).strip()).rstrip(".")
    for pat, rep in _CAVEMAN_SUBS:
        cleaned = re.sub(pat, rep, cleaned, flags=re.IGNORECASE)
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


def _make_etag(*parts, weak: bool = False) -> str:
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
    return Response(status_code=304, headers={**HEADERS, "ETag": etag, **(extra_headers or {})})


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

    def measurements_page(request):
        def read():
            from adaptive_planning.measurement_dashboard import COHORTS, render_measurement_limit, render_measurements
            is_api = request.url.path == "/api/measurements"
            allowed = {"plan_id", "after", "limit"} | (set() if is_api else {"cohort"})
            values = _query(request, allowed)
            cohort = values.get("cohort", "all" if values.get("plan_id") else "operational")
            if cohort not in COHORTS:
                raise DomainError("invalid", "Unsupported measurement cohort")
            plan_id = values.get("plan_id")
            try:
                data = service.read_measurements(plan_id, _integer(values, "after", 0), _integer(values, "limit", 100))
                response = _bounded_json(data)  # Bound the full report before cohort filtering.
            except DomainError as error:
                if is_api or error.code != "limit_exceeded":
                    raise
                return HTMLResponse(render_measurement_limit(bool(plan_id), TABS),
                                    status_code=413 if plan_id else 200, headers=HEADERS)
            if is_api:
                return response
            return HTMLResponse(render_measurements(data, cohort, values), headers=HEADERS)
        return _public_read(read)

    def index(request):
        def read():
            values = _query(request, {"limit", "after", "before", "tab"})
            tab = values.get("tab", "open")
            after, before, limit = _plan_index_arguments(values)
            chosen = limit if "limit" in values else None
            cursor = ("after", after) if after is not None else ("before", before) if before is not None else None
            try:
                page = tab_page(tab, after, before, limit)
            except DomainError as error:
                if error.code != "conflict":
                    raise
                return HTMLResponse(render_plan_index_restart(tab, chosen, cursor), status_code=409, headers=HEADERS)
            _bounded_json(page)  # Preserve the public response limit before rendering any subset.
            return HTMLResponse(render_compact_plan_index(
                page, chosen, cursor, owner_controls=request.scope.get("owner_controls", False)), headers=HEADERS)
        return _public_read(read)

    def plan_page(request):
        def read():
            view = service.read_plan(request.path_params["plan_id"])
            base = "/api/plans/" + quote(view.plan_id, safe="")
            attrs = {"mode": "service", "plan-id": view.plan_id, "plan-url": base + "?readiness=1",
                     "coordination-url": base + "/coordination", "events-url": base + "/events",
                     "recovery-warnings-url": base + "/recovery-warnings"}
            body = "<body " + " ".join(f'data-{key}="{escape(value, quote=True)}"'
                                          for key, value in attrs.items()) + ">"
            template = _asset("index.html").decode("utf-8")
            report = "/measurements?" + urlencode({"plan_id": view.plan_id})
            template = template.replace('href="/measurements"', f'href="{escape(report, quote=True)}"', 1)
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
                etag = _make_etag("plans", wm, service._base_url, projections.MAX_PAGE_BYTES)
                if _concrete_etag_matches(tags, etag):
                    return None, etag
                return {"plans": projections.list_plans(db, include_terminal=True)}, etag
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
                etag = _make_etag("plan-index", tab if has_tab else None, after, before, limit, wm,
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
                # The plan can be unchanged while another plan advances the store.
                # Return its sequence from the same read transaction, even on 304.
                sequence = projections._store_sequence(db)
                if readiness:
                    etag = _make_etag("plan", plan_id, True, fence, service._base_url,
                                      projections.MAX_PAGE_BYTES, projections.COORDINATION_SUMMARY_LIMIT,
                                      weak=True)
                else:
                    etag = _make_etag("plan", plan_id, False, fence, sequence,
                                      service._base_url, projections.MAX_PAGE_BYTES,
                                      projections.COORDINATION_SUMMARY_LIMIT)
                if _concrete_etag_matches(tags, etag):
                    return None, etag, fence, sequence
                data = (projections.dashboard_plan(db, plan_id, fence=fence) if readiness
                        else projections.project_plan(db, plan_id))
                return data, etag, fence, sequence
            data, etag, fence, sequence = service._run_read(run)
            headers = {"X-Plan-Fence": fence, "X-Store-Sequence": str(sequence)}
            if data is None:
                return _not_modified(etag, extra_headers=headers)
            response = _bounded_json(data, extra_headers={"ETag": etag, **headers})
            if wildcard:
                return _not_modified(etag, extra_headers=headers)
            if request.method == "HEAD":
                return Response(headers=dict(response.headers))
            return response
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
            plan_id = request.path_params["plan_id"]
            values = _query(request, {"after", "limit"})
            after = _integer(values, "after", 0)
            limit = _integer(values, "limit", 100)
            def run(db):
                events = projections.read_events(db, plan_id, after, limit)
                fence = projections.plan_fence(db, plan_id)
                return {"events": events}, fence
            data, fence = service._run_read(run)
            return _bounded_json(data, extra_headers={"X-Plan-Fence": fence})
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
        return Response(_asset("app.js"), media_type="text/javascript", headers=HEADERS)

    def stylesheet(request):
        return Response(_asset("style.css"), media_type="text/css", headers=HEADERS)

    def measurements_stylesheet(request):
        return Response(_asset("measurements.css"), media_type="text/css", headers=HEADERS)

    return [Route("/", index, methods=["GET", "HEAD"]),
            Route("/api/plan-actions", action_endpoint(service), methods=["POST"]),
            Route("/measurements", measurements_page, methods=["GET", "HEAD"]),
            Route("/api/measurements", measurements_page, methods=["GET", "HEAD"]),
            Route("/plans/{plan_id}", plan_page, methods=["GET", "HEAD"]),
            Route("/api/plans", api_plans, methods=["GET", "HEAD"]),
            Route("/api/plan-index", api_plan_index, methods=["GET", "HEAD"]),
            Route("/api/plans/{plan_id}", api_plan, methods=["GET", "HEAD"]),
            Route("/api/plans/{plan_id}/coordination", api_coordination, methods=["GET", "HEAD"]),
            Route("/api/plans/{plan_id}/events", api_events, methods=["GET", "HEAD"]),
            Route("/api/plans/{plan_id}/recovery-warnings", api_recovery_warnings, methods=["GET", "HEAD"]),
            Route("/app.js", script, methods=["GET", "HEAD"]),
            Route("/measurements.css", measurements_stylesheet, methods=["GET", "HEAD"]),
            Route("/style.css", stylesheet, methods=["GET", "HEAD"])]
