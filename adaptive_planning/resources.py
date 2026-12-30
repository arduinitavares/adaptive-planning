"""Host-attested resource identity, durable reconciliation and conservative overlap.

Paths are identity evidence, never paths to open. Registration changes identity
only; neither registration nor reconciliation alters an execution use.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import json
import hashlib
import hmac
import math
import re
import sqlite3
import sys
import uuid
from dataclasses import dataclass, replace
from functools import cache
from pathlib import PurePosixPath

from adaptive_planning import plans, schema
from adaptive_planning.core import MAX_FILE_BYTES, MAX_TEXT_LEN
from adaptive_planning.ownership import require_kind_capabilities, require_orchestrator
from adaptive_planning.schema import EVENTS_USE_AUDIT_EXPR
from adaptive_planning.types import (
    Command, DomainError, ExecutionContext, MutationReceipt, ReservationView, ResourceClaim, ResourceId,
    _to_execution_context,
)

_FIELDS = frozenset({"v", "device", "inode", "case_insensitive", "external_identity"})


@dataclass(frozen=True, slots=True)
class _Attestation:
    device: str | None
    inode: str | None
    case_insensitive: bool
    external_identity: str | None

    @property
    def physical(self) -> tuple[str, str] | None:
        return (self.device, self.inode) if self.device is not None else None

    def encode(self) -> str:
        return json.dumps({"v": 1, "device": self.device, "inode": self.inode,
                           "case_insensitive": self.case_insensitive, "external_identity": self.external_identity},
                          sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _decimal(value: object) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= 1024 and value.isascii() and value.isdecimal()
            and (value == "0" or not value.startswith("0")))


def _canonical_path(path: object) -> bool:
    if not isinstance(path, str) or not path or len(path) > MAX_TEXT_LEN or "\0" in path:
        return False
    if path == "/":
        return True
    if not path.startswith("/") or path.endswith("/") or "//" in path:
        return False
    if "/." in path:
        for part in path.split("/"):
            if part == "." or part == "..":
                return False
    return True


def _norm_path(
    path: str, policy: bool | None, *, known_canonical: bool,
) -> tuple[str, str, str, str, bool | None]:
    if known_canonical or _canonical_path(path):
        exact = path
        folded = path.casefold()
    else:
        exact = str(PurePosixPath(path))
        folded = str(PurePosixPath(path.casefold()))
    return exact, exact.rstrip("/") + "/", folded, folded.rstrip("/") + "/", policy


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate attestation field")
    return result


_CANONICAL_PHYSICAL_RE = re.compile(
    r'\A\{"case_insensitive":(true|false),"device":"(0|[1-9][0-9]{0,1023})",'
    r'"external_identity":null,"inode":"(0|[1-9][0-9]{0,1023})","v":1\}\Z',
    re.ASCII,
)
_CANONICAL_PATH_ONLY_RE = re.compile(
    r'\A\{"case_insensitive":(true|false),"device":null,"external_identity":null,"inode":null,"v":1\}\Z',
    re.ASCII,
)
_CANONICAL_EXTERNAL_RE = re.compile(
    r'\A\{"case_insensitive":(true|false),"device":null,'
    r'"external_identity":"([^\x00-\x1f"\\]{1,' + str(MAX_TEXT_LEN) + r'})","inode":null,"v":1\}\Z',
)


def _decode(raw: str | None) -> _Attestation | None:
    """Unknown/legacy evidence is never positively decoded or overwritten by reads."""
    if raw is None:
        return None
    if isinstance(raw, str):
        match = _CANONICAL_PHYSICAL_RE.match(raw)
        if match is not None:
            return _Attestation(match.group(2), match.group(3), match.group(1) == "true", None)
        match = _CANONICAL_PATH_ONLY_RE.match(raw)
        if match is not None:
            return _Attestation(None, None, match.group(1) == "true", None)
        match = _CANONICAL_EXTERNAL_RE.match(raw)
        if match is not None:
            return _Attestation(None, None, match.group(1) == "true", match.group(2))
    try:
        value = json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(value, dict) or set(value) != _FIELDS or type(value["v"]) is not int or value["v"] != 1:
        return None
    device, inode, case, external = (value[k] for k in ("device", "inode", "case_insensitive", "external_identity"))
    if type(case) is not bool:
        return None
    if (device is not None or inode is not None) and not (_decimal(device) and _decimal(inode)):
        return None
    if external is not None and (not isinstance(external, str) or not external or "\0" in external
                                 or len(external) > MAX_TEXT_LEN):
        return None
    return _Attestation(device, inode, case, external)


@dataclass(frozen=True, slots=True)
class _Resource:
    resource_id: str
    host_id: str
    kind: str
    repository_id: str | None
    raw: str | None
    canonical_path: str | None
    status: str


def _resolve_identity(
    rid: str, host: str, lookup, roots: dict[str, str], *, added: list[str] | None = None,
) -> ResourceId:
    """Interpret registered redirect metadata without deciding physical identity."""
    if rid in roots:
        return roots[rid]
    origin = lookup(rid)
    if origin is None:
        raise DomainError("not_found", "The resource is not registered")
    if origin[0] != host:
        raise DomainError("invalid", "The resource belongs to a different host")
    visited = set()
    current = rid
    while True:
        row = lookup(current)
        if current in visited or row is None or row[0] != host or row[1] != origin[1]:
            raise DomainError("held", "Resource redirects are not consistent")
        visited.add(current)
        cached_root = roots.get(current)
        if cached_root is not None:
            for item in visited:
                if added is not None and item not in roots:
                    added.append(item)
                roots[item] = cached_root
            return cached_root
        status, target = row[2:]
        if ((status == "active" and target is not None)
                or (status == "retired" and target is None) or status not in ("active", "retired")):
            raise DomainError("held", "Resource canonical status is not consistent")
        if target is None:
            for item in visited:
                if added is not None and item not in roots:
                    added.append(item)
                roots[item] = current
            return current
        current = target


def resolve_resource_id(connection: sqlite3.Connection, resource_id: ResourceId) -> ResourceId:
    """Resolve a current public reference; preserve unsupported legacy evidence."""
    host = connection.execute("SELECT host_id FROM installation WHERE id=1").fetchone()[0]
    def lookup(rid):
        return connection.execute(
            "SELECT r.host_id, r.kind, r.status, d.survivor_id FROM resources r "
            "LEFT JOIN resource_redirects d ON d.retired_id = r.resource_id WHERE r.resource_id = ?", (rid,)).fetchone()
    return _resolve_identity(resource_id, host, lookup, {})


_COMPONENT_CTE_INDEXED_SQL = (
    "WITH RECURSIVE comp(rid) AS ("
    "  SELECT value FROM json_each(?)"
    "  UNION"
    "  SELECT d.survivor_id FROM resource_redirects d JOIN comp c ON d.retired_id = c.rid"
    "  UNION"
    "  SELECT d.retired_id FROM resource_redirects d INDEXED BY idx_resource_redirects_survivor "
    "  JOIN comp c ON d.survivor_id = c.rid"
    "  UNION"
    "  SELECT r.repository_id FROM resources r JOIN comp c ON r.resource_id = c.rid"
    "  WHERE r.repository_id IS NOT NULL"
    ") "
    "SELECT c.rid, r.host_id, r.kind, r.repository_id, r.physical_identity, r.canonical_path, r.status "
    "FROM comp c LEFT JOIN resources r ON r.resource_id = c.rid"
)
_COMPONENT_CTE_FALLBACK_SQL = (
    "WITH RECURSIVE comp(rid) AS ("
    "  SELECT value FROM json_each(?)"
    "  UNION"
    "  SELECT d.survivor_id FROM resource_redirects d JOIN comp c ON d.retired_id = c.rid"
    "  UNION"
    "  SELECT d.retired_id FROM resource_redirects d JOIN comp c ON d.survivor_id = c.rid"
    "  UNION"
    "  SELECT r.repository_id FROM resources r JOIN comp c ON r.resource_id = c.rid"
    "  WHERE r.repository_id IS NOT NULL"
    ") "
    "SELECT c.rid, r.host_id, r.kind, r.repository_id, r.physical_identity, r.canonical_path, r.status "
    "FROM comp c LEFT JOIN resources r ON r.resource_id = c.rid"
)
_COMPONENT_CTE_SQL = _COMPONENT_CTE_INDEXED_SQL


def _is_empty_readonly_context(context: object) -> bool:
    return (
        isinstance(context, ExecutionContext)
        and context.kind == "read-only"
        and context.writes is False
        and context.repository_exclusive is False
        and context.repository_id is None
        and context.workspace_id is None
        and isinstance(context.external_ids, (tuple, list))
        and not context.external_ids
    )


def _context_seed_ids(context: object) -> tuple[str, ...]:
    if not isinstance(context, ExecutionContext):
        return ()
    seeds: list[str] = []
    if isinstance(context.repository_id, str) and context.repository_id:
        seeds.append(context.repository_id)
    if isinstance(context.workspace_id, str) and context.workspace_id:
        seeds.append(context.workspace_id)
    if isinstance(context.external_ids, (tuple, list)):
        for rid in context.external_ids:
            if isinstance(rid, str) and rid:
                seeds.append(rid)
    return tuple(dict.fromkeys(seeds))


class _Registry:
    def __init__(self, db: sqlite3.Connection, *, seed_ids=None):
        self.db = db
        self.host = db.execute("SELECT host_id FROM installation WHERE id=1").fetchone()[0]
        self.rows: dict[str, _Resource] = {}
        self.redirects: dict[str, str] = {}
        self.attestations: dict[str, _Attestation | None] = {}
        self.roots: dict[str, str] = {}
        self.aliases: tuple[tuple[str, str], ...] = ()
        self._aliases_by_rid: dict[str, list[str]] = {}
        self.groups: dict[str, tuple[_Resource, ...]] = {}
        self._known_cache: dict[str, bool] = {}
        self._supported_cache: dict[str, bool] = {}
        self._parent_cache: dict[str, str | None] = {}
        self._paths_cache: dict[str, tuple[tuple[str, bool | None], ...]] = {}
        self._norm_paths_cache: dict[str, tuple[tuple[str, str, str, str, bool | None], ...]] = {}
        self._match_index = None
        self._match_calls = 0
        self._scoped = seed_ids is not None
        self._missing_ids: set[str] = set()
        if seed_ids is None:
            self._load_all()
        else:
            self._load_components(seed_ids)

    @classmethod
    def for_resources(cls, db: sqlite3.Connection, seed_ids) -> _Registry:
        """Load only the connected redirect components, parent repositories, and aliases of seed_ids."""
        return cls(db, seed_ids=seed_ids)

    def _load_all(self) -> None:
        self.rows = {row[0]: _Resource(*row) for row in self.db.execute(
            "SELECT resource_id, host_id, kind, repository_id, physical_identity, canonical_path, status FROM resources")}
        self.redirects = dict(self.db.execute("SELECT retired_id, survivor_id FROM resource_redirects"))
        self.attestations = {rid: _decode(row.raw) for rid, row in self.rows.items()}
        self.aliases = tuple(self.db.execute(
            "SELECT canonical_path, resource_id FROM aliases WHERE host_id=?", (self.host,)))
        for path, rid in self.aliases:
            row = self.rows.get(rid)
            if row is None or row.host_id != self.host:
                raise DomainError("held", "Resource aliases are not consistent with the host namespace")
            self._aliases_by_rid.setdefault(rid, []).append(path)
        self._validate_loaded(self.rows, has_redirects=bool(self.redirects))

    def _load_components(self, seed_ids) -> None:
        seeds = tuple(dict.fromkeys(
            rid for rid in seed_ids
            if isinstance(rid, str) and rid and rid not in self.rows and rid not in self._missing_ids
        ))
        if not seeds:
            return
        seeds_json = json.dumps(seeds)
        try:
            comp_rows = self.db.execute(_COMPONENT_CTE_INDEXED_SQL, (seeds_json,)).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such index" not in str(exc):
                raise
            comp_rows = self.db.execute(_COMPONENT_CTE_FALLBACK_SQL, (seeds_json,)).fetchall()
        new_ids: list[str] = []
        new_rows: dict[str, _Resource] = {}
        added_missing: list[str] = []
        added_redirects: list[str] = []
        added_alias_rids: dict[str, int] = {}
        prev_aliases_len = len(self.aliases)
        added_roots: list[str] = []
        added_groups: list[str] = []
        added_parents: list[str] = []
        try:
            for rid, host_id, kind, repository_id, physical_identity, canonical_path, status in comp_rows:
                if rid in self.rows or rid in self._missing_ids:
                    continue
                new_ids.append(rid)
                if host_id is None:
                    self._missing_ids.add(rid)
                    added_missing.append(rid)
                else:
                    row_obj = _Resource(rid, host_id, kind, repository_id, physical_identity, canonical_path, status)
                    self.rows[rid] = row_obj
                    self.attestations[rid] = _decode(physical_identity)
                    new_rows[rid] = row_obj
            if not new_ids:
                return
            new_ids_json = json.dumps(new_ids)
            new_redirects = self.db.execute(
                "SELECT retired_id, survivor_id FROM resource_redirects "
                "WHERE retired_id IN (SELECT value FROM json_each(?))",
                (new_ids_json,),
            ).fetchall()
            for retired_id, survivor_id in new_redirects:
                if retired_id not in self.redirects:
                    added_redirects.append(retired_id)
                self.redirects[retired_id] = survivor_id
            new_aliases = self.db.execute(
                "SELECT canonical_path, resource_id FROM aliases "
                "WHERE host_id=? AND resource_id IN (SELECT value FROM json_each(?))",
                (self.host, new_ids_json),
            ).fetchall()
            if new_aliases:
                self.aliases = (*self.aliases, *new_aliases)
                for path, rid in new_aliases:
                    row = self.rows.get(rid)
                    if row is None or row.host_id != self.host:
                        raise DomainError("held", "Resource aliases are not consistent with the host namespace")
                    existing = self._aliases_by_rid.get(rid)
                    if rid not in added_alias_rids:
                        added_alias_rids[rid] = 0 if existing is None else len(existing)
                    if existing is None:
                        self._aliases_by_rid[rid] = [path]
                    else:
                        existing.append(path)
            self._validate_loaded(
                new_rows,
                has_redirects=bool(new_redirects),
                added_roots=added_roots,
                added_groups=added_groups,
                added_parents=added_parents,
            )
        except BaseException:
            for rid in new_rows:
                self.rows.pop(rid, None)
                self.attestations.pop(rid, None)
            for rid in added_missing:
                self._missing_ids.discard(rid)
            for rid in added_redirects:
                self.redirects.pop(rid, None)
            self.aliases = self.aliases[:prev_aliases_len]
            for rid, prev_len in added_alias_rids.items():
                if prev_len == 0:
                    self._aliases_by_rid.pop(rid, None)
                else:
                    lst = self._aliases_by_rid.get(rid)
                    if lst is not None:
                        del lst[prev_len:]
            for rid in added_roots:
                self.roots.pop(rid, None)
            for root in added_groups:
                self.groups.pop(root, None)
            for rid in added_parents:
                self._parent_cache.pop(rid, None)
            raise

    def _promote_to_full(self) -> None:
        if not self._scoped:
            return
        self._scoped = False
        self._missing_ids.clear()
        self.rows.clear()
        self.redirects.clear()
        self.attestations.clear()
        self.roots.clear()
        self.aliases = ()
        self._aliases_by_rid.clear()
        self.groups.clear()
        self._known_cache.clear()
        self._supported_cache.clear()
        self._parent_cache.clear()
        self._paths_cache.clear()
        self._norm_paths_cache.clear()
        self._match_index = None
        self._load_all()

    def _validate_loaded(
        self,
        new_rows: dict[str, _Resource],
        *,
        has_redirects: bool,
        added_roots: list[str] | None = None,
        added_groups: list[str] | None = None,
        added_parents: list[str] | None = None,
    ) -> None:
        def _record_root(rid: str, root: str) -> None:
            if added_roots is not None and rid not in self.roots:
                added_roots.append(rid)
            self.roots[rid] = root

        def _lookup_local(current: str):
            row = self.rows.get(current)
            return None if row is None else (row.host_id, row.kind, row.status, self.redirects.get(current))

        def _resolve_tracking(rid: str) -> str:
            root = self.roots.get(rid)
            if root is not None:
                return root
            if added_roots is None:
                return self.resolve(rid)
            return _resolve_identity(rid, self.host, _lookup_local, self.roots, added=added_roots)

        def _parent_tracking(rid: str) -> str | None:
            existed = rid in self._parent_cache
            parent = self.parent(rid)
            if added_parents is not None and not existed:
                added_parents.append(rid)
            return parent

        if not has_redirects:
            new_groups: dict[str, tuple[_Resource, ...]] = {}
            for rid, row in new_rows.items():
                if row.host_id == self.host:
                    if row.status == "active" and rid not in self.redirects:
                        _record_root(rid, rid)
                        new_groups[rid] = (row,)
                    else:
                        root = _resolve_tracking(rid)
                        new_groups[root] = (row,)
            for root, members in new_groups.items():
                if added_groups is not None and root not in self.groups:
                    added_groups.append(root)
                self.groups[root] = members
            for root, members in new_groups.items():
                if members[0].repository_id is None:
                    if added_parents is not None and root not in self._parent_cache:
                        added_parents.append(root)
                    self._parent_cache[root] = None
                else:
                    _parent_tracking(root)
        else:
            new_host_rids: list[str] = []
            for rid, row in new_rows.items():
                if row.host_id == self.host:
                    new_host_rids.append(rid)
                    if row.status == "active" and rid not in self.redirects:
                        _record_root(rid, rid)
                    else:
                        _resolve_tracking(rid)
            grouped: dict[str, list[_Resource]] = {}
            for rid in new_host_rids:
                grouped.setdefault(self.roots[rid], []).append(self.rows[rid])
            # Validate complete inbound histories and repository FKs, not only the
            # starting ID. Contradictory redirects must not hide an unresolved use.
            for root, rows in grouped.items():
                members = tuple(rows)
                if added_groups is not None and root not in self.groups:
                    added_groups.append(root)
                self.groups[root] = members
                if added_parents is not None:
                    added_parents.extend(
                        row.resource_id for row in members if row.resource_id not in self._parent_cache
                    )
                self._validate_group(root, members)

    def _validate_group(self, root: str, members: tuple[_Resource, ...]) -> None:
        if len(members) == 1:
            if members[0].repository_id is None:
                self._parent_cache[root] = None
            else:
                self.parent(root)
            return
        physicals = set()
        externals = set()
        cases = set()
        for row in members:
            att = self.attestations[row.resource_id]
            if att is not None:
                if att.physical is not None:
                    physicals.add(att.physical)
                if att.external_identity is not None:
                    externals.add(att.external_identity)
                cases.add(att.case_insensitive)
        if len(physicals) > 1 or len(externals) > 1 or len(cases) > 1:
            raise DomainError("held", "Resource identity history is contradictory")
        parents = {self.parent(row.resource_id) for row in members}
        if len(parents) > 1:
            raise DomainError("held", "Resource repository history is contradictory")

    def _clear_derived_caches(self) -> None:
        self._known_cache.clear()
        self._supported_cache.clear()
        self._paths_cache.clear()
        self._norm_paths_cache.clear()
        self._match_index = None

    def _validate_registered(self, rid: str, new_row: _Resource | None, alias_path: str | None) -> None:
        """Incrementally validate register_claim writes with exact _Registry.__init__ parity."""
        if new_row is not None:
            self.rows[rid] = new_row
            self.attestations[rid] = _decode(new_row.raw)
            self.roots.pop(rid, None)
            resolved = self.resolve(rid)
            self.groups[resolved] = (new_row,)
            self._validate_group(resolved, (new_row,))
        if alias_path is not None:
            row = self.rows.get(rid)
            if row is None or row.host_id != self.host:
                raise DomainError("held", "Resource aliases are not consistent with the host namespace")
            self._aliases_by_rid.setdefault(rid, []).append(alias_path)
        self._clear_derived_caches()

    def _validate_reconciled(
        self,
        survivor: str,
        retired_ids: tuple[str, ...],
        encoded_identity: str,
        alias_path: str | None,
    ) -> None:
        """Incrementally validate reconcile_resources merges with exact _Registry.__init__ parity."""
        merged_ids = [
            member.resource_id
            for root in (survivor, *retired_ids)
            for member in self.groups[root]
        ]
        for rid in retired_ids:
            self.rows[rid] = replace(self.rows[rid], status="retired")
            self.redirects[rid] = survivor
            self.groups.pop(rid, None)
        self.rows[survivor] = replace(self.rows[survivor], raw=encoded_identity)
        self.attestations[survivor] = _decode(encoded_identity)
        for mid in merged_ids:
            self.roots.pop(mid, None)
        self._parent_cache.clear()
        for mid in merged_ids:
            if self.resolve(mid) != survivor:
                raise DomainError("held", "Resource redirects are not consistent")
        merged_members = tuple(self.rows[mid] for mid in merged_ids)
        self.groups[survivor] = merged_members
        self._validate_group(survivor, merged_members)
        if alias_path is not None:
            row = self.rows.get(survivor)
            if row is None or row.host_id != self.host:
                raise DomainError("held", "Resource aliases are not consistent with the host namespace")
            self._aliases_by_rid.setdefault(survivor, []).append(alias_path)
        self._clear_derived_caches()

    def _validate_updated_identity(self, rid: str, encoded_identity: str) -> None:
        """Incrementally validate an active identity update with exact _Registry.__init__ parity."""
        self.rows[rid] = replace(self.rows[rid], raw=encoded_identity)
        self.attestations[rid] = _decode(encoded_identity)
        self.roots.pop(rid, None)
        resolved = self.resolve(rid)
        members = tuple(self.rows[member.resource_id] for member in self.groups[resolved])
        self.groups[resolved] = members
        self._validate_group(resolved, members)
        self._clear_derived_caches()

    def resolve(self, rid: str) -> str:
        root = self.roots.get(rid)
        if root is not None:
            return root
        if self._scoped and isinstance(rid, str) and rid and rid not in self.rows and rid not in self._missing_ids:
            self._load_components((rid,))
            root = self.roots.get(rid)
            if root is not None:
                return root
        def lookup(current):
            row = self.rows.get(current)
            return None if row is None else (row.host_id, row.kind, row.status, self.redirects.get(current))
        return _resolve_identity(rid, self.host, lookup, self.roots)

    def members(self, root: str) -> tuple[_Resource, ...]:
        return self.groups[root]

    def known(self, rid: str) -> bool:
        cached = self._known_cache.get(rid)
        if cached is not None:
            return cached
        row, attestation = self.rows[rid], self.attestations[rid]
        if attestation is None:
            result = False
        else:
            cpath = row.canonical_path
            valid = True
            if cpath is not None and not _canonical_path(cpath):
                valid = False
            rid_aliases = self._aliases_by_rid.get(rid)
            if valid and rid_aliases:
                for path in rid_aliases:
                    if path != cpath and not _canonical_path(path):
                        valid = False
                        break
            if not valid:
                result = False
            elif row.kind == "external":
                result = attestation.external_identity is not None
            else:
                result = (attestation.external_identity is None and (
                    attestation.physical is not None
                    or cpath is not None
                    or bool(rid_aliases)))
        self._known_cache[rid] = result
        return result

    def supported_history(self, root: str) -> bool:
        cached = self._supported_cache.get(root)
        if cached is not None:
            return cached
        if not self.known(root):
            self._supported_cache[root] = False
            return False
        members = self.groups[root]
        if len(members) == 1:
            self._supported_cache[root] = True
            return True
        result = all(
            self.known(row.resource_id) or (row.resource_id != root and row.raw is None)
            for row in members
        )
        self._supported_cache[root] = result
        return result

    def parent(self, rid: str) -> str | None:
        if rid in self._parent_cache:
            return self._parent_cache[rid]
        row = self.rows[rid]
        if row.repository_id is None:
            self._parent_cache[rid] = None
            return None
        try:
            parent = self.resolve(row.repository_id)
        except DomainError:
            raise DomainError("held", "The resource repository identity is not consistent") from None
        if row.kind != "workspace" or self.rows[parent].kind != "repository":
            raise DomainError("held", "The resource repository relationship is not consistent")
        self._parent_cache[rid] = parent
        return parent

    def paths(self, root: str) -> tuple[tuple[str, bool | None], ...]:
        cached = self._paths_cache.get(root)
        if cached is not None:
            return cached
        paths = []
        root_supported = None
        for row in self.members(root):
            attestation = self.attestations[row.resource_id]
            policy = attestation.case_insensitive if attestation else None
            if policy is None and row.raw is None:
                if root_supported is None:
                    root_supported = self.supported_history(root)
                if root_supported:
                    policy = self.attestations[root].case_insensitive
            if row.canonical_path:
                paths.append((row.canonical_path, policy))
            for path in self._aliases_by_rid.get(row.resource_id, ()):
                paths.append((path, policy))
        result = tuple(paths)
        self._paths_cache[root] = result
        return result

    def norm_paths(self, root: str) -> tuple[tuple[str, str, str, str, bool | None], ...]:
        cached = self._norm_paths_cache.get(root)
        if cached is not None:
            return cached
        normalized = []
        seen: set[tuple[str, bool | None]] = set()
        known_single = len(self.groups[root]) == 1 and self._known_cache.get(root) is True
        for pair in self.paths(root):
            if pair in seen:
                continue
            seen.add(pair)
            normalized.append(_norm_path(*pair, known_canonical=known_single))
        result = tuple(normalized)
        self._norm_paths_cache[root] = result
        return result

    def _ensure_match_index(self):
        if self._match_index is not None:
            return self._match_index
        physical_to_roots: dict[tuple[str, str], set[str]] = {}
        external_to_roots: dict[str, set[str]] = {}
        folded_path_to_entries: dict[str, list[tuple[str, str, bool | None]]] = {}
        unsupported_roots: set[str] = set()
        for root, members in self.groups.items():
            if not self.supported_history(root):
                unsupported_roots.add(root)
            for row in members:
                old = self.attestations[row.resource_id]
                if old is not None:
                    if old.physical is not None:
                        physical_to_roots.setdefault(old.physical, set()).add(root)
                    if old.external_identity is not None:
                        external_to_roots.setdefault(old.external_identity, set()).add(root)
            seen_paths: set[tuple[str, bool | None]] = set()
            for pair in self.paths(root):
                if pair in seen_paths:
                    continue
                seen_paths.add(pair)
                path, policy = pair
                folded_path_to_entries.setdefault(path.casefold(), []).append((root, path, policy))
        self._match_index = (physical_to_roots, external_to_roots, folded_path_to_entries, unsupported_roots)
        return self._match_index

    def _matches_direct(self, claim: ResourceClaim, attestation: _Attestation) -> tuple[set[str], set[str], set[str]]:
        aliases: set[str] = set()
        keys: set[str] = set()
        unknown: set[str] = set()
        has_key = attestation.physical is not None or attestation.external_identity is not None
        phys = attestation.physical
        ext = attestation.external_identity
        cpath = claim.canonical_path
        claim_ci = claim.case_insensitive
        cfold = None if cpath is None else cpath.casefold()
        attestations = self.attestations
        aliases_by_rid = self._aliases_by_rid
        for root, members in self.groups.items():
            supported = None
            if has_key:
                supported = self.supported_history(root)
                if not supported:
                    unknown.add(root)
            matched_alias = False
            for row in members:
                rid = row.resource_id
                old = attestations[rid]
                if old is not None and ((phys is not None and phys == old.physical)
                                        or (ext is not None and ext == old.external_identity)):
                    keys.add(root)
                if cpath is not None and not matched_alias:
                    policy = old.case_insensitive if old is not None else None
                    if policy is None and row.raw is None:
                        if supported is None:
                            supported = self.supported_history(root)
                        if supported:
                            policy = attestations[root].case_insensitive
                    folded = claim_ci or policy is not False
                    rcpath = row.canonical_path
                    if rcpath:
                        if (rcpath.casefold() == cfold) if folded else (rcpath == cpath):
                            matched_alias = True
                    if not matched_alias:
                        rid_aliases = aliases_by_rid.get(rid)
                        if rid_aliases:
                            for path in rid_aliases:
                                if rcpath and path == rcpath:
                                    continue
                                if (path.casefold() == cfold) if folded else (path == cpath):
                                    matched_alias = True
                                    break
            if matched_alias:
                aliases.add(root)
                if supported is None:
                    supported = self.supported_history(root)
                if not supported:
                    unknown.add(root)
        return aliases, keys, unknown

    def matches(self, claim: ResourceClaim, attestation: _Attestation) -> tuple[set[str], set[str], set[str]]:
        if self._scoped:
            self._promote_to_full()
        self._match_calls += 1
        if self._match_index is None and self._match_calls == 1:
            return self._matches_direct(claim, attestation)
        physical_to_roots, external_to_roots, folded_path_to_entries, unsupported_roots = self._ensure_match_index()
        aliases: set[str] = set()
        keys: set[str] = set()
        unknown: set[str] = set()
        # A legacy physical format is not established. It may already
        # represent an incoming key; only explicit reconciliation can
        # positively attach missing information.
        if attestation.physical is not None or attestation.external_identity is not None:
            unknown.update(unsupported_roots)
        if attestation.physical is not None:
            keys.update(physical_to_roots.get(attestation.physical, ()))
        if attestation.external_identity is not None:
            keys.update(external_to_roots.get(attestation.external_identity, ()))
        if claim.canonical_path is not None:
            cpath = claim.canonical_path
            cfold = cpath.casefold()
            for root, path, policy in folded_path_to_entries.get(cfold, ()):
                folded = claim.case_insensitive or policy is not False
                if folded or path == cpath:
                    aliases.add(root)
                    if root in unsupported_roots:
                        unknown.add(root)
        return aliases, keys, unknown

    def compatible(self, root: str, claim: ResourceClaim, attestation: _Attestation, *, reconcile=False) -> None:
        for row in self.members(root):
            if row.kind != claim.kind:
                raise DomainError("resource_conflict", "The resource kind contradicts an existing identity")
            if self.parent(row.resource_id) != claim.repository_id:
                raise DomainError("resource_conflict", "The resource repository relationship contradicts the claim")
            old = self.attestations[row.resource_id]
            if old is None:
                if row.raw is not None or (not reconcile and not self.supported_history(root)):
                    raise DomainError("held", "Resource identity evidence requires explicit supported reconciliation")
                continue
            if (old.case_insensitive != attestation.case_insensitive
                    or (old.physical is not None and attestation.physical is not None and old.physical != attestation.physical)
                    or (old.external_identity is not None and attestation.external_identity is not None
                        and old.external_identity != attestation.external_identity)):
                raise DomainError("resource_conflict", "The resource claim contradicts registered identity evidence")


def _claim(registry: _Registry, claim: ResourceClaim) -> tuple[ResourceClaim, _Attestation]:
    if not isinstance(claim, ResourceClaim) or claim.host_id != registry.host:
        raise DomainError("invalid", "A claim must attest the current installation host")
    if claim.kind not in ("repository", "workspace", "external") or type(claim.case_insensitive) is not bool:
        raise DomainError("invalid", "The resource claim is not valid")
    if (claim.device is None) != (claim.inode is None):
        raise DomainError("invalid", "Physical identity requires both device and inode")
    values = []
    for value in (claim.device, claim.inode):
        if value is None:
            values.append(None)
            continue
        if type(value) is not int or value < 0:
            raise DomainError("invalid", "Physical identity requires nonnegative integers")
        try:
            decimal = str(value)
        except ValueError:
            raise DomainError("invalid", "Physical identity exceeds the supported precision") from None
        if len(decimal) > 1024:
            raise DomainError("invalid", "Physical identity exceeds the supported precision")
        values.append(decimal)
    path = claim.canonical_path
    if path is not None and not _canonical_path(path):
        raise DomainError("invalid", "A canonical host path must be absolute and unambiguous")
    external = claim.external_identity
    if external is not None and (not isinstance(external, str) or not external or "\0" in external
                                 or len(external) > MAX_TEXT_LEN):
        raise DomainError("invalid", "External identity must be a nonempty bounded string")
    if claim.kind == "external":
        if external is None or claim.repository_id is not None:
            raise DomainError("invalid", "An external claim requires its own external identity")
    elif external is not None or (path is None and values[0] is None):
        raise DomainError("invalid", "A filesystem claim requires host-attested path or physical identity")
    parent = claim.repository_id
    if parent is not None:
        if claim.kind != "workspace" or not isinstance(parent, str):
            raise DomainError("invalid", "Only a workspace may refer to a repository")
        parent = registry.resolve(parent)
        if registry.rows[parent].kind != "repository":
            raise DomainError("invalid", "A workspace parent must be a repository")
        if not registry.supported_history(parent):
            raise DomainError("held", "Repository identity requires reconciliation")
    return replace(claim, repository_id=parent), _Attestation(values[0], values[1], claim.case_insensitive, external)


def _add_alias(db: sqlite3.Connection, host: str, path: str | None, rid: str) -> bool:
    if path is not None:
        existing = db.execute("SELECT resource_id FROM aliases WHERE host_id=? AND canonical_path=?", (host, path)).fetchone()
        # Existing targets remain immutable, including retired foreign keys.
        if existing is None:
            db.execute("INSERT INTO aliases (alias_id, host_id, canonical_path, resource_id, created_at) VALUES (?, ?, ?, ?, ?)",
                       (str(uuid.uuid4()), host, path, rid, plans._timestamp()))
            return True
    return False


def register_claim(connection: sqlite3.Connection, claim: ResourceClaim) -> ResourceId:
    """Private import-bootstrap primitive: identity only, no capabilities or uses."""
    registry = _Registry(connection)
    claim, attestation = _claim(registry, claim)
    aliases, keys, unknown = registry.matches(claim, attestation)
    if unknown:
        raise DomainError("held", "Unknown historical identity requires reconciliation")
    candidates = aliases | keys
    if len(candidates) > 1:
        raise DomainError("resource_conflict", "Physical and alias claims require explicit reconciliation")
    new_row: _Resource | None = None
    if candidates:
        rid = next(iter(candidates))
        registry.compatible(rid, claim, attestation)
        old = registry.attestations[rid]
        if old.physical is None and attestation.physical is not None:
            raise DomainError("resource_conflict", "Attaching a physical identity requires explicit reconciliation")
    else:
        rid = str(uuid.uuid4())
        encoded = attestation.encode()
        connection.execute("INSERT INTO resources (resource_id, host_id, kind, repository_id, physical_identity, "
                           "canonical_path, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'active', ?)",
                           (rid, registry.host, claim.kind, claim.repository_id, encoded,
                            claim.canonical_path, plans._timestamp()))
        new_row = _Resource(rid, registry.host, claim.kind, claim.repository_id, encoded, claim.canonical_path, "active")
    alias_added = _add_alias(connection, registry.host, claim.canonical_path, rid)
    registry._validate_registered(rid, new_row, claim.canonical_path if alias_added else None)
    return rid


def _begin(connection: sqlite3.Connection, command: Command, kind: str):
    if command.kind != kind:
        raise DomainError("invalid", "The command kind does not match the resource operation")
    if command.epoch != connection.execute("SELECT epoch FROM installation WHERE id=1").fetchone()[0]:
        raise DomainError("stale_epoch", "The installation epoch has changed")
    require_kind_capabilities(command.kind, None, command.orchestrator_token, command.attempt_token)
    require_orchestrator(connection, command)
    plan = plans._load_plan(connection, command.plan_id)
    plans._check_preconditions(plan, command)
    return plan, plans._snapshot_proposal(plan)


def _publish(connection: sqlite3.Connection, command: Command, plan, previous, committed) -> MutationReceipt:
    revision, ts = plan.revision + 1, plans._timestamp(plan.updated_at)
    connection.execute("UPDATE plans SET revision=?, updated_at=? WHERE plan_id=?", (revision, ts, plan.plan_id))
    # Claim paths/physical keys and domain grants never enter public events.
    plans._insert_event(connection, plan.plan_id, revision, command.kind, command.actor, ts, committed)
    view = plans._commit_projection(connection, plan.plan_id, previous)
    return MutationReceipt(committed, view.metadata, view.metadata, False, None)


def register_resource(connection: sqlite3.Connection, command: Command) -> MutationReceipt:
    plan, previous = _begin(connection, command, "register_resource")
    rid = register_claim(connection, command.payload["claim"])
    return _publish(connection, command, plan, previous, {"resource_id": rid})


def reconcile_resources(connection: sqlite3.Connection, command: Command) -> MutationReceipt:
    plan, previous = _begin(connection, command, "reconcile_resources")
    registry = _Registry(connection)
    payload = command.payload
    ids, reason = payload["resource_ids"], payload["reason"]
    if not ids or len(set(ids)) != len(ids) or not reason.strip() or len(reason) > MAX_TEXT_LEN:
        raise DomainError("invalid", "Reconciliation requires distinct resources and an explicit bounded reason")
    claim, attestation = _claim(registry, payload["canonical_claim"])
    if attestation.physical is None and attestation.external_identity is None:
        raise DomainError("invalid", "Reconciliation requires explicit same-physical identity evidence")
    if payload.get("device_correction") is not None:
        return _correct_device(connection, command, plan, previous, registry, claim, attestation)
    roots = {registry.resolve(rid) for rid in ids}
    aliases, keys, unknown = registry.matches(claim, attestation)
    if (aliases | keys) - roots:
        raise DomainError("resource_conflict", "Reconciliation omits a competing canonical identity")
    if unknown - roots:
        raise DomainError("held", "Unlisted historical identity evidence remains unknown")
    for rid in roots:
        registry.compatible(rid, claim, attestation, reconcile=True)
    if len(aliases) > 1 or (not aliases and len(keys) > 1):
        raise DomainError("resource_conflict", "The canonical claim has ambiguous matches")
    survivor = next(iter(aliases or keys)) if aliases or keys else min(roots)
    previous_attestation = registry.attestations[survivor]
    accepted = attestation if previous_attestation is None else _Attestation(
        previous_attestation.device or attestation.device, previous_attestation.inode or attestation.inode,
        previous_attestation.case_insensitive, previous_attestation.external_identity or attestation.external_identity)
    ts = plans._timestamp()
    retired = tuple(sorted(roots - {survivor}))
    for rid in retired:
        connection.execute("UPDATE resources SET status='retired' WHERE resource_id=?", (rid,))
        connection.execute("INSERT INTO resource_redirects (retired_id, survivor_id, created_at) VALUES (?, ?, ?)",
                           (rid, survivor, ts))
    # Losers leave the active indexes first; their original keys and FKs remain.
    encoded = accepted.encode()
    connection.execute("UPDATE resources SET physical_identity=? WHERE resource_id=?", (encoded, survivor))
    alias_added = _add_alias(connection, registry.host, claim.canonical_path, survivor)
    registry._validate_reconciled(survivor, retired, encoded, claim.canonical_path if alias_added else None)
    committed = {"resource_id": survivor, "retired_resource_ids": list(retired),
                 "identity_was_attested": previous_attestation is not None,
                 "physical_key_was_known": previous_attestation is not None and previous_attestation.physical is not None,
                 "external_key_was_known": previous_attestation is not None and previous_attestation.external_identity is not None}
    return _publish(connection, command, plan, previous, committed)


def _correct_device(connection, command, plan, previous, registry, claim, attestation):
    """Operator-only attestation correction. The MCP schema does not expose this input."""
    ids = command.payload["resource_ids"]
    correction = command.payload["device_correction"]
    if len(ids) != 1:
        raise DomainError("invalid", "Device correction requires one canonical workspace")
    rid = ids[0]
    if registry.resolve(rid) != rid or len(registry.members(rid)) != 1 or not registry.supported_history(rid):
        raise DomainError("held", "Device correction requires supported single-member identity history")
    row, old = registry.rows[rid], registry.attestations[rid]
    if row.kind != "workspace" or row.status != "active" or old is None or old.physical is None:
        raise DomainError("resource_conflict", "Device correction requires a known active workspace")
    if (claim.kind != row.kind or claim.canonical_path != row.canonical_path or row.canonical_path is None
            or claim.repository_id != row.repository_id
            or command.payload["canonical_claim"].repository_id != row.repository_id
            or registry.parent(rid) != row.repository_id
            or attestation.inode != old.inode or attestation.case_insensitive != old.case_insensitive
            or attestation.external_identity != old.external_identity):
        raise DomainError("resource_conflict", "Device correction must preserve the rest of the identity")
    if attestation.physical is None or attestation.device == old.device:
        raise DomainError("invalid", "Device correction requires a different known device")
    if any(path != row.canonical_path for path in registry._aliases_by_rid.get(rid, ())):
        raise DomainError("held", "Additional alias paths require separate identity recovery")
    binding = {"resource_id": row.resource_id, "host_id": row.host_id, "kind": row.kind,
               "repository_id": row.repository_id, "physical_identity": row.raw,
               "canonical_path": row.canonical_path, "status": row.status}
    digest = hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(",", ":"),
                                      ensure_ascii=False).encode("utf-8")).hexdigest()
    if not hmac.compare_digest(digest, correction.expected_identity_digest):
        raise DomainError("stale", "The recorded resource identity has changed")
    evidence = correction.evidence
    artifact = evidence.artifact
    if (evidence.result != "passed" or evidence.blockers or evidence.workspace_id != rid
            or not evidence.summary.strip() or not evidence.check.strip() or artifact is None
            or not artifact.version or not artifact.version.strip()
            or not isinstance(artifact.digest, str) or re.fullmatch(r"[0-9a-f]{64}", artifact.digest) is None):
        raise DomainError("invalid", "Device correction requires successful bound operator evidence")
    aliases, keys, unknown = registry.matches(claim, attestation)
    if aliases != {rid} or keys or unknown:
        raise DomainError("resource_conflict", "Device correction has ambiguous or unknown identity matches")
    if conflicting_uses(connection, (rid,), repository_exclusive=True, registry=registry):
        raise DomainError("held", "Device correction requires stopped overlapping resource uses")
    encoded = attestation.encode()
    connection.execute("UPDATE resources SET physical_identity=? WHERE resource_id=?", (encoded, rid))
    registry._validate_updated_identity(rid, encoded)
    return _publish(connection, command, plan, previous,
                    {"resource_id": rid, "device_corrected": True, "evidence_artifact_digest": artifact.digest})


def resolve_context(connection: sqlite3.Connection, context: ExecutionContext, *,
                    registry: _Registry | None = None) -> tuple[ResourceId, ...]:
    if registry is None:
        if _is_empty_readonly_context(context):
            return ()
        registry = _Registry(connection, seed_ids=_context_seed_ids(context))
    return _resolve_context(registry, context)


def _resolve_context(registry: _Registry, context: ExecutionContext) -> tuple[ResourceId, ...]:
    if (not isinstance(context, ExecutionContext) or type(context.writes) is not bool
            or type(context.repository_exclusive) is not bool
            or context.kind not in ("repository", "non-repository", "external-only", "read-only")):
        raise DomainError("invalid", "The execution context is not valid")
    def resource(rid, kind):
        if not isinstance(rid, str) or not rid:
            raise DomainError("invalid", "The execution context requires registered identity")
        root = registry.resolve(rid)
        if registry.rows[root].kind != kind:
            raise DomainError("invalid", "The context resource has the wrong kind")
        if not registry.supported_history(root):
            raise DomainError("held", "The context identity requires reconciliation")
        return root
    repository = resource(context.repository_id, "repository") if context.repository_id is not None else None
    workspace = resource(context.workspace_id, "workspace") if context.workspace_id is not None else None
    external = tuple(resource(rid, "external") for rid in context.external_ids)
    if workspace is not None and registry.parent(workspace) != repository:
        raise DomainError("invalid", "The workspace does not match the asserted repository context")
    if context.kind == "read-only":
        if context.writes or context.repository_exclusive:
            raise DomainError("invalid", "Read-only context cannot assert writable use")
    elif context.kind == "repository":
        if repository is None:
            raise DomainError("invalid", "Repository identity is required")
    elif context.kind == "non-repository":
        if repository is not None or workspace is None or context.repository_exclusive:
            raise DomainError("invalid", "A known non-repository workspace is required")
    elif repository is not None or workspace is not None or not external or context.repository_exclusive:
        raise DomainError("invalid", "An external-only context requires external identities")
    selected = repository if context.kind == "repository" and (workspace is None or context.repository_exclusive) else workspace
    return tuple(dict.fromkeys((*((selected,) if selected else ()), *external)))


def _norm_path_overlap(
    left: tuple[str, str, str, str, bool | None],
    right: tuple[str, str, str, str, bool | None],
) -> bool:
    la, la_pfx, lfa, lfa_pfx, acase = left
    rb, rb_pfx, rfb, rfb_pfx, bcase = right
    if acase is False and bcase is False:
        return la == rb or la.startswith(rb_pfx) or rb.startswith(la_pfx)
    return lfa == rfb or lfa.startswith(rfb_pfx) or rfb.startswith(lfa_pfx)


def _path_overlap(left: tuple[str, bool | None], right: tuple[str, bool | None]) -> bool:
    a, acase = left
    b, bcase = right
    if acase is not False or bcase is not False:
        a, b = a.casefold(), b.casefold()
    a, b = str(PurePosixPath(a)), str(PurePosixPath(b))
    return a == b or a.startswith(b.rstrip("/") + "/") or b.startswith(a.rstrip("/") + "/")


def _resource_overlap(registry, left, right, repository_exclusive, scope):
    """The same identity predicate serves active conflicts and retained handoff proof."""
    if left == right:
        return True
    if not registry.supported_history(left) or not registry.supported_history(right):
        return True
    a, b = registry.rows[left], registry.rows[right]
    ar = left if a.kind == "repository" else registry.parent(left)
    br = right if b.kind == "repository" else registry.parent(right)
    if ar is not None and ar == br and (a.kind == "repository" or b.kind == "repository"
                                       or repository_exclusive or scope == "repository"):
        return True
    apaths, bpaths = registry.norm_paths(left), registry.norm_paths(right)
    if any(_norm_path_overlap(ap, bp) for ap in apaths for bp in bpaths):
        return True
    # Opaque external keys are distinct from filesystem identity. Unknown
    # filesystem location cannot establish isolation from another writer.
    if a.kind != "external" and b.kind != "external" and (not apaths or not bpaths):
        return True
    return False


def _any_request_overlaps(registry, req_info, canonical, repository_exclusive, scope) -> bool:
    for request, _, _, _, _ in req_info:
        if request == canonical:
            return True
    if not registry.supported_history(canonical):
        return True
    b = registry.rows[canonical]
    br = canonical if b.kind == "repository" else registry.parent(canonical)
    bpaths = registry.norm_paths(canonical)
    for _, left_supported, akind, ar, apaths in req_info:
        if not left_supported:
            return True
        if ar is not None and ar == br and (akind == "repository" or b.kind == "repository"
                                            or repository_exclusive or scope == "repository"):
            return True
        if apaths and bpaths and any(_norm_path_overlap(ap, bp) for ap in apaths for bp in bpaths):
            return True
        if akind != "external" and b.kind != "external" and (not apaths or not bpaths):
            return True
    return False


def conflicting_uses(connection: sqlite3.Connection, resource_ids: tuple[ResourceId, ...],
                     repository_exclusive: bool, *, registry: _Registry | None = None,
                     _live_uses: list[tuple[str, str, str]] | None = None) -> tuple[str, ...]:
    live_uses = (
        connection.execute(
            "SELECT use_id, resource_id, scope FROM resource_uses WHERE status IN ('active', 'unresolved')"
        ).fetchall()
        if _live_uses is None else _live_uses
    )
    if registry is None:
        seeds = tuple(dict.fromkeys((*resource_ids, *(rid for _, rid, _ in live_uses))))
        registry = _Registry(connection, seed_ids=seeds)
    requested = tuple(dict.fromkeys(registry.resolve(rid) for rid in resource_ids))
    req_info = []
    for request in requested:
        supported = registry.supported_history(request)
        row = registry.rows[request]
        repo = request if row.kind == "repository" else registry.parent(request)
        npaths = registry.norm_paths(request) if supported else ()
        req_info.append((request, supported, row.kind, repo, npaths))
    conflicts = []
    overlap_cache: dict[tuple[str, str], bool] = {}
    for use_id, rid, scope in live_uses:
        canonical = registry.resolve(rid)
        if not req_info:
            continue
        key = (canonical, scope)
        hit = overlap_cache.get(key)
        if hit is None:
            hit = _any_request_overlaps(registry, req_info, canonical, repository_exclusive, scope)
            overlap_cache[key] = hit
        if hit:
            conflicts.append(use_id)
    conflicts.sort()
    return tuple(conflicts)


# Execution roles are independent of resource identity and physical obligations.
_USE_NAMESPACE = "execution_uses"


def canonical_context(connection, execution, *, registry: _Registry | None = None):
    if registry is None:
        if _is_empty_readonly_context(execution):
            return execution if isinstance(execution.external_ids, tuple) else replace(execution, external_ids=())
        registry = _Registry(connection, seed_ids=_context_seed_ids(execution))
    _resolve_context(registry, execution)
    return replace(execution,
                   repository_id=None if execution.repository_id is None else registry.resolve(execution.repository_id),
                   workspace_id=None if execution.workspace_id is None else registry.resolve(execution.workspace_id),
                   external_ids=tuple(dict.fromkeys(registry.resolve(rid) for rid in execution.external_ids)))


def _owned_uses(connection, plan_id, attempt_id):
    return {row[0]: row for row in connection.execute(
        "SELECT use_id,resource_id,plan_id,attempt_id,absent_work_id,scope,status,created_at,rowid "
        "FROM resource_uses WHERE plan_id=? AND attempt_id=? ORDER BY rowid", (plan_id, attempt_id))}


def _member(row):
    return {"use_id": row[0], "resource_id": row[1], "scope": row[5], "created_at": row[7]}


def _source(plan_id, attempt_id, step_id, assignee, definition_version, data):
    return {"plan_id": plan_id, "attempt_id": attempt_id, "step_id": step_id, "assignee": assignee,
            "definition_version": definition_version, "definition": data.get("definition"),
            "origin_epoch": data.get("epoch"), "origin_generation": data.get("generation")}


def _json_object(raw, label):
    try:
        value = json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, TypeError, RecursionError):
        raise DomainError("invalid", f"The {label} is malformed") from None
    if not isinstance(value, dict):
        raise DomainError("invalid", f"The {label} is malformed")
    return value


def _members(connection, declared, owned, get_registry=None):
    if not isinstance(declared, list):
        raise DomainError("invalid", "Execution-use members must be a complete list")
    if not declared:
        return []
    registry = None if get_registry is None else get_registry()
    ids = []
    for item in declared:
        if (not isinstance(item, dict) or set(item) != {"use_id", "resource_id", "scope", "created_at"}
                or not isinstance(item.get("use_id"), str) or item["use_id"] not in owned
                or item != _member(owned[item["use_id"]]) or item["use_id"] in ids):
            raise DomainError("invalid", "Execution-use membership contradicts retained physical rows")
        row = owned[item["use_id"]]
        if registry is not None:
            canonical = registry.resolve(row[1])
            kind = registry.rows[canonical].kind
        else:
            canonical = resolve_resource_id(connection, row[1])
            kind = connection.execute("SELECT kind FROM resources WHERE resource_id=?", (canonical,)).fetchone()[0]
        if row[4] is not None or row[5] != kind:
            raise DomainError("invalid", "Execution use has contradictory ownership or resource scope")
        ids.append(item["use_id"])
    return ids


def _original_coverage(connection, execution, members, owned, get_registry):
    if not execution.writes and not members:
        return
    registry = get_registry()
    expected = set(_resolve_context(registry, execution)) if execution.writes else set()
    covered = {registry.resolve(owned[item["use_id"]][1]) for item in members}
    if covered != expected:
        raise DomainError("invalid", "The original implementation cohort contradicts its frozen context")


_WRITER_EVENT_KINDS = frozenset({"assign_step", "reopen_attempt", "reserve_verification", "release_resource_use"})
_UNSET = object()
_MISSING = object()
_JSON_EXACT_TYPES = frozenset((str, int, bool, float, type(None), dict, list, tuple))


class _CanonFallback(Exception):
    """Signal top-level fallback to exact _canon_eq on deeply nested structures."""

_USE_AUDIT_SQL = (
    "SELECT sequence,kind,actor,published_at,payload FROM events "
    f"WHERE plan_id=? AND ({EVENTS_USE_AUDIT_EXPR}) = 1 ORDER BY sequence"
)
_USE_AUDIT_FULL_SQL = (
    "SELECT sequence,kind,actor,published_at,payload FROM events "
    "WHERE plan_id=? ORDER BY sequence"
)


def _use_audit_query() -> str:
    if sqlite3.sqlite_version_info < (3, 38, 0):
        return _USE_AUDIT_FULL_SQL
    get_limit = getattr(sys, "get_int_max_str_digits", None)
    if get_limit is not None:
        limit = get_limit()
        if 0 < limit < 4300:
            return _USE_AUDIT_FULL_SQL
    return _USE_AUDIT_SQL


def _canon_bytes(value) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def _canon_eq(a, b) -> bool:
    try:
        return _canon_bytes(a) == _canon_bytes(b)
    except (ValueError, TypeError, RecursionError):
        return False


def _strict_json_eq(a, b) -> bool:
    """Enforce exact canonical-JSON byte equality without serializing both sides."""
    try:
        return _strict_json_eq_inner(a, b, 0, None, None)
    except _CanonFallback:
        return _canon_eq(a, b)
    except RecursionError:
        return _canon_eq(a, b)


def _strict_json_eq_inner(
    a, b, depth: int, seen_a: set[int] | None, seen_b: set[int] | None
) -> bool:
    ta = type(a)
    tb = type(b)
    if ta is str and tb is str:
        if a != b:
            return False
        if a.isascii():
            return True
        try:
            a.encode("utf-8")
            return True
        except UnicodeEncodeError:
            return False
    if ta is int and tb is int:
        if a != b:
            return False
        if a.bit_length() >= 2000:
            try:
                str(a)
            except ValueError:
                return False
        return True
    if ta is bool and tb is bool:
        return a is b
    if a is None and b is None:
        return True
    if ta is float and tb is float:
        return math.isfinite(a) and a == b and (a != 0.0 or math.copysign(1.0, a) == math.copysign(1.0, b))
    if ta is dict and tb is dict:
        if len(a) != len(b):
            return False
        if not a:
            return True
        if depth >= 64:
            raise _CanonFallback
        id_a = id(a)
        id_b = id(b)
        if seen_a is None:
            seen_a = {id_a}
            seen_b = {id_b}
        else:
            if id_a in seen_a or id_b in seen_b:
                return False
            seen_a.add(id_a)
            seen_b.add(id_b)
        try:
            for k, av in a.items():
                if type(k) is not str:
                    raise _CanonFallback
                if not k.isascii():
                    try:
                        k.encode("utf-8")
                    except UnicodeEncodeError:
                        return False
                bv = b.get(k, _MISSING)
                if bv is _MISSING:
                    for bk in b:
                        if type(bk) is not str:
                            raise _CanonFallback
                    return False
                if not _strict_json_eq_inner(av, bv, depth + 1, seen_a, seen_b):
                    return False
            for bk in b:
                if type(bk) is not str:
                    raise _CanonFallback
            return True
        finally:
            seen_a.remove(id_a)
            seen_b.remove(id_b)
    if (ta is list or ta is tuple) and (tb is list or tb is tuple):
        if len(a) != len(b):
            return False
        if not a:
            return True
        if depth >= 64:
            raise _CanonFallback
        id_a = id(a)
        id_b = id(b)
        if seen_a is None:
            seen_a = {id_a}
            seen_b = {id_b}
        else:
            if id_a in seen_a or id_b in seen_b:
                return False
            seen_a.add(id_a)
            seen_b.add(id_b)
        try:
            for av, bv in zip(a, b):
                if not _strict_json_eq_inner(av, bv, depth + 1, seen_a, seen_b):
                    return False
            return True
        finally:
            seen_a.remove(id_a)
            seen_b.remove(id_b)
    if ta in _JSON_EXACT_TYPES and tb in _JSON_EXACT_TYPES:
        return False
    raise _CanonFallback


class _ExecutionUseScope:
    """Read-only validation scope for reusing execution_uses and _Registry within one transaction."""

    __slots__ = ("connection", "plan_id", "attempt_id", "result", "registry")

    def __init__(self, connection: sqlite3.Connection, plan_id: str, attempt_id: str | None):
        self.connection = connection
        self.plan_id = plan_id
        self.attempt_id = attempt_id
        self.result: tuple[dict, dict] | None = None
        self.registry: _Registry | None = None

    def get_registry(self) -> _Registry:
        if self.registry is None:
            self.registry = _Registry(self.connection)
        return self.registry


_EXECUTION_USE_SCOPE: ContextVar[_ExecutionUseScope | None] = ContextVar(
    "adaptive_planning_execution_use_scope", default=None
)


@contextmanager
def _reuse_execution_uses(connection: sqlite3.Connection, plan_id: str, attempt_id: str | None):
    scope = _ExecutionUseScope(connection, plan_id, attempt_id)
    token = _EXECUTION_USE_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _EXECUTION_USE_SCOPE.reset(token)

_LEGACY_EVENTS_INDEXED_SQL = (
    "SELECT sequence, payload FROM events INDEXED BY idx_events_plan_kind_seq "
    "WHERE plan_id=? AND kind='assign_step' "
    "UNION ALL "
    "SELECT sequence, payload FROM events INDEXED BY idx_events_plan_kind_seq "
    "WHERE plan_id=? AND kind='reserve_verification' "
    "ORDER BY sequence"
)
_LEGACY_EVENTS_FALLBACK_SQL = (
    "SELECT sequence, payload FROM events WHERE plan_id=? AND kind='assign_step' "
    "UNION ALL "
    "SELECT sequence, payload FROM events WHERE plan_id=? AND kind='reserve_verification' "
    "ORDER BY sequence"
)


def _open_legacy_events_cursor(connection: sqlite3.Connection, plan_id: str) -> sqlite3.Cursor:
    try:
        return connection.execute(_LEGACY_EVENTS_INDEXED_SQL, (plan_id, plan_id))
    except sqlite3.OperationalError as exc:
        if "no such index" not in str(exc):
            raise
        return connection.execute(_LEGACY_EVENTS_FALLBACK_SQL, (plan_id, plan_id))


class _PlanUseEventScanner:
    """Single incremental scan of plan events per projection, preserving exact cross-kind first-seen provenance."""

    def __init__(self, connection: sqlite3.Connection, plan_id: str):
        self._connection = connection
        self._plan_id = plan_id
        self._cursor = None
        self._first_seen: dict[str, tuple] = {}
        self.events_by_seq: dict[int, tuple[str, str, dict]] = {}
        self._exhausted = False
        self._error: DomainError | None = None
        self._legacy_cursor = None
        self._legacy_exhausted = False
        self._legacy_blocked: set[str] = set()
        self._legacy_error: Exception | None = None

    def _start(self):
        if self._cursor is None:
            self._cursor = self._connection.execute(_use_audit_query(), (self._plan_id,))

    def _start_legacy(self):
        if self._legacy_cursor is None:
            self._legacy_cursor = _open_legacy_events_cursor(self._connection, self._plan_id)

    def _close_legacy(self) -> None:
        if self._legacy_cursor is not None:
            self._legacy_cursor.close()
            self._legacy_cursor = None

    def close(self) -> None:
        if self._cursor is not None:
            self._cursor.close()
            self._cursor = None
        self._close_legacy()

    def legacy_metadata_blocked(self, attempt_id: str) -> bool:
        """Incrementally scan reserve_verification/assign_step events once per plan with exact lazy-stop and error parity."""
        if attempt_id in self._legacy_blocked:
            return True
        if self._legacy_error is not None:
            raise self._legacy_error
        if self._legacy_exhausted:
            return False
        try:
            self._start_legacy()
        except Exception as error:
            self._legacy_error = error
            self._close_legacy()
            raise
        while True:
            try:
                row = self._legacy_cursor.fetchone()
            except Exception as error:
                self._legacy_error = error
                self._close_legacy()
                raise
            if row is None:
                self._legacy_exhausted = True
                self._close_legacy()
                return False
            try:
                event = _json_object(row[1], "verification history")
            except DomainError as error:
                self._legacy_error = error
                self._close_legacy()
                raise
            if "use_id" in event or "execution_transitions" in event:
                aid = event.get("attempt_id")
                if isinstance(aid, str):
                    self._legacy_blocked.add(aid)
                    if aid == attempt_id:
                        return True

    def first_group_events(self, groups):
        remaining = set(groups)
        if not remaining:
            return
        already = []
        for anchor in list(remaining):
            hit = self._first_seen.get(anchor)
            if hit is not None:
                remaining.remove(anchor)
                already.append((anchor, hit))
        if already:
            already.sort(key=lambda item: item[1][0])
            for item in already:
                yield item
        if not remaining:
            return
        if self._error is not None:
            raise self._error
        if self._exhausted:
            raise DomainError("invalid", "Verifier group lacks coherent original creation proof")
        self._start()
        while remaining:
            row = self._cursor.fetchone()
            if row is None:
                self._exhausted = True
                self.close()
                raise DomainError("invalid", "Verifier group lacks coherent original creation proof")
            sequence, kind, actor, published, raw = row
            try:
                event = _json_object(raw, "verifier audit event")
            except DomainError as error:
                self._error = error
                self.close()
                raise
            if kind in _WRITER_EVENT_KINDS:
                self.events_by_seq[sequence] = (kind, actor, event)
            anchor = event.get("use_id")
            if isinstance(anchor, str) and anchor not in self._first_seen:
                entry = (sequence, kind, actor, published, event)
                self._first_seen[anchor] = entry
                if anchor in remaining:
                    remaining.remove(anchor)
                    yield anchor, entry


def _writer_proof(connection, source, writer, role, anchor, ids, *, events_by_seq=None):
    if writer is None:  # Coherently proved pre-namespace implementation history has unknown writer liveness.
        if role != "implementation":
            raise DomainError("invalid", "Verifier writer provenance is missing")
        return
    if (not isinstance(writer, dict) or set(writer) != {"state", "epoch", "generation", "sequence", "reason", "ownership_version", "actor"}
            or writer["state"] not in ("active", "stopped") or type(writer["sequence"]) is not int
            or type(writer["ownership_version"]) is not int or writer["ownership_version"] < 1
            or writer["sequence"] < 1 or any(not isinstance(writer[k], str) or not writer[k].strip()
                                            for k in ("epoch", "generation", "reason", "actor"))):
        raise DomainError("invalid", "Execution writer provenance is malformed")
    cached = None if events_by_seq is None else events_by_seq.get(writer["sequence"])
    if cached is not None:
        ev_kind, ev_actor, event = cached
        found = True
    else:
        row = connection.execute("SELECT kind,payload,actor FROM events WHERE plan_id=? AND sequence=?",
                                 (source["plan_id"], writer["sequence"])).fetchone()
        if row is None:
            found = False
            ev_kind = ev_actor = event = None
        else:
            found = True
            ev_kind, ev_actor = row[0], row[2]
            event = _json_object(row[1], "writer audit event")
            if events_by_seq is not None and ev_kind in _WRITER_EVENT_KINDS:
                events_by_seq[writer["sequence"]] = (ev_kind, ev_actor, event)
    transition = {"role": role, "anchor": anchor, "use_ids": ids,
                  **{key: writer[key] for key in ("state", "epoch", "generation", "reason", "ownership_version", "actor")}}
    allowed = ("assign_step", "reopen_attempt") if writer["state"] == "active" and role == "implementation" else (
        ("reserve_verification",) if writer["state"] == "active" else ("reserve_verification", "release_resource_use"))
    if (not found or ev_kind not in allowed or ev_actor != writer["actor"] or event.get("attempt_id") != source["attempt_id"]
            or event.get("step_id") != source["step_id"] or event.get("definition") != source["definition"]
            or not isinstance(event.get("execution_transitions"), list)
            or event["execution_transitions"].count(transition) != 1):
        raise DomainError("invalid", "Execution writer transition lacks exact original audit proof")


def _first_group_events(connection, plan_id, groups, *, scanner: _PlanUseEventScanner | None = None):
    """Stream the first reference to each anchor, including non-creation events."""
    if scanner is not None:
        yield from scanner.first_group_events(groups)
        return
    remaining = set(groups)
    if not remaining:
        return
    for sequence, kind, actor, published, raw in connection.execute(_use_audit_query(), (plan_id,)):
        event = _json_object(raw, "verifier audit event")
        anchor = event.get("use_id")
        if isinstance(anchor, str) and anchor in remaining:
            remaining.remove(anchor)
            yield anchor, (sequence, kind, actor, published, event)
            if not remaining:
                return
    raise DomainError("invalid", "Verifier group lacks coherent original creation proof")


def _group_proof(connection, source, anchor, group, owned, original_ids, first, submissions, get_registry, *, events_by_seq=None):
    fields = {"anchor", "members", "verifier", "context", "artifact", "cycle", "definition", "source_use_ids", "creation", "writer"}
    if (not isinstance(group, dict) or set(group) != fields or group["anchor"] != anchor
            or not isinstance(anchor, str) or not isinstance(group["verifier"], str) or not group["verifier"].strip()
            or group["verifier"] == source["assignee"] or group["definition"] != source["definition"]):
        raise DomainError("invalid", "Verifier group binding is malformed")
    ids = _members(connection, group["members"], owned, get_registry)
    if not ids or anchor not in ids or len({owned[item][6] for item in ids}) != 1:
        raise DomainError("invalid", "Verifier group has missing or inconsistent physical members")
    execution = _to_execution_context(group["context"])
    registry = get_registry()
    resources = _resolve_context(registry, execution)
    if not execution.writes or set(resources) != {registry.resolve(owned[item][1]) for item in ids}:
        raise DomainError("invalid", "Verifier members contradict their immutable execution context")
    sources = group["source_use_ids"]
    if (not isinstance(sources, list) or any(not isinstance(item, str) for item in sources) or len(sources) != len(set(sources))
            or (sources and sources != original_ids)):
        raise DomainError("invalid", "Verifier handoff does not identify the exact implementation cohort")
    creation = group["creation"]
    if (not isinstance(creation, dict) or set(creation) != {"sequence", "epoch", "generation", "ownership_version", "actor", "published_at"}
            or type(creation["sequence"]) is not int or creation["sequence"] < 1
            or type(creation["ownership_version"]) is not int or creation["ownership_version"] < 1
            or any(not isinstance(creation[key], str) or not creation[key].strip()
                   for key in ("epoch", "generation", "actor", "published_at"))):
        raise DomainError("invalid", "Verifier creation authority is malformed")
    immutable = {key: value for key, value in group.items() if key != "writer"}
    if (first[:4] != (creation["sequence"], "reserve_verification", creation["actor"], creation["published_at"])
            or first[4].get("verification_group") != immutable
            or first[4].get("attempt_id") != source["attempt_id"]
            or first[4].get("step_id") != source["step_id"] or first[4].get("definition") != source["definition"]):
        raise DomainError("invalid", "Verifier group lacks coherent original creation proof")
    from adaptive_planning.reviews import _validate_review_cycle
    _validate_review_cycle(connection, source, group["cycle"], group["artifact"], creation["sequence"], submissions)
    original = first[4]
    required = {"artifact": group["artifact"], "cycle": group["cycle"], "verification_group": immutable,
                "attempt_id": source["attempt_id"], "step_id": source["step_id"], "definition": source["definition"],
                "definition_version": source["definition_version"], "verifier": group["verifier"]}
    optional = {"plan_id": source["plan_id"], "producer_step_id": source["step_id"],
                "result_version": group["cycle"].get("result_version"),
                "checkpoint_sequence": group["cycle"].get("checkpoint_sequence")}
    links_match = (all(key in original and _strict_json_eq(original[key], value)
                       for key, value in required.items())
                   and all(key not in original or _strict_json_eq(original[key], value)
                           for key, value in optional.items()))
    if not links_match:
        raise DomainError("invalid", "Original verifier creation links contradict its immutable group")
    transitions = original.get("execution_transitions")
    if not isinstance(transitions, list) or any(not isinstance(item, dict) for item in transitions):
        raise DomainError("invalid", "Original verifier creation transitions are malformed")
    verification = [item for item in transitions if item.get("role") == "verification"]
    if (len(verification) != 1 or not isinstance(verification[0].get("reason"), str)
            or not verification[0]["reason"].strip()):
        raise DomainError("invalid", "Original verifier activation lacks exact creation proof")
    authority = {key: creation[key] for key in ("epoch", "generation", "ownership_version", "actor")}
    expected = [{"role": "verification", "anchor": anchor, "use_ids": ids, "state": "active",
                 "reason": verification[0]["reason"], **authority}]
    handle, reason = original.get("handoff_from"), original.get("stopped_reason")
    if sources:
        if (not isinstance(handle, str) or handle not in sources or not isinstance(reason, str) or not reason.strip()):
            raise DomainError("invalid", "Original handoff lacks its source handle and meaningful stopped assertion")
        handle_resource = registry.resolve(owned[handle][1])
        if not any(_resource_overlap(registry, registry.resolve(rid), handle_resource,
                                     execution.repository_exclusive, owned[handle][5]) for rid in resources):
            raise DomainError("invalid", "Original handoff handle does not overlap its retained verification context")
        expected.append({"role": "implementation", "anchor": None, "use_ids": original_ids, "state": "stopped",
                         "reason": reason, **authority})
    elif handle is not None or reason is not None:
        raise DomainError("invalid", "Separate verification cannot assert an implementation handoff or stop")
    if len(transitions) != len(expected):
        transitions_match = False
    elif len(expected) == 1:
        transitions_match = _strict_json_eq(transitions[0], expected[0])
    elif len(expected) == 2:
        transitions_match = (
            (_strict_json_eq(transitions[0], expected[0]) and _strict_json_eq(transitions[1], expected[1]))
            or (_strict_json_eq(transitions[0], expected[1]) and _strict_json_eq(transitions[1], expected[0]))
        )
    else:
        try:
            transitions_match = (sorted(_canon_bytes(item) for item in transitions)
                                 == sorted(_canon_bytes(item) for item in expected))
        except (ValueError, TypeError, RecursionError):
            transitions_match = False
    if not transitions_match:
        raise DomainError("invalid", "Original verifier creation contradicts its complete cohort and creation authority")
    _writer_proof(connection, source, group["writer"], "verification", anchor, ids, events_by_seq=events_by_seq)
    return ids


def _execution_use_seeds(execution: ExecutionContext, owned: dict[str, tuple], data: dict) -> tuple[str, ...]:
    seeds: list[str] = list(_context_seed_ids(execution))
    for row in owned.values():
        rid = row[1]
        if isinstance(rid, str) and rid:
            seeds.append(rid)
    ns = data.get(_USE_NAMESPACE)
    if isinstance(ns, dict):
        groups = ns.get("groups")
        if isinstance(groups, dict):
            for group in groups.values():
                if isinstance(group, dict):
                    ctx = group.get("context")
                    if isinstance(ctx, dict):
                        for key in ("repository_id", "workspace_id"):
                            val = ctx.get(key)
                            if isinstance(val, str) and val:
                                seeds.append(val)
                        ext = ctx.get("external_ids")
                        if isinstance(ext, (list, tuple)):
                            for val in ext:
                                if isinstance(val, str) and val:
                                    seeds.append(val)
    return tuple(dict.fromkeys(seeds))


def execution_uses(connection, plan_id, attempt_id, *, registry: _Registry | None = None,
                   get_registry=None, scanner: _PlanUseEventScanner | None = None, attempt_row=_UNSET, owned=_UNSET):
    """Decode every owned physical row exactly once; absent legacy metadata requires full proof."""
    scope = _EXECUTION_USE_SCOPE.get()
    use_scope = (
        scope is not None
        and scope.connection is connection
        and scope.plan_id == plan_id
        and scope.attempt_id == attempt_id
        and owned is _UNSET
    )
    if use_scope and scope.result is not None:
        return scope.result
    if get_registry is None:
        if registry is not None:
            get_registry = lambda: registry
            if use_scope and scope.registry is None:
                scope.registry = registry
        elif use_scope:
            get_registry = scope.get_registry
    result = _execution_uses(connection, plan_id, attempt_id, get_registry,
                             scanner=scanner, attempt_row=attempt_row, owned=owned)
    if use_scope:
        scope.result = result
    return result


def _execution_uses(connection, plan_id, attempt_id, get_registry, *,
                    scanner: _PlanUseEventScanner | None = None, attempt_row=_UNSET, owned=_UNSET):
    row = (connection.execute("SELECT step_id,assignee,definition_version,payload FROM attempts WHERE plan_id=? AND attempt_id=?",
                              (plan_id, attempt_id)).fetchone()
           if attempt_row is _UNSET else attempt_row)
    if row is None:
        raise DomainError("invalid", "Execution-use owner is missing")
    data = _json_object(row[3], "execution-use attempt")
    source = _source(plan_id, attempt_id, *row[:3], data)
    definition = source["definition"]
    if (not isinstance(definition, dict) or definition.get("step_id") != row[0]
            or definition.get("definition_version") != row[2]
            or not all(isinstance(source[key], str) and source[key].strip()
                       for key in ("assignee", "origin_epoch", "origin_generation"))):
        raise DomainError("invalid", "Execution-use frozen source is malformed")
    execution = _to_execution_context(data.get("context"))
    if owned is _UNSET:
        owned = _owned_uses(connection, plan_id, attempt_id)
    if get_registry is None:
        get_registry = cache(lambda: _Registry(connection, seed_ids=_execution_use_seeds(execution, owned, data)))
    if _USE_NAMESPACE not in data:
        if scanner is not None:
            if scanner.legacy_metadata_blocked(attempt_id):
                raise DomainError("invalid", "Missing explicit execution metadata cannot be inferred as legacy implementation")
        else:
            cursor = _open_legacy_events_cursor(connection, plan_id)
            try:
                for _, raw in cursor:
                    event = _json_object(raw, "verification history")
                    if event.get("attempt_id") == attempt_id and ("use_id" in event or "execution_transitions" in event):
                        raise DomainError("invalid", "Missing explicit execution metadata cannot be inferred as legacy implementation")
            finally:
                cursor.close()
        members = [_member(item) for item in owned.values()]
        _members(connection, members, owned, get_registry)
        if len({item["resource_id"] for item in members}) != len(members):
            raise DomainError("invalid", "Legacy implementation membership is ambiguous")
        _original_coverage(connection, execution, members, owned, get_registry)
        namespace = {"v": 1, "source": source, "implementation": {"members": members, "writer": None}, "groups": {}}
        return namespace, owned
    namespace = data[_USE_NAMESPACE]
    if (not isinstance(namespace, dict) or set(namespace) != {"v", "source", "implementation", "groups"}
            or type(namespace["v"]) is not int or namespace["v"] != 1 or namespace["source"] != source
            or not isinstance(namespace["implementation"], dict)
            or set(namespace["implementation"]) != {"members", "writer"} or not isinstance(namespace["groups"], dict)):
        raise DomainError("invalid", "Execution-use namespace is unknown or contradictory")
    implementation = namespace["implementation"]
    original_ids = _members(connection, implementation["members"], owned, get_registry)
    _original_coverage(connection, execution, implementation["members"], owned, get_registry)
    events_by_seq = None if scanner is None else scanner.events_by_seq
    _writer_proof(connection, source, implementation["writer"], "implementation", None, original_ids,
                  events_by_seq=events_by_seq)
    classified = set(original_ids)
    # A checkpoint proof is valid only for this frozen source and database snapshot.
    submissions = {}
    groups = namespace["groups"]
    for anchor, first in _first_group_events(connection, plan_id, groups, scanner=scanner):
        ids = _group_proof(connection, source, anchor, groups[anchor], owned, original_ids, first, submissions,
                           get_registry, events_by_seq=events_by_seq)
        if classified.intersection(ids):
            raise DomainError("invalid", "Execution-use roles have overlapping membership")
        classified.update(ids)
    if classified != set(owned):
        raise DomainError("invalid", "Execution-use namespace leaves physical obligations unclassified")
    return namespace, owned


def save_execution_uses(connection, plan_id, attempt_id, namespace, *, releasing_verification=False):
    """Merge role metadata without changing frozen history or worker counters.

    A validated stopped verifier release retains its full writer proof even when
    historical metadata has filled the admission limit. Public pages remain bounded.
    """
    row = connection.execute("SELECT payload FROM attempts WHERE plan_id=? AND attempt_id=?", (plan_id, attempt_id)).fetchone()
    if row is None:
        raise DomainError("invalid", "Execution-use owner is missing")
    data = _json_object(row[0], "execution-use attempt")
    data[_USE_NAMESPACE] = namespace
    if not releasing_verification and len(plans.canonical_bytes(data)) > MAX_FILE_BYTES:
        raise DomainError("limit_exceeded", "Execution-use history exceeds the 10MB content limit")
    connection.execute("UPDATE attempts SET payload=? WHERE plan_id=? AND attempt_id=?",
                       (json.dumps(data, sort_keys=True, ensure_ascii=False), plan_id, attempt_id))


def writer_transition(namespace, role, anchor, state, command, plan, sequence, reason):
    target = namespace["implementation"] if role == "implementation" else namespace["groups"][anchor]
    writer = {"state": state, "epoch": command.epoch, "generation": plan.generation, "sequence": sequence, "reason": reason,
              "ownership_version": command.ownership_version, "actor": command.actor}
    target["writer"] = writer
    return {"role": role, "anchor": anchor, "use_ids": [item["use_id"] for item in target["members"]],
            **{key: writer[key] for key in ("state", "epoch", "generation", "reason", "ownership_version", "actor")}}


def _writer_active(connection, plan_id, writer, rows, *, authority=None):
    if all(row[6] == "released" for row in rows):
        return False
    if authority is not None:
        epoch, generation = authority()
    else:
        generation = connection.execute("SELECT generation FROM plans WHERE plan_id=?", (plan_id,)).fetchone()[0]
        epoch = plans._installation_epoch(connection)
    return (writer is None or writer["state"] != "stopped" or writer["epoch"] != epoch
            or writer["generation"] != generation)


class _OrphanContext:
    """Transaction-local cache for orphan cohort proof across W unresolved orphans."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        get_registry=None,
        validated_origins: dict[str, tuple[dict, str, str]] | None = None,
    ):
        self.connection = connection
        self._get_registry = get_registry
        self._host: str | None = None
        self._declared_events: dict[str, list[tuple[str, dict]]] | None = None
        self._validated_origins: dict[str, tuple[dict, str, str]] = (
            {} if validated_origins is None else validated_origins
        )
        self._producers_cache: list = []
        self._roots: dict[str, str] = {}
        self._res_meta: dict[str, tuple[str, str, str, str | None] | None] = {}
        self._preloaded_work_ids: set[str] | None = None
        self._parents: dict[str, tuple] = {}
        self._declarations: dict[str, dict[str, list[tuple]]] = {}
        self._uses_by_work: dict[str, list[tuple]] = {}
        self._members_by_work: dict[str, list[tuple]] = {}

    def _registry_if_loaded(self) -> _Registry | None:
        if self._get_registry is not None and getattr(self._get_registry, "_loaded", False):
            return self._get_registry()
        return None

    @property
    def host(self) -> str:
        if self._host is None:
            reg = self._registry_if_loaded()
            if reg is not None:
                self._host = reg.host
            else:
                self._host = self.connection.execute("SELECT host_id FROM installation WHERE id=1").fetchone()[0]
        return self._host

    def declared_events(self) -> dict[str, list[tuple[str, dict]]]:
        if self._declared_events is None:
            by_producer: dict[str, list[tuple[str, dict]]] = {}
            for event_actor, raw in self.connection.execute(
                    "SELECT actor,payload FROM events WHERE plan_id IS NULL AND plan_revision IS NULL AND kind='host_work_declared'"):
                event = _json_object(raw, "host work producer event")
                pid = event.get("producer_id")
                if isinstance(pid, str):
                    by_producer.setdefault(pid, []).append((event_actor, event))
            self._declared_events = by_producer
        return self._declared_events

    def record_declared_event(self, actor: str, event: dict) -> None:
        if self._declared_events is not None:
            pid = event.get("producer_id")
            if isinstance(pid, str):
                self._declared_events.setdefault(pid, []).append((actor, event))

    def invalidate_work(self, work_id: str | None = None, *, events_changed: bool = False,
                        resources_changed: bool = False) -> None:
        if events_changed:
            self._declared_events = None
        if resources_changed:
            self._roots.clear()
            self._res_meta.clear()
            self._get_registry = None
        if self._preloaded_work_ids is not None:
            if work_id is None:
                self._preloaded_work_ids = None
                self._parents.clear()
                self._declarations.clear()
                self._uses_by_work.clear()
                self._members_by_work.clear()
            else:
                self._preloaded_work_ids.discard(work_id)
                self._parents.pop(work_id, None)
                self._uses_by_work.pop(work_id, None)
                self._members_by_work.pop(work_id, None)
                self._declarations.pop(work_id, None)

    def validate_restore_origin(self, restore_id: str) -> tuple[str, str]:
        from adaptive_planning import recovery
        entry = self._validated_origins.get(restore_id)
        if entry is None:
            recovery._validate_restore_origin_chain(
                self.connection, restore_id, self._validated_origins, self._producers_cache
            )
            entry = self._validated_origins[restore_id]
        return entry[1], entry[2]

    def preload(self, work_ids) -> None:
        ids = list(dict.fromkeys(work_ids))
        if not ids:
            return
        payload = json.dumps(ids)
        self._preloaded_work_ids = set(ids)
        self._parents = {
            row[0]: row for row in self.connection.execute(
                "SELECT absent_work_id,host_id,resource_id,scope,declared_identity,status,created_at,anchor_use_id,producer_id "
                "FROM absent_host_work WHERE absent_work_id IN (SELECT value FROM json_each(?))",
                (payload,),
            )
        }
        self._declarations = {}
        for row in self.connection.execute(
                "SELECT producer_id,absent_work_id,kind,actor,state,payload "
                "FROM host_work_declarations WHERE absent_work_id IN (SELECT value FROM json_each(?))",
                (payload,),
        ):
            self._declarations.setdefault(row[1], {}).setdefault(row[0], []).append(row[2:])
        self._uses_by_work = {wid: [] for wid in ids}
        rids_needed: set[str] = set()
        for row in self.connection.execute(
                "SELECT use_id,resource_id,plan_id,attempt_id,absent_work_id,scope,status,created_at,rowid "
                "FROM resource_uses WHERE absent_work_id IN (SELECT value FROM json_each(?)) ORDER BY rowid,use_id",
                (payload,),
        ):
            self._uses_by_work[row[4]].append(row)
            rids_needed.add(row[1])
        self._members_by_work = {wid: [] for wid in ids}
        for wid, rid, scope in self.connection.execute(
                "SELECT absent_work_id,resource_id,scope "
                "FROM absent_host_work_members WHERE absent_work_id IN (SELECT value FROM json_each(?))",
                (payload,),
        ):
            self._members_by_work[wid].append((rid, scope))
        if rids_needed:
            reg = self._registry_if_loaded()
            if reg is None:
                rids_json = json.dumps(list(rids_needed))
                for row in self.connection.execute(
                        "SELECT r.resource_id, r.host_id, r.kind, r.status, d.survivor_id "
                        "FROM resources r LEFT JOIN resource_redirects d ON d.retired_id = r.resource_id "
                        "WHERE r.resource_id IN (SELECT value FROM json_each(?))",
                        (rids_json,),
                ):
                    self._res_meta[row[0]] = row[1:]
            elif reg._scoped:
                missing = tuple(rid for rid in rids_needed if rid not in reg.rows and rid not in reg._missing_ids)
                if missing:
                    reg._load_components(missing)

    def _lookup_res(self, rid: str):
        if rid in self._res_meta:
            return self._res_meta[rid]
        row = self.connection.execute(
            "SELECT r.host_id, r.kind, r.status, d.survivor_id FROM resources r "
            "LEFT JOIN resource_redirects d ON d.retired_id = r.resource_id WHERE r.resource_id = ?",
            (rid,),
        ).fetchone()
        self._res_meta[rid] = row
        return row

    def resource_host_kind(self, rid: str) -> tuple[str, str] | None:
        reg = self._registry_if_loaded()
        if reg is not None:
            if reg._scoped and isinstance(rid, str) and rid and rid not in reg.rows and rid not in reg._missing_ids:
                reg._load_components((rid,))
            row = reg.rows.get(rid)
            return None if row is None else (row.host_id, row.kind)
        meta = self._lookup_res(rid)
        return None if meta is None else (meta[0], meta[1])

    def resolve_rid(self, rid: str) -> str:
        reg = self._registry_if_loaded()
        if reg is not None:
            return reg.resolve(rid)
        root = self._roots.get(rid)
        if root is not None:
            return root
        return _resolve_identity(rid, self.host, self._lookup_res, self._roots)

    def get_parent(self, work_id: str):
        if self._preloaded_work_ids is not None and work_id in self._preloaded_work_ids:
            return self._parents.get(work_id)
        return self.connection.execute(
            "SELECT absent_work_id,host_id,resource_id,scope,declared_identity,status,created_at,anchor_use_id,producer_id "
            "FROM absent_host_work WHERE absent_work_id=?",
            (work_id,),
        ).fetchone()

    def get_declarations(self, producer_id: str, work_id: str):
        if self._preloaded_work_ids is not None and work_id in self._preloaded_work_ids:
            by_work = self._declarations.get(work_id)
            return [] if by_work is None else by_work.get(producer_id, [])
        return self.connection.execute(
            "SELECT kind,actor,state,payload FROM host_work_declarations WHERE producer_id=? AND absent_work_id=?",
            (producer_id, work_id),
        ).fetchall()

    def get_uses(self, work_id: str):
        if self._preloaded_work_ids is not None and work_id in self._preloaded_work_ids:
            return self._uses_by_work.get(work_id, [])
        return self.connection.execute(
            "SELECT use_id,resource_id,plan_id,attempt_id,absent_work_id,scope,status,created_at,rowid "
            "FROM resource_uses WHERE absent_work_id=? ORDER BY rowid,use_id",
            (work_id,),
        ).fetchall()

    def get_members(self, work_id: str):
        if self._preloaded_work_ids is not None and work_id in self._preloaded_work_ids:
            return self._members_by_work.get(work_id, [])
        return self.connection.execute(
            "SELECT resource_id,scope FROM absent_host_work_members WHERE absent_work_id=?",
            (work_id,),
        ).fetchall()


