from __future__ import annotations

import re
import sqlite3

SCHEMA_VERSION: int = 2

# Identity indexes decode only the strictly shaped v1 attestation. CASE, rather
# than AND evaluation order, keeps historical opaque/malformed text readable.
_RESOURCE_ATTESTATION = "CASE WHEN json_valid(physical_identity) THEN physical_identity ELSE '{}' END"
_DEVICE = f"json_extract({_RESOURCE_ATTESTATION}, '$.device')"
_INODE = f"json_extract({_RESOURCE_ATTESTATION}, '$.inode')"
_EXTERNAL = f"json_extract({_RESOURCE_ATTESTATION}, '$.external_identity')"


def _decimal_identity(expression: str) -> str:
    return (f"instr({expression}, char(0)) = 0 AND length({expression}) BETWEEN 1 AND 1024 AND "
            f"({expression} = '0' OR ({expression} GLOB '[1-9]*' AND {expression} NOT GLOB '*[^0-9]*'))")


# JSON paths can truncate NUL-bearing labels. Remove escaped backslash pairs
# before checking for a NUL escape, so literal backslash-u0000 text stays valid.
_RESOURCE_V1 = f"""
    json_type({_RESOURCE_ATTESTATION}) = 'object'
    AND instr({_RESOURCE_ATTESTATION}, char(0)) = 0
    AND instr(replace({_RESOURCE_ATTESTATION}, char(92) || char(92), ''), char(92) || 'u0000') = 0
    AND json_type({_RESOURCE_ATTESTATION}, '$.v') = 'integer'
    AND json_extract({_RESOURCE_ATTESTATION}, '$.v') = 1
    AND json_type({_RESOURCE_ATTESTATION}, '$.case_insensitive') IN ('true', 'false')
    AND ((json_type({_RESOURCE_ATTESTATION}, '$.device') = 'null'
          AND json_type({_RESOURCE_ATTESTATION}, '$.inode') = 'null')
         OR (json_type({_RESOURCE_ATTESTATION}, '$.device') = 'text'
             AND json_type({_RESOURCE_ATTESTATION}, '$.inode') = 'text'
             AND {_decimal_identity(_DEVICE)} AND {_decimal_identity(_INODE)}))
    AND (json_type({_RESOURCE_ATTESTATION}, '$.external_identity') = 'null'
         OR (json_type({_RESOURCE_ATTESTATION}, '$.external_identity') = 'text'
             AND length({_EXTERNAL}) BETWEEN 1 AND 10000 AND instr({_EXTERNAL}, char(0)) = 0))
    AND json_remove({_RESOURCE_ATTESTATION}, '$.v', '$.device', '$.inode',
                    '$.case_insensitive', '$.external_identity') = '{{}}'
"""

# Covering expression definitions shared by schema indexes and read queries.
# Guarded with json_valid(payload) so index builds never fail on malformed rows
# while preserving exact SQLite json_extract/json_type semantics on valid rows.
PLAN_TAB_PAUSED_EXPR: str = (
    "CASE WHEN json_valid(payload) THEN "
    "CASE WHEN json_extract(payload, '$.draft.stop_reason') IS NOT NULL THEN 1 ELSE 0 END "
    "ELSE NULL END"
)

PLAN_TAB_UNBLOCKED_EXPR: str = (
    "CASE WHEN json_valid(payload) THEN "
    "CASE WHEN json_extract(payload, '$.draft.stop_reason') IS NULL "
    "AND json_extract(payload, '$.draft.block_reason') IS NULL "
    "AND (json_type(payload, '$.draft.roadmap') IS NULL "
    "OR (json_type(payload, '$.draft.roadmap') = 'array' "
    "AND json_array_length(payload, '$.draft.roadmap') = 0)) "
    "THEN 1 ELSE 0 END "
    "ELSE NULL END"
)

