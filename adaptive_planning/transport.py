"""Typed semantic tools over the official MCP server and the shared service authority."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import is_dataclass
import inspect
import json
import logging
import math
import os
import time
from threading import Lock, RLock
from types import FunctionType
from typing import Annotated, Any, Literal, NamedTuple, TYPE_CHECKING, get_args, get_origin
import weakref

import anyio
import pydantic_core
from mcp import MCPError
from mcp.server import MCPServer, ServerRequestContext
from mcp.server.context import CallNext, HandlerResult
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.server.mcpserver.resolve import find_resolved_parameters
from mcp.server.mcpserver.tools import Tool as _SdkTool
from mcp.server.mcpserver.utilities.context_injection import find_context_parameter
from mcp.server.mcpserver.utilities.func_metadata import FuncMetadata, func_metadata
from mcp.server.transport_security import (
    DEFAULT_MAX_REQUEST_BODY_SIZE,
    TransportSecurityMiddleware,
    TransportSecuritySettings,
)
from mcp.shared._callable_inspection import is_async_callable
from mcp.shared.inbound import (
    MCP_METHOD_HEADER,
    MCP_NAME_HEADER,
    MCP_PROTOCOL_VERSION_HEADER,
    find_invalid_x_mcp_header,
)
from mcp.shared.tool_name_validation import validate_and_warn_tool_name
from mcp.types import CallToolResult, ErrorData, JSONRPCError, ListToolsResult, TextContent, Tool as MCPTool, ToolAnnotations
from mcp_types import methods as _mcp_methods
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, StrictBool, StrictInt, ValidationError, WithJsonSchema
from pydantic.fields import FieldInfo
from starlette.types import ASGIApp, Receive, Scope, Send

from adaptive_planning import plans, types as domain
from adaptive_planning.types import DomainError, Metadata, PlanView, parse_command

if TYPE_CHECKING:
    from adaptive_planning.app import PlanningService

_LOG = logging.getLogger("adaptive_planning.transport")
_READ_NAMES = frozenset({"read_service_info", "list_plans", "read_plan_index", "read_plan", "read_events",
                         "list_ready", "read_coordination", "read_measurements"})
_OBSERVATION_WRITES = frozenset({"record_measurement"})
_ARGUMENTS = {
    "read_measurements": frozenset({"plan_id", "after", "limit"}),
    "record_measurement": frozenset({"observation"}),
    "read_service_info": frozenset(), "list_plans": frozenset({"include_terminal"}),
    "read_plan_index": frozenset({"after", "before", "limit"}),
    "read_plan": frozenset({"plan_id"}), "read_events": frozenset({"plan_id", "after", "limit"}),
    "list_ready": frozenset({"plan_id"}), "read_coordination": frozenset({"plan_id", "after", "limit"}),
    "create_plan": frozenset({"command"}), "import_plan": frozenset({"command"}), "revise_plan": frozenset({"command"}), "takeover": frozenset({"command"}),
    "register_resource": frozenset({"command"}), "reconcile_resources": frozenset({"command"}),
    "assign_step": frozenset({"command"}),
    "bind_availability": frozenset({"command"}), "start_step": frozenset({"command"}),
    "report_activity": frozenset({"command"}),
    "record_checkpoint": frozenset({"command"}),
    "resolve_reassessment": frozenset({"command"}), "invalidate_result": frozenset({"command"}),
    "resolve_invalidation": frozenset({"command"}),
    "record_review": frozenset({"command"}), "reserve_verification": frozenset({"command"}),
    "accept_step": frozenset({"command"}),
    "release_resource_use": frozenset({"command"}), "reopen_attempt": frozenset({"command"}),
    "sweep_stale": frozenset({"command"}), "resolve_attempt": frozenset({"command"}),
    "append_late_evidence": frozenset({"command"}),
    "resolve_store_hold": frozenset({"command"}),
}
_MESSAGES = {
    "invalid": "Tool arguments are invalid.", "not_found": "The requested planning record was not found.",
    "conflict": "The command conflicts with current state.", "forbidden": "The command is not authorized.",
    "fenced": "The ownership grant is no longer current.", "stale_epoch": "The installation epoch has changed.",
    "stale": "The planning metadata is no longer current.", "held": "The operation is held.",
    "resource_conflict": "The requested resources conflict.", "busy": "The planning store is busy.",
    "schema_newer": "The store schema is newer than this service.", "handoff_conflict": "The handoff conflicts with current state.",
    "limit_exceeded": "The public result exceeds the response limit.", "unsupported": "The operation is not enabled.",
    "duplicate_candidate": "A possible duplicate plan exists; supply an explicit new plan intent.",
    "history_incomplete": "The public planning history is incomplete.",
    "internal_error": "The tool could not be completed.",
}
_PROTOCOL_MESSAGES = {-32700: "Parse error", -32600: "Invalid request", -32601: "Method not found",
                      -32602: "Invalid request parameters", -32603: "Internal error"}
_SDK_LOGGER_NAMES = ("mcp.server._streamable_http_modern", "mcp.server.runner")
_SDK_LOG_SCOPE = ContextVar("planning_sdk_log_scope", default=False)
_SDK_LOG_LOCK = RLock()
_SDK_LOG_USERS = 0


class _OwnedSdkLogs(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # These pinned server channels can log peer notification names before
        # middleware. Suppress their diagnostics only in our owned context.
        return not _SDK_LOG_SCOPE.get()


_SDK_LOG_FILTER = _OwnedSdkLogs()


@contextmanager
def mcp_server_diagnostics():
    """Contain SDK diagnostics across owned requests, background tasks and lifespan."""
    global _SDK_LOG_USERS
    with _SDK_LOG_LOCK:
        if _SDK_LOG_USERS == 0:
            for name in _SDK_LOGGER_NAMES:
                logging.getLogger(name).addFilter(_SDK_LOG_FILTER)
        _SDK_LOG_USERS += 1
    token = _SDK_LOG_SCOPE.set(True)
    try:
        yield
    finally:
        _SDK_LOG_SCOPE.reset(token)
        with _SDK_LOG_LOCK:
            _SDK_LOG_USERS -= 1
            if _SDK_LOG_USERS == 0:
                for name in _SDK_LOGGER_NAMES:
                    logging.getLogger(name).removeFilter(_SDK_LOG_FILTER)


class MCPServerDiagnostics:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        with mcp_server_diagnostics():
            await self.app(scope, receive, send)


class MCPHttpErrors:
    """Project only the official HTTP child's bounded JSON error responses."""

    def __init__(self, app: ASGIApp, *, max_error_body_bytes: int = 64 * 1024) -> None:
        self.app = app
        self.max_error_body_bytes = max_error_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = None
        body = bytearray()
        project = False
        failed = False

        async def projected_send(message):
            nonlocal start, project, failed
            if failed:
                # No fallback from inside the SDK may publish the original diagnostic.
                raise DomainError("internal_error", "The protocol error response could not be completed.") from None
            if message["type"] == "http.response.start":
                headers = dict(message.get("headers", ()))
                content_type = headers.get(b"content-type", b"").split(b";", 1)[0].lower()
                project = message["status"] >= 400 and content_type == b"application/json"
                if project:
                    start = dict(message)
                    return
            elif message["type"] == "http.response.body" and project:
                chunk = message.get("body", b"")
                if len(body) + len(chunk) > self.max_error_body_bytes:
                    failed = True
                    raise DomainError("limit_exceeded", "The protocol error response exceeds the diagnostic limit.") from None
                body.extend(chunk)
                if message.get("more_body", False):
                    return
                try:
                    original = JSONRPCError.model_validate_json(body)
                except ValidationError:
                    failed = True
                    raise DomainError("internal_error", "The protocol error response is not valid.") from None
                projected = JSONRPCError(jsonrpc="2.0", id=original.id, error=ErrorData(
                    code=original.error.code,
                    message=_PROTOCOL_MESSAGES.get(original.error.code, "The protocol request could not be completed.")))
                payload = projected.model_dump_json(by_alias=True, exclude_unset=True).encode("utf-8")
                start["headers"] = [(key, value) for key, value in start["headers"] if key.lower() != b"content-length"]
                start["headers"].append((b"content-length", str(len(payload)).encode("ascii")))
                await send(start)
                await send({"type": "http.response.body", "body": payload})
                return
            await send(message)

        await self.app(scope, receive, projected_send)