def _inventory_declaration(connection, producer_id, work_id, actor, host, visited=None, *, _ctx: _OrphanContext | None = None):
    from adaptive_planning import recovery
    visited=set() if visited is None else visited
    if producer_id in visited:
        raise DomainError('invalid','Orphan producer ancestry is cyclic')
    visited.add(producer_id)
    if _ctx is not None:
        decls = _ctx.get_declarations(producer_id, work_id)
        saved = decls[0] if decls else None
    else:
        saved=connection.execute('SELECT kind,actor,state,payload FROM host_work_declarations WHERE producer_id=? AND absent_work_id=?',(producer_id,work_id)).fetchone()
    if saved is None or saved[0]!='inventory' or saved[1]!=actor:
        raise DomainError('invalid','Orphan producer ancestry is absent or contradictory')
    record=_json_object(saved[3],'orphan inventory producer')
    if _ctx is not None:
        origin=_ctx.validate_restore_origin(record['restore_id'])
    else:
        origin=connection.execute('SELECT new_epoch,host_id FROM restore_origins WHERE restore_id=?',(record['restore_id'],)).fetchone()
        recovery.restore_origin(connection,record['restore_id'])
    if (record.get('format')!=1 or record.get('producer')!='inventory' or origin!=(record['epoch'],host) or
            record['work']['work_id']!=work_id or record['work']['actor']!=actor or record['work']['state']!=saved[2]):
        raise DomainError('invalid','Inventory orphan has no exact restore/source binding')
    if _ctx is not None:
        matches=_ctx.declared_events().get(producer_id, [])
    else:
        matches=[]
        for event_actor,raw in connection.execute(
            f"SELECT actor,payload FROM events "
            f"WHERE plan_id IS NULL AND plan_revision IS NULL AND kind='host_work_declared' "
            f"AND {schema.HOST_WORK_DECLARED_PRODUCER_EXPR} = ? "
            f"UNION ALL "
            f"SELECT actor,payload FROM events "
            f"WHERE plan_id IS NULL AND plan_revision IS NULL AND kind='host_work_declared' "
            f"AND {schema.HOST_WORK_DECLARED_PRODUCER_EXPR} IS NULL",
            (producer_id,),
        ):
            event=_json_object(raw,'host work producer event')
            if event.get('producer_id')==producer_id:
                matches.append((event_actor,event))
    expected=dict(producer_id=producer_id,absent_work_id=work_id,actor=actor,record_digest=hashlib.sha256(saved[3].encode()).hexdigest())
    if matches!=[('local-administrator',expected)]:
        raise DomainError('invalid','Inventory producer contradicts its retained event')
    prior=record.get('prior_producer_id')
    if prior is not None:
        previous=_inventory_declaration(connection,prior,work_id,actor,host,visited,_ctx=_ctx)
        if (record['members'][:len(previous['members'])]!=previous['members'] or
                record.get('identity_reason_id')!=previous.get('identity_reason_id')):
            raise DomainError('invalid','Inventory attachment removed its original producer obligation')
    else:
        identity=record.get('identity_reason_id')
        if identity is not None:
            reason=connection.execute('SELECT epoch,kind,details FROM store_hold_reasons WHERE reason_id=?',(identity,)).fetchone()
            expected=json.dumps(dict(restore_id=record['restore_id'],work_id=work_id,actor=actor,producer_id=producer_id),sort_keys=True)
            if reason!=(record['epoch'],'absent-identity',expected):
                raise DomainError('invalid','Orphan identity reason is not its exact original producer obligation')
    return record