# Strictly shaped printable-ASCII actor + 4-key host_work_declared payload;
# any non-TEXT, NUL-bearing, non-ASCII/invalid-UTF-8, oversized, malformed,
# or duplicate-keyed row indexes as NULL for Python fallback.
HOST_WORK_DECLARED_PRODUCER_EXPR: str = (
    "CASE WHEN typeof(actor) = 'text' THEN "
    "CASE WHEN instr(actor, char(0)) = 0 THEN "
    "CASE WHEN actor NOT GLOB '*[^ -~]*' THEN "
    "CASE WHEN typeof(payload) = 'text' THEN "
    "CASE WHEN instr(payload, char(0)) = 0 THEN "
    "CASE WHEN length(payload) < 4300 THEN "
    "CASE WHEN payload NOT GLOB '*[^ -~]*' THEN "
    "CASE WHEN instr(payload, char(92) || 'u') = 0 THEN "
    "CASE WHEN json_valid(payload) THEN "
    "CASE WHEN json_type(payload) = 'object' "
    "AND json_type(payload, '$.producer_id') = 'text' "
    "AND json_type(payload, '$.absent_work_id') = 'text' "
    "AND json_type(payload, '$.actor') = 'text' "
    "AND json_type(payload, '$.record_digest') = 'text' "
    "AND json_remove(payload, '$.producer_id', '$.absent_work_id', '$.actor', '$.record_digest') = '{}' "
    "THEN json_extract(payload, '$.producer_id') "
    "ELSE NULL END ELSE NULL END ELSE NULL END ELSE NULL END ELSE NULL END "
    "ELSE NULL END ELSE NULL END ELSE NULL END ELSE NULL END ELSE NULL END"
)

SCHEMA_STATEMENTS: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS restore_origins (
    restore_id TEXT PRIMARY KEY,
    prior_epoch TEXT NOT NULL,
    new_epoch TEXT NOT NULL UNIQUE,
    host_id TEXT NOT NULL,
    source_digest TEXT NOT NULL,
    source_cutoff TEXT NOT NULL,
    payload TEXT NOT NULL
);""",
    """CREATE TABLE IF NOT EXISTS restore_attempt_origins (
    restore_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY(restore_id,plan_id,attempt_id),
    FOREIGN KEY(restore_id) REFERENCES restore_origins(restore_id) ON DELETE RESTRICT,
    FOREIGN KEY(plan_id,attempt_id) REFERENCES attempts(plan_id,attempt_id) ON DELETE RESTRICT
);""",
    """CREATE INDEX IF NOT EXISTS idx_restore_attempt_origins_plan_att ON restore_attempt_origins (plan_id, attempt_id);""",
    # 1. installation singleton
    """CREATE TABLE IF NOT EXISTS installation (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    epoch TEXT NOT NULL UNIQUE,
    schema_version INTEGER NOT NULL,
    host_id TEXT NOT NULL,
    authority_kind TEXT NOT NULL CHECK (authority_kind IN ('authority', 'backup')),
    dashboard_url TEXT NOT NULL DEFAULT '',
    store_hold INTEGER NOT NULL DEFAULT 0,
    restore_cutoff TEXT,
    created_at TEXT NOT NULL
);""",
    # 2. plans
    """CREATE TABLE IF NOT EXISTS plans (
    plan_id TEXT PRIMARY KEY,
    generation TEXT NOT NULL UNIQUE,
    revision INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'draft',
    title TEXT NOT NULL DEFAULT '',
    ownership_version INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}'
);""",
    f"""CREATE INDEX IF NOT EXISTS idx_plans_tab_cover ON plans (
    plan_id, generation, ownership_version,
    ({PLAN_TAB_PAUSED_EXPR}),
    ({PLAN_TAB_UNBLOCKED_EXPR})
);""",
    # 3. steps
    """CREATE TABLE IF NOT EXISTS steps (
    plan_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'pending',
    definition_version TEXT NOT NULL DEFAULT 'v1',
    payload TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (plan_id, step_id),
    FOREIGN KEY (plan_id) REFERENCES plans (plan_id) ON DELETE CASCADE
);""",
    """CREATE INDEX IF NOT EXISTS idx_steps_unfinished ON steps (plan_id)
WHERE state NOT IN ('complete', 'retired');""",
    # 4. attempts
    """CREATE TABLE IF NOT EXISTS attempts (
    plan_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    assignee TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'assigned',
    version INTEGER NOT NULL DEFAULT 1,
    definition_version TEXT NOT NULL DEFAULT 'v1',
    started_at TEXT,
    stopped_at TEXT,
    payload TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (plan_id, attempt_id),
    UNIQUE (plan_id, attempt_id, step_id),
    FOREIGN KEY (plan_id, step_id) REFERENCES steps (plan_id, step_id) ON DELETE CASCADE
);""",
    """CREATE INDEX IF NOT EXISTS idx_attempts_step_history ON attempts (plan_id, step_id);""",
    """CREATE INDEX IF NOT EXISTS idx_attempts_live_plan ON attempts (plan_id, state)