async def _safe_protocol_errors(ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
    # The official public middleware seam wraps unknown methods and params validation.
    # Leave IDs, dispatch and error serialization to the SDK; retain codes, omit peer data.
    try:
        return await call_next(ctx)
    except MCPError as error:
        code = error.code
    except ValidationError:
        code = -32602
    except Exception:
        code = -32603
    _LOG.warning("protocol rejected: code=%d", code)
    raise MCPError(code=code, message=_PROTOCOL_MESSAGES.get(code, "The protocol request could not be completed.")) from None


class _InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class _CreatePayload(_InputModel):
    creation_id: str
    draft: dict[str, Any]
    new_plan_intent: str | None


class _RevisePayload(_InputModel):
    draft: dict[str, Any]
    reason: str
    authorization_change: dict[str, Any] | None
    retire_steps: list[dict[str, Any]] = Field(default_factory=list)


class _TakeoverPayload(_InputModel):
    expected_ownership_version: int
    reason: str


class _ResourceClaimInput(_InputModel):
    host_id: str
    kind: Literal["repository", "workspace", "external"]
    device: int | None
    inode: int | None
    canonical_path: str | None = Field(repr=False)
    case_insensitive: bool
    repository_id: str | None
    external_identity: str | None = Field(repr=False)


class _RegisterResourcePayload(_InputModel):
    claim: _ResourceClaimInput


class _ReconcileResourcesPayload(_InputModel):
    resource_ids: list[str]
    canonical_claim: _ResourceClaimInput
    reason: str


class _ExecutionContextInput(_InputModel):
    kind: Literal["repository", "non-repository", "external-only", "read-only"]
    repository_id: str | None
    workspace_id: str | None
    repository_exclusive: bool
    external_ids: list[str]
    writes: bool
    checked_base: str | None


class _ExecutionContextClaimsInput(_InputModel):
    kind: Literal["repository", "non-repository", "external-only", "read-only"]
    repository_claim: _ResourceClaimInput | None
    workspace_claim: _ResourceClaimInput | None
    repository_exclusive: bool
    external_claims: list[_ResourceClaimInput]
    writes: bool
    checked_base: str | None


class _DocumentRefInput(_InputModel):
    path: str
    branch: str | None
    commit: str | None
    version: str
    task_id: str | None


class _ImportPayload(_InputModel):
    host_id: str
    source_directory_id: str | None
    source_directory_claim: _ResourceClaimInput | None
    original_task_id: str
    original_snapshot: dict[str, Any]
    provenance: _DocumentRefInput
    writers_stopped: str
    known_contexts: dict[str, _ExecutionContextInput | _ExecutionContextClaimsInput]


class _AssignStepPayload(_InputModel):
    step_id: str
    assignee: str
    context: _ExecutionContextInput


class _ArtifactInput(_InputModel):
    kind: Literal["code", "document", "data", "observation"]
    identity: str
    version: str
    digest: str | None
    summary: str


class _EvidenceInput(_InputModel):
    summary: str
    artifact: _ArtifactInput | None
    workspace_id: str | None
    check: str
    result: Literal["passed", "failed", "blocked", "observation"]
    limitations: list[str]
    blockers: list[str]


class _AvailabilityInput(_InputModel):
    prerequisite: str
    result_version: str
    method: Literal["ancestor", "merge", "cherry-pick", "equivalent", "observation"]
    checked_base: str
    artifact_digest: str | None
    evidence: _EvidenceInput


class _BindAvailabilityPayload(_InputModel):
    bindings: list[_AvailabilityInput]
    checked_base: str


class _ActivityPayload(_InputModel):
    origin_worker: str
    relay: str | None
    observed_activity: str


class _ReassessmentInput(_InputModel):
    summary: str
    facts: list[str]
    assumptions: list[str]
    disposition: Literal["unchanged", "material"]
    reason: str
    affected_steps: list[str]
    unbounded: StrictBool
    proposed_draft: dict[str, Any] | None


class _CheckpointInput(_InputModel):
    outcome: Literal["passed", "failed", "blocked"]
    check: str
    evidence: list[_EvidenceInput]
    reassessment: _ReassessmentInput
    origin_worker: str
    relay: str | None
    artifact: _ArtifactInput | None


class _RecordCheckpointPayload(_InputModel):
    checkpoint: _CheckpointInput


class _ResolveReassessmentPayload(_InputModel):
    checkpoint_id: str
    decision: Literal["apply", "reject", "hold"]
    reason: str
    draft: dict[str, Any] | None
    affected_steps: list[str]
    unbounded: StrictBool


class _InvalidateResultPayload(_InputModel):
    step_id: str
    result_version: str
    reason: str
    evidence: list[_EvidenceInput]


class _ResolveInvalidationPayload(_InputModel):
    invalidation_id: str
    affected_step_id: str
    disposition: Literal["revalidated", "superseded", "replanned"]
    corrective_step_id: str | None
    corrected_result_version: str | None
    evidence: list[_EvidenceInput]
    reason: str


class _ReviewInput(_InputModel):
    reviewer: str
    artifact: _ArtifactInput
    verdict: Literal["passed", "failed"]
    findings: list[str]
    evidence: list[_EvidenceInput]
    verification_use_id: str | None


class _RecordReviewPayload(_InputModel):
    step_id: str
    review: _ReviewInput


class _AcceptStepPayload(_InputModel):
    step_id: str
    artifact: _ArtifactInput
    stopped_resource_ids: list[str]
    stopped_reason: str | None


class _ReserveVerificationPayload(_InputModel):
    step_id: str
    verifier: str
    context: _ExecutionContextInput
    handoff_from: str | None
    stopped_reason: str | None


class _ReleaseResourceUsePayload(_InputModel):
    use_id: str
    resource_ids: list[str]
    reason: str
    stopped: StrictBool


class _ReopenAttemptPayload(_InputModel):
    reason: str


class _SweepStalePayload(_InputModel):
    pass


class _ResolveAttemptPayload(_InputModel):
    resolution: Literal["confirm-owner", "replace", "reject", "release", "attach-context"]
    reason: str
    next_step_state: Literal["pending", "blocked", "retired"]
    stopped_resource_ids: list[str]
    replacement_assignee: str | None
    replacement_context: _ExecutionContextInput | None
    attached_context: dict[str, Any] | None = None


class _AppendLateEvidencePayload(_InputModel):
    origin_attempt_id: str
    evidence: list[_EvidenceInput]
    stopped_resource_ids: list[str]
    reason: str


class _HostWorkInput(_InputModel):
    work_id: str
    actor: str
    state: Literal['running','stopped','unknown']
    resource_ids: list[str]
    resource_claims: list[_ResourceClaimInput]
    evidence: list[_EvidenceInput]


class _ResourceResolutionInput(_InputModel):
    use_id: str | None
    absent_work_id: str | None
    resource_ids: list[str]
    resolution: Literal['stopped','isolated','unresolved']
    reason: str


class _ResolveStoreHoldPayload(_InputModel):
    backup_cutoff: str
    inventory_complete: StrictBool
    absent_work_inventory: list[_HostWorkInput]
    resource_resolutions: list[_ResourceResolutionInput]
    reason: str


class _Envelope(_InputModel):
    epoch: str
    key: str
    actor: str
    plan_id: str | None = None
    generation: str | None = None
    expected_revision: int | None = None
    ownership_version: int | None = None
    orchestrator_token: str | None = Field(default=None, repr=False)
    attempt_id: str | None = None
    attempt_token: str | None = Field(default=None, repr=False)
    attempt_version: int | None = None
    definition_version: str | None = None


class CreatePlanInput(_Envelope):
    kind: Literal["create_plan"]
    payload: _CreatePayload


class ImportPlanInput(_Envelope):
    kind: Literal["import_plan"]
    payload: _ImportPayload


class RevisePlanInput(_Envelope):
    kind: Literal["revise_plan"]
    payload: _RevisePayload


class TakeoverInput(_Envelope):
    kind: Literal["takeover"]
    payload: _TakeoverPayload


class RegisterResourceInput(_Envelope):
    kind: Literal["register_resource"]
    payload: _RegisterResourcePayload


class ReconcileResourcesInput(_Envelope):
    kind: Literal["reconcile_resources"]
    payload: _ReconcileResourcesPayload


class AssignStepInput(_Envelope):
    kind: Literal["assign_step"]
    payload: _AssignStepPayload


class BindAvailabilityInput(_Envelope):
    kind: Literal["bind_availability"]
    payload: _BindAvailabilityPayload


class StartStepInput(_Envelope):
    kind: Literal["start_step"]
    payload: _ActivityPayload


class ReportActivityInput(_Envelope):
    kind: Literal["report_activity"]
    payload: _ActivityPayload


class RecordCheckpointInput(_Envelope):
    kind: Literal["record_checkpoint"]
    payload: _RecordCheckpointPayload


class ResolveReassessmentInput(_Envelope):
    kind: Literal["resolve_reassessment"]
    payload: _ResolveReassessmentPayload


class InvalidateResultInput(_Envelope):
    kind: Literal["invalidate_result"]
    payload: _InvalidateResultPayload


class ResolveInvalidationInput(_Envelope):
    kind: Literal["resolve_invalidation"]
    payload: _ResolveInvalidationPayload


class RecordReviewInput(_Envelope):
    kind: Literal["record_review"]
    payload: _RecordReviewPayload


class AcceptStepInput(_Envelope):
    kind: Literal["accept_step"]
    payload: _AcceptStepPayload


class ReserveVerificationInput(_Envelope):
    kind: Literal["reserve_verification"]
    payload: _ReserveVerificationPayload


class ReleaseResourceUseInput(_Envelope):
    kind: Literal["release_resource_use"]
    payload: _ReleaseResourceUsePayload


class ReopenAttemptInput(_Envelope):
    kind: Literal["reopen_attempt"]
    payload: _ReopenAttemptPayload


class SweepStaleInput(_Envelope):
    kind: Literal["sweep_stale"]
    payload: _SweepStalePayload


class ResolveAttemptInput(_Envelope):
    kind: Literal["resolve_attempt"]
    payload: _ResolveAttemptPayload


class AppendLateEvidenceInput(_Envelope):
    kind: Literal["append_late_evidence"]
    payload: _AppendLateEvidencePayload


class ResolveStoreHoldInput(_Envelope):
    kind: Literal['resolve_store_hold']
    payload: _ResolveStoreHoldPayload


_MUTATION_INPUT_MODELS: dict[str, type[_Envelope]] = {
    "create_plan": CreatePlanInput,
    "import_plan": ImportPlanInput,
    "revise_plan": RevisePlanInput,
    "takeover": TakeoverInput,
    "register_resource": RegisterResourceInput,
    "reconcile_resources": ReconcileResourcesInput,
    "assign_step": AssignStepInput,
    "bind_availability": BindAvailabilityInput,
    "start_step": StartStepInput,
    "report_activity": ReportActivityInput,
    "record_checkpoint": RecordCheckpointInput,
    "resolve_reassessment": ResolveReassessmentInput,
    "invalidate_result": InvalidateResultInput,
    "resolve_invalidation": ResolveInvalidationInput,
    "record_review": RecordReviewInput,
    "accept_step": AcceptStepInput,
    "reserve_verification": ReserveVerificationInput,
    "release_resource_use": ReleaseResourceUseInput,
    "reopen_attempt": ReopenAttemptInput,
    "sweep_stale": SweepStaleInput,
    "resolve_attempt": ResolveAttemptInput,
    "append_late_evidence": AppendLateEvidenceInput,
    "resolve_store_hold": ResolveStoreHoldInput,
}

CommandInput = Annotated[CreatePlanInput | ImportPlanInput | RevisePlanInput | TakeoverInput | RegisterResourceInput | ReconcileResourcesInput | AssignStepInput
                         | BindAvailabilityInput | StartStepInput | ReportActivityInput | RecordCheckpointInput
                         | ResolveReassessmentInput | InvalidateResultInput | ResolveInvalidationInput
                         | RecordReviewInput | AcceptStepInput | ReserveVerificationInput | ReleaseResourceUseInput | ReopenAttemptInput
                         | SweepStaleInput | ResolveAttemptInput | AppendLateEvidenceInput | ResolveStoreHoldInput,
                         Field(discriminator="kind")]
_PUBLIC_FIELDS = frozenset({"command", "kind", "payload", *_Envelope.model_fields,
                           *_CreatePayload.model_fields, *_ImportPayload.model_fields, *_RevisePayload.model_fields, *_TakeoverPayload.model_fields,
                           *_ResourceClaimInput.model_fields, *_RegisterResourcePayload.model_fields,
                           *_ReconcileResourcesPayload.model_fields,
                           *_ExecutionContextInput.model_fields, *_ExecutionContextClaimsInput.model_fields,
                           *_DocumentRefInput.model_fields, *_AssignStepPayload.model_fields,
                           *_ArtifactInput.model_fields, *_EvidenceInput.model_fields, *_AvailabilityInput.model_fields,
                           *_AcceptStepPayload.model_fields,
                           *_BindAvailabilityPayload.model_fields, *_ActivityPayload.model_fields,
                           *_ReassessmentInput.model_fields, *_CheckpointInput.model_fields, *_RecordCheckpointPayload.model_fields,
                           *_ResolveReassessmentPayload.model_fields, *_InvalidateResultPayload.model_fields,
                           *_ResolveInvalidationPayload.model_fields,
                           *_ReviewInput.model_fields, *_RecordReviewPayload.model_fields,
                           *_ReserveVerificationPayload.model_fields, *_ReleaseResourceUsePayload.model_fields,
                           *_ReopenAttemptPayload.model_fields,
                           *_SweepStalePayload.model_fields, *_ResolveAttemptPayload.model_fields,
                           *_AppendLateEvidencePayload.model_fields,
                           *_HostWorkInput.model_fields, *_ResourceResolutionInput.model_fields, *_ResolveStoreHoldPayload.model_fields,
                           "plan_id", "include_terminal", "after", "limit", *_ARGUMENTS,
                           "observation", "source_record_id", "observed_at", "checkpoint_sequence", "data"})


# Explicit public shapes: adding a DTO or field requires a public-contract decision.
# Input-only/internal command envelopes and private receipts are never projected here.
_PUBLIC_DTOS = {
    domain.InstallationView: ("epoch", "schema_version", "host_id", "dashboard_url", "store_hold", "restore_cutoff"),
    Metadata: ("epoch", "plan_id", "generation", "revision", "ownership_version", "dashboard_url"),
    domain.ArtifactRef: ("kind", "identity", "version", "digest", "summary"),
    domain.DocumentRef: ("path", "branch", "commit", "version", "task_id"),
    domain.StepDefinition: ("step_id", "title", "dependencies", "completion_check", "document", "definition_version", "review_required", "final_gate"),
    domain.RoadmapStage: ("stage_id", "title", "dependencies", "condition"),
    domain.Authorization: ("mode", "interval", "since_revision", "note", "baseline", "claimed"),
    domain.ReservationView: ("use_id", "plan_id", "attempt_id", "absent_work_id", "resource_ids", "actor", "writer_active", "unresolved", "repository_exclusive"),
    domain.ExecutionContext: ("kind", "repository_id", "workspace_id", "repository_exclusive", "external_ids", "writes", "checked_base"),
    domain.Evidence: ("summary", "artifact", "workspace_id", "check", "result", "limitations", "blockers"),
    domain.PlanDraft: ("objective", "acceptance_criteria", "constraints", "facts", "assumptions", "next_check", "authorization", "steps", "documents", "workspace_refs", "workflow", "horizon", "stop_reason", "block_reason", "roadmap"),
    domain.Reassessment: ("summary", "facts", "assumptions", "disposition", "reason", "affected_steps", "unbounded", "proposed_draft"),
    domain.Checkpoint: ("outcome", "check", "evidence", "reassessment", "origin_worker", "relay", "artifact"),
    domain.Review: ("reviewer", "artifact", "verdict", "findings", "evidence", "verification_use_id"),
    domain.ReviewView: ("plan_id", "step_id", "attempt_id", "definition_version", "recorded_sequence", "review"),
    domain.AttemptView: ("attempt_id", "step_id", "assignee", "state", "prior_state", "version", "definition_version", "last_activity", "context", "recovery_required", "result_version"),
    domain.HoldView: ("hold_id", "kind", "step_id", "source_id", "reason"),
    domain.InvalidationView: ("invalidation_id", "producer_step_id", "result_version", "affected_steps", "resolved_steps", "recorded_sequence"),
    domain.CoordinationItem: ("kind", "value"),
    domain.CoordinationPage: ("plan_id", "revision", "store_sequence", "items", "next_cursor", "total_counts"),
    domain.CoordinationView: ("attempts", "reservations", "holds", "reviews", "result_versions", "store_hold", "restore_cutoff", "ownership_actor", "ownership_version", "store_sequence", "next_cursor", "total_counts", "has_live_attempts", "has_unresolved_uses", "has_plan_holds"),
    PlanView: ("plan_id", "metadata", "draft", "legacy_snapshot", "legacy_publication", "coordination", "status", "published_at"),
    domain.Event: ("sequence", "plan_revision", "plan_id", "kind", "actor", "origin_worker", "relay", "published_at", "payload"),
    domain.ReadyStep: ("step_id", "ready", "reasons"),
}


_PUBLIC_DTO_FIELD_SETS = {cls: frozenset(fields) for cls, fields in _PUBLIC_DTOS.items()}
_PUBLIC_PRIMITIVES = frozenset((type(None), str, bool, int))


def _public_json(value: Any) -> Any:
    """Detach known public DTOs and JSON; refuse typed private or unknown shapes.

    Arbitrary valid JSON keys/prose remain user data. Flattened credentials cannot
    be distinguished from identical legitimate JSON without a new domain policy.
    """
    active: set[int] = set()
    primitives = _PUBLIC_PRIMITIVES
    dto_field_sets = _PUBLIC_DTO_FIELD_SETS
    frozen_dict = domain.FrozenDict
    plan_draft = domain.PlanDraft

    def reject():
        raise DomainError("internal_error", "The public result violates the release contract.") from None

    def convert(item):
        item_type = type(item)
        if item_type in primitives:
            return item
        if item_type is dict or item_type is frozen_dict:
            identity = id(item)
            if identity in active:
                reject()
            active.add(identity)
            try:
                result = {}
                for key, child in item.items():
                    if type(key) is not str:
                        reject()
                    result[key] = child if type(child) in primitives else convert(child)
                return result
            finally:
                active.remove(identity)
        if item_type is list or item_type is tuple:
            identity = id(item)
            if identity in active:
                reject()
            active.add(identity)
            try:
                return [child if type(child) in primitives else convert(child) for child in item]
            finally:
                active.remove(identity)
        if item_type is float:
            if not math.isfinite(item):
                reject()
            return item
        field_set = dto_field_sets.get(item_type)
        if field_set is not None:
            identity = id(item)
            if identity in active:
                reject()
            active.add(identity)
            try:
                attrs = item.__dict__
                if attrs.keys() != field_set:
                    reject()
                if item_type is plan_draft and attrs["roadmap"] is None:
                    return {
                        field: child if type(child) in primitives else convert(child)
                        for field, child in attrs.items()
                        if field != "roadmap"
                    }
                return {
                    field: child if type(child) in primitives else convert(child)
                    for field, child in attrs.items()
                }
            finally:
                active.remove(identity)
        if is_dataclass(item) or not isinstance(item, Mapping):
            reject()
        identity = id(item)
        if identity in active:
            reject()
        active.add(identity)
        try:
            result = {}
            for key, child in item.items():
                if type(key) is not str:
                    reject()
                result[key] = child if type(child) in primitives else convert(child)
            return result
        finally:
            active.remove(identity)

    try:
        return convert(value)
    except Exception:
        # No offending value, key, path, subclass name or recursive diagnostic escapes.
        reject()


def _error_payload(code: str, metadata: Metadata | None = None) -> dict[str, Any]:
    code = code if code in _MESSAGES else "internal_error"
    error: dict[str, Any] = {"code": code, "message": _MESSAGES[code]}
    if type(metadata) is Metadata:
        try:
            error["current_metadata"] = _public_json(metadata)
        except DomainError:
            # Preserve the safe domain code while omitting contaminated public metadata.
            pass
    return {"error": error}


def _validation_details(error: ValidationError) -> dict[str, Any]:
    # Removing input/context does not sanitize custom messages or peer-controlled locations.
    # Only known field names and numeric array positions survive; messages are constant.
    errors = error.errors(include_input=False, include_context=False, include_url=False)
    return {"validation_error_count": len(errors),
            "details": [{"loc": [part if type(part) is int or part in _PUBLIC_FIELDS else "input" for part in item["loc"]],
                         "message": "Invalid value."} for item in errors[:20]]}


class _ServiceToolError(ToolError):
    def __init__(self, error: DomainError) -> None:
        self.payload = _error_payload(error.code, error.current_metadata)
        super().__init__(self.payload["error"]["message"])


_TRACE_LOCK = Lock()
_TRACE_EXECUTOR: ThreadPoolExecutor | None = None
_TRACE_EXECUTOR_PID = os.getpid()
_TRACE_PENDING = 0
_SERVICE_PENDING_TRACES: weakref.WeakKeyDictionary[Any, set[Future]] = weakref.WeakKeyDictionary()
_MAX_TRACE_WORKERS = 4
_MAX_PENDING_TRACES = 1024


def _reset_trace_executor_after_fork() -> None:
    global _TRACE_LOCK, _TRACE_EXECUTOR, _TRACE_EXECUTOR_PID, _TRACE_PENDING, _SERVICE_PENDING_TRACES
    _TRACE_LOCK = Lock()
    _TRACE_EXECUTOR = None
    _TRACE_EXECUTOR_PID = os.getpid()
    _TRACE_PENDING = 0
    _SERVICE_PENDING_TRACES = weakref.WeakKeyDictionary()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_trace_executor_after_fork)