def orphan_cohort(connection, work_id, *, _ctx: _OrphanContext | None = None):
    """Prove one actual historical work cohort before projection or release."""
    try:
        if _ctx is not None:
            parent=_ctx.get_parent(work_id)
            host=_ctx.host
        else:
            parent=connection.execute('SELECT absent_work_id,host_id,resource_id,scope,declared_identity,status,created_at,anchor_use_id,producer_id FROM absent_host_work WHERE absent_work_id=?',(work_id,)).fetchone()
            host=connection.execute('SELECT host_id FROM installation').fetchone()[0]
        if parent is None or parent[1]!=host or not parent[4] or not parent[8]:
            raise DomainError('invalid','Orphan parent has no coherent local producer')
        declarations=(_ctx.get_declarations(parent[8],work_id) if _ctx is not None else
                      connection.execute('SELECT kind,actor,state,payload FROM host_work_declarations WHERE producer_id=? AND absent_work_id=?',(parent[8],work_id)).fetchall())
        if len(declarations)!=1 or declarations[0][1]!=parent[4]:
            raise DomainError('invalid','Orphan declaration is absent or contradictory')
        kind,actor,state,raw=declarations[0]
        record=_json_object(raw,'orphan producer')
        if record.get('format')!=1 or record.get('producer')!=kind:
            raise DomainError('invalid','Orphan producer format is unsupported')
        if kind=='migration':
            original=record['original_parent']
            if original[:5]!=list(parent[:5]) or original[6]!=parent[6]:
                raise DomainError('invalid','Migration orphan parent differs from retained history')
        elif kind=='inventory':
            record=_inventory_declaration(connection,parent[8],work_id,actor,host,_ctx=_ctx)
        else:
            raise DomainError('invalid','Orphan producer kind is unsupported')
        rows=(_ctx.get_uses(work_id) if _ctx is not None else
              connection.execute('SELECT use_id,resource_id,plan_id,attempt_id,absent_work_id,scope,status,created_at,rowid FROM resource_uses WHERE absent_work_id=? ORDER BY rowid,use_id',(work_id,)).fetchall())
        actual=[dict(use_id=row[0],resource_id=row[1],scope=row[5],created_at=row[7]) for row in rows]
        if actual!=record['members'] or any(row[2] is not None or row[3] is not None for row in rows):
            raise DomainError('invalid','Orphan physical rows differ from immutable membership')
        members=(_ctx.get_members(work_id) if _ctx is not None else
                 connection.execute('SELECT resource_id,scope FROM absent_host_work_members WHERE absent_work_id=?',(work_id,)).fetchall())
        if set(members)!={(row[1],row[5]) for row in rows}:
            raise DomainError('invalid','Orphan member relation is incomplete or contradictory')
        resolved_by_rid: dict[str, str] = {}
        for row in rows:
            rid = row[1]
            info = (_ctx.resource_host_kind(rid) if _ctx is not None else
                    connection.execute('SELECT host_id,kind FROM resources WHERE resource_id=?',(rid,)).fetchone())
            if info!=(host,row[5]):
                raise DomainError('invalid','Orphan raw member belongs to another host or scope')
            if rid not in resolved_by_rid:
                resolved_by_rid[rid] = _ctx.resolve_rid(rid) if _ctx is not None else resolve_resource_id(connection,rid)
        if (rows and parent[7]!=rows[0][0]) or (not rows and parent[7] is not None):
            raise DomainError('invalid','Orphan stable anchor is not its retained first use')
        remaining=[row for row in rows if row[6]!='released']
        canonical=tuple(sorted({resolved_by_rid[row[1]] for row in remaining}))
        return dict(parent=parent,record=record,rows=rows,remaining=remaining,resource_ids=canonical,
                    anchor=rows[0] if rows else None,actor=actor,identity_reason_id=record.get('identity_reason_id'))
    except DomainError:
        raise
    except (KeyError,TypeError,ValueError,IndexError) as error:
        raise DomainError('invalid','Orphan cohort producer is malformed') from error


