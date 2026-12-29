"""Shared planning service: idempotent command execution and immutable, bounded reads."""
from __future__ import annotations

import os
import sqlite3
import sys
import uuid
import weakref
import zlib
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timezone
from typing import Callable

import anyio.lowlevel
import anyio.to_thread
from starlette.applications import Starlette
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.routing import Mount
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from adaptive_planning.admin import load_service_token,resolve_store_hold
from adaptive_planning.config import Config, DEFAULT_STALE_SECONDS, RequestBoundary, http_allowlists

from adaptive_planning import attempts, checkpoints, dashboard, imports, lifecycle, plans, recovery, resources, reviews
from adaptive_planning.ownership import command_relay, require_kind_capabilities, require_orchestrator
from adaptive_planning.store import Store,store_is_held
from adaptive_planning.types import (
    Command,
    CoordinationPage,
    DomainError,
    Event,
    InstallationView,
    MutationReceipt,
    PlanId,
    PlanView,
    ReadyStep,
    WORKER_KINDS,
)

# Mutations share one transaction and the same domain authentication/replay authority.
HANDLERS: dict[str, Callable[[sqlite3.Connection, Command], MutationReceipt]] = {
    "resolve_store_hold": resolve_store_hold,
    "create_plan": plans.create_plan,
    "import_plan": imports.import_plan,
    "revise_plan": plans.revise_plan,
    "takeover": plans.takeover,
    "register_resource": resources.register_resource,
    "reconcile_resources": resources.reconcile_resources,
    "assign_step": attempts.assign_step,
    "bind_availability": attempts.bind_availability,
    "start_step": attempts.start_step,
    "report_activity": attempts.report_activity,
    "record_checkpoint": checkpoints.record_checkpoint,
    "resolve_reassessment": checkpoints.resolve_reassessment,
    "invalidate_result": checkpoints.invalidate_result,
    "resolve_invalidation": checkpoints.resolve_invalidation,
    "record_review": reviews.record_review,
    "accept_step": attempts.accept_step,
    "reserve_verification": reviews.reserve_verification,
    "release_resource_use": reviews.release_resource_use,
    "reopen_attempt": attempts.reopen_attempt,
    "sweep_stale": recovery.sweep_stale,
    "resolve_attempt": recovery.resolve_attempt,
    "append_late_evidence": recovery.append_late_evidence,
}


class _BatchRolledBack(Exception):
    """SQLite aborted a batch inside the write callback, before Store could commit."""