def _note_trace_drop(sink: Callable) -> None:
    owner = getattr(sink, "__self__", None)
    if owner is not None and hasattr(owner, "trace_measurement_call"):
        from adaptive_planning.measurement_service import record_drop
        record_drop(owner)
    else:
        _LOG.warning("MCP measurement trace could not be retained")


def _get_trace_executor() -> ThreadPoolExecutor:
    global _TRACE_EXECUTOR, _TRACE_EXECUTOR_PID, _TRACE_PENDING
    pid = os.getpid()
    if _TRACE_EXECUTOR is None or _TRACE_EXECUTOR_PID != pid:
        _TRACE_EXECUTOR = ThreadPoolExecutor(max_workers=_MAX_TRACE_WORKERS, thread_name_prefix="mcp-trace")
        _TRACE_EXECUTOR_PID = pid
        _TRACE_PENDING = 0
        _SERVICE_PENDING_TRACES.clear()
    return _TRACE_EXECUTOR


def _run_trace_task(sink: Callable, public_name: str, elapsed_ms: float, outcome: str) -> None:
    global _TRACE_PENDING
    try:
        sink(public_name, elapsed_ms, outcome)
    except Exception:
        _note_trace_drop(sink)
    finally:
        with _TRACE_LOCK:
            if _TRACE_PENDING > 0:
                _TRACE_PENDING -= 1


def _submit_trace(sink: Callable, public_name: str, elapsed_ms: float, outcome: str) -> Future | None:
    """Submit a trace to a bounded request-independent worker; count failed/overflow submissions as drops."""
    global _TRACE_PENDING
    dropped = False
    fut: Future | None = None
    owner = getattr(sink, "__self__", None)
    owner_ref: weakref.ReferenceType[Any] | None = None
    if owner is not None:
        try:
            owner_ref = weakref.ref(owner)
        except TypeError:
            owner = None
    with _TRACE_LOCK:
        if _TRACE_PENDING >= _MAX_PENDING_TRACES:
            dropped = True
        else:
            try:
                executor = _get_trace_executor()
                _TRACE_PENDING += 1
                try:
                    fut = executor.submit(_run_trace_task, sink, public_name, elapsed_ms, outcome)
                except Exception:
                    _TRACE_PENDING -= 1
                    dropped = True
                else:
                    if owner is not None:
                        pending = _SERVICE_PENDING_TRACES.get(owner)
                        if pending is None:
                            pending = set()
                            _SERVICE_PENDING_TRACES[owner] = pending
                        pending.add(fut)
            except Exception:
                dropped = True
    if fut is not None and owner_ref is not None:
        def _discard_pending(done_fut: Future, _ref: weakref.ReferenceType[Any] = owner_ref) -> None:
            svc = _ref()
            if svc is None:
                return
            with _TRACE_LOCK:
                pending_set = _SERVICE_PENDING_TRACES.get(svc)
                if pending_set is not None:
                    pending_set.discard(done_fut)
                    if not pending_set:
                        _SERVICE_PENDING_TRACES.pop(svc, None)

        # Register outside _TRACE_LOCK because add_done_callback runs immediately if already done.
        fut.add_done_callback(_discard_pending)
    if dropped:
        _note_trace_drop(sink)
    return fut


def drain_traces(service: Any, *, timeout: float | None = None) -> None:
    """Wait for all previously-submitted measurement traces for `service` to settle."""
    if os.getpid() != _TRACE_EXECUTOR_PID:
        return
    with _TRACE_LOCK:
        pending = _SERVICE_PENDING_TRACES.get(service)
        if not pending:
            return
        snapshot = tuple(pending)
    deadline = None if timeout is None else time.monotonic() + timeout
    for fut in snapshot:
        if fut.done():
            continue
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        try:
            fut.result(timeout=remaining)
        except Exception:
            pass