def select_orphan_stop(connection,use_id,resource_ids):
    """Select a declared writer's complete remaining cohort by any real member."""
    row=connection.execute('SELECT absent_work_id FROM resource_uses WHERE use_id=?',(use_id,)).fetchone()
    if row is None or row[0] is None:
        raise DomainError('invalid','Stop target has no actual absent work owner')
    work=orphan_cohort(connection,row[0])
    identity=work['identity_reason_id']
    if identity is not None:
        reason=connection.execute('SELECT resolved FROM store_hold_reasons WHERE reason_id=?',(identity,)).fetchone()
        if reason is None or reason[0]!=1:
            raise DomainError('held','Unidentified orphan work cannot be physically released')
    canonical=[resolve_resource_id(connection,rid) for rid in resource_ids]
    if len(set(canonical))!=len(canonical):
        raise DomainError('invalid','Orphan stop selectors must be distinct canonical identities')
    selected=set(canonical)
    if not selected or selected!=set(work['resource_ids']):
        raise DomainError('invalid','Stop requires the full remaining canonical writer cohort')
    return work,[member[0] for member in work['remaining']]


def orphan_reservation_projections(connection, *, get_registry=None):
    """Project all unresolved store-global orphan cohorts once per read snapshot."""
    # With no plan ID, only the global branch of the existing query can
    # match. Keep cohort checks and hidden counts identical to a single read.
    return reservation_projections(connection, None, get_registry=get_registry)