WHERE state IN ('assigned', 'active', 'submitted', 'stale');""",
    # 5. capabilities
    """CREATE TABLE IF NOT EXISTS capabilities (
    capability_id TEXT PRIMARY KEY,
    epoch TEXT NOT NULL,
    plan_id TEXT,
    role TEXT NOT NULL,
    secret_hash TEXT,
    valid_until TEXT,
    revoked INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (plan_id) REFERENCES plans (plan_id) ON DELETE CASCADE
);""",
    """CREATE INDEX IF NOT EXISTS idx_capabilities_lookup ON capabilities (plan_id, role, epoch, secret_hash);""",
    """CREATE INDEX IF NOT EXISTS idx_capabilities_active_orch ON capabilities (plan_id, role, revoked)
WHERE revoked = 0;""",
    # 6. resources
    """CREATE TABLE IF NOT EXISTS resources (
    resource_id TEXT PRIMARY KEY,
    host_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('repository', 'workspace', 'external')),
    repository_id TEXT,
    physical_identity TEXT,
    canonical_path TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    CHECK (repository_id IS NULL OR kind = 'workspace'),
    UNIQUE (host_id, resource_id),
    FOREIGN KEY (host_id, repository_id) REFERENCES resources (host_id, resource_id) ON DELETE RESTRICT
);""",
    """CREATE INDEX IF NOT EXISTS idx_resources_host ON resources (host_id);""",
    """CREATE INDEX IF NOT EXISTS idx_resources_host_physical ON resources (host_id, physical_identity);""",
    f"""CREATE UNIQUE INDEX IF NOT EXISTS idx_resources_canonical_physical
ON resources (host_id, {_DEVICE} COLLATE BINARY, {_INODE} COLLATE BINARY)
WHERE status = 'active' AND ({_RESOURCE_V1}) AND json_type({_RESOURCE_ATTESTATION}, '$.device') = 'text';""",
    f"""CREATE UNIQUE INDEX IF NOT EXISTS idx_resources_canonical_external
ON resources (host_id, {_EXTERNAL} COLLATE BINARY)
WHERE status = 'active' AND ({_RESOURCE_V1}) AND json_type({_RESOURCE_ATTESTATION}, '$.external_identity') = 'text';""",
    """CREATE TRIGGER IF NOT EXISTS trg_resources_validate_parent_insert
BEFORE INSERT ON resources
WHEN NEW.repository_id IS NOT NULL
BEGIN
    SELECT CASE
        WHEN NOT EXISTS (
            SELECT 1 FROM resources
            WHERE resource_id = NEW.repository_id
              AND host_id = NEW.host_id
              AND kind = 'repository'
        )
        THEN RAISE(ABORT, 'Parent repository must exist on same host with kind repository')
    END;
END;""",
    """CREATE TRIGGER IF NOT EXISTS trg_resources_validate_parent_update
BEFORE UPDATE OF repository_id, host_id, kind ON resources
WHEN NEW.repository_id IS NOT NULL
BEGIN
    SELECT CASE
        WHEN NOT EXISTS (
            SELECT 1 FROM resources
            WHERE resource_id = NEW.repository_id
              AND host_id = NEW.host_id
              AND kind = 'repository'
        )
        THEN RAISE(ABORT, 'Parent repository must exist on same host with kind repository')
    END;
END;""",
    """CREATE TRIGGER IF NOT EXISTS trg_resources_prevent_parent_kind_change
BEFORE UPDATE OF kind ON resources
WHEN OLD.kind = 'repository' AND NEW.kind != 'repository'
BEGIN
    SELECT CASE
        WHEN EXISTS (SELECT 1 FROM resources WHERE repository_id = OLD.resource_id)
        THEN RAISE(ABORT, 'Cannot change kind of repository with dependent workspace resources')
    END;