def _exceeds_page_limit(content: Sequence[Any], limit: int) -> bool:
    """Check total UTF-8 byte length of TextContent blocks against limit without unnecessary encoding."""
    min_bytes = 0
    max_bytes = 0
    non_ascii: list[str] = []
    for block in content:
        if not isinstance(block, TextContent):
            continue
        text = block.text
        length = len(text)
        if text.isascii():
            min_bytes += length
            max_bytes += length
        else:
            min_bytes += length
            max_bytes += length * 4
            non_ascii.append(text)
        if min_bytes > limit:
            return True
    if max_bytes <= limit:
        return False
    exact = min_bytes
    for text in non_ascii:
        exact += len(text.encode("utf-8")) - len(text)
        if exact > limit:
            return True
    return exact > limit


_MODERN_TOOLS_LIST_VERSION = "2026-07-28"
_MAX_FAST_TOOLS_LIST_BODY_BYTES = 64 * 1024
_ROUTING_HEADERS_BYTES = frozenset((
    MCP_PROTOCOL_VERSION_HEADER.encode("ascii"),
    MCP_METHOD_HEADER.encode("ascii"),
    MCP_NAME_HEADER.encode("ascii"),
))
_SINGLETON_FAST_HEADERS_BYTES = frozenset((
    b"content-type",
    b"accept",
    b"content-length",
    b"host",
    b"origin",
))


def _accept_allows_json(accept_header: str) -> bool:
    for media_type in accept_header.split(","):
        cleaned = media_type.strip().split(";", 1)[0].strip().lower()
        if cleaned in ("application/json", "application/*", "*/*"):
            return True
    return False


class _FastToolsListASGI:
    """Strictly gated ASGI fast path for stateless 2026-07-28 JSON `tools/list` requests.

    Any header mismatch, duplicate routing header, query string, custom tool/middleware,
    oversized/malformed body, extra parameter (e.g. cursor), or legacy protocol falls
    through cleanly to the wrapped official MCP SDK ASGI application.
    """

    def __init__(
        self,
        app: ASGIApp,
        server: _PlanningMCPServer,
        *,
        path: str,
        security_settings: TransportSecuritySettings | None,
        max_request_body_size: int,
    ) -> None:
        self.app = app
        self._server = server
        self._path = path
        self._security = TransportSecurityMiddleware(security_settings) if security_settings is not None else None
        self._max_body = min(_MAX_FAST_TOOLS_LIST_BODY_BYTES, max_request_body_size)

    def _can_attempt_fast_path(self, scope: Scope) -> bool:
        if scope["type"] != "http" or scope.get("method") != "POST" or scope.get("path") != self._path:
            return False
        if scope.get("query_string"):
            return False
        server = self._server
        if not getattr(server, "_static_catalog_valid", False):
            return False
        low = server._lowlevel_server
        manager = getattr(low, "_session_manager", None)
        if manager is None or getattr(manager, "_task_group", None) is None:
            return False
        if tuple(low.middleware) != getattr(server, "_baseline_middleware", ()) or low.cache_hints or server._extensions:
            return False
        if type(server).list_tools is not _PlanningMCPServer.list_tools:
            return False

        seen_routing: set[bytes] = set()
        seen_singletons: set[bytes] = set()
        proto_val: bytes | None = None
        method_val: bytes | None = None
        content_type_val: bytes | None = None
        accept_val: bytes | None = None
        content_length_val: bytes | None = None
        host_val: bytes | None = None
        origin_val: bytes | None = None

        for raw_name, raw_value in scope.get("headers", ()):
            name = raw_name.lower()
            if name in _ROUTING_HEADERS_BYTES:
                if name in seen_routing:
                    return False
                seen_routing.add(name)
                if name == b"mcp-protocol-version":
                    proto_val = raw_value
                elif name == b"mcp-method":
                    method_val = raw_value
                else:
                    # mcp-name is not valid on tools/list; let SDK reject/handle.
                    return False
            elif name in _SINGLETON_FAST_HEADERS_BYTES:
                if name in seen_singletons:
                    return False
                seen_singletons.add(name)
                if name == b"content-type":
                    content_type_val = raw_value
                elif name == b"accept":
                    accept_val = raw_value
                elif name == b"content-length":
                    content_length_val = raw_value
                elif name == b"host":
                    host_val = raw_value
                elif name == b"origin":
                    origin_val = raw_value

        if proto_val != b"2026-07-28" or method_val != b"tools/list":
            return False
        if content_type_val is None or accept_val is None:
            return False
        try:
            content_type = content_type_val.decode("latin-1")
            accept = accept_val.decode("latin-1")
        except UnicodeDecodeError:
            return False
        if not content_type.lower().startswith("application/json") or not _accept_allows_json(accept):
            return False
        if content_length_val is not None:
            try:
                cl = int(content_length_val.decode("ascii").strip())
            except (UnicodeDecodeError, ValueError):
                return False
            if cl < 0 or cl > self._max_body:
                return False
        security = self._security
        if security is not None and security.settings.enable_dns_rebinding_protection:
            host = host_val.decode("latin-1") if host_val is not None else None
            origin = origin_val.decode("latin-1") if origin_val is not None else None
            if not security._validate_host(host) or not security._validate_origin(origin):
                return False
        return True

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self._can_attempt_fast_path(scope):
            await self.app(scope, receive, send)
            return

        buffered: list[dict[str, Any]] = []
        body_parts: list[bytes] = []
        total_len = 0
        exceeded = False
        while True:
            message = await receive()
            buffered.append(message)
            if message.get("type") != "http.request":
                break
            chunk = message.get("body", b"")
            if chunk:
                total_len += len(chunk)
                if total_len > self._max_body:
                    exceeded = True
                    break
                body_parts.append(chunk)
            if not message.get("more_body", False):
                break

        async def replay_receive() -> dict[str, Any]:
            if buffered:
                return buffered.pop(0)
            return await receive()

        if exceeded or not body_parts:
            await self.app(scope, replay_receive, send)
            return

        raw_body = body_parts[0] if len(body_parts) == 1 else b"".join(body_parts)
        try:
            decoded = json.loads(raw_body)
        except (ValueError, RecursionError):
            await self.app(scope, replay_receive, send)
            return

        if (
            type(decoded) is not dict
            or decoded.get("jsonrpc") != "2.0"
            or decoded.get("method") != "tools/list"
            or "id" not in decoded
            or type(decoded["id"]) not in (int, str)
            or not (decoded.keys() <= {"jsonrpc", "id", "method", "params"})
        ):
            await self.app(scope, replay_receive, send)
            return

        params = decoded.get("params")
        if type(params) is not dict or params.keys() != {"_meta"}:
            await self.app(scope, replay_receive, send)
            return
        meta = params["_meta"]
        if (
            type(meta) is not dict
            or meta.get("io.modelcontextprotocol/protocolVersion") != _MODERN_TOOLS_LIST_VERSION
            or "io.modelcontextprotocol/clientCapabilities" not in meta
            or type(meta["io.modelcontextprotocol/clientCapabilities"]) is not dict
            or "traceparent" in meta
            or "tracestate" in meta
        ):
            await self.app(scope, replay_receive, send)
            return
        try:
            _mcp_methods.validate_client_request("tools/list", _MODERN_TOOLS_LIST_VERSION, params)
        except (ValidationError, KeyError):
            await self.app(scope, replay_receive, send)
            return

        result_bytes = self._server._modern_tools_list_result_bytes()
        id_bytes = json.dumps(decoded["id"], separators=(",", ":")).encode("utf-8")
        payload = b'{"jsonrpc":"2.0","id":' + id_bytes + b',"result":' + result_bytes + b"}"
        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [
                (b"content-length", str(len(payload)).encode("ascii")),
                (b"content-type", b"application/json"),
            ],
        })
        await send({"type": "http.response.body", "body": payload, "more_body": False})