def reservation_projections(connection, plan_id, *, get_registry=None, precomputed_orphans=None):
    """One coherent verifier anchor or conservative physical fallback, shared by counts and pages."""
    if precomputed_orphans is not None:
        orphan_views, orphan_hidden = precomputed_orphans
        rows = tuple(connection.execute(
            "SELECT u.use_id,u.resource_id,u.plan_id,u.attempt_id,u.absent_work_id,u.scope,u.status,u.created_at,u.rowid,"
            "NULL FROM resource_uses u WHERE u.plan_id=? ORDER BY u.rowid", (plan_id,)))
        if not rows:
            return dict(orphan_views), orphan_hidden
    else:
        orphan_views, orphan_hidden = None, 0
        rows = tuple(connection.execute(
            "SELECT u.use_id,u.resource_id,u.plan_id,u.attempt_id,u.absent_work_id,u.scope,u.status,u.created_at,u.rowid,"
            "h.declared_identity FROM resource_uses u LEFT JOIN absent_host_work h ON h.absent_work_id=u.absent_work_id "
            "WHERE u.plan_id=? OR (u.plan_id IS NULL AND u.status!='released') ORDER BY u.rowid", (plan_id,)))
        if not rows:
            return {}, 0
    decoded, failed = {}, set()
    # Keep this lazy and local. Legacy rows may not need a registry, and even
    # the same transaction can change identities between projections.
    registry_box: list[_Registry] = []
    seed_ids = tuple(dict.fromkeys(row[1] for row in rows))

    def projection_registry():
        if registry_box:
            return registry_box[0]
        reg = get_registry() if get_registry is not None else _Registry(connection, seed_ids=seed_ids)
        registry_box.append(reg)
        projection_registry._loaded = True
        return reg
    projection_registry._loaded = False

    owned_by_attempt: dict[str, dict[str, tuple]] = {}
    attempt_ids: list[str] = []
    orphan_work_ids: list[str] = []
    seen_orphans: set[str] = set()
    for row in rows:
        if row[2] is not None:
            aid = row[3]
            if aid not in owned_by_attempt:
                owned_by_attempt[aid] = {}
                attempt_ids.append(aid)
            owned_by_attempt[aid][row[0]] = row[:9]
        elif row[4] not in seen_orphans:
            seen_orphans.add(row[4])
            orphan_work_ids.append(row[4])

    attempt_rows: dict[str, tuple] = {}
    if attempt_ids:
        for arow in connection.execute(
                "SELECT attempt_id,step_id,assignee,definition_version,payload FROM attempts "
                "WHERE plan_id=? AND attempt_id IN (SELECT value FROM json_each(?))",
                (plan_id, json.dumps(attempt_ids)),
        ):
            attempt_rows[arow[0]] = arow[1:]

    scanner = _PlanUseEventScanner(connection, plan_id)
    try:
        for aid in attempt_ids:
            try:
                decoded[aid] = _execution_uses(
                    connection, plan_id, aid, projection_registry,
                    scanner=scanner,
                    attempt_row=attempt_rows.get(aid),
                    owned=owned_by_attempt[aid],
                )
            except (DomainError, ValueError, TypeError, KeyError, RecursionError):
                failed.add(aid)
    finally:
        scanner.close()

    orphan_ctx = None
    if orphan_work_ids:
        orphan_ctx = _OrphanContext(connection, get_registry=projection_registry)
        orphan_ctx.preload(orphan_work_ids)

    authority_box: list[tuple[str, str]] = []
    def get_authority():
        if not authority_box:
            epoch = plans._installation_epoch(connection)
            generation = connection.execute("SELECT generation FROM plans WHERE plan_id=?", (plan_id,)).fetchone()[0]
            authority_box.append((epoch, generation))
        return authority_box[0]

    fallback_roots: dict[str, str] = {}
    fallback_host: list[str] = []
    def resolve_rid(rid: str) -> str:
        if registry_box:
            return registry_box[0].resolve(rid)
        root = fallback_roots.get(rid)
        if root is not None:
            return root
        if not fallback_host:
            fallback_host.append(connection.execute("SELECT host_id FROM installation WHERE id=1").fetchone()[0])
        def lookup(current):
            return connection.execute(
                "SELECT r.host_id, r.kind, r.status, d.survivor_id FROM resources r "
                "LEFT JOIN resource_redirects d ON d.retired_id = r.resource_id WHERE r.resource_id = ?",
                (current,),
            ).fetchone()
        return _resolve_identity(rid, fallback_host[0], lookup, fallback_roots)

    originals_by_attempt = {
        aid: {item["use_id"] for item in ns["implementation"]["members"]}
        for aid, (ns, _) in decoded.items()
    }
    result = {}
    orphan_work = set()
    for row in rows:
        actor, writer, selected = row[9] or "", row[6] != "released", [row]
        if row[2] is None:
            if row[4] in orphan_work:
                continue
            orphan_work.add(row[4])
            cohort = orphan_cohort(connection, row[4], _ctx=orphan_ctx)
            anchor = cohort['anchor']
            result[anchor[8]] = ReservationView(
                anchor[0], None, None, row[4], cohort['resource_ids'], cohort['actor'],
                bool(cohort['remaining']), bool(cohort['remaining']),
                any(item[5] == 'repository' for item in cohort['remaining']),
            )
            continue
        actor = ""
        if row[3] in decoded:
            namespace, owned = decoded[row[3]]
            if row[0] in originals_by_attempt[row[3]]:
                actor = namespace["source"]["assignee"]
                writer = _writer_active(connection, row[2], namespace["implementation"]["writer"], [row], authority=get_authority)
            else:
                # execution_uses proved that groups are keyed by their physical anchor
                # and classified every member exactly once.
                group = namespace["groups"].get(row[0])
                if group is None:
                    continue
                selected = [owned[item["use_id"]] for item in group["members"]]
                actor = group["verifier"]
                writer = _writer_active(connection, row[2], group["writer"], selected, authority=get_authority)
        result[row[8]] = ReservationView(
            use_id=row[0], plan_id=row[2], attempt_id=row[3], absent_work_id=row[4],
            resource_ids=tuple(dict.fromkeys(resolve_rid(item[1]) for item in selected)),
            actor=actor, writer_active=writer, unresolved=any(item[6] == "unresolved" for item in selected),
            repository_exclusive=any(item[5] == "repository" for item in selected))
    if orphan_views is not None:
        plan_hidden = len(rows) - len(result)
        if orphan_views:
            result = dict(sorted((*result.items(), *orphan_views.items())))
        return result, plan_hidden + orphan_hidden
    return result, len(rows) - len(result)