END;""",
    # 7. resource_redirects
    """CREATE TABLE IF NOT EXISTS resource_redirects (
    retired_id TEXT PRIMARY KEY,
    survivor_id TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT '',
    CHECK (retired_id != survivor_id),
    FOREIGN KEY (retired_id) REFERENCES resources (resource_id) ON DELETE CASCADE,
    FOREIGN KEY (survivor_id) REFERENCES resources (resource_id) ON DELETE CASCADE
);""",
    """CREATE TRIGGER IF NOT EXISTS trg_resource_redirects_no_cycle_insert
BEFORE INSERT ON resource_redirects
BEGIN
    SELECT CASE
        WHEN EXISTS (
            WITH RECURSIVE path(node) AS (
                SELECT NEW.survivor_id
                UNION ALL
                SELECT r.survivor_id FROM resource_redirects r JOIN path p ON r.retired_id = p.node
            )
            SELECT 1 FROM path WHERE node = NEW.retired_id
        )
        THEN RAISE(ABORT, 'Cycle detected in resource redirects')
    END;
END;""",
    """CREATE TRIGGER IF NOT EXISTS trg_resource_redirects_no_cycle_update
BEFORE UPDATE ON resource_redirects
BEGIN
    SELECT CASE
        WHEN EXISTS (
            WITH RECURSIVE path(node) AS (
                SELECT NEW.survivor_id
                UNION ALL
                SELECT r.survivor_id FROM resource_redirects r JOIN path p ON r.retired_id = p.node
                WHERE r.retired_id != OLD.retired_id
            )
            SELECT 1 FROM path WHERE node = NEW.retired_id
        )
        THEN RAISE(ABORT, 'Cycle detected in resource redirects')
    END;
END;""",
    # 8. aliases
    """CREATE TABLE IF NOT EXISTS aliases (
    alias_id TEXT PRIMARY KEY,
    host_id TEXT NOT NULL,
    canonical_path TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT '',
    UNIQUE (host_id, canonical_path),
    FOREIGN KEY (host_id, resource_id) REFERENCES resources (host_id, resource_id) ON DELETE CASCADE
);""",
    """CREATE INDEX IF NOT EXISTS idx_aliases_host ON aliases (host_id);""",
    """CREATE INDEX IF NOT EXISTS idx_aliases_host_resource ON aliases (host_id, resource_id);""",
    # 9. absent_host_work
    """CREATE TABLE IF NOT EXISTS absent_host_work (
    absent_work_id TEXT PRIMARY KEY,
    host_id TEXT NOT NULL,
    resource_id TEXT,
    scope TEXT NOT NULL CHECK (scope IN ('repository', 'workspace', 'external')),
    declared_identity TEXT,
    status TEXT NOT NULL DEFAULT 'unresolved',
    created_at TEXT NOT NULL DEFAULT '',
    anchor_use_id TEXT,
    producer_id TEXT,
    UNIQUE (absent_work_id, scope),
    FOREIGN KEY (resource_id) REFERENCES resources (resource_id) ON DELETE RESTRICT
);""",
    """CREATE INDEX IF NOT EXISTS idx_absent_host_work_host ON absent_host_work (host_id);""",
    """CREATE INDEX IF NOT EXISTS idx_absent_host_work_anchor ON absent_host_work (anchor_use_id);""",
    """CREATE TABLE IF NOT EXISTS absent_host_work_members (
    absent_work_id TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    scope TEXT NOT NULL CHECK(scope IN ('repository','workspace','external')),
    PRIMARY KEY(absent_work_id,resource_id,scope),
    FOREIGN KEY(absent_work_id) REFERENCES absent_host_work(absent_work_id) ON DELETE RESTRICT,
    FOREIGN KEY(resource_id) REFERENCES resources(resource_id) ON DELETE RESTRICT
);""",
    """CREATE TRIGGER IF NOT EXISTS trg_absent_member_insert
BEFORE INSERT ON absent_host_work_members BEGIN
    SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM resources r JOIN absent_host_work w
    ON w.absent_work_id=NEW.absent_work_id WHERE r.resource_id=NEW.resource_id
    AND r.host_id=w.host_id AND r.kind=NEW.scope)
    THEN RAISE(ABORT,'Orphan member host or kind mismatch') END;
END;""",
    """CREATE TRIGGER IF NOT EXISTS trg_absent_member_update