class _PlanningMCPServer(MCPServer):
    _static_catalog_valid: bool = False

    def add_tool(self, *args: Any, **kwargs: Any) -> None:
        self._static_catalog_valid = False
        super().add_tool(*args, **kwargs)

    def remove_tool(self, name: str) -> None:
        self._static_catalog_valid = False
        super().remove_tool(name)

    def _catalog_cache_key(self) -> tuple[Any, ...]:
        stamp = self._lowlevel_server.server_info_stamp
        stamp_key = tuple(sorted(stamp.items()))
        tools = self._tool_manager.list_tools()
        spec_key = tuple(
            (t.name, id(_TOOL_SPECS.get(t.name)), getattr(_TOOL_SPECS.get(t.name), "parameters_json", None) is not None)
            for t in tools
        )
        return (stamp_key, spec_key)

    def _build_catalog_entries(self) -> tuple[dict[str, Any], bytes]:
        """Materialize all 32 tool schemas once and cache both dumped dict and modern wire JSON bytes."""
        global _CATALOG_CACHE_KEY, _CATALOG_DUMPED, _CATALOG_MODERN_BYTES
        # Ensure every lazy tool has populated its parameters_json in _TOOL_SPECS first.
        tools = self._tool_manager.list_tools()
        for tool in tools:
            priv = object.__getattribute__(tool, "__pydantic_private__") if isinstance(tool, Tool) else None
            handler = priv.get("_lazy_handler") if priv is not None else None
            _ensure_parameters_json(tool.name, handler)
        cache_key = self._catalog_cache_key()
        if _CATALOG_CACHE_KEY == cache_key and _CATALOG_DUMPED is not None and _CATALOG_MODERN_BYTES is not None:
            return _CATALOG_DUMPED, _CATALOG_MODERN_BYTES
        with _TOOL_SPEC_LOCK:
            if _CATALOG_CACHE_KEY == cache_key and _CATALOG_DUMPED is not None and _CATALOG_MODERN_BYTES is not None:
                return _CATALOG_DUMPED, _CATALOG_MODERN_BYTES
            mcp_tools = []
            for info in tools:
                spec = _TOOL_SPECS.get(info.name)
                if spec is not None and spec.parameters_json is not None:
                    input_schema = json.loads(spec.parameters_json)
                    output_schema = json.loads(spec.output_schema_json) if spec.output_schema_json is not None else None
                else:
                    input_schema = info.parameters
                    output_schema = info.output_schema
                mcp_tools.append(
                    MCPTool(
                        name=info.name,
                        title=info.title,
                        description=info.description,
                        input_schema=input_schema,
                        output_schema=output_schema,
                        annotations=info.annotations,
                        icons=info.icons,
                        _meta=info.meta,
                    )
                )
            dumped = ListToolsResult(tools=mcp_tools).model_dump(by_alias=True, mode="json", exclude_none=True)
            sieved = _mcp_methods.serialize_server_result("tools/list", _MODERN_TOOLS_LIST_VERSION, dumped)
            if sieved.get("resultType") is None:
                sieved["resultType"] = "complete"
            sieved["_meta"] = {"io.modelcontextprotocol/serverInfo": self._lowlevel_server.server_info_stamp}
            modern_bytes = json.dumps(sieved, separators=(",", ":")).encode("utf-8")
            _CATALOG_CACHE_KEY = cache_key
            _CATALOG_DUMPED = dumped
            _CATALOG_MODERN_BYTES = modern_bytes
            return dumped, modern_bytes

    def _modern_tools_list_result_bytes(self) -> bytes:
        _, modern_bytes = self._build_catalog_entries()
        return modern_bytes

    async def _handle_list_tools(self, ctx: ServerRequestContext[Any, Any], params: Any) -> Any:
        if self._static_catalog_valid and type(self).list_tools is _PlanningMCPServer.list_tools:
            dumped, _ = self._build_catalog_entries()
            return dict(dumped)
        return await super()._handle_list_tools(ctx, params)

    def streamable_http_app(
        self,
        *,
        streamable_http_path: str = "/mcp",
        json_response: bool = False,
        stateless_http: bool = False,
        event_store: Any = None,
        retry_interval: int | None = None,
        max_request_body_size: int = DEFAULT_MAX_REQUEST_BODY_SIZE,
        session_idle_timeout: float | None = 30 * 60,
        max_sessions: int | None = 10_000,
        transport_security: TransportSecuritySettings | None = None,
        host: str = "127.0.0.1",
    ) -> Any:
        app = super().streamable_http_app(
            streamable_http_path=streamable_http_path,
            json_response=json_response,
            stateless_http=stateless_http,
            event_store=event_store,
            retry_interval=retry_interval,
            max_request_body_size=max_request_body_size,
            session_idle_timeout=session_idle_timeout,
            max_sessions=max_sessions,
            transport_security=transport_security,
            host=host,
        )
        if stateless_http and json_response and self.settings.auth is None and self._token_verifier is None:
            return _FastToolsListASGI(
                app,
                self,
                path=streamable_http_path,
                security_settings=transport_security,
                max_request_body_size=max_request_body_size,
            )
        return app

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> CallToolResult:
        started = time.perf_counter()
        outcome = "internal_error"
        cancelled = False
        try:
            result = await self._dispatch_tool(name, arguments, context)
            outcome = "tool_error" if result.is_error else "ok"
            return result
        except anyio.get_cancelled_exc_class():
            cancelled = True
            raise
        finally:
            sink = getattr(self, "measurement_sink", None)
            if sink is not None:
                public_name = name if isinstance(name, str) and name in _ARGUMENTS else "unknown"
                elapsed_ms = (time.perf_counter() - started) * 1000
                # Submit synchronously without blocking caller on ledger I/O; pending traces
                # are drained deterministically at measurement read and service close boundaries.
                _submit_trace(sink, public_name, elapsed_ms, outcome)
                if not cancelled:
                    await anyio.lowlevel.checkpoint_if_cancelled()

    async def _dispatch_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> CallToolResult:
        # The SDK's public dispatch method owns schema validation. Returning an official
        # error result here keeps its wire wrapper from logging exception causes or raw locs.
        public_name = name if isinstance(name, str) and name in _ARGUMENTS else "unknown"
        payload = None
        if public_name == "unknown":
            payload = _error_payload("unsupported")
        elif not isinstance(arguments, dict) or set(arguments) - _ARGUMENTS[public_name]:
            payload = _error_payload("invalid")
        else:
            try:
                result = await super().call_tool(name, arguments, context)
                if public_name in _READ_NAMES:
                    # Defense-in-depth over the serialized public text, including aggregate
                    # list envelopes. Reject an oversized complete result without truncation.
                    if _exceeds_page_limit(result.content, plans.MAX_PAGE_BYTES):
                        payload = _error_payload("limit_exceeded")
                    else:
                        return result
                else:
                    return result
            except _ServiceToolError as error:
                payload = error.payload
            except UnexpectedToolError:
                payload = _error_payload("internal_error")
            except ToolError as error:
                payload = _error_payload("invalid")
                if isinstance(error.__cause__, _ServiceToolError):
                    payload = error.__cause__.payload
                elif isinstance(error.__cause__, ValidationError):
                    payload["error"].update(_validation_details(error.__cause__))
            except Exception:
                payload = _error_payload("internal_error")
        _LOG.warning("tool failed: name=%s code=%s", public_name, payload["error"]["code"])
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))],
                              structured_content=payload, is_error=True)


# Identity provenance is weak and batch-local; function attributes convey no authority.
# Each callback retains only an integer key and compares the exact expired reference.
_HANDLER_LOCK = RLock()
_HANDLER_ISSUANCE: dict[int, tuple[weakref.ReferenceType, str, str, object]] = {}


def _issue_handler(handler: Callable, name: str, role: str, batch: object) -> None:
    identity = id(handler)

    def collected(reference):
        with _HANDLER_LOCK:
            current = _HANDLER_ISSUANCE.get(identity)
            if current is not None and current[0] is reference:
                del _HANDLER_ISSUANCE[identity]

    reference = weakref.ref(handler, collected)
    with _HANDLER_LOCK:
        _HANDLER_ISSUANCE[identity] = (reference, name, role, batch)


def _validate_registered_handlers(tool_handlers: Mapping[str, Callable]) -> dict[str, Callable]:
    def reject():
        raise DomainError("internal_error", "The registered tools violate the release contract.") from None

    try:
        handlers = dict(tool_handlers)  # Hold genuine functions while validating a stable snapshot.
    except Exception:
        reject()
    mutations = domain.BOOTSTRAP_KINDS | domain.ORCHESTRATOR_KINDS | domain.WORKER_KINDS
    expected = mutations | _READ_NAMES | _OBSERVATION_WRITES
    if (set(handlers) != expected or set(_ARGUMENTS) != expected
            or set(_MUTATION_DESCRIPTIONS) != mutations
            or set(_MUTATION_INPUT_MODELS) != mutations
            or any(_ARGUMENTS[name] != frozenset({"command"}) for name in mutations)):
        reject()
    batch = None
    with _HANDLER_LOCK:
        for name, handler in handlers.items():
            if type(handler) is not FunctionType:
                reject()
            issued = _HANDLER_ISSUANCE.get(id(handler))
            if issued is None:
                reject()
            reference, issued_name, role, issued_batch = issued
            referent = reference()  # One dereference yields a strong local reference.
            if (referent is not handler or issued_name != name or handler.__name__ != name
                    or role != ("read" if name in _READ_NAMES else "observation" if name in _OBSERVATION_WRITES else "mutation")):
                reject()
            if batch is None:
                batch = issued_batch
            elif batch is not issued_batch:
                reject()
    return handlers


def validate_release_contract(tool_handlers: Mapping[str, Callable], public_view: PlanView) -> None:
    """Audit actual issued handlers and the same projection used by public reads.

    This audits the registration contract; it does not confine malicious trusted
    Python code or claim universal detection of credentials already flattened to JSON.
    """
    _validate_registered_handlers(tool_handlers)
    _public_json(public_view)


_MUTATION_DESCRIPTIONS = {
    'create_plan': 'Create an authorized plan and return its private bootstrap receipt.',
    'import_plan': 'Import an authorized legacy plan with explicit publisher authority handoff.',
    'revise_plan': 'Revise a plan with current metadata and its orchestrator grant.',
    'takeover': 'Take over a plan using the expected ownership version; return the new grant privately.',
    'register_resource': "Register current-host identity with the current plan owner's grant; create no execution use.",
    'reconcile_resources': 'Reconcile explicitly attested equivalent identities while preserving every unresolved use.',
    'assign_step': 'Assign one frozen authorized step after atomic scope, ownership and resource checks.',
    'bind_availability': "Bind accepted prerequisite outputs to one assigned consumer's final checked base.",
    'start_step': 'Start an authenticated worker after final-base input and current execution guards.',
    'report_activity': 'Record actual authenticated worker observation without changing execution lifecycle.',
    'record_checkpoint': 'Submit attributed worker findings and provisional reassessment holds atomically.',
    'resolve_reassessment': 'Classify one checkpoint and its residual holds; relay affected workers at a safe boundary.',
    'invalidate_result': 'Invalidate an accepted output and hold its producer and transitive consumers without deleting history.',
    'resolve_invalidation': 'Resolve one affected hold with exact artifact proof or an actual revised consumer route.',
    'record_review': 'Record an immutable verdict for the exact submitted or invalidated accepted artifact.',
    'accept_step': 'Accept one exact submitted output; stop only explicitly named original implementation resources.',
    'reserve_verification': 'Reserve an attributable writable verifier group without freeing retained implementation use.',
    'release_resource_use': 'Record an exact stopped-use observation and release the complete named use only when confirmed.',
    'reopen_attempt': 'Reopen the same current submitted attempt after scope, hold and retained-use checks.',
    'sweep_stale': 'Explicitly record overdue ownership in one target-plan batch without releasing resources.',
    'resolve_attempt': 'Confirm observed ownership or explicitly cancel, retire or replace an exact swept native attempt.',
    'append_late_evidence': 'Retain attributed historical observations and stop reports without releasing or accepting work.',
    'resolve_store_hold': 'Record explicit local absent-writer inventory and exact resource observations after restore.',
}


