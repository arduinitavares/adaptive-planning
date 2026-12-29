"""Explicit legacy authority handoff and recovery import."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import sqlite3
import threading
import uuid

from adaptive_planning import plans, recovery, resources
from adaptive_planning.core import validate_published_snapshot, PlanValidationError
from adaptive_planning.ownership import current_private, issue_orchestrator
from adaptive_planning.types import (
    Authorization,
    Command,
    DocumentRef,
    DomainError,
    ExecutionContext,
    ExecutionContextClaims,
    JSONValue,
    MutationReceipt,
    PlanDraft,
    ResourceClaim,
    ResourceId,
    StepDefinition,
)
from typing import Any, Mapping


_LAST_IMPORT_ORIGIN = threading.local()


def _unfreeze_json(val: Any) -> Any:
    val_type = type(val)
    if val_type is str or val_type is int or val is None or val_type is bool or val_type is float:
        return val
    if val_type is dict:
        return {k: _unfreeze_json(v) for k, v in val.items()}
    if val_type is list or val_type is tuple:
        return [_unfreeze_json(x) for x in val]
    if isinstance(val, Mapping):
        return {k: _unfreeze_json(v) for k, v in val.items()}
    return val


def _path_ancestors(path: str) -> tuple[str, ...]:
    if path == "/":
        return ("/",)
    parts = path.split("/")
    out = ["/"]
    cur = ""
    for part in parts[1:]:
        cur = f"{cur}/{part}"
        out.append(cur)
    return tuple(out)


class _BatchConflictIndex:
    """In-memory active/unresolved resource-use index with exact conflicting_uses parity."""

    def __init__(self, connection: sqlite3.Connection, registry: resources._Registry):
        self.registry = registry
        self.active_canonicals: set[str] = set()
        self.has_unsupported_active: bool = False
        self.active_repos_any: set[str] = set()
        self.active_repos_exclusive: set[str] = set()
        self.has_active_fs: bool = False
        self.active_fs_without_paths: set[str] = set()
        self._cs_exact_paths: set[str] = set()
        self._cs_exact_ancestors: set[str] = set()
        self._ci_folded_paths: set[str] = set()
        self._ci_folded_ancestors: set[str] = set()
        self._all_folded_paths: set[str] = set()
        self._all_folded_ancestors: set[str] = set()
        self._all_active_norm_paths: list[tuple[str, str, str, str, bool | None]] = []
        self._fallback_norm_paths: list[tuple[str, str, str, str, bool | None]] = []
        self._indexed_canonicals_paths: set[str] = set()

        seen_pairs: set[tuple[str, str]] = set()
        for rid, scope in connection.execute(
                "SELECT resource_id, scope FROM resource_uses WHERE status IN ('active', 'unresolved')"):
            canonical = registry.resolve(rid)
            pair = (canonical, scope)
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                self.add_active(canonical, scope)

    def _index_norm_paths(self, norm_paths: tuple[tuple[str, str, str, str, bool | None], ...]) -> None:
        for bp in norm_paths:
            exact, _, folded, _, bcase = bp
            self._all_active_norm_paths.append(bp)
            if not (resources._canonical_path(exact) and resources._canonical_path(folded)):
                self._fallback_norm_paths.append(bp)
                continue
            folded_ancs = _path_ancestors(folded)
            self._all_folded_paths.add(folded)
            self._all_folded_ancestors.update(folded_ancs)
            if bcase is False:
                exact_ancs = _path_ancestors(exact)
                self._cs_exact_paths.add(exact)
                self._cs_exact_ancestors.update(exact_ancs)
            else:
                self._ci_folded_paths.add(folded)
                self._ci_folded_ancestors.update(folded_ancs)

    def add_active(self, canonical: str, scope: str) -> None:
        reg = self.registry
        self.active_canonicals.add(canonical)
        if not reg.supported_history(canonical):
            self.has_unsupported_active = True
            return
        row = reg.rows[canonical]
        bkind = row.kind
        br = canonical if bkind == "repository" else reg.parent(canonical)
        if br is not None:
            self.active_repos_any.add(br)
            if bkind == "repository" or scope == "repository":
                self.active_repos_exclusive.add(br)
        if canonical not in self._indexed_canonicals_paths:
            self._indexed_canonicals_paths.add(canonical)
            bpaths = reg.norm_paths(canonical)
            if bpaths:
                self._index_norm_paths(bpaths)
            if bkind != "external":
                self.has_active_fs = True
                if not bpaths:
                    self.active_fs_without_paths.add(canonical)

    def on_alias_added(self, canonical: str) -> None:
        if canonical not in self.active_canonicals:
            return
        reg = self.registry
        if not reg.supported_history(canonical):
            self.has_unsupported_active = True
            return
        bpaths = reg.norm_paths(canonical)
        if bpaths:
            self.active_fs_without_paths.discard(canonical)
            self._index_norm_paths(bpaths)

    def _path_overlaps(self, ap: tuple[str, str, str, str, bool | None]) -> bool:
        exact, _, folded, _, acase = ap
        if not (resources._canonical_path(exact) and resources._canonical_path(folded)):
            return any(resources._norm_path_overlap(ap, bp) for bp in self._all_active_norm_paths)
        if self._fallback_norm_paths and any(resources._norm_path_overlap(ap, bp) for bp in self._fallback_norm_paths):
            return True
        if acase is False:
            if exact in self._cs_exact_ancestors:
                return True
            for anc in _path_ancestors(exact):
                if anc in self._cs_exact_paths:
                    return True
            if self._ci_folded_paths:
                if folded in self._ci_folded_ancestors:
                    return True
                for anc in _path_ancestors(folded):
                    if anc in self._ci_folded_paths:
                        return True
            return False
        if folded in self._all_folded_ancestors:
            return True
        for anc in _path_ancestors(folded):
            if anc in self._all_folded_paths:
                return True
        return False

    def has_conflict(self, resource_ids: tuple[ResourceId, ...], repository_exclusive: bool) -> bool:
        if not resource_ids or not self.active_canonicals:
            return False
        reg = self.registry
        if self.has_unsupported_active:
            return True
        for rid in dict.fromkeys(reg.resolve(r) for r in resource_ids):
            if rid in self.active_canonicals:
                return True
            if not reg.supported_history(rid):
                return True
            row = reg.rows[rid]
            akind = row.kind
            ar = rid if akind == "repository" else reg.parent(rid)
            if ar is not None:
                if akind == "repository" or repository_exclusive:
                    if ar in self.active_repos_any:
                        return True
                elif ar in self.active_repos_exclusive:
                    return True
            apaths = reg.norm_paths(rid)
            if akind != "external":
                if not apaths:
                    if self.has_active_fs:
                        return True
                elif self.active_fs_without_paths:
                    return True
            for ap in apaths:
                if self._path_overlaps(ap):
                    return True
        return False


class _BatchImportState:
    """Single-transaction batch registry, alias tracker, and deferred resource writes for import_plan."""

    def __init__(self, connection: sqlite3.Connection, registry: resources._Registry):
        self.connection = connection
        self.registry = registry
        self.alias_paths: set[str] = {path for path, _ in registry.aliases}
        self.conflict_index: _BatchConflictIndex | None = None
        self.pending_resources: list[tuple] = []
        self.pending_aliases: list[tuple] = []

    def get_conflict_index(self) -> _BatchConflictIndex:
        if self.conflict_index is None:
            self.conflict_index = _BatchConflictIndex(self.connection, self.registry)
        return self.conflict_index

    def register_claim(self, claim: ResourceClaim, *, immediate: bool = False) -> ResourceId:
        reg = self.registry
        checked, attestation = resources._claim(reg, claim)
        aliases, keys, unknown = reg.matches(checked, attestation)
        if unknown:
            raise DomainError("held", "Unknown historical identity requires reconciliation")
        candidates = aliases | keys
        if len(candidates) > 1:
            raise DomainError("resource_conflict", "Physical and alias claims require explicit reconciliation")
        is_new = False
        if candidates:
            rid = next(iter(candidates))
            reg.compatible(rid, checked, attestation)
            old = reg.attestations[rid]
            if old.physical is None and attestation.physical is not None:
                raise DomainError("resource_conflict", "Attaching a physical identity requires explicit reconciliation")
        else:
            is_new = True
            rid = str(uuid.uuid4())
            encoded = attestation.encode()
            res_row = (
                rid, reg.host, checked.kind, checked.repository_id, encoded,
                checked.canonical_path, plans._timestamp(),
            )
            if immediate:
                self.connection.execute(
                    "INSERT INTO resources (resource_id, host_id, kind, repository_id, physical_identity, "
                    "canonical_path, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'active', ?)",
                    res_row,
                )
            else:
                self.pending_resources.append(res_row)
            row_obj = resources._Resource(
                rid, reg.host, checked.kind, checked.repository_id, encoded, checked.canonical_path, "active",
            )
            reg.rows[rid] = row_obj
            reg.attestations[rid] = attestation
            reg.roots[rid] = rid
            reg.groups[rid] = (row_obj,)
            reg._parent_cache[rid] = checked.repository_id
            reg._known_cache[rid] = True
            reg._supported_cache[rid] = True
            if reg._match_index is not None:
                phys_idx, ext_idx, path_idx, _ = reg._match_index
                if attestation.physical is not None:
                    phys_idx.setdefault(attestation.physical, set()).add(rid)
                if attestation.external_identity is not None:
                    ext_idx.setdefault(attestation.external_identity, set()).add(rid)
                if checked.canonical_path is not None:
                    path_idx.setdefault(checked.canonical_path.casefold(), []).append(
                        (rid, checked.canonical_path, attestation.case_insensitive)
                    )

        cpath = checked.canonical_path
        if cpath is not None and cpath not in self.alias_paths:
            alias_row = (str(uuid.uuid4()), reg.host, cpath, rid, plans._timestamp())
            if immediate:
                self.connection.execute(
                    "INSERT INTO aliases (alias_id, host_id, canonical_path, resource_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    alias_row,
                )
            else:
                self.pending_aliases.append(alias_row)
            self.alias_paths.add(cpath)
            reg._aliases_by_rid.setdefault(rid, []).append(cpath)
            if not is_new:
                reg._paths_cache.pop(rid, None)
                reg._norm_paths_cache.pop(rid, None)
                reg._known_cache.pop(rid, None)
                reg._supported_cache.pop(rid, None)
                if reg._match_index is not None:
                    _, _, path_idx, _ = reg._match_index
                    old_att = reg.attestations[rid]
                    policy = old_att.case_insensitive if old_att is not None else None
                    entries = path_idx.setdefault(cpath.casefold(), [])
                    entry = (rid, cpath, policy)
                    if entry not in entries:
                        entries.append(entry)
                if self.conflict_index is not None:
                    self.conflict_index.on_alias_added(rid)
        return rid

    def flush_resources(self) -> None:
        if self.pending_resources:
            self.connection.executemany(
                "INSERT INTO resources (resource_id, host_id, kind, repository_id, physical_identity, "
                "canonical_path, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'active', ?)",
                self.pending_resources,
            )
            self.pending_resources.clear()
        if self.pending_aliases:
            self.connection.executemany(
                "INSERT INTO aliases (alias_id, host_id, canonical_path, resource_id, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                self.pending_aliases,
            )
            self.pending_aliases.clear()


def resolve_context_claims(
    connection: sqlite3.Connection,
    context: ExecutionContextClaims | ExecutionContext,
    *,
    _batch: _BatchImportState | None = None,
) -> ExecutionContext:
    """Resolve context claims repository-first into canonical ResourceIds."""
    registry = None if _batch is None else _batch.registry
    if isinstance(context, ExecutionContext):
        return resources.canonical_context(connection, context, registry=registry)

    if not isinstance(context, ExecutionContextClaims):
        raise DomainError("invalid", "Context must be ExecutionContext or ExecutionContextClaims")

    register = resources.register_claim if _batch is None else (lambda _conn, claim: _batch.register_claim(claim))

    repo_id: ResourceId | None = None
    if context.repository_claim is not None:
        if context.repository_claim.kind != "repository":
            raise DomainError("invalid", "repository_claim must be repository kind")
        repo_id = register(connection, context.repository_claim)

    ws_id: ResourceId | None = None
    if context.workspace_claim is not None:
        ws_claim = context.workspace_claim
        if ws_claim.kind != "workspace":
            raise DomainError("invalid", "workspace_claim must be workspace kind")
        if ws_claim.repository_id is not None and repo_id is not None and ws_claim.repository_id != repo_id:
            raise DomainError("invalid", "Contradictory repository parent in workspace claim")
        if repo_id is not None and ws_claim.repository_id is None:
            ws_claim = replace(ws_claim, repository_id=repo_id)
        ws_id = register(connection, ws_claim)

    ext_ids: list[ResourceId] = []
    for ext_claim in context.external_claims:
        if ext_claim.kind != "external":
            raise DomainError("invalid", "external_claim must be external kind")
        ext_ids.append(register(connection, ext_claim))

    return resources.canonical_context(
        connection,
        ExecutionContext(
            kind=context.kind,
            repository_id=repo_id,
            workspace_id=ws_id,
            repository_exclusive=context.repository_exclusive,
            external_ids=tuple(ext_ids),
            writes=context.writes,
            checked_base=context.checked_base,
        ),
        registry=registry,
    )


def _source_root(registry: resources._Registry, resource_id: str, host_id: str) -> ResourceId:
    """Canonical current-host workspace identity for a raw source directory reference."""
    if resource_id not in registry.rows:
        raise DomainError("not_found", f"Source directory resource {resource_id!r} not found")
    root = registry.resolve(resource_id)
    row = registry.rows[root]
    if row.host_id != host_id or row.kind != "workspace":
        raise DomainError("invalid", "Source directory resource must be a workspace kind on current host")
    if not registry.supported_history(root):
        raise DomainError("held", "The source directory identity requires reconciliation")
    return root


def _original_receipt(connection: sqlite3.Connection, plan_id: str, origin: dict):
    """The immutable original bootstrap receipt linked by the validated origin; corruption fails closed."""
    stored = connection.execute(
        "SELECT response_payload, plan_id, command_digest FROM requests WHERE epoch = ? AND key = ?",
        (origin["request_epoch"], origin["request_key"])).fetchone()
    if stored is None:
        raise DomainError("invalid", "Stored original request receipt is missing")
    if stored[1] != plan_id or stored[2] != origin["command_digest"]:
        raise DomainError("invalid", "Stored original request receipt is not linked to this import origin")
    try:
        committed, committed_metadata, private = plans.decode_response(stored[0])
    except (ValueError, TypeError, KeyError, AttributeError):
        raise DomainError("invalid", "Stored original request receipt is malformed") from None
    if (committed != {"source_directory_id": origin["committed_source_directory_id"]}
            or committed_metadata.plan_id != plan_id or committed_metadata.epoch != origin["request_epoch"]
            or committed_metadata.generation != origin["plan_generation"]
            or committed_metadata.revision != origin["original_snapshot"].get("revision", 0)
            or committed_metadata.ownership_version != 1
            or private is None or not isinstance(private.orchestrator_token, str) or private.attempt_token is not None):
        raise DomainError("invalid", "Stored original request receipt contradicts its import origin")
    return committed, committed_metadata, private


def stored_receipt(connection: sqlite3.Connection, command: Command, receipt: MutationReceipt) -> MutationReceipt:
    """Only the first bootstrap request row may persist the original private grant."""
    if command.kind != "import_plan" or receipt.private is None:
        return receipt
    cached = getattr(_LAST_IMPORT_ORIGIN, "value", None)
    if cached is not None:
        _LAST_IMPORT_ORIGIN.value = None
        conn_id, total_changes, plan_id, cmd_id, rcpt_id, origin_epoch, origin_key = cached
        if (connection.in_transaction
                and id(connection) == conn_id
                and connection.total_changes == total_changes
                and receipt.committed_metadata.plan_id == plan_id
                and id(command) == cmd_id
                and id(receipt) == rcpt_id):
            if origin_epoch == command.epoch and origin_key == command.key:
                return receipt
            return replace(receipt, private=None)
    origin = recovery.origin_link(connection, receipt.committed_metadata.plan_id)
    if origin["request_epoch"] == command.epoch and origin["request_key"] == command.key:
        return receipt
    return replace(receipt, private=None)


def _incoming_source_root(registry: resources._Registry, payload: Mapping, host_id: str) -> ResourceId:
    """Canonical identity of an incoming source reference using read-only registry evidence only.

    Exact replay never registers a claim, inserts an alias or guesses a host: a physical claim must already
    identify exactly one registered source, with no weaker path-only fallback.
    """
    source_id, claim = payload.get("source_directory_id"), payload.get("source_directory_claim")
    if (source_id is not None) == (claim is not None):
        raise DomainError("invalid", "Import requires exactly one of source_directory_id or source_directory_claim")
    if claim is None:
        return _source_root(registry, source_id, host_id)
    if claim.kind != "workspace" or claim.host_id != host_id or claim.device is None or claim.inode is None:
        raise DomainError("invalid", "The replayed source claim is not a physical current-host workspace claim")
    checked, attestation = resources._claim(registry, claim)
    aliases, keys, unknown = registry.matches(checked, attestation)
    if unknown:
        raise DomainError("held", "Unknown historical identity requires reconciliation")
    candidates = aliases | keys
    if len(candidates) != 1:
        raise DomainError("invalid", "The replayed source claim does not identify exactly one registered source")
    root = next(iter(candidates))
    registry.compatible(root, checked, attestation)
    if registry.attestations[root].physical is None and attestation.physical is not None:
        raise DomainError("resource_conflict", "Attaching a physical identity requires explicit reconciliation")
    return _source_root(registry, root, host_id)


def import_replay(connection: sqlite3.Connection, command: Command, replayed: MutationReceipt) -> MutationReceipt:
    """Disclose only the linked original grant, and only while it is still current."""
    if command.kind != "import_plan":
        return replayed
    payload = command.payload
    registry = resources._Registry(connection)
    host_id = registry.host
    if payload.get("host_id") != host_id:
        raise DomainError("invalid", "The replayed import receipt contradicts its request row and import origin")
    # The incoming source, not the stored request plan, selects the origin; the request row must agree with it.
    root = _incoming_source_root(registry, payload, host_id)
    mapped = [row for row in connection.execute(
        "SELECT import_id, source_directory_id, plan_id FROM imports WHERE host_id = ? AND original_task_id = ?",
        (host_id, payload.get("original_task_id"))).fetchall() if registry.resolve(row[1]) == root]
    request = connection.execute("SELECT plan_id FROM requests WHERE epoch = ? AND key = ?",
                                 (command.epoch, command.key)).fetchone()
    if request is None:
        raise DomainError("invalid", "The replayed request row is missing")
    plan_id = request[0]
    if len(mapped) != 1 or mapped[0][2] != plan_id:
        raise DomainError("invalid", "The replayed import receipt contradicts its request row and import origin")
    origin = recovery.origin_link(connection, plan_id)
    if (origin["import_id"] != mapped[0][0] or registry.resolve(origin["source_directory_id"]) != root
            or registry.resolve(origin["committed_source_directory_id"]) != root):
        raise DomainError("invalid", "The replayed import receipt contradicts its request row and import origin")
    committed, committed_metadata, private = _original_receipt(connection, plan_id, origin)
    snapshot = payload.get("original_snapshot")
    if (replayed.committed != committed or replayed.committed_metadata != committed_metadata
            or replayed.current_metadata.plan_id != plan_id or payload.get("host_id") != origin["host_id"]
            or payload.get("original_task_id") != origin["original_task_id"] or not isinstance(snapshot, (dict, Mapping))
            or hashlib.sha256(plans.canonical_bytes(_unfreeze_json(snapshot))).hexdigest() != origin["content_digest"]):
        raise DomainError("invalid", "The replayed import receipt contradicts its request row and import origin")
    return replace(replayed, private=current_private(connection, plan_id, private))


def import_plan(connection: sqlite3.Connection, command: Command) -> MutationReceipt:
    """Import an authorized legacy plan with explicit publisher authority handoff."""
    _LAST_IMPORT_ORIGIN.value = None
    epoch, host_id = connection.execute("SELECT epoch, host_id FROM installation WHERE id = 1").fetchone()
    if command.epoch != epoch:
        raise DomainError("stale_epoch", "The installation epoch has changed; re-read service info")

    payload = command.payload

    if payload["host_id"] != host_id:
        raise DomainError("invalid", f"Host ID {payload['host_id']!r} does not match installation {host_id!r}")

    s_dir_id = payload["source_directory_id"]
    s_dir_claim = payload["source_directory_claim"]
    if (s_dir_id is not None) == (s_dir_claim is not None):
        raise DomainError("invalid", "Import requires exactly one of source_directory_id or source_directory_claim")

    provenance = payload.get("provenance")
    if not isinstance(provenance, DocumentRef):
        raise DomainError("invalid", "Import requires a provenance document reference")

    writers_stopped = payload.get("writers_stopped")
    if not isinstance(writers_stopped, str) or not writers_stopped.strip():
        raise DomainError("invalid", "writers_stopped must be a bounded non-empty string")

    original_snapshot_raw = payload.get("original_snapshot")
    if not isinstance(original_snapshot_raw, (dict, Mapping)):
        raise DomainError("invalid", "original_snapshot must be a dictionary")
    original_snapshot = _unfreeze_json(original_snapshot_raw)

    if original_snapshot.get("schemaVersion") != 2:
        raise DomainError("invalid", "Only valid v2 snapshot is supported; v1 must be migrated first")

    if original_snapshot.get("taskId") != payload.get("original_task_id"):
        raise DomainError("invalid", "original_task_id does not match snapshot taskId")

    try:
        validate_published_snapshot(original_snapshot)
    except PlanValidationError as error:
        raise DomainError("invalid", f"Invalid legacy snapshot: {error}") from error
    except Exception as error:
        raise DomainError("invalid", f"Malformed snapshot: {error}") from error

    canonical_snapshot_bytes = json.dumps(
        original_snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")
    if len(canonical_snapshot_bytes) > plans.MAX_FILE_BYTES:
        raise DomainError("limit_exceeded", "Snapshot exceeds the 10MB limit")
    content_digest = hashlib.sha256(canonical_snapshot_bytes).hexdigest()

    # Resolve the raw source reference, then validate its canonical current-host workspace target.
    if s_dir_claim is not None:
        if s_dir_claim.kind != "workspace":
            raise DomainError("invalid", "Source directory claim must be workspace kind")
        if s_dir_claim.host_id != host_id:
            raise DomainError("invalid", "Source directory claim host_id does not match installation")
        if s_dir_claim.device is None or s_dir_claim.inode is None:
            raise DomainError("invalid", "New source directory claim requires physical device and inode")

    registry = resources._Registry(connection)
    batch_state = _BatchImportState(connection, registry)
    if s_dir_claim is not None:
        raw_dir_id = batch_state.register_claim(s_dir_claim, immediate=True)
    else:
        raw_dir_id = s_dir_id

    canonical_dir_id = _source_root(registry, raw_dir_id, host_id)

    # Canonicalize both the incoming and every stored raw source; collapsed mappings are ambiguous.
    matching_imports = []
    for candidate in connection.execute(
            "SELECT import_id, source_directory_id, plan_id, content_digest FROM imports "
            "WHERE host_id = ? AND original_task_id = ?", (host_id, payload["original_task_id"])).fetchall():
        if registry.resolve(candidate[1]) == canonical_dir_id:
            matching_imports.append(candidate)
    if len(matching_imports) > 1:
        raise DomainError("handoff_conflict", "Ambiguous multiple mappings collapsed to canonical key")
    if matching_imports:
        existing_plan_id, existing_digest = matching_imports[0][2], matching_imports[0][3]
        if existing_digest != content_digest:
            raise DomainError("handoff_conflict", "Snapshot content has changed after handoff")
        origin = recovery.origin_link(connection, existing_plan_id)
        if origin["import_id"] != matching_imports[0][0]:
            raise DomainError("invalid", "The import map contradicts its origin event")
        committed, committed_metadata, private = _original_receipt(connection, existing_plan_id, origin)
        current_meta = plans._metadata(connection, existing_plan_id)
        receipt = MutationReceipt(
            committed, committed_metadata, current_meta, False,
            current_private(connection, existing_plan_id, private),
        )
        _LAST_IMPORT_ORIGIN.value = (
            id(connection), connection.total_changes, existing_plan_id,
            id(command), id(receipt), origin["request_epoch"], origin["request_key"],
        )
        return receipt

    # Validate known_contexts
    known_contexts = payload.get("known_contexts", {})
    if not isinstance(known_contexts, (dict, Mapping)):
        raise DomainError("invalid", "known_contexts must be a dictionary")

    in_progress_step_ids = {
        s["id"] for s in original_snapshot.get("steps", []) if s.get("status") == "in-progress"
    }
    for k in known_contexts:
        if k not in in_progress_step_ids:
            raise DomainError("invalid", f"Irrelevant known context key {k!r}")

    # Build new plan
    plan_id = str(uuid.uuid4())
    generation = str(uuid.uuid4())
    ts = plans._timestamp()
    import_id = str(uuid.uuid4())
    source_revision = original_snapshot.get("revision", 0)

    scope_info = original_snapshot.get("scope", {})
    since_revision = scope_info.get("sinceRevision", 0)
    mode = scope_info.get("mode", original_snapshot.get("executionMode", "first-step"))
    baseline = tuple(scope_info.get("baseline", ()))
    claimed = scope_info.get("claimed")
    interval = "legacy:" + hashlib.sha256(
        plans.canonical_bytes([host_id, raw_dir_id, original_snapshot["taskId"], original_snapshot.get("generation"), since_revision])
    ).hexdigest()

    # Only a retained source history note authorizes; otherwise the note stays empty and the origin says so.
    note, note_found = "", False
    for entry in original_snapshot.get("history", []):
        if entry.get("revision") == since_revision and entry.get("authorizationNote"):
            note, note_found = entry["authorizationNote"], True
            break

    authorization = Authorization(
        mode=mode,
        interval=interval,
        since_revision=since_revision,
        note=note,
        baseline=baseline,
        claimed=claimed,
    )

    # Step definitions
    step_defs: list[tuple[StepDefinition, dict[str, JSONValue], int]] = []
    for ordinal, s_dict in enumerate(original_snapshot.get("steps", [])):
        s_def = recovery.legacy_step_definition(
            host_id, raw_dir_id, payload["original_task_id"], original_snapshot.get("generation"), source_revision, s_dict)
        step_defs.append((s_def, s_dict, ordinal))

    # Next check
    next_step_id = original_snapshot.get("nextStepId")
    next_check = ""
    if next_step_id:
        for s_def, s_dict, _ in step_defs:
            if s_dict["id"] == next_step_id:
                next_check = s_dict.get("check", "")
                break

    snap_status = original_snapshot.get("status")
    stop_reason = "Imported legacy stopped status" if snap_status == "stopped" else None
    block_reason = "Imported legacy blocked status" if snap_status == "blocked" else None

    plan_draft = PlanDraft(
        objective=original_snapshot["objective"],
        acceptance_criteria=(),
        constraints=(),
        facts=(),
        assumptions=(),
        next_check=next_check,
        authorization=authorization,
        steps=tuple(sd for sd, _, _ in step_defs),
        documents=(provenance,),
        workspace_refs=(),
        workflow=None,
        horizon=10,
        stop_reason=stop_reason,
        block_reason=block_reason,
    )

    connection.execute(
        "INSERT INTO plans (plan_id, generation, revision, status, title, ownership_version, created_at, updated_at, payload) "
        "VALUES (?, ?, ?, 'planning', ?, 1, ?, ?, ?)",
        (
            plan_id,
            generation,
            source_revision,
            plan_draft.objective,
            ts,
            ts,
            json.dumps({"draft": plans._draft_json(plan_draft, authorization)}, sort_keys=True, ensure_ascii=False),
        ),
    )

    step_rows: list[tuple] = []
    step_def_jsons: dict[str, dict[str, JSONValue]] = {}
    for s_def, s_dict, ordinal in step_defs:
        s_state = s_dict.get("status", "pending")
        evidence = s_dict.get("evidence", [])
        retired_reason = s_dict.get("retiredReason")
        s_def_json = {
            "step_id": s_def.step_id,
            "title": s_def.title,
            "dependencies": list(s_def.dependencies),
            "completion_check": s_def.completion_check,
            "document": None if s_def.document is None else plans.to_jsonable(s_def.document),
            "definition_version": s_def.definition_version,
            "review_required": s_def.review_required,
            "final_gate": s_def.final_gate,
        }
        step_def_jsons[s_def.step_id] = s_def_json
        step_obj = plans._Step(s_def.step_id, s_state, s_def_json, list(evidence), retired_reason, ordinal)
        step_rows.append(
            (plan_id, s_def.step_id, s_def.title, s_state, s_def.definition_version, plans._step_payload(step_obj))
        )
    if step_rows:
        connection.executemany(
            "INSERT INTO steps (plan_id, step_id, title, state, definition_version, payload) VALUES (?, ?, ?, ?, ?, ?)",
            step_rows,
        )

    # In-progress unresolved attempts: immutable constructor identities and original context lineage.
    constructor_attempts: dict[str, str] = {}
    initial_contexts: dict[str, JSONValue] = {}
    plan_meta = (epoch, generation, ts)
    batch_writes: dict[str, list[tuple]] = {
        "attempts": [],
        "holds": [],
        "store_hold_reasons": [],
        "resource_uses": [],
    }
    source_tag = f"import:{import_id}"
    for s_def, s_dict, _ in step_defs:
        if s_dict.get("status") == "in-progress":
            raw_ctx = known_contexts.get(s_def.step_id)
            ctx = resolve_context_claims(connection, raw_ctx, _batch=batch_state) if raw_ctx is not None else None
            ctx_json = None if ctx is None else {
                "kind": ctx.kind,
                "repository_id": ctx.repository_id,
                "workspace_id": ctx.workspace_id,
                "repository_exclusive": ctx.repository_exclusive,
                "external_ids": list(ctx.external_ids),
                "writes": ctx.writes,
                "checked_base": ctx.checked_base,
            }
            attempt_id = str(uuid.uuid4())
            conflict_checker = batch_state.get_conflict_index() if (ctx is not None and ctx.writes) else None
            recovery.create_unresolved_attempt(
                connection,
                plan_id,
                s_def.step_id,
                ctx,
                source=source_tag,
                attempt_id=attempt_id,
                plan_meta=plan_meta,
                step_def_json=step_def_jsons[s_def.step_id],
                context_json=ctx_json,
                registry=registry,
                conflict_checker=conflict_checker,
                batch_writes=batch_writes,
            )
            constructor_attempts[s_def.step_id] = attempt_id
            initial_contexts[s_def.step_id] = ctx_json

    batch_state.flush_resources()
    recovery.flush_unresolved_attempt_batch(connection, batch_writes)

    grant = issue_orchestrator(connection, plan_id, command.actor)

    event_payload = {
        "v": 1,
        "import_id": import_id,
        "plan_id": plan_id,
        "plan_generation": generation,
        "request_epoch": command.epoch,
        "request_key": command.key,
        "command_digest": plans.command_digest(command),
        "host_id": host_id,
        "source_directory_id": raw_dir_id,
        "committed_source_directory_id": canonical_dir_id,
        "original_task_id": payload["original_task_id"],
        "content_digest": content_digest,
        "original_snapshot": original_snapshot,
        "provenance": plans.to_jsonable(provenance),
        "writers_stopped": writers_stopped,
        "authorization_renewed": False,
        "authorization_note_missing": not note_found,
        "initial_contexts": initial_contexts,
        "constructor_attempts": constructor_attempts,
    }
    event_json = json.dumps(event_payload, sort_keys=True, ensure_ascii=False, allow_nan=False)
    if len(event_json) * 4 > plans.MAX_FILE_BYTES:
        compact_event_bytes = json.dumps(
            event_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        ).encode("utf-8")
        if len(compact_event_bytes) > plans.MAX_FILE_BYTES:
            raise DomainError("limit_exceeded", "Import origin event exceeds 10MB limit")
    connection.execute(
        "INSERT INTO events (plan_id, plan_revision, kind, actor, published_at, payload) VALUES (?, ?, ?, ?, ?, ?)",
        (plan_id, source_revision, "import_plan", command.actor, ts, event_json),
    )

    connection.execute(
        "INSERT INTO imports (import_id, host_id, source_directory_id, original_task_id, plan_id, content_digest, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (import_id, host_id, raw_dir_id, payload["original_task_id"], plan_id, content_digest, ts),
    )

    view = plans._commit_projection(connection, plan_id, None)
    committed = {"source_directory_id": canonical_dir_id}
    receipt = MutationReceipt(committed, view.metadata, view.metadata, False, grant)
    _LAST_IMPORT_ORIGIN.value = (
        id(connection), connection.total_changes, plan_id,
        id(command), id(receipt), command.epoch, command.key,
    )
    return receipt