BEFORE UPDATE ON absent_host_work_members BEGIN
    SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM resources r JOIN absent_host_work w
    ON w.absent_work_id=NEW.absent_work_id WHERE r.resource_id=NEW.resource_id
    AND r.host_id=w.host_id AND r.kind=NEW.scope)
    THEN RAISE(ABORT,'Orphan member host or kind mismatch') END;
END;""",
    """CREATE TABLE IF NOT EXISTS host_work_declarations (
    producer_id TEXT PRIMARY KEY,
    absent_work_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    actor TEXT NOT NULL,
    state TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(absent_work_id) REFERENCES absent_host_work(absent_work_id) ON DELETE RESTRICT
);""",
    """CREATE INDEX IF NOT EXISTS idx_host_work_declarations_work ON host_work_declarations (absent_work_id);""",
    # 10. store_hold_reasons
    """CREATE TABLE IF NOT EXISTS store_hold_reasons (
    reason_id TEXT PRIMARY KEY,
    epoch TEXT NOT NULL,
    kind TEXT NOT NULL,
    details TEXT NOT NULL,
    resolved INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT ''
);""",
    """CREATE INDEX IF NOT EXISTS idx_store_hold_reasons_open ON store_hold_reasons (resolved)
WHERE resolved = 0;""",
    # 11. resource_uses
    """CREATE TABLE IF NOT EXISTS resource_uses (
    use_id TEXT PRIMARY KEY,
    resource_id TEXT NOT NULL,
    plan_id TEXT,
    attempt_id TEXT,
    absent_work_id TEXT,
    scope TEXT NOT NULL CHECK (scope IN ('repository', 'workspace', 'external')),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'unresolved', 'released')),
    created_at TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (resource_id) REFERENCES resources (resource_id) ON DELETE RESTRICT,
    FOREIGN KEY (plan_id, attempt_id) REFERENCES attempts (plan_id, attempt_id) ON DELETE RESTRICT,
    FOREIGN KEY (absent_work_id, resource_id, scope) REFERENCES absent_host_work_members (absent_work_id, resource_id, scope) ON DELETE RESTRICT,
    CHECK (
        (plan_id IS NOT NULL AND attempt_id IS NOT NULL AND absent_work_id IS NULL)
        OR
        (plan_id IS NULL AND attempt_id IS NULL AND absent_work_id IS NOT NULL)
    )
);""",
    """CREATE INDEX IF NOT EXISTS idx_resource_uses_unresolved ON resource_uses (resource_id, status)
WHERE status IN ('active', 'unresolved');""",
    """CREATE INDEX IF NOT EXISTS idx_resource_uses_live_use_id ON resource_uses (use_id, resource_id, scope, status)
WHERE status IN ('active', 'unresolved');""",
    """CREATE INDEX IF NOT EXISTS idx_resource_uses_plan_attempt ON resource_uses (plan_id, attempt_id);""",
    """CREATE INDEX IF NOT EXISTS idx_resource_uses_nonreleased_plan ON resource_uses (plan_id, status)
WHERE status != 'released';""",
    """CREATE INDEX IF NOT EXISTS idx_resource_uses_absent ON resource_uses (absent_work_id);""",
    """CREATE TRIGGER IF NOT EXISTS trg_resource_uses_scope_insert
BEFORE INSERT ON resource_uses
WHEN NEW.absent_work_id IS NOT NULL
BEGIN
    SELECT CASE
        WHEN EXISTS (
            SELECT 1 FROM resources r JOIN absent_host_work w ON w.absent_work_id=NEW.absent_work_id
            WHERE r.resource_id=NEW.resource_id AND (r.host_id != w.host_id OR r.kind != NEW.scope)
        )
        THEN RAISE(ABORT, 'Orphan resource_use scope must match absent_host_work scope')
    END;
END;""",
    """CREATE TRIGGER IF NOT EXISTS trg_resource_uses_scope_update
BEFORE UPDATE OF absent_work_id, scope ON resource_uses
WHEN NEW.absent_work_id IS NOT NULL
BEGIN
    SELECT CASE
        WHEN EXISTS (
            SELECT 1 FROM resources r JOIN absent_host_work w ON w.absent_work_id=NEW.absent_work_id
            WHERE r.resource_id=NEW.resource_id AND (r.host_id != w.host_id OR r.kind != NEW.scope)
        )
        THEN RAISE(ABORT, 'Orphan resource_use scope must match absent_host_work scope')
    END;