def _require_nonempty(value: Any, message: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DomainError("invalid", message)
    return value


def _artifact_from_model(model: _ArtifactInput) -> domain.ArtifactRef:
    return domain.ArtifactRef(
        kind=model.kind,
        identity=model.identity,
        version=model.version,
        digest=model.digest,
        summary=model.summary,
    )


def _document_from_model(model: _DocumentRefInput) -> domain.DocumentRef:
    return domain.DocumentRef(
        path=model.path,
        branch=model.branch,
        commit=model.commit,
        version=model.version,
        task_id=model.task_id,
    )


def _claim_from_model(model: _ResourceClaimInput) -> domain.ResourceClaim:
    return domain.ResourceClaim(
        host_id=model.host_id,
        kind=model.kind,
        device=model.device,
        inode=model.inode,
        canonical_path=model.canonical_path,
        case_insensitive=model.case_insensitive,
        repository_id=model.repository_id,
        external_identity=model.external_identity,
    )


def _context_from_model(model: _ExecutionContextInput) -> domain.ExecutionContext:
    return domain.ExecutionContext(
        kind=model.kind,
        repository_id=model.repository_id,
        workspace_id=model.workspace_id,
        repository_exclusive=model.repository_exclusive,
        external_ids=tuple(model.external_ids),
        writes=model.writes,
        checked_base=model.checked_base,
    )


def _context_claims_from_model(model: _ExecutionContextClaimsInput) -> domain.ExecutionContextClaims:
    return domain.ExecutionContextClaims(
        kind=model.kind,
        repository_claim=_claim_from_model(model.repository_claim) if model.repository_claim is not None else None,
        workspace_claim=_claim_from_model(model.workspace_claim) if model.workspace_claim is not None else None,
        repository_exclusive=model.repository_exclusive,
        external_claims=tuple(_claim_from_model(c) for c in model.external_claims),
        writes=model.writes,
        checked_base=model.checked_base,
    )


def _evidence_from_model(model: _EvidenceInput) -> domain.Evidence:
    return domain.Evidence(
        summary=model.summary,
        artifact=_artifact_from_model(model.artifact) if model.artifact is not None else None,
        workspace_id=model.workspace_id,
        check=model.check,
        result=model.result,
        limitations=tuple(model.limitations),
        blockers=tuple(model.blockers),
    )


def _availability_from_model(model: _AvailabilityInput) -> domain.Availability:
    return domain.Availability(
        prerequisite=model.prerequisite,
        result_version=model.result_version,
        method=model.method,
        checked_base=model.checked_base,
        artifact_digest=model.artifact_digest,
        evidence=_evidence_from_model(model.evidence),
    )


def _reassessment_from_model(model: _ReassessmentInput) -> domain.Reassessment:
    return domain.Reassessment(
        summary=model.summary,
        facts=tuple(model.facts),
        assumptions=tuple(model.assumptions),
        disposition=model.disposition,
        reason=model.reason,
        affected_steps=tuple(model.affected_steps),
        unbounded=model.unbounded,
        proposed_draft=domain._to_plan_draft(model.proposed_draft) if model.proposed_draft is not None else None,
    )


def _checkpoint_from_model(model: _CheckpointInput) -> domain.Checkpoint:
    return domain.Checkpoint(
        outcome=model.outcome,
        check=model.check,
        evidence=tuple(_evidence_from_model(e) for e in model.evidence),
        reassessment=_reassessment_from_model(model.reassessment),
        origin_worker=model.origin_worker,
        relay=model.relay,
        artifact=_artifact_from_model(model.artifact) if model.artifact is not None else None,
    )


def _review_from_model(model: _ReviewInput) -> domain.Review:
    return domain.Review(
        reviewer=model.reviewer,
        artifact=_artifact_from_model(model.artifact),
        verdict=model.verdict,
        findings=tuple(model.findings),
        evidence=tuple(_evidence_from_model(e) for e in model.evidence),
        verification_use_id=model.verification_use_id,
    )


def _host_work_from_model(model: _HostWorkInput) -> domain.HostWork:
    return domain.HostWork(
        work_id=model.work_id,
        actor=model.actor,
        state=model.state,
        resource_ids=tuple(model.resource_ids),
        resource_claims=tuple(_claim_from_model(c) for c in model.resource_claims),
        evidence=tuple(_evidence_from_model(e) for e in model.evidence),
    )


def _resource_resolution_from_model(model: _ResourceResolutionInput) -> domain.ResourceResolution:
    return domain.ResourceResolution(
        use_id=model.use_id,
        absent_work_id=model.absent_work_id,
        resource_ids=tuple(model.resource_ids),
        resolution=model.resolution,
        reason=model.reason,
    )


def _command_from_input(command: _Envelope) -> domain.CommandEnvelope:
    """Convert a strict Pydantic mutation input directly into a frozen CommandEnvelope."""
    try:
        return _command_from_input_impl(command)
    except DomainError:
        raise
    except (RecursionError, TypeError) as err:
        raise DomainError("invalid", f"Malformed command input: {err}") from err


def _command_from_input_impl(command: _Envelope) -> domain.CommandEnvelope:
    kind = command.kind
    epoch = _require_nonempty(command.epoch, "Field 'epoch' must be a non-empty string")
    key = _require_nonempty(command.key, "Field 'key' must be a non-empty string")
    actor = _require_nonempty(command.actor, "Field 'actor' must be a non-empty string")

    plan_id = command.plan_id
    if plan_id is not None:
        _require_nonempty(plan_id, "Field 'plan_id' must be a non-empty string or null")
    generation = command.generation
    if generation is not None:
        _require_nonempty(generation, "Field 'generation' must be a non-empty string or null")
    expected_revision = command.expected_revision
    if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
        raise DomainError("invalid", "Field 'expected_revision' must be a non-negative integer or null")
    ownership_version = command.ownership_version
    if ownership_version is not None and (type(ownership_version) is not int or ownership_version < 0):
        raise DomainError("invalid", "Field 'ownership_version' must be a non-negative integer or null")
    orchestrator_token = command.orchestrator_token
    if orchestrator_token is not None and not isinstance(orchestrator_token, str):
        raise DomainError("invalid", "Field 'orchestrator_token' must be a string or null")
    attempt_id = command.attempt_id
    if attempt_id is not None:
        _require_nonempty(attempt_id, "Field 'attempt_id' must be a non-empty string or null")
    attempt_token = command.attempt_token
    if attempt_token is not None and not isinstance(attempt_token, str):
        raise DomainError("invalid", "Field 'attempt_token' must be a string or null")
    attempt_version = command.attempt_version
    if attempt_version is not None and (type(attempt_version) is not int or attempt_version < 0):
        raise DomainError("invalid", "Field 'attempt_version' must be a non-negative integer or null")
    definition_version = command.definition_version
    if definition_version is not None:
        _require_nonempty(definition_version, "Field 'definition_version' must be a non-empty string or null")

    p: Any = command.payload
    validated_payload: dict[str, Any]
    if kind == "create_plan":
        _require_nonempty(p.creation_id, "create_plan requires non-empty string creation_id")
        validated_payload = {
            "creation_id": p.creation_id,
            "draft": domain._to_plan_draft(p.draft),
            "new_plan_intent": p.new_plan_intent,
        }
    elif kind == "revise_plan":
        _require_nonempty(p.reason, "revise_plan requires non-empty string reason")
        validated_payload = {
            "draft": domain._to_plan_draft(p.draft),
            "reason": p.reason,
            "authorization_change": (
                domain._to_authorization_change(p.authorization_change)
                if p.authorization_change is not None else None
            ),
            "retire_steps": tuple(domain._to_retirement_request(r) for r in p.retire_steps),
        }
    elif kind == "takeover":
        if type(p.expected_ownership_version) is not int or p.expected_ownership_version < 0:
            raise DomainError("invalid", "takeover requires non-negative integer expected_ownership_version")
        _require_nonempty(p.reason, "takeover requires non-empty string reason")
        validated_payload = {
            "expected_ownership_version": p.expected_ownership_version,
            "reason": p.reason,
        }
    elif kind == "register_resource":
        validated_payload = {"claim": _claim_from_model(p.claim)}
    elif kind == "reconcile_resources":
        _require_nonempty(p.reason, "reconcile_resources requires non-empty string reason")
        validated_payload = {
            "resource_ids": tuple(p.resource_ids),
            "canonical_claim": _claim_from_model(p.canonical_claim),
            "reason": p.reason,
        }
    elif kind == "invalidate_result":
        _require_nonempty(p.step_id, "invalidate_result requires non-empty string step_id")
        _require_nonempty(p.result_version, "invalidate_result requires non-empty string result_version")
        _require_nonempty(p.reason, "invalidate_result requires non-empty string reason")
        validated_payload = {
            "step_id": p.step_id,
            "result_version": p.result_version,
            "reason": p.reason,
            "evidence": tuple(_evidence_from_model(e) for e in p.evidence),
        }
    elif kind == "resolve_invalidation":
        _require_nonempty(p.invalidation_id, "resolve_invalidation requires non-empty string invalidation_id")
        _require_nonempty(p.affected_step_id, "resolve_invalidation requires non-empty string affected_step_id")
        _require_nonempty(p.reason, "resolve_invalidation requires non-empty string reason")
        validated_payload = {
            "invalidation_id": p.invalidation_id,
            "affected_step_id": p.affected_step_id,
            "disposition": p.disposition,
            "corrective_step_id": p.corrective_step_id,
            "corrected_result_version": p.corrected_result_version,
            "evidence": tuple(_evidence_from_model(e) for e in p.evidence),
            "reason": p.reason,
        }
    elif kind == "assign_step":
        _require_nonempty(p.step_id, "assign_step requires non-empty string step_id")
        _require_nonempty(p.assignee, "assign_step requires non-empty string assignee")
        validated_payload = {
            "step_id": p.step_id,
            "assignee": p.assignee,
            "context": _context_from_model(p.context),
        }
    elif kind == "bind_availability":
        _require_nonempty(p.checked_base, "bind_availability requires non-empty string checked_base")
        validated_payload = {
            "bindings": tuple(_availability_from_model(b) for b in p.bindings),
            "checked_base": p.checked_base,
        }
    elif kind in ("start_step", "report_activity"):
        _require_nonempty(p.origin_worker, f"{kind} requires non-empty string origin_worker")
        _require_nonempty(p.observed_activity, f"{kind} requires non-empty string observed_activity")
        validated_payload = {
            "origin_worker": p.origin_worker,
            "relay": p.relay,
            "observed_activity": p.observed_activity,
        }
    elif kind == "record_checkpoint":
        validated_payload = {"checkpoint": _checkpoint_from_model(p.checkpoint)}
    elif kind == "resolve_reassessment":
        _require_nonempty(p.checkpoint_id, "resolve_reassessment requires non-empty string checkpoint_id")
        _require_nonempty(p.reason, "resolve_reassessment requires non-empty string reason")
        validated_payload = {
            "checkpoint_id": p.checkpoint_id,
            "decision": p.decision,
            "reason": p.reason,
            "draft": domain._to_plan_draft(p.draft) if p.draft is not None else None,
            "affected_steps": tuple(p.affected_steps),
            "unbounded": p.unbounded,
        }
    elif kind == "reopen_attempt":
        _require_nonempty(p.reason, "reopen_attempt requires non-empty string reason")
        validated_payload = {"reason": p.reason}
    elif kind == "sweep_stale":
        validated_payload = {}
    elif kind == "record_review":
        _require_nonempty(p.step_id, "record_review requires non-empty string step_id")
        validated_payload = {
            "step_id": p.step_id,
            "review": _review_from_model(p.review),
        }
    elif kind == "accept_step":
        _require_nonempty(p.step_id, "accept_step requires non-empty string step_id")
        validated_payload = {
            "step_id": p.step_id,
            "artifact": _artifact_from_model(p.artifact),
            "stopped_resource_ids": tuple(p.stopped_resource_ids),
            "stopped_reason": p.stopped_reason,
        }
    elif kind == "resolve_attempt":
        _require_nonempty(p.reason, "resolve_attempt requires non-empty string reason")
        rep_ctx = _context_from_model(p.replacement_context) if p.replacement_context is not None else None
        att_ctx = p.attached_context
        if p.resolution != "attach-context":
            if att_ctx is not None:
                raise DomainError("invalid", f"resolve_attempt resolution '{p.resolution}' requires attached_context to be None")
            att_ctx_val = None
        elif att_ctx is None:
            att_ctx_val = None
        elif domain._is_execution_context_claims(att_ctx):
            att_ctx_val = domain._to_execution_context_claims(att_ctx)
        else:
            att_ctx_val = domain._to_execution_context(att_ctx)
        validated_payload = {
            "resolution": p.resolution,
            "reason": p.reason,
            "next_step_state": p.next_step_state,
            "stopped_resource_ids": tuple(p.stopped_resource_ids),
            "replacement_assignee": p.replacement_assignee,
            "replacement_context": rep_ctx,
            "attached_context": att_ctx_val,
        }
    elif kind == "reserve_verification":
        _require_nonempty(p.step_id, "reserve_verification requires non-empty string step_id")
        _require_nonempty(p.verifier, "reserve_verification requires non-empty string verifier")
        validated_payload = {
            "step_id": p.step_id,
            "verifier": p.verifier,
            "context": _context_from_model(p.context),
            "handoff_from": p.handoff_from,
            "stopped_reason": p.stopped_reason,
        }
    elif kind == "release_resource_use":
        _require_nonempty(p.use_id, "release_resource_use requires non-empty string use_id")
        _require_nonempty(p.reason, "release_resource_use requires non-empty string reason")
        validated_payload = {
            "use_id": p.use_id,
            "resource_ids": tuple(p.resource_ids),
            "reason": p.reason,
            "stopped": p.stopped,
        }
    elif kind == "append_late_evidence":
        _require_nonempty(p.origin_attempt_id, "append_late_evidence requires non-empty string origin_attempt_id")
        _require_nonempty(p.reason, "append_late_evidence requires non-empty string reason")
        validated_payload = {
            "origin_attempt_id": p.origin_attempt_id,
            "evidence": tuple(_evidence_from_model(e) for e in p.evidence),
            "stopped_resource_ids": tuple(p.stopped_resource_ids),
            "reason": p.reason,
        }
    elif kind == "import_plan":
        _require_nonempty(p.host_id, "import_plan requires non-empty string host_id")
        has_id = p.source_directory_id is not None
        has_claim = p.source_directory_claim is not None
        if has_id == has_claim:
            raise DomainError("invalid", "import_plan requires exactly one of source_directory_id or source_directory_claim")
        claim_val = _claim_from_model(p.source_directory_claim) if has_claim else None
        _require_nonempty(p.original_task_id, "import_plan requires non-empty string original_task_id")
        orig_snap_val = domain._validate_and_freeze_json_tree(p.original_snapshot)
        prov = _document_from_model(p.provenance)
        _require_nonempty(p.writers_stopped, "import_plan requires non-empty string writers_stopped")
        known_ctx = {
            k: (_context_claims_from_model(v) if isinstance(v, _ExecutionContextClaimsInput) else _context_from_model(v))
            for k, v in p.known_contexts.items()
        }
        validated_payload = {
            "host_id": p.host_id,
            "source_directory_id": p.source_directory_id,
            "source_directory_claim": claim_val,
            "original_task_id": p.original_task_id,
            "original_snapshot": orig_snap_val,
            "provenance": prov,
            "writers_stopped": p.writers_stopped,
            "known_contexts": domain.FrozenDict._from_frozen(known_ctx),
        }
    elif kind == "resolve_store_hold":
        _require_nonempty(p.backup_cutoff, "resolve_store_hold requires non-empty string backup_cutoff")
        _require_nonempty(p.reason, "resolve_store_hold requires non-empty string reason")
        validated_payload = {
            "backup_cutoff": p.backup_cutoff,
            "inventory_complete": p.inventory_complete,
            "absent_work_inventory": tuple(_host_work_from_model(w) for w in p.absent_work_inventory),
            "resource_resolutions": tuple(_resource_resolution_from_model(r) for r in p.resource_resolutions),
            "reason": p.reason,
        }
    else:
        return parse_command(command.model_dump(mode="python"))

    if kind in domain.BOOTSTRAP_KINDS:
        if orchestrator_token is not None or attempt_token is not None:
            raise DomainError("invalid", f"Bootstrap kind '{kind}' forbids orchestrator and attempt tokens")
    elif kind in domain.WORKER_KINDS:
        relay = validated_payload["checkpoint"].relay if kind == "record_checkpoint" else validated_payload["relay"]
        if relay is None and orchestrator_token is not None:
            raise DomainError("invalid", f"Worker kind '{kind}' without relay forbids orchestrator token")
    elif kind in domain.ORCHESTRATOR_KINDS:
        if attempt_token is not None:
            raise DomainError("invalid", f"Orchestrator kind '{kind}' forbids attempt token")

    return domain.CommandEnvelope(
        kind=kind,  # type: ignore[arg-type]
        epoch=epoch,
        key=key,
        actor=actor,
        plan_id=plan_id,
        generation=generation,
        expected_revision=expected_revision,
        ownership_version=ownership_version,
        orchestrator_token=orchestrator_token,
        attempt_id=attempt_id,
        attempt_token=attempt_token,
        attempt_version=attempt_version,
        definition_version=definition_version,
        payload=domain.FrozenDict._from_frozen(validated_payload),
    )


def _mutation_handler(service: PlanningService, kind: str) -> Callable:
    input_model = _MUTATION_INPUT_MODELS[kind]

    def handler(command: Any) -> dict[str, Any]:
        try:
            if not isinstance(command, input_model) or command.kind != kind:
                raise DomainError("invalid", "The command kind must match its semantic tool.")
            parsed = _command_from_input(command)
            # Resolve live authority at invocation, after registration and fixture setup.
            return plans.to_jsonable(service.execute(parsed))
        except DomainError as error:
            raise _ServiceToolError(error) from None

    handler.__name__ = kind
    handler.__qualname__ = f"registered_handlers.<locals>.{kind}"
    handler.__doc__ = _MUTATION_DESCRIPTIONS[kind]
    handler.__annotations__ = {"command": input_model, "return": dict[str, Any]}
    return handler


class MeasurementInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source_record_id: str = Field(min_length=1, max_length=160)
    epoch: str = Field(min_length=1, max_length=160)
    plan_id: str = Field(min_length=1, max_length=160)
    kind: Literal["context", "outcome", "defect", "effort", "coverage"]
    observed_at: str
    step_id: str | None = None
    attempt_id: str | None = None
    checkpoint_sequence: StrictInt | None = None
    data: dict[str, Any] = Field(description="Kind-specific receipt data. Call read_measurements and read receipt_contract for required fields, exact scope, idempotency and examples. Missing usage stays unknown.")
    orchestrator_token: str | None = None
    attempt_token: str | None = None


def registered_handlers(service: PlanningService) -> Mapping[str, Callable]:
    """Issue one complete batch of actual read and centrally gated mutation handlers."""
    def read_value(operation):
        try:
            return _public_json(operation())
        except DomainError as error:
            raise _ServiceToolError(error) from None

    def read_service_info() -> dict[str, Any]:
        """Read the public installation identity and dashboard URL."""
        return read_value(service.read_service_info)

    def read_measurements(plan_id: str | None = None, after: StrictInt = 0, limit: StrictInt = 100) -> dict[str, Any]:
        """Read automatic canonical lifecycle KPIs, semantic receipts, versions and bounded traces. Includes receipt_contract with the complete remote-readable record_measurement contract. Missing values are unknown."""
        return read_value(lambda: service.read_measurements(plan_id, after, limit))

    def record_measurement(observation: MeasurementInput) -> dict[str, Any]:
        """Append an idempotent receipt without changing planning state. First read read_measurements.receipt_contract for fields, authentication and examples. Reuse the same source_record_id and immutable body for retries; submit usage deltas once."""
        value = observation.model_dump(mode="python")
        owner, worker = value.pop("orchestrator_token"), value.pop("attempt_token")
        return read_value(lambda: service.record_measurement(value, owner, worker))

    def list_plans(include_terminal: StrictBool = False) -> dict[str, Any]:
        """List complete public plan views within the public response limit."""
        return {"plans": read_value(lambda: service.list_plans(include_terminal, max_bytes=plans.MAX_PAGE_BYTES))}

    def read_plan_index(after: str | None = None, before: str | None = None,
                        limit: StrictInt = plans.PLAN_INDEX_DEFAULT) -> dict[str, Any]:
        """Page through summaries of all plans, including archived plans, newest first."""
        return read_value(lambda: service.read_plan_index(after=after, before=before, limit=limit))

    def read_plan(plan_id: str) -> dict[str, Any]:
        """Read a public plan, metadata and bounded coordination summary."""
        return read_value(lambda: service.read_plan(plan_id))

    def read_events(plan_id: str, after: StrictInt = 0, limit: StrictInt = 100) -> dict[str, Any]:
        """Read a bounded public event page after the given sequence."""
        return {"events": read_value(lambda: service.read_events(plan_id, after, limit))}

    def list_ready(plan_id: str) -> dict[str, Any]:
        """Read planning readiness and reasons without assigning execution."""
        return {"steps": read_value(lambda: service.list_ready(plan_id))}

    def read_coordination(plan_id: str, after: str | None = None, limit: StrictInt = 100) -> dict[str, Any]:
        """Read a bounded public coordination page using its opaque cursor."""
        return read_value(lambda: service.read_coordination(plan_id, after, limit))

    handlers = {
        "read_service_info": read_service_info, "list_plans": list_plans, "read_plan_index": read_plan_index,
        "read_plan": read_plan, "read_events": read_events,
        "list_ready": list_ready, "read_coordination": read_coordination,
        "read_measurements": read_measurements, "record_measurement": record_measurement,
    }
    handlers.update((kind, _mutation_handler(service, kind)) for kind in _MUTATION_DESCRIPTIONS)
    batch = object()  # Standalone identity; does not retain service, handlers or SDK server.
    for name, handler in handlers.items():
        _issue_handler(handler, name, "read" if name in _READ_NAMES else "observation" if name in _OBSERVATION_WRITES else "mutation", batch)
    return handlers


class _ToolSpec(NamedTuple):
    arg_model: Any
    output_model: Any
    wrap_output: bool
    parameters_json: str | None
    output_schema_json: str | None
    is_async: bool
    context_kwarg: str | None
    has_x_mcp_header: bool


_TOOL_SPEC_LOCK = RLock()
_TOOL_SPECS: dict[str, _ToolSpec] = {}
_CATALOG_CACHE_KEY: tuple[Any, ...] | None = None
_CATALOG_DUMPED: dict[str, Any] | None = None
_CATALOG_MODERN_BYTES: bytes | None = None
_TYPE_X_MCP_HEADER_RISK: dict[Any, bool] = {}


def _type_may_have_x_mcp_header(annotation: Any, visiting: set[int]) -> bool:
    """Conservatively check if `annotation` can emit `x-mcp-header` in JSON schema."""
    if annotation is None or annotation in (str, int, bool, float, Any, type(None)):
        return False
    try:
        cached = _TYPE_X_MCP_HEADER_RISK.get(annotation)
        if cached is not None:
            return cached
    except TypeError:
        cached = None
    ident = id(annotation)
    if ident in visiting:
        return False
    visiting.add(ident)
    risk = False
    try:
        origin = get_origin(annotation)
        if origin is Annotated:
            args = get_args(annotation)
            if _type_may_have_x_mcp_header(args[0], visiting):
                risk = True
            else:
                for meta in args[1:]:
                    if isinstance(meta, WithJsonSchema):
                        risk = True
                        break
                    if isinstance(meta, FieldInfo) and meta.json_schema_extra is not None:
                        risk = True
                        break
        elif origin is not None:
            for arg in get_args(annotation):
                if _type_may_have_x_mcp_header(arg, visiting):
                    risk = True
                    break
        elif isinstance(annotation, type) and issubclass(annotation, BaseModel):
            if annotation.model_config.get("json_schema_extra") is not None:
                risk = True
            elif annotation.__get_pydantic_json_schema__.__func__ is not BaseModel.__get_pydantic_json_schema__.__func__:
                risk = True
            else:
                for field_info in annotation.model_fields.values():
                    if field_info.json_schema_extra is not None:
                        risk = True
                        break
                    for meta in field_info.metadata:
                        if isinstance(meta, WithJsonSchema):
                            risk = True
                            break
                        if isinstance(meta, FieldInfo) and meta.json_schema_extra is not None:
                            risk = True
                            break
                    if risk or _type_may_have_x_mcp_header(field_info.annotation, visiting):
                        risk = True
                        break
        elif hasattr(annotation, "__get_pydantic_json_schema__"):
            risk = True
    finally:
        visiting.remove(ident)
    try:
        _TYPE_X_MCP_HEADER_RISK[annotation] = risk
    except TypeError:
        pass
    return risk


def _handler_may_have_x_mcp_header(handler: Callable[..., Any]) -> bool:
    """Return True if any parameter annotation on `handler` might declare `x-mcp-header`."""
    try:
        sig = inspect.signature(handler, eval_str=True)
    except Exception:
        return True
    visiting: set[int] = set()
    for param in sig.parameters.values():
        if param.annotation is inspect.Parameter.empty:
            continue
        if _type_may_have_x_mcp_header(param.annotation, visiting):
            return True
    return False


def _ensure_arg_model(name: str, handler: Callable[..., Any] | None) -> _ToolSpec:
    spec = _TOOL_SPECS.get(name)
    if spec is not None and spec.arg_model is not None:
        return spec
    with _TOOL_SPEC_LOCK:
        spec = _TOOL_SPECS.get(name)
        if spec is not None and spec.arg_model is not None:
            return spec
        if handler is None:
            raise DomainError("internal_error", f"Tool specification for {name!r} is missing its handler.")
        skip_names = [spec.context_kwarg] if spec is not None and spec.context_kwarg is not None else []
        arg_model = func_metadata(handler, skip_names=skip_names, structured_output=False).arg_model
        if spec is not None:
            spec = spec._replace(arg_model=arg_model)
            _TOOL_SPECS[name] = spec
            return spec
        output_schema_json = json.dumps({"additionalProperties": True, "title": f"{name}DictOutput", "type": "object"})
        spec = _ToolSpec(
            arg_model=arg_model,
            output_model=Annotated[dict[str, Any], Field(title=f"{name}DictOutput")],
            wrap_output=False,
            parameters_json=None,
            output_schema_json=output_schema_json,
            is_async=is_async_callable(handler),
            context_kwarg=None,
            has_x_mcp_header=False,
        )
        _TOOL_SPECS[name] = spec
        return spec


def _ensure_parameters_json(name: str, handler: Callable[..., Any] | None) -> str:
    spec = _TOOL_SPECS.get(name)
    if spec is not None and spec.parameters_json is not None:
        return spec.parameters_json
    with _TOOL_SPEC_LOCK:
        spec = _TOOL_SPECS.get(name)
        if spec is not None and spec.parameters_json is not None:
            return spec.parameters_json
        spec = _ensure_arg_model(name, handler)
        parameters = spec.arg_model.model_json_schema(by_alias=True)
        if find_invalid_x_mcp_header(parameters) is not None:
            raise DomainError("internal_error", f"Tool {name!r} has an invalid x-mcp-header annotation.")
        parameters_json = json.dumps(parameters)
        spec = spec._replace(
            parameters_json=parameters_json,
            has_x_mcp_header=spec.has_x_mcp_header or _schema_has_x_mcp_header(parameters),
        )
        _TOOL_SPECS[name] = spec
        return parameters_json


class Tool(_SdkTool):
    """SDK Tool subclass that defers Pydantic argument-model and JSON-schema generation until needed."""

    _lazy_spec_name: str | None = PrivateAttr(default=None)
    _lazy_handler: Callable[..., Any] | None = PrivateAttr(default=None)
    _params_ready: bool = PrivateAttr(default=True)
    _meta_ready: bool = PrivateAttr(default=True)
    _lazy_output_schema_json: str | None = PrivateAttr(default=None)

    def _materialize_fn_metadata(self) -> FuncMetadata:
        priv = object.__getattribute__(self, "__pydantic_private__")
        name = priv["_lazy_spec_name"]
        handler = priv["_lazy_handler"]
        spec = _ensure_arg_model(name, handler)
        output_schema = json.loads(spec.output_schema_json) if spec.output_schema_json is not None else None
        meta = FuncMetadata(
            arg_model=spec.arg_model,
            output_model=spec.output_model,
            output_schema=output_schema,
            wrap_output=spec.wrap_output,
        )
        self.__dict__["fn_metadata"] = meta
        priv["_meta_ready"] = True
        return meta

    def _materialize_parameters(self) -> dict[str, Any]:
        priv = object.__getattribute__(self, "__pydantic_private__")
        name = priv["_lazy_spec_name"]
        handler = priv["_lazy_handler"]
        params = json.loads(_ensure_parameters_json(name, handler))
        self.__dict__["parameters"] = params
        priv["_params_ready"] = True
        return params

    def __getattribute__(self, item: str) -> Any:
        if item == "fn_metadata":
            priv = object.__getattribute__(self, "__pydantic_private__")
            if priv is not None and not priv.get("_meta_ready", True):
                return object.__getattribute__(self, "_materialize_fn_metadata")()
        elif item == "parameters":
            priv = object.__getattribute__(self, "__pydantic_private__")
            if priv is not None and not priv.get("_params_ready", True):
                return object.__getattribute__(self, "_materialize_parameters")()
        elif item == "output_schema":
            priv = object.__getattribute__(self, "__pydantic_private__")
            if priv is not None and not priv.get("_meta_ready", True):
                cached = self.__dict__.get("output_schema")
                if cached is not None:
                    return cached
                raw = priv.get("_lazy_output_schema_json")
                if raw is not None:
                    decoded = json.loads(raw)
                    self.__dict__["output_schema"] = decoded
                    return decoded
        return super().__getattribute__(item)

    @classmethod
    def from_function(
        cls,
        fn: Callable[..., Any],
        name: str | None = None,
        title: str | None = None,
        description: str | None = None,
        context_kwarg: str | None = None,
        annotations: ToolAnnotations | None = None,
        icons: list[Any] | None = None,
        meta: dict[str, Any] | None = None,
        structured_output: bool | None = None,
    ) -> Tool:
        func_name = name or fn.__name__
        validate_and_warn_tool_name(func_name)
        is_async = is_async_callable(fn)
        if context_kwarg is None:
            context_kwarg = find_context_parameter(fn)
        resolved_params = find_resolved_parameters(fn)
        ret_ann = fn.__annotations__.get("return")
        if (
            resolved_params
            or context_kwarg is not None
            or structured_output is not None
            or ret_ann not in (dict[str, Any], "dict[str, Any]")
            or _handler_may_have_x_mcp_header(fn)
        ):
            return _SdkTool.from_function(  # type: ignore[return-value]
                fn,
                name=name,
                title=title,
                description=description,
                context_kwarg=context_kwarg,
                annotations=annotations,
                icons=icons,
                meta=meta,
                structured_output=structured_output,
            )
        output_schema_json = json.dumps({"additionalProperties": True, "title": f"{func_name}DictOutput", "type": "object"})
        tool = cls.model_construct(
            fn=fn,
            name=func_name,
            title=title,
            description=description or fn.__doc__ or "",
            parameters={},
            fn_metadata=None,  # type: ignore[arg-type]
            is_async=is_async,
            context_kwarg=None,
            resolved_params={},
            resolver_plans={},
            annotations=annotations,
            icons=icons,
            meta=meta,
        )
        priv = object.__getattribute__(tool, "__pydantic_private__")
        priv["_lazy_spec_name"] = func_name
        priv["_lazy_handler"] = fn
        priv["_params_ready"] = False
        priv["_meta_ready"] = False
        priv["_lazy_output_schema_json"] = output_schema_json
        return tool


def _schema_has_x_mcp_header(node: Any) -> bool:
    """Return True if any JSON-schema object in `node` declares an `x-mcp-header` annotation."""
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, Mapping):
            if "x-mcp-header" in current:
                return True
            stack.extend(current.values())
        elif isinstance(current, (list, tuple)):
            stack.extend(current)
    return False