class PlanningService:
    def __init__(self, store: Store, *, base_url: str, clock: Callable[[], datetime],
                 stale_seconds: int = DEFAULT_STALE_SECONDS) -> None:
        if isinstance(stale_seconds, bool) or not isinstance(stale_seconds, int) or stale_seconds < 1:
            raise DomainError("invalid", "stale_seconds must be a positive integer")
        self._store = store
        self._base_url = base_url.rstrip("/")
        self._clock = clock
        self._stale_seconds = stale_seconds
        self._install_store_close_drain(store)

    def _install_store_close_drain(self, store: Store) -> None:
        services = getattr(store, "_trace_drain_services", None)
        if services is None:
            services = weakref.WeakSet()
            store._trace_drain_services = services
            original_close = store.close

            def close_with_trace_drain() -> None:
                if (
                    os.getpid() == getattr(store, "_birth_pid", os.getpid())
                    and not getattr(getattr(store, "_operation_local", None), "depth", 0)
                    and not getattr(store, "_closed", False)
                ):
                    transport_mod = sys.modules.get("adaptive_planning.transport")
                    if transport_mod is not None:
                        drain = getattr(transport_mod, "drain_traces", None)
                        if drain is not None:
                            for svc in list(services):
                                drain(svc)
                original_close()

            store.close = close_with_trace_drain  # type: ignore[method-assign]
        services.add(self)

    def close(self) -> None:
        self._store.close()

    def _run_write(self, operation: Callable[[sqlite3.Connection], object]) -> object:
        with plans.service_context(self._base_url, self._clock), attempts.activity_policy(self._stale_seconds):
            return self._store.write(operation)

    def _run_read(self, operation: Callable[[sqlite3.Connection], object]) -> object:
        with plans.service_context(self._base_url, self._clock):
            return self._store.read(operation)

    # ------------------------------------------------------------------ commands
    def execute(self, command: Command) -> MutationReceipt:
        return self._run_write(lambda db: self._execute(db, command))  # type: ignore[return-value]

    def manage_plan(self, action: str, target: dict) -> dict:
        return self._run_write(lambda db: lifecycle.manage_plan(db, action, target))  # type: ignore[return-value]

    def manage_plans(self, action: str, targets: list[dict]) -> list[dict]:
        if not isinstance(action, str) or action not in lifecycle._SUMMARIES:
            raise DomainError("invalid", "Unknown plan management action")
        if not isinstance(targets, (list, tuple)):
            raise DomainError("invalid", "Plan management targets must be a list")
        if not targets:
            self._store._check_open()
            return []

        def batch(db: sqlite3.Connection) -> list[dict]:
            try:
                return lifecycle.manage_plans(db, action, targets)
            except Exception as error:
                # Store owns COMMIT and hasn't reached it yet. A lost transaction
                # here means rollback, even for SQLITE_NOMEM (Python MemoryError).
                if db.in_transaction or getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
                    raise
                raise _BatchRolledBack from error

        try:
            return self._run_write(batch)  # type: ignore[return-value]
        except _BatchRolledBack:
            # Release the failed batch's traceback before allocating more memory.
            pass

        # Recheck every grant and revision with the original request key, once.
        results = []
        for target in targets:
            plan_id = lifecycle.target_plan_id(target)
            try:
                results.append(self.manage_plan(action, target))
            except DomainError as error:
                results.append(lifecycle.domain_failure(plan_id, error))
            except Exception:
                results.append(lifecycle.item_error(plan_id, "internal_error"))
        return results

    def _execute(self, db: sqlite3.Connection, command: Command) -> MutationReceipt:
        epoch = db.execute("SELECT epoch FROM installation WHERE id = 1").fetchone()[0]
        if command.epoch != epoch:
            raise DomainError("stale_epoch", "The installation epoch has changed; re-read service info")
        if command.kind not in HANDLERS:
            raise DomainError("unsupported", f"Command kind {command.kind!r} is not enabled")
        require_kind_capabilities(
            command.kind, command_relay(command), command.orchestrator_token, command.attempt_token)
        # The matrix leaves the orchestrator token only on orchestrator and relayed commands. Authentication
        # of the current owner, epoch and generation precedes exact replay, which precedes new-command checks.
        digest_scope = plans._command_digest_scope() if command.kind == "import_plan" else nullcontext()
        with digest_scope:
            try:
                authenticated_attempt = None
                if command.kind in WORKER_KINDS:
                    authenticated_attempt = attempts.require_attempt(db, command)
                elif command.orchestrator_token is not None:
                    require_orchestrator(db, command)
                replayed = plans.replay_request(db, command)
                if replayed is not None:
                    replayed = imports.import_replay(db, command, replayed)
                    return recovery.replacement_replay(db, command, replayed)
                if command.plan_id is not None and command.kind != "takeover" and lifecycle.is_archived(db, command.plan_id):
                    raise DomainError("held", "Restore the archived plan first")
                if authenticated_attempt is not None:
                    with attempts._authenticated_attempt(db, command, authenticated_attempt):
                        receipt = HANDLERS[command.kind](db, command)
                else:
                    receipt = HANDLERS[command.kind](db, command)
            except DomainError as error:
                if error.current_metadata is None and error.code in ("stale", "conflict") and command.plan_id:
                    try:
                        error.current_metadata = plans._metadata(db, command.plan_id)
                    except DomainError:
                        pass
                raise
            db.execute(
                "INSERT INTO requests (request_id, epoch, key, command_digest, plan_id, response_payload, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (str(uuid.uuid4()), epoch, command.key, plans.command_digest(command),
                 receipt.committed_metadata.plan_id,
                 plans.encode_response(imports.stored_receipt(db, command, receipt)), self._clock().isoformat()))
            return receipt

    # ------------------------------------------------------------------ reads
    def read_service_info(self) -> InstallationView:
        def run(db: sqlite3.Connection) -> InstallationView:
            epoch, version, host_id, hold, cutoff = db.execute(
                "SELECT epoch, schema_version, host_id, store_hold, restore_cutoff FROM installation WHERE id = 1"
            ).fetchone()
            return InstallationView(epoch=epoch, schema_version=version, host_id=host_id,
                                    dashboard_url=f"{self._base_url}/", store_hold=store_is_held(db),
                                    restore_cutoff=cutoff)
        return self._run_read(run)  # type: ignore[return-value]

    def list_plans(self, include_terminal: bool = False, *, max_bytes: int | None = None) -> tuple[PlanView, ...]:
        return self._run_read(lambda db: plans.list_plans(db, include_terminal, max_bytes=max_bytes))  # type: ignore[return-value]

    def read_plan(self, plan_id: PlanId) -> PlanView:
        return self._run_read(lambda db: plans.project_plan(db, plan_id))  # type: ignore[return-value]

    def check_plan_shell(self, plan_id: PlanId) -> PlanId:
        return self._run_read(lambda db: plans.check_plan_shell(db, plan_id))  # type: ignore[return-value]

    def read_plan_index(
        self, after: str | None = None, before: str | None = None, limit: int = plans.PLAN_INDEX_DEFAULT,
    ) -> dict:
        return self._run_read(  # type: ignore[return-value]
            lambda db: plans.read_plan_index(db, after, before, limit))

    def list_ready(self, plan_id: PlanId) -> tuple[ReadyStep, ...]:
        return self._run_read(lambda db: attempts.ready_steps(db, plan_id))  # type: ignore[return-value]

    def read_events(
        self, plan_id: PlanId, after: int = 0, limit: int = plans.EVENTS_LIMIT_DEFAULT,
    ) -> tuple[Event, ...]:
        return self._run_read(lambda db: plans.read_events(db, plan_id, after, limit))  # type: ignore[return-value]

    def read_coordination(
        self, plan_id: PlanId, after: str | None = None, limit: int = plans.COORDINATION_PAGE_DEFAULT,
    ) -> CoordinationPage:
        return self._run_read(  # type: ignore[return-value]
            lambda db: plans.read_coordination_page(db, plan_id, after, limit))

    def read_recovery_warnings(self, plan_id: PlanId) -> dict:
        return self._run_read(  # type: ignore[return-value]
            lambda db: recovery.recovery_warnings(db, plan_id, self._clock(), self._stale_seconds))

    def record_measurement(self, observation, orchestrator_token=None, attempt_token=None):
        from adaptive_planning.measurement_service import record
        return record(self, observation, orchestrator_token, attempt_token)

    def read_measurements(self, plan_id=None, after=0, limit=100):
        from adaptive_planning.measurement_service import read
        return read(self, plan_id, after, limit)

    def trace_measurement_call(self, tool, duration_ms, outcome):
        from adaptive_planning.measurement_service import trace
        trace(self, tool, duration_ms, outcome)