END;""",
    # 12. availability
    """CREATE TABLE IF NOT EXISTS availability (
    plan_id TEXT NOT NULL,
    prerequisite TEXT NOT NULL,
    result_version TEXT NOT NULL,
    method TEXT NOT NULL,
    checked_base TEXT NOT NULL,
    artifact_digest TEXT,
    evidence TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (plan_id, prerequisite, result_version),
    FOREIGN KEY (plan_id, result_version, prerequisite) REFERENCES result_versions (plan_id, result_version, step_id) ON DELETE CASCADE
);""",
    # 13. checkpoints
    """CREATE TABLE IF NOT EXISTS checkpoints (
    plan_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    sequence INTEGER NOT NULL DEFAULT 1,
    outcome TEXT NOT NULL,
    check_name TEXT NOT NULL,
    evidence TEXT NOT NULL,
    origin_worker TEXT NOT NULL,
    relay TEXT,
    artifact TEXT,
    reassessment TEXT,
    created_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (plan_id, attempt_id, sequence),
    FOREIGN KEY (plan_id, attempt_id) REFERENCES attempts (plan_id, attempt_id) ON DELETE CASCADE
);""",
    """CREATE INDEX IF NOT EXISTS idx_checkpoints_plan_seq ON checkpoints (plan_id, sequence);""",
    # 14. holds
    """CREATE TABLE IF NOT EXISTS holds (
    hold_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (plan_id) REFERENCES plans (plan_id) ON DELETE CASCADE
);""",
    """CREATE INDEX IF NOT EXISTS idx_holds_plan_active ON holds (plan_id, active)
WHERE active = 1;""",
    """CREATE INDEX IF NOT EXISTS idx_holds_plan ON holds (plan_id);""",
    # 15. reviews
    """CREATE TABLE IF NOT EXISTS reviews (
    review_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    verdict TEXT NOT NULL,
    findings TEXT NOT NULL,
    evidence TEXT NOT NULL,
    artifact TEXT NOT NULL,
    verification_use_id TEXT,
    created_at TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (plan_id, attempt_id, step_id) REFERENCES attempts (plan_id, attempt_id, step_id) ON DELETE CASCADE
);""",
    """CREATE INDEX IF NOT EXISTS idx_reviews_plan_step_attempt ON reviews (plan_id, step_id, attempt_id);""",
    """CREATE INDEX IF NOT EXISTS idx_reviews_plan_attempt_step ON reviews (plan_id, attempt_id, step_id);""",
    # 16. result_versions
    """CREATE TABLE IF NOT EXISTS result_versions (
    plan_id TEXT NOT NULL,
    result_version TEXT NOT NULL,
    step_id TEXT NOT NULL,
    artifact_kind TEXT NOT NULL DEFAULT 'code',
    identity TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    digest TEXT,
    created_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (plan_id, result_version),
    UNIQUE (plan_id, result_version, step_id),
    FOREIGN KEY (plan_id, step_id) REFERENCES steps (plan_id, step_id) ON DELETE CASCADE
);""",
    """CREATE INDEX IF NOT EXISTS idx_result_versions_plan_step ON result_versions (plan_id, step_id, result_version);""",
    # 17. events
    """CREATE TABLE IF NOT EXISTS events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id TEXT,
    plan_revision INTEGER,
    kind TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    origin_worker TEXT,
    relay TEXT,
    published_at TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (plan_id) REFERENCES plans (plan_id) ON DELETE SET NULL
);""",
    """CREATE INDEX IF NOT EXISTS idx_events_plan ON events (plan_id);""",
    """CREATE INDEX IF NOT EXISTS idx_events_plan_kind_seq ON events (plan_id, kind, sequence);""",
    """CREATE INDEX IF NOT EXISTS idx_events_lifecycle ON events (plan_id, sequence, kind)
WHERE kind IN ('archive_plan', 'restore_plan');""",
    f"""CREATE INDEX IF NOT EXISTS idx_events_host_work_declared_producer ON events (({HOST_WORK_DECLARED_PRODUCER_EXPR}))