def _no_x_mcp_header_schema(_name: str) -> None:
    return None


def _wrap_read_tool(handler: Callable) -> Callable:
    """Serialize read tool results to compact UTF-8 JSON inside the worker thread and bound size."""
    def wrapped(**kwargs: Any) -> CallToolResult:
        pub = handler(**kwargs)
        try:
            raw = pydantic_core.to_json(pub)
        except Exception:
            raise _ServiceToolError(DomainError("internal_error", "The public result violates the release contract.")) from None
        if len(raw) > plans.MAX_PAGE_BYTES:
            raise _ServiceToolError(DomainError("limit_exceeded", "The public result exceeds the response limit."))
        return CallToolResult(
            content=[TextContent(type="text", text=raw.decode("utf-8"))],
            structured_content=pub,
        )

    return wrapped


def _tool_spec(name: str, handler: Callable, annotations: ToolAnnotations) -> _ToolSpec:
    spec = _TOOL_SPECS.get(name)
    if spec is not None:
        return spec
    with _TOOL_SPEC_LOCK:
        spec = _TOOL_SPECS.get(name)
        if spec is not None:
            return spec
        template = Tool.from_function(handler, name=name, annotations=annotations)
        if template.resolved_params or template.resolver_plans:
            raise DomainError("internal_error", "Tool resolvers are not supported by cached tool specs.")
        priv = object.__getattribute__(template, "__pydantic_private__") if isinstance(template, Tool) else None
        if priv is not None and not priv.get("_meta_ready", True):
            spec = _ToolSpec(
                arg_model=None,
                output_model=Annotated[dict[str, Any], Field(title=f"{name}DictOutput")],
                wrap_output=False,
                parameters_json=None,
                output_schema_json=priv["_lazy_output_schema_json"],
                is_async=template.is_async,
                context_kwarg=template.context_kwarg,
                has_x_mcp_header=False,
            )
        else:
            meta = template.fn_metadata
            spec = _ToolSpec(
                arg_model=meta.arg_model,
                output_model=meta.output_model,
                wrap_output=meta.wrap_output,
                parameters_json=json.dumps(template.parameters),
                output_schema_json=json.dumps(meta.output_schema) if meta.output_schema is not None else None,
                is_async=template.is_async,
                context_kwarg=template.context_kwarg,
                has_x_mcp_header=_schema_has_x_mcp_header(template.parameters),
            )
        _TOOL_SPECS[name] = spec
        return spec


