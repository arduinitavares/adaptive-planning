"""Local owner action endpoint over the planning service's mutation contract."""
from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse

from adaptive_planning.lifecycle import OutstandingRequirements
from adaptive_planning.types import DomainError

if TYPE_CHECKING:
    from adaptive_planning.app import PlanningService


_MAX_BODY_BYTES = 128 * 1024
_MAX_TARGETS = 100
_ACTIONS = {"finish", "pause", "resume", "archive", "restore"}
_TARGET_FIELDS = {"plan_id", "epoch", "generation", "revision", "ownership_version", "key"}
_GRANT_FIELD = "orchestrator_token"
_UUID4 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_PLAN_STATUSES = {"planning", "running", "stopped", "blocked", "complete"}
_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
_ITEM_MESSAGES = {
    "invalid": "The plan action is invalid.",
    "not_found": "The plan could not be found.",
    "conflict": "The action conflicts with the current plan state. Refresh the plan and try again.",
    "forbidden": "A current owner grant is required for this plan.",
    "fenced": "The owner grant has been superseded.",
    "stale": "The plan metadata has changed. Refresh the plan and try again.",
    "stale_epoch": "The installation epoch has changed. Refresh the plan and use a current owner grant.",
    "held": "Resolve the active hold before trying again.",
    "resource_conflict": "Resolve the plan's outstanding resource use before trying again.",
    "busy": "The planning store is busy. Try again.",
    "unsupported": "The plan action is unavailable.",
    "internal_error": "The plan action could not be completed.",
}
_REQUIREMENT_MESSAGES = {
    "required plan step": "Add at least one step to the plan.",
    "unfinished step": "Complete or retire the remaining steps.",
    "provisional stage": "Expand or remove the remaining provisional stages before finishing.",
    "explicit plan block": "Clear the plan's block control.",
    "live attempt": "Resolve active worker attempts.",
    "active reservation": "Release active reservations.",
    "unresolved resource use": "Resolve outstanding resource use.",
    "active plan hold": "Resolve active plan holds.",
    "active store hold": "Resolve active store holds.",
}


def _request_error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status, headers=_HEADERS)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return result


def _bounded_text(value: object, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit and value.isprintable() and bool(value.strip())


def _positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def _validate(payload) -> tuple[str, list[dict]]:
    if not isinstance(payload, dict) or payload.keys() != {"action", "targets"}:
        raise ValueError("Invalid action envelope")
    action, targets = payload["action"], payload["targets"]
    if not isinstance(action, str) or action not in _ACTIONS:
        raise ValueError("Invalid action")
    if (not isinstance(targets, list) or not 1 <= len(targets) <= _MAX_TARGETS
            or (action != "archive" and len(targets) != 1)):
        raise ValueError("Invalid target count")

    plan_ids, keys = set(), set()
    for target in targets:
        if not isinstance(target, dict) or target.keys() - {_GRANT_FIELD} != _TARGET_FIELDS:
            raise ValueError("Invalid target fields")
        if not all(_bounded_text(target[field], 128) for field in ("plan_id", "epoch", "generation")):
            raise ValueError("Invalid plan identity")
        if not all(_positive_int(target[field]) for field in ("revision", "ownership_version")):
            raise ValueError("Invalid plan version")
        key, plan_id = target["key"], target["plan_id"]
        if not isinstance(key, str) or _UUID4.fullmatch(key) is None:
            raise ValueError("Invalid action key")
        grant = target.get(_GRANT_FIELD, "")
        if grant != "" and not _bounded_text(grant, 256):
            raise ValueError("Invalid owner grant")
        if plan_id in plan_ids or key in keys:
            raise ValueError("Repeated plan or action key")
        plan_ids.add(plan_id)
        keys.add(key)
    return action, targets


def _item_error(plan_id: str, code: str, *, message: str | None = None) -> dict:
    if code not in _ITEM_MESSAGES:
        code = "internal_error"
    return {"plan_id": plan_id, "ok": False, "code": code, "message": message or _ITEM_MESSAGES[code]}


def _domain_failure(plan_id: str, error: DomainError) -> dict:
    code = error.code if isinstance(error.code, str) else "internal_error"
    if isinstance(error, OutstandingRequirements) and all(k in _REQUIREMENT_MESSAGES for k in error.labels):
        message = " ".join(_REQUIREMENT_MESSAGES[k] for k in error.labels)
        return _item_error(plan_id, code, message=message)
    return _item_error(plan_id, code)


def _item_success(plan_id: str, action: str, receipt: dict) -> dict:
    status, archived, revision, replayed = (receipt[field] for field in ("status", "archived", "revision", "replayed"))
    if (receipt["plan_id"] != plan_id or receipt["action"] != action or receipt["ok"] is not True
            or not isinstance(status, str) or status not in _PLAN_STATUSES
            or type(archived) is not bool or not _positive_int(revision) or type(replayed) is not bool):
        return _item_error(plan_id, "internal_error")
    return {"plan_id": plan_id, "ok": True, "action": action, "status": status,
            "archived": archived, "revision": revision, "replayed": replayed}


def action_endpoint(service: PlanningService) -> Callable[[Request], Awaitable[JSONResponse]]:
    from adaptive_planning.app import writer_gate

    async def endpoint(request: Request) -> JSONResponse:
        if request.scope.get("owner_controls") is not True:
            return _request_error(403, "forbidden", "Local owner controls are required.")
        if request.scope.get("query_string"):
            return _request_error(400, "invalid", "Query parameters are not accepted for plan actions.")
        content_types = request.headers.getlist("content-type")
        if len(content_types) != 1 or content_types[0].partition(";")[0].strip().lower() != "application/json":
            return _request_error(415, "unsupported_media_type", "Plan actions require application/json.")

        body = bytearray()
        try:
            async for chunk in request.stream():
                if len(body) + len(chunk) > _MAX_BODY_BYTES:
                    return _request_error(413, "limit_exceeded", "The plan action request is too large.")
                body.extend(chunk)
            action, targets = _validate(json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object))
        except (ValueError, RecursionError, ClientDisconnect):
            return _request_error(400, "invalid", "The plan action request is invalid.")

        results = []
        for target in targets:
            plan_id = target["plan_id"]
            if not target.get(_GRANT_FIELD):
                results.append(_item_error(plan_id, "forbidden"))
                continue
            try:
                async with writer_gate(service):
                    receipt = await run_in_threadpool(service.manage_plan, action, target)
                result = _item_success(plan_id, action, receipt)
            except DomainError as error:
                result = _domain_failure(plan_id, error)
            except Exception:
                # A single failure must not hide or prevent other independent results.
                result = _item_error(plan_id, "internal_error")
            results.append(result)
        return JSONResponse({"results": results}, headers=_HEADERS)

    return endpoint