_GZIP_EXCLUDED_TYPES = frozenset({
    "application/gzip",
    "application/x-gzip",
    "application/zip",
    "audio/*",
    "font/woff",
    "font/woff2",
    "image/avif",
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/webp",
    "text/event-stream",
    "video/*",
})
_GZIP_LIMITER: anyio.lowlevel.RunVar[anyio.CapacityLimiter] = anyio.lowlevel.RunVar("_adaptive_planning_gzip_limiter")


def _gzip_limiter() -> anyio.CapacityLimiter:
    try:
        return _GZIP_LIMITER.get()
    except LookupError:
        limiter = anyio.CapacityLimiter(40)
        _GZIP_LIMITER.set(limiter)
        return limiter


def _accepts_gzip(scope: Scope) -> bool:
    values = [value.decode("latin-1") for name, value in scope.get("headers", ()) if name.lower() == b"accept-encoding"]
    return dashboard.accepts_gzip(values)


def _weaken_strong_etag(headers: MutableHeaders) -> None:
    etag = headers.get("etag")
    if etag is not None:
        stripped = etag.strip()
        if stripped and not stripped.startswith("W/"):
            headers["ETag"] = "W/" + stripped


def _is_below_minimum_size(headers: Headers, minimum_size: int) -> bool:
    raw = headers.get("content-length")
    if raw is None:
        return False
    try:
        length = int(raw.strip())
    except ValueError:
        return False
    return 0 <= length < minimum_size