WHERE plan_id IS NULL AND plan_revision IS NULL AND kind = 'host_work_declared';""",
    # 18. requests
    """CREATE TABLE IF NOT EXISTS requests (
    request_id TEXT PRIMARY KEY,
    epoch TEXT NOT NULL,
    key TEXT NOT NULL,
    command_digest TEXT NOT NULL CHECK (length(command_digest) = 64),
    plan_id TEXT,
    response_payload TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT '',
    UNIQUE (epoch, key),
    FOREIGN KEY (plan_id) REFERENCES plans (plan_id) ON DELETE SET NULL
);""",
    """CREATE INDEX IF NOT EXISTS idx_requests_plan ON requests (plan_id);""",
    # 19. creation_ids
    """CREATE TABLE IF NOT EXISTS creation_ids (
    epoch TEXT NOT NULL,
    creation_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (epoch, creation_id),
    FOREIGN KEY (plan_id) REFERENCES plans (plan_id) ON DELETE CASCADE
);""",
    # 20. imports
    """CREATE TABLE IF NOT EXISTS imports (
    import_id TEXT PRIMARY KEY,
    host_id TEXT NOT NULL,
    source_directory_id TEXT NOT NULL,
    original_task_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT '',
    UNIQUE (host_id, source_directory_id, original_task_id),
    FOREIGN KEY (plan_id) REFERENCES plans (plan_id) ON DELETE CASCADE
);""",
    """CREATE INDEX IF NOT EXISTS idx_imports_plan ON imports (plan_id);""",
    """CREATE INDEX IF NOT EXISTS idx_imports_host_task ON imports (host_id, original_task_id);""",
)

SCHEMA_DDL: str = "\n\n".join(SCHEMA_STATEMENTS)

_NONUNIQUE_INDEX_RE = re.compile(r"^CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+([A-Za-z0-9_]+)\b")
NONUNIQUE_INDEX_STATEMENTS: tuple[tuple[str, str], ...] = tuple(
    (match.group(1), statement)
    for statement in SCHEMA_STATEMENTS
    if (match := _NONUNIQUE_INDEX_RE.match(statement)) is not None
)


def initialize_schema(connection: sqlite3.Connection) -> None:
    """Initialize all normative database tables, constraints, triggers, and indexes without breaking transactions."""
    for statement in SCHEMA_STATEMENTS:
        connection.execute(statement)


def ensure_indexes(connection: sqlite3.Connection) -> tuple[str, ...]:
    """Idempotently add missing non-unique indexes to an admitted v2 authority store without leaving partial state.

    When all indexes already exist, executes zero DDL statements. When indexes are missing, runs inside the
    caller's active transaction if present; otherwise wraps creation in an explicit transaction when in manual
    transaction mode (`isolation_level is None`) so a mid-upgrade failure rolls back cleanly. If `sqlite_stat1`
    already exists on an upgraded store, refreshes table statistics via `ANALYZE <table>` for each affected table
    so newly created indexes are immediately eligible alongside existing analyzed indexes.
    """
    existing = {
        row[0]
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
    }
    missing = tuple((name, statement) for name, statement in NONUNIQUE_INDEX_STATEMENTS if name not in existing)
    if not missing:
        return ()
    has_stat1 = (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_stat1'"
        ).fetchone()
        is not None
    )
    manage_tx = not connection.in_transaction and connection.isolation_level is None
    if manage_tx:
        connection.execute("BEGIN IMMEDIATE")
    try:
        for _, statement in missing:
            connection.execute(statement)
        if has_stat1:
            placeholders = ",".join("?" for _ in missing)
            affected_tables = [
                row[0]
                for row in connection.execute(
                    f"SELECT DISTINCT tbl_name FROM sqlite_master "
                    f"WHERE type = 'index' AND name IN ({placeholders}) ORDER BY tbl_name",
                    tuple(name for name, _ in missing),
                )
            ]
            for table in affected_tables:
                quoted = '"' + table.replace('"', '""') + '"'
                connection.execute(f"ANALYZE {quoted}")
        if manage_tx:
            connection.execute("COMMIT")
    except Exception:
        if manage_tx and connection.in_transaction:
            try:
                connection.execute("ROLLBACK")
            except Exception:
                pass
        raise
    return tuple(name for name, _ in missing)