def build_mcp(service: PlanningService) -> MCPServer:
    handlers = _validate_registered_handlers(registered_handlers(service))
    tools: list[_SdkTool] = []
    any_x_mcp_header = False
    for name, handler in handlers.items():
        annotations = (ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
                       if name in _READ_NAMES
                       else ToolAnnotations(read_only_hint=False, idempotent_hint=True, open_world_hint=False))
        spec = _tool_spec(name, handler, annotations)
        any_x_mcp_header = any_x_mcp_header or spec.has_x_mcp_header
        tool_fn = _wrap_read_tool(handler) if name in _READ_NAMES else handler
        tool = Tool.model_construct(
            fn=tool_fn,
            name=name,
            title=None,
            description=handler.__doc__ or "",
            parameters={},
            fn_metadata=None,  # type: ignore[arg-type]
            is_async=spec.is_async,
            context_kwarg=spec.context_kwarg,
            resolved_params={},
            resolver_plans={},
            annotations=annotations,
            icons=None,
            meta=None,
        )
        priv = object.__getattribute__(tool, "__pydantic_private__")
        priv["_lazy_spec_name"] = name
        priv["_lazy_handler"] = handler
        priv["_params_ready"] = False
        priv["_meta_ready"] = False
        priv["_lazy_output_schema_json"] = spec.output_schema_json
        tools.append(tool)
    server = _PlanningMCPServer("adaptive-planning", tools=tools, middleware=[_safe_protocol_errors])
    server._static_catalog_valid = True
    server._baseline_middleware = tuple(server._lowlevel_server.middleware)
    if not any_x_mcp_header and hasattr(server._lowlevel_server, "get_tool_input_schema"):
        server._lowlevel_server.get_tool_input_schema = _no_x_mcp_header_schema
    server.measurement_sink = service.trace_measurement_call
    return server