def _is_excluded_type(content_type: str) -> bool:
    media = content_type.partition(";")[0].strip().lower()
    if not media:
        return False
    return media in _GZIP_EXCLUDED_TYPES or (media.partition("/")[0] + "/*") in _GZIP_EXCLUDED_TYPES


def _has_no_transform(headers: Headers) -> bool:
    for value in headers.getlist("cache-control"):
        for directive in value.split(","):
            if directive.strip().lower() == "no-transform":
                return True
    return False


def _add_vary_accept_encoding(headers: MutableHeaders) -> None:
    tokens = {
        token.strip().lower()
        for value in headers.getlist("vary")
        for token in value.split(",")
        if token.strip()
    }
    if "accept-encoding" not in tokens and "*" not in tokens:
        headers.add_vary_header("Accept-Encoding")


class GZipResponseMiddleware:
    """ASGI gzip compression that never buffers SSE/non-transform streams and always negotiates Vary."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        minimum_size: int = 512,
        compresslevel: int = 1,
        thread_minimum_size: int = 128 * 1024,
    ) -> None:
        self.app = app
        self.minimum_size = minimum_size
        self.compresslevel = compresslevel
        self.thread_minimum_size = thread_minimum_size

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        accepts = _accepts_gzip(scope)
        method = scope.get("method", "GET").upper()
        initial_message: Message | None = None
        passthrough = False
        started = False
        head_body_sent = False
        compressor: zlib._Compress | None = None

        def compress_single(data: bytes) -> bytes:
            comp = zlib.compressobj(self.compresslevel, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
            return comp.compress(data) + comp.flush()

        def compress_chunk(data: bytes, more_body: bool) -> bytes:
            nonlocal compressor
            if compressor is None:
                compressor = zlib.compressobj(self.compresslevel, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
            if more_body:
                return compressor.compress(data) + compressor.flush(zlib.Z_SYNC_FLUSH)
            return compressor.compress(data) + compressor.flush()

        async def run_compress(fn: Callable[..., bytes], *args) -> bytes:
            data = args[0]
            if len(data) >= self.thread_minimum_size:
                return await anyio.to_thread.run_sync(fn, *args, limiter=_gzip_limiter())
            return fn(*args)

        async def compressed_send(message: Message) -> None:
            nonlocal initial_message, passthrough, started, head_body_sent
            message_type = message["type"]
            if message_type == "http.response.start":
                status = message["status"]
                raw_headers = list(message.get("headers", ()))
                headers = Headers(raw=raw_headers)
                uncompressible = (
                    status < 200
                    or status in (204, 206, 304)
                    or "content-encoding" in headers
                    or _is_excluded_type(headers.get("content-type", ""))
                    or _has_no_transform(headers)
                )
                if uncompressible:
                    passthrough = True
                    started = True
                    await send(message)
                    return
                prepared = {**message, "headers": raw_headers}
                mutable_start = MutableHeaders(raw=raw_headers)
                _add_vary_accept_encoding(mutable_start)
                if not accepts:
                    passthrough = True
                    started = True
                    await send(prepared)
                    return
                if method == "HEAD":
                    if not _is_below_minimum_size(headers, self.minimum_size):
                        del mutable_start["Content-Length"]
                    passthrough = True
                    started = True
                    await send(prepared)
                    return
                initial_message = prepared
                return

            if passthrough:
                if method == "HEAD" and message_type == "http.response.body":
                    if not message.get("more_body", False) and not head_body_sent:
                        head_body_sent = True
                        await send({"type": "http.response.body", "body": b"", "more_body": False})
                    return
                await send(message)
                return

            if message_type == "http.response.pathsend":
                passthrough = True
                if not started and initial_message is not None:
                    started = True
                    await send(initial_message)
                await send(message)
                return

            if message_type != "http.response.body":
                await send(message)
                return

            body = message.get("body", b"")
            more_body = message.get("more_body", False)
            if not started:
                started = True
                assert initial_message is not None
                if not more_body and len(body) < self.minimum_size:
                    await send(initial_message)
                    await send(message)
                    return
                if not more_body:
                    compressed = await run_compress(compress_single, body)
                    if len(compressed) < len(body):
                        mutable = MutableHeaders(raw=initial_message["headers"])
                        mutable["Content-Encoding"] = "gzip"
                        mutable["Content-Length"] = str(len(compressed))
                        _weaken_strong_etag(mutable)
                        await send(initial_message)
                        await send({**message, "body": compressed})
                        return
                    await send(initial_message)
                    await send(message)
                    return
                chunk = await run_compress(compress_chunk, body, True)
                mutable = MutableHeaders(raw=initial_message["headers"])
                mutable["Content-Encoding"] = "gzip"
                del mutable["Content-Length"]
                _weaken_strong_etag(mutable)
                await send(initial_message)
                await send({**message, "body": chunk})
                return

            chunk = await run_compress(compress_chunk, body, more_body)
            await send({**message, "body": chunk})

        await self.app(scope, receive, compressed_send)


def build_app(config: Config) -> Starlette:
    """Compose one service authority, its dashboard and the official MCP app."""
    # Credential loading precedes even Store construction: ordinary startup never initializes it.
    token = load_service_token(config)
    clock = lambda: datetime.now(timezone.utc)
    store = Store(config.data_dir / "planning.sqlite", clock)
    try:
        return _compose_app(config, token, clock, store)
    except BaseException:
        store.close()
        raise


def _compose_app(config, token, clock, store):
    from mcp.server.transport_security import TransportSecuritySettings

    service = PlanningService(store, base_url=config.lan_base_url or config.base_url, clock=clock,
                              stale_seconds=config.stale_seconds)
    from adaptive_planning.transport import MCPHttpErrors, MCPServerDiagnostics, build_mcp, mcp_server_diagnostics
    from adaptive_planning.dashboard import dashboard_routes
    server = build_mcp(service)
    allowed_pairs = http_allowlists(config)
    mcp_app = server.streamable_http_app(
        streamable_http_path="/mcp", json_response=True, stateless_http=True,
        max_request_body_size=12 * 1024 * 1024,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                                    allowed_hosts=[host for host, _ in allowed_pairs],
                                                    allowed_origins=[origin for _, origin in allowed_pairs]),
        host="0.0.0.0",
    )

    @asynccontextmanager
    async def lifespan(app):
        try:
            with mcp_server_diagnostics():
                async with server.session_manager.run():
                    yield
        finally:
            service.close()

    async def public_server_error(request, error):
        # Starlette can answer before re-raising to the outer RequestBoundary. Ignore
        # exception text and use the boundary's same constant public failure shape.
        return JSONResponse({"error": {"code": "internal_error", "message": "The request could not be completed."}},
                            status_code=500, headers={"Cache-Control": "no-store"})

    app = Starlette(routes=[*dashboard_routes(service),
                            Mount("/", app=MCPHttpErrors(MCPServerDiagnostics(mcp_app)))], lifespan=lifespan,
                    exception_handlers={500: public_server_error})
    app.state.service = service
    app.state.mcp = server
    app.state.close = service.close
    # Starlette normally places ServerErrorMiddleware outside user middleware. Wrap the
    # complete eagerly built stack inside GZipResponseMiddleware and then RequestBoundary
    # so Host/Origin/Bearer checks run outermost and MCPHttpErrors inspects uncompressed JSON.
    app.middleware_stack = RequestBoundary(
        GZipResponseMiddleware(app.build_middleware_stack(), minimum_size=512, compresslevel=1),
        config,
        token,
    )
    return app
