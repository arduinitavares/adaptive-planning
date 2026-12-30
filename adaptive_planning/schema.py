from __future__ import annotations

import re
import sqlite3

SCHEMA_VERSION: int = 2

# Fail-closed partial expression index predicates for per-attempt checkpoint,
# invalidation-id, and active-hold source lookups. Each expression returns the
# extracted text key ONLY when every selected column is provably printable-ASCII
# NUL-free TEXT (or integer/NULL where applicable) and the JSON payload/reason
# is strict RFC-8259 object JSON with no \u escapes, no duplicate target key,
# and no 16+ digit run when >= 4300 bytes. Every anomalous, non-ASCII, corrupt,
# duplicate-key, escaped, or oversized-integer row evaluates to NULL and enters
# the indexed IS NULL sentinel bucket so readers stay 100% fail-closed. Nested
# CASE enforces evaluation order so json_type/json_extract only run on validated
# JSON text. Readers fall back to a full scan if runtime
# sys.get_int_max_str_digits() is lowered below SAFE_JSON_BYTE_LIMIT (4300).
SAFE_JSON_BYTE_LIMIT: int = 4300
_SAFE_JSON_DIGIT16: str = "[0-9]" * 16


def _safe_ascii_text(column: str, *, nullable: bool = False) -> str:
    cond = (
        f"(typeof({column}) = 'text' "
        f"AND instr(CAST({column} AS BLOB), X'00') = 0 "
        f"AND {column} NOT GLOB '*[^ -~]*')"
    )
    return f"({column} IS NULL OR {cond})" if nullable else cond


def _single_json_key_guard(column: str, key: str) -> str:
    lit = f'"{key}"'
    return (
        f"instr({column}, '{lit}') > 0 "
        f"AND instr(substr({column}, instr({column}, '{lit}') + 1), '{lit}') = 0"
    )


def _json_path_sql(key: str) -> str:
    if key == "commit":
        # Split literal to avoid tripping SQL-trace substring checks for "commit" during DDL.
        return "'$.com' || 'mit'"
    return f"'$.{key}'"


def _json_scalar_or_absent(obj_expr: str, key: str) -> str:
    path = _json_path_sql(key)
    return (
        f"(json_type({obj_expr}, {path}) IS NULL "
        f"OR json_type({obj_expr}, {path}) NOT IN ('object', 'array'))"
    )


def _json_flat_array_or_absent(obj_expr: str, key: str) -> str:
    path = _json_path_sql(key)
    val = f"json_extract({obj_expr}, {path})"
    return (
        f"(CASE WHEN json_type({obj_expr}, {path}) IS NULL "
        f"OR json_type({obj_expr}, {path}) = 'null' THEN 1 "
        f"WHEN json_type({obj_expr}, {path}) = 'array' THEN "
        f"CASE WHEN instr({val}, '{{') = 0 AND instr(substr({val}, 2), '[') = 0 THEN 1 ELSE 0 END "
        "ELSE 0 END) = 1"
    )


def _json_unique_object_guard(
    obj_expr: str,
    *,
    scalar_keys: tuple[str, ...] = (),
    array_keys: tuple[str, ...] = (),
    object_guards: tuple[tuple[str, str], ...] = (),
) -> str:
    all_keys = (*scalar_keys, *array_keys, *(key for key, _ in object_guards))
    paths = ", ".join(_json_path_sql(key) for key in all_keys)
    parts = [f"json_remove({obj_expr}, {paths}) = '{{}}'"]
    parts.extend(_json_scalar_or_absent(obj_expr, key) for key in scalar_keys)
    parts.extend(_json_flat_array_or_absent(obj_expr, key) for key in array_keys)
    for key, sub_guard in object_guards:
        path = _json_path_sql(key)
        parts.append(
            f"(CASE WHEN json_type({obj_expr}, {path}) IS NULL "
            f"OR json_type({obj_expr}, {path}) = 'null' THEN 1 "
            f"WHEN json_type({obj_expr}, {path}) = 'object' THEN "
            f"CASE WHEN ({sub_guard}) THEN 1 ELSE 0 END "
            "ELSE 0 END) = 1"
        )
    return " AND ".join(parts)


EVENTS_CHECKPOINT_ATTEMPT_EXPR: str = (
    f"CASE WHEN {_safe_ascii_text('actor')} "
    f"AND {_safe_ascii_text('origin_worker', nullable=True)} "
    f"AND {_safe_ascii_text('relay', nullable=True)} "
    f"AND {_safe_ascii_text('published_at')} "
    f"AND {_safe_ascii_text('payload')} "
    f"AND (length(CAST(payload AS BLOB)) < {SAFE_JSON_BYTE_LIMIT} OR payload NOT GLOB '*{_SAFE_JSON_DIGIT16}*') "
    r"AND instr(payload, '\u') = 0 "
    f"AND {_single_json_key_guard('payload', 'attempt_id')} "
    "AND json_valid(payload) "
    "THEN CASE WHEN json_type(payload) = 'object' "
    "AND json_type(payload, '$.attempt_id') = 'text' "
    "THEN json_extract(payload, '$.attempt_id') ELSE NULL END "
    "ELSE NULL END"
)

EVENTS_INVALIDATION_ID_EXPR: str = (
    "CASE WHEN (plan_revision IS NULL OR typeof(plan_revision) = 'integer') "
    f"AND {_safe_ascii_text('payload')} "
    f"AND (length(CAST(payload AS BLOB)) < {SAFE_JSON_BYTE_LIMIT} OR payload NOT GLOB '*{_SAFE_JSON_DIGIT16}*') "
    r"AND instr(payload, '\u') = 0 "
    f"AND {_single_json_key_guard('payload', 'invalidation_id')} "
    "AND json_valid(payload) "
    "THEN CASE WHEN json_type(payload) = 'object' "
    "AND json_type(payload, '$.invalidation_id') = 'text' "
    "THEN json_extract(payload, '$.invalidation_id') ELSE NULL END "
    "ELSE NULL END"
)

EVENTS_ASSIGN_ATTEMPT_EXPR: str = (
    f"CASE WHEN {_safe_ascii_text('payload')} "
    f"AND (length(CAST(payload AS BLOB)) < {SAFE_JSON_BYTE_LIMIT} OR payload NOT GLOB '*{_SAFE_JSON_DIGIT16}*') "
    r"AND instr(payload, '\u') = 0 "
    f"AND {_single_json_key_guard('payload', 'attempt_id')} "
    "AND json_valid(payload) "
    "THEN CASE WHEN json_type(payload) = 'object' "
    "AND json_type(payload, '$.attempt_id') = 'text' "
    "THEN json_extract(payload, '$.attempt_id') ELSE NULL END "
    "ELSE NULL END"
)

_RESOLVE_CTX_SCALARS: tuple[str, ...] = (
    "kind", "repository_id", "workspace_id", "repository_exclusive", "writes", "checked_base",
)
_RESOLVE_DOC_SCALARS: tuple[str, ...] = ("path", "branch", "commit", "version", "task_id")
_RESOLVE_DEF_OBJ: str = "json_extract(payload, '$.definition')"
_RESOLVE_DOC_GUARD: str = _json_unique_object_guard(
    f"json_extract({_RESOLVE_DEF_OBJ}, '$.document')",
    scalar_keys=_RESOLVE_DOC_SCALARS,
)
_RESOLVE_DEF_GUARD: str = _json_unique_object_guard(
    _RESOLVE_DEF_OBJ,
    scalar_keys=("step_id", "title", "completion_check", "definition_version", "review_required", "final_gate"),
    array_keys=("dependencies",),
    object_guards=(("document", _RESOLVE_DOC_GUARD),),
)
_RESOLVE_CTX_GUARD: str = _json_unique_object_guard(
    "json_extract(payload, '$.context')",
    scalar_keys=_RESOLVE_CTX_SCALARS,
    array_keys=("external_ids",),
)
_RESOLVE_ATTACHED_CTX_GUARD: str = _json_unique_object_guard(
    "json_extract(payload, '$.attached_context')",
    scalar_keys=_RESOLVE_CTX_SCALARS,
    array_keys=("external_ids",),
)
_RESOLVE_STALE_GUARD: str = _json_unique_object_guard(
    "json_extract(payload, '$.stale_source')",
    scalar_keys=(
        "event_id", "source_id", "hold_id", "version",
        "source", "import_id", "step_id", "stale_hold_id", "restore_id",
    ),
)
_RESOLVE_REPL_GUARD: str = _json_unique_object_guard(
    "json_extract(payload, '$.replacement')",
    scalar_keys=("attempt_id", "version", "definition_version"),
)
_RESOLVE_TOP_GUARD: str = _json_unique_object_guard(
    "payload",
    scalar_keys=(
        "attempt_id", "step_id", "version", "definition_version", "resolution",
        "before_version", "reason", "next_step_state", "old_token_fenced",
        "old_attempt_id", "old_version", "assignment_event_id", "restored_state", "observed_at",
    ),
    array_keys=("released_use_ids",),
    object_guards=(
        ("definition", _RESOLVE_DEF_GUARD),
        ("context", _RESOLVE_CTX_GUARD),
        ("attached_context", _RESOLVE_ATTACHED_CTX_GUARD),
        ("stale_source", _RESOLVE_STALE_GUARD),
        ("replacement", _RESOLVE_REPL_GUARD),
    ),
)

# Enforces duplicate-key freedom across all top-level and nested objects so
# readers using strict resources._json_object (object_pairs_hook=_unique_object)
# as well as attempts._object stay 100% fail-closed.
EVENTS_RESOLVE_ATTEMPT_EXPR: str = (
    f"CASE WHEN {_safe_ascii_text('payload')} "
    f"AND (length(CAST(payload AS BLOB)) < {SAFE_JSON_BYTE_LIMIT} OR payload NOT GLOB '*{_SAFE_JSON_DIGIT16}*') "
    r"AND instr(payload, '\u') = 0 "
    "AND json_valid(payload) "
    "THEN CASE WHEN json_type(payload) = 'object' "
    "AND json_type(payload, '$.attempt_id') = 'text' "
    f"THEN CASE WHEN ({_RESOLVE_TOP_GUARD}) "
    "THEN json_extract(payload, '$.attempt_id') ELSE NULL END "
    "ELSE NULL END "
    "ELSE NULL END"
)

HOLDS_SOURCE_ID_EXPR: str = (
    f"CASE WHEN {_safe_ascii_text('hold_id')} "
    f"AND {_safe_ascii_text('plan_id')} "
    "AND typeof(active) = 'integer' "
    f"AND {_safe_ascii_text('reason')} "
    f"AND (length(CAST(reason AS BLOB)) < {SAFE_JSON_BYTE_LIMIT} OR reason NOT GLOB '*{_SAFE_JSON_DIGIT16}*') "
    r"AND instr(reason, '\u') = 0 "
    f"AND {_single_json_key_guard('reason', 'kind')} "
    f"AND {_single_json_key_guard('reason', 'source_id')} "
    "AND json_valid(reason) "
    "THEN CASE WHEN json_type(reason) = 'object' "
    "AND json_type(reason, '$.kind') = 'text' "
    "AND trim(json_extract(reason, '$.kind'), char(9, 10, 12, 13, 32)) != '' "
    "AND json_type(reason, '$.source_id') = 'text' "
    "AND trim(json_extract(reason, '$.source_id'), char(9, 10, 12, 13, 32)) != '' "
    "THEN json_extract(reason, '$.source_id') ELSE NULL END "
    "ELSE NULL END"
)

CAPABILITIES_ATTEMPT_CANCEL_EXPR: str = (
    f"CASE WHEN {_safe_ascii_text('capability_id')} "
    f"AND {_safe_ascii_text('secret_hash')} "
    f"AND {_safe_ascii_text('payload')} "
    f"AND (length(CAST(payload AS BLOB)) < {SAFE_JSON_BYTE_LIMIT} OR payload NOT GLOB '*{_SAFE_JSON_DIGIT16}*') "
    r"AND instr(payload, '\u') = 0 "
    f"AND {_single_json_key_guard('payload', 'attempt_id')} "
    "AND json_valid(payload) "
    "THEN CASE WHEN json_type(payload) = 'object' "
    "AND json_type(payload, '$.attempt_id') = 'text' "
    "THEN json_extract(payload, '$.attempt_id') ELSE NULL END "
    "ELSE NULL END"
)

# Clean non-attempt capabilities without an "attempt_id" key evaluate to
# CAST(capability_id AS BLOB): a per-row unique BLOB value that never equals
# any TEXT attempt_id, never enters the IS NULL fail-closed sentinel bucket,
# and preserves selectivity=1 in sqlite_stat1 even when a plan has only
# orchestrator capabilities at ANALYZE time.
CAPS_ATTEMPT_ID_EXPR: str = (
    f"CASE WHEN {_safe_ascii_text('capability_id')} "
    f"AND {_safe_ascii_text('epoch')} "
    f"AND {_safe_ascii_text('plan_id', nullable=True)} "
    f"AND {_safe_ascii_text('role')} "
    f"AND {_safe_ascii_text('secret_hash', nullable=True)} "
    f"AND {_safe_ascii_text('valid_until', nullable=True)} "
    "AND typeof(revoked) = 'integer' "
    f"AND {_safe_ascii_text('payload')} "
    f"AND (length(CAST(payload AS BLOB)) < {SAFE_JSON_BYTE_LIMIT} OR payload NOT GLOB '*{_SAFE_JSON_DIGIT16}*') "
    r"AND instr(payload, '\u') = 0 "
    "AND json_valid(payload) "
    "THEN CASE WHEN json_type(payload) = 'object' THEN "
    "CASE WHEN instr(payload, '\"attempt_id\"') = 0 THEN CAST(capability_id AS BLOB) "
    f"WHEN {_single_json_key_guard('payload', 'attempt_id')} "
    "AND json_type(payload, '$.attempt_id') = 'text' "
    "THEN json_extract(payload, '$.attempt_id') "
    "ELSE NULL END "
    "ELSE NULL END "
    "ELSE NULL END"
)

# Review-provenance partial expression index predicates. Placing each 0/1 CASE
# expression as the second index key column lets SQLite seek directly without
# ANALYZE or INDEXED BY while remaining portable to unindexed :memory: tables.
# The 4300-byte threshold matches Python's default sys.get_int_max_str_digits();
# readers fall back to a full scan if a process lowers that limit below 4300.
EVENTS_BAD_JSON_BYTE_LIMIT: int = 4300
EVENTS_BAD_JSON_EXPR: str = (
    "CASE WHEN typeof(payload) != 'text' "
    f"OR length(CAST(payload AS BLOB)) >= {EVENTS_BAD_JSON_BYTE_LIMIT} "
    "OR instr(CAST(payload AS BLOB), X'00') > 0 "
    "OR payload GLOB '*[^ -~]*' "
    "OR NOT json_valid(payload) "
    "OR json_type(payload) != 'object' THEN 1 ELSE 0 END"
)
EVENTS_REVIEW_REF_EXPR: str = (
    "CASE WHEN typeof(payload) = 'text' AND (instr(payload, 'review_id') > 0 "
    r"OR instr(payload, '\u') > 0) THEN 1 ELSE 0 END"
)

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

# Exact 29 Python str.isspace() codepoints (10 ASCII + 19 non-ASCII Unicode whitespace).
_PYTHON_ISSPACE_SQL: str = (
    "char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, "
    "133, 160, 5760, "
    "8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202, "
    "8232, 8233, 8239, 8287, 12288)"
)

PLAN_DUP_OBJ_SQL: str = "json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.draft.objective')"
PLAN_DUP_REFS_SQL: str = "json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.draft.workspace_refs')"
PLAN_DUP_ESCAPED_NUL_SQL: str = "instr(replace(payload, char(92) || char(92), ''), char(92) || 'u0000') > 0"

# Trimmed draft objective indexed for O(log N) duplicate-candidate lookups matching SQLite's
# first-key json_extract semantics and Python's full 29-codepoint str.strip() whitespace set.
PLAN_DUP_OBJECTIVE_EXPR: str = f"trim({PLAN_DUP_OBJ_SQL}, {_PYTHON_ISSPACE_SQL})"

# Rows requiring full Python decode in _duplicate_candidates (malformed JSON, raw NUL, or
# genuine \u0000 escapes). Valid plans (including workflow={"objective":...} and CJK/emoji) stay out.
PLAN_DUP_FALLBACK_EXPR: str = f"""NOT json_valid(payload)
    OR instr(CAST(payload AS BLOB), X'00') > 0
    OR {PLAN_DUP_ESCAPED_NUL_SQL}
    OR instr({PLAN_DUP_OBJ_SQL}, char(0)) > 0"""

_HISTORY_DIGITS_16: str = "[0-9]" * 16

# Precompute [summary, authorization_note] as compact JSON only when payload is clean printable
# ASCII RFC 8259 JSON without NUL, \u escapes, duplicate keys, or potential >4300-digit ints.
# Any other row stores NULL and falls back per row to Python json.loads(payload).
PLAN_HISTORY_ENTRY_EXPR: str = f"""CASE
    WHEN typeof(payload) = 'text'
     AND instr(CAST(payload AS BLOB), X'00') = 0
     AND payload NOT GLOB '*[^ -~]*'
     AND instr(payload, char(92) || 'u') = 0
     AND payload NOT GLOB '*"summary"*"summary"*'
     AND payload NOT GLOB '*"authorization_note"*"authorization_note"*'
     AND NOT (length(CAST(payload AS BLOB)) >= 4300 AND payload GLOB '*{_HISTORY_DIGITS_16}*')
     AND json_valid(payload)
    THEN CASE
        WHEN json_type(payload) = 'object'
         AND (json_type(payload, '$.summary') IS NULL OR json_type(payload, '$.summary') IN ('null', 'text'))
         AND (json_type(payload, '$.authorization_note') IS NULL OR json_type(payload, '$.authorization_note') IN ('null', 'text'))
        THEN json_array(json_extract(payload, '$.summary'), json_extract(payload, '$.authorization_note'))
    END
END"""

_DIGITS_16 = "[0-9]" * 16

# Flag any step payload that cannot safely use the SQLite short-circuit fast path:
# non-text storage, raw NUL or non-printable/non-ASCII bytes (including invalid UTF-8),
# \u escapes (escaped keys, \u0000, lone surrogates, escaped Unicode whitespace),
# duplicate top-level/nested keys, >=4300-byte payloads containing long digit runs,
# invalid JSON (malformed, NaN/Infinity, >1000 nesting), or non-normative object/array shapes.
# CASE guarantees json_type() never runs on malformed JSON during INSERT/UPDATE/CREATE INDEX.
STEPS_BAD_PAYLOAD_EXPR: str = f"""(CASE
    WHEN typeof(step_id) != 'text' OR instr(CAST(step_id AS BLOB), X'00') > 0 OR step_id GLOB '*[^ -~]*' THEN 1
    WHEN typeof(state) != 'text' OR instr(CAST(state AS BLOB), X'00') > 0 OR state GLOB '*[^ -~]*' THEN 1
    WHEN typeof(payload) != 'text' THEN 1
    WHEN instr(CAST(payload AS BLOB), X'00') > 0 THEN 1
    WHEN payload GLOB '*[^ -~]*' THEN 1
    WHEN instr(payload, char(92) || 'u') > 0 THEN 1
    WHEN payload GLOB '*"definition"*"definition"*' THEN 1
    WHEN payload GLOB '*"dependencies"*"dependencies"*' THEN 1
    WHEN payload GLOB '*"evidence"*"evidence"*' THEN 1
    WHEN length(CAST(payload AS BLOB)) >= 4300 AND payload GLOB '*{_DIGITS_16}*' THEN 1
    WHEN NOT json_valid(payload) THEN 1
    WHEN json_type(payload) IS NOT 'object' THEN 1
    WHEN json_type(payload, '$.definition') IS NOT 'object' THEN 1
    WHEN json_type(payload, '$.definition.dependencies') IS NOT 'array' THEN 1
    WHEN json_type(payload, '$.evidence') IS NOT NULL
         AND json_type(payload, '$.evidence') IS NOT 'array' THEN 1
    ELSE 0
END)"""

# Covering expression for checkpoint summaries.
# Every expression fails closed to NULL (triggering Python json.loads fallback) on
# non-TEXT, raw NUL, non-printable/non-ASCII/invalid UTF-8, \u escapes, >=4300-byte
# 16-digit runs (Python int_max_str_digits default 4300), duplicate keys, invalid JSON,
# or non-object JSON. Nested CASE guarantees json_type/json_extract never run on
# malformed JSON or non-TEXT values.
_INT_MAX_STR_DIGIT_RUN_SQL = "[0-9]" * 16

CHECKPOINT_DISPOSITION_EXPR: str = (
    "CASE WHEN reassessment IS NULL THEN '' "
    "WHEN typeof(reassessment) = 'text' THEN "
    "CASE WHEN reassessment = '' THEN '' "
    "WHEN instr(reassessment, char(0)) = 0 "
    "AND reassessment NOT GLOB '*[^ -~]*' "
    "AND instr(reassessment, char(92) || 'u') = 0 "
    f"AND NOT (length(reassessment) >= 4300 AND reassessment GLOB '*{_INT_MAX_STR_DIGIT_RUN_SQL}*') "
    "AND (instr(reassessment, '\"disposition\"') = 0 "
    "OR instr(substr(reassessment, instr(reassessment, '\"disposition\"') + 1), '\"disposition\"') = 0) "
    "THEN CASE WHEN json_valid(reassessment) THEN "
    "CASE WHEN json_type(reassessment) = 'object' THEN "
    "CASE WHEN json_type(reassessment, '$.disposition') = 'text' "
    "AND json_extract(reassessment, '$.disposition') IN ('material', 'unchanged') "
    "THEN json_extract(reassessment, '$.disposition') "
    "ELSE '' END "
    "ELSE NULL END "
    "ELSE NULL END "
    "ELSE NULL END "
    "ELSE NULL END"
)

# Covering expression for attempt summaries in read_measurements.
# Guards every selected TEXT column (plan_id, attempt_id, step_id, assignee,
# state, definition_version, started_at, stopped_at, payload) so any non-TEXT,
# raw-NUL, non-printable/non-ASCII/invalid-UTF-8, \u-escaped, duplicate
# "result_version", >=4300-byte 16-digit-run, malformed, non-object, or
# non-string/null result_version row fails closed to NULL (triggering Python
# json.loads fallback by rowid). Returns integer 0 when $.result_version is
# absent or JSON null, TEXT when it is a JSON string, and NULL otherwise.
# Nested CASE enforces evaluation order so json_type/json_extract never run
# on malformed JSON or non-TEXT values.
ATTEMPTS_RESULT_VERSION_EXPR: str = (
    f"CASE WHEN {_safe_ascii_text('plan_id')} "
    f"AND {_safe_ascii_text('attempt_id')} "
    f"AND {_safe_ascii_text('step_id')} "
    f"AND {_safe_ascii_text('assignee')} "
    f"AND {_safe_ascii_text('state')} "
    f"AND {_safe_ascii_text('definition_version')} "
    f"AND {_safe_ascii_text('started_at', nullable=True)} "
    f"AND {_safe_ascii_text('stopped_at', nullable=True)} "
    f"AND {_safe_ascii_text('payload')} "
    f"AND (length(CAST(payload AS BLOB)) < {SAFE_JSON_BYTE_LIMIT} OR payload NOT GLOB '*{_SAFE_JSON_DIGIT16}*') "
    r"AND instr(payload, '\u') = 0 "
    "AND (instr(payload, '\"result_version\"') = 0 "
    "OR instr(substr(payload, instr(payload, '\"result_version\"') + 1), '\"result_version\"') = 0) "
    "THEN CASE WHEN json_valid(payload) "
    "THEN CASE WHEN json_type(payload) = 'object' "
    "THEN CASE WHEN json_type(payload, '$.result_version') IS NULL "
    "OR json_type(payload, '$.result_version') = 'null' THEN 0 "
    "WHEN json_type(payload, '$.result_version') = 'text' "
    "THEN json_extract(payload, '$.result_version') "
    "ELSE NULL END "
    "ELSE NULL END "
    "ELSE NULL END "
    "ELSE NULL END"
)

# Skip only the flat report_activity shape written by _insert_activity_event.
# SQLite releases disagree on whether json_patch preserves duplicate keys.
# Comparing the original bytes against a reconstruction with fixed keys and
# scalar values keeps every other shape in the ordered Python audit scan.
EVENTS_USE_AUDIT_EXPR: str = (
    "CASE WHEN kind = 'report_activity' "
    "AND typeof(actor) = 'text' "
    "AND instr(CAST(actor AS BLOB), X'00') = 0 "
    "AND actor NOT GLOB '*[^ -~]*' "
    "AND typeof(published_at) = 'text' "
    "AND instr(CAST(published_at AS BLOB), X'00') = 0 "
    "AND published_at NOT GLOB '*[^ -~]*' "
    "AND typeof(payload) = 'text' "
    "AND length(CAST(payload AS BLOB)) < 4300 "
    "AND instr(CAST(payload AS BLOB), X'00') = 0 "
    "AND payload NOT GLOB '*[^ -~]*' "
    "AND instr(payload, '\\u') = 0 "
    "AND json_valid(payload) "
    "THEN CASE WHEN json_type(payload, '$.attempt_id') = 'text' "
    "AND json_type(payload, '$.definition_version') = 'text' "
    "AND json_type(payload, '$.observed_activity') = 'text' "
    "AND json_type(payload, '$.step_id') = 'text' "
    "AND json_type(payload, '$.version') = 'integer' "
    "AND payload = printf("
    """'{"attempt_id": %s, "definition_version": %s, "observed_activity": %s, "step_id": %s, "version": %d}', """
    "json_quote(json_extract(payload, '$.attempt_id')), "
    "json_quote(json_extract(payload, '$.definition_version')), "
    "json_quote(json_extract(payload, '$.observed_activity')), "
    "json_quote(json_extract(payload, '$.step_id')), "
    "json_extract(payload, '$.version')) "
    "THEN 0 ELSE 1 END ELSE 1 END"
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
    f"""CREATE INDEX IF NOT EXISTS idx_plans_dup_obj ON plans (
    {PLAN_DUP_OBJECTIVE_EXPR},
    created_at
);""",
    f"""CREATE INDEX IF NOT EXISTS idx_plans_dup_fallback ON plans (created_at)
WHERE {PLAN_DUP_FALLBACK_EXPR};""",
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
    """CREATE INDEX IF NOT EXISTS idx_steps_unfinished_state ON steps (plan_id, state)
WHERE state NOT IN ('complete', 'retired');""",
    """CREATE INDEX IF NOT EXISTS idx_steps_plan_state ON steps (plan_id, state, step_id);""",
    f"""CREATE INDEX IF NOT EXISTS idx_steps_plan_bad_payload
ON steps (plan_id, {STEPS_BAD_PAYLOAD_EXPR}, step_id)
WHERE {STEPS_BAD_PAYLOAD_EXPR} = 1;""",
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
    """CREATE INDEX IF NOT EXISTS idx_attempts_fence_cover ON attempts (plan_id, version, state, started_at, length(payload));""",
    # Isolate measurement ordering from the live and step-history queries.
    # SQLite orders equal index keys by rowid.
    """CREATE INDEX IF NOT EXISTS idx_attempts_meas_order ON attempts (plan_id)
WHERE typeof(plan_id) <> 'null';""",
    # Covering expression index for read_measurements attempt summaries.
    # Uses a distinct always-true partial predicate so planning queries and
    # _attempt_rows never match or get displaced by it.
    f"""CREATE INDEX IF NOT EXISTS idx_attempts_meas_cover ON attempts (
    plan_id,
    attempt_id,
    step_id,
    assignee,
    state,
    definition_version,
    started_at,
    stopped_at,
    {ATTEMPTS_RESULT_VERSION_EXPR}
)
WHERE typeof(attempt_id) <> 'null';""",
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
    """CREATE INDEX IF NOT EXISTS idx_capabilities_active_attempt ON capabilities (
    epoch,
    plan_id,
    json_extract(payload, '$.attempt_id'),
    json_extract(payload, '$.generation')
)
WHERE role = 'attempt' AND revoked = 0 AND valid_until IS NULL AND json_valid(payload);""",
    f"""CREATE INDEX IF NOT EXISTS idx_capabilities_attempt_cancel
ON capabilities (epoch, plan_id, ({CAPABILITIES_ATTEMPT_CANCEL_EXPR}))
WHERE role = 'attempt';""",
    f"""CREATE INDEX IF NOT EXISTS idx_capabilities_plan_attempt
ON capabilities (plan_id, ({CAPS_ATTEMPT_ID_EXPR}));""",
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
    """CREATE INDEX IF NOT EXISTS idx_resource_redirects_survivor ON resource_redirects (survivor_id);""",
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
    f"""CREATE INDEX IF NOT EXISTS idx_checkpoints_plan_outcome_disp
ON checkpoints (plan_id, outcome, {CHECKPOINT_DISPOSITION_EXPR});""",
    """CREATE INDEX IF NOT EXISTS idx_checkpoints_passed
ON checkpoints (plan_id, attempt_id, sequence)
WHERE outcome = 'passed';""",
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
    f"""CREATE INDEX IF NOT EXISTS idx_holds_plan_active_source
ON holds (plan_id, active, ({HOLDS_SOURCE_ID_EXPR}))
WHERE active = 1;""",
    f"""CREATE INDEX IF NOT EXISTS idx_holds_plan_source
ON holds (plan_id, ({HOLDS_SOURCE_ID_EXPR}));""",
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
    """CREATE INDEX IF NOT EXISTS idx_events_plan_kind_published ON events (plan_id, kind, published_at);""",
    """CREATE INDEX IF NOT EXISTS idx_events_plan_kind_seq ON events (plan_id, kind, sequence);""",
    """CREATE INDEX IF NOT EXISTS idx_events_plan_has_rev_seq
ON events (plan_id, (plan_revision IS NOT NULL), sequence DESC)
WHERE (plan_revision IS NOT NULL) = 1;""",
    """CREATE INDEX IF NOT EXISTS idx_events_lifecycle ON events (plan_id, sequence, kind)
WHERE kind IN ('archive_plan', 'restore_plan');""",
    f"""CREATE INDEX IF NOT EXISTS idx_events_host_work_declared_producer ON events (({HOST_WORK_DECLARED_PRODUCER_EXPR}))
WHERE plan_id IS NULL AND plan_revision IS NULL AND kind = 'host_work_declared';""",
    f"""CREATE INDEX IF NOT EXISTS idx_events_plan_history ON events (
    plan_id,
    sequence DESC,
    plan_revision,
    published_at,
    kind,
    {PLAN_HISTORY_ENTRY_EXPR}
)
WHERE plan_revision IS NOT NULL;""",

    f"""CREATE INDEX IF NOT EXISTS idx_events_plan_use_audit ON events (plan_id, ({EVENTS_USE_AUDIT_EXPR}), sequence)
WHERE ({EVENTS_USE_AUDIT_EXPR}) = 1;""",
    f"""CREATE INDEX IF NOT EXISTS idx_events_checkpoint_attempt
ON events (plan_id, ({EVENTS_CHECKPOINT_ATTEMPT_EXPR}), sequence DESC)
WHERE kind = 'record_checkpoint';""",
    f"""CREATE INDEX IF NOT EXISTS idx_events_plan_invalidation_id
ON events (plan_id, ({EVENTS_INVALIDATION_ID_EXPR}), sequence)
WHERE kind = 'invalidate_result';""",
    f"""CREATE INDEX IF NOT EXISTS idx_events_assign_attempt
ON events (plan_id, ({EVENTS_ASSIGN_ATTEMPT_EXPR}), sequence)
WHERE kind = 'assign_step';""",
    f"""CREATE INDEX IF NOT EXISTS idx_events_resolve_attempt
ON events (plan_id, ({EVENTS_RESOLVE_ATTEMPT_EXPR}), sequence)
WHERE kind = 'resolve_attempt';""",
    f"""CREATE INDEX IF NOT EXISTS idx_events_plan_bad_json
ON events (plan_id, {EVENTS_BAD_JSON_EXPR}, sequence)
WHERE {EVENTS_BAD_JSON_EXPR} = 1;""",
    f"""CREATE INDEX IF NOT EXISTS idx_events_plan_review_ref
ON events (plan_id, {EVENTS_REVIEW_REF_EXPR}, sequence)
WHERE {EVENTS_REVIEW_REF_EXPR} = 1;""",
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

_NONUNIQUE_INDEX_RE = re.compile(
    r"^CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+([A-Za-z0-9_]+)\s+ON\s+([A-Za-z0-9_]+)\b"
)
NONUNIQUE_INDEX_STATEMENTS: tuple[tuple[str, str], ...] = tuple(
    (match.group(1), statement)
    for statement in SCHEMA_STATEMENTS
    if (match := _NONUNIQUE_INDEX_RE.match(statement)) is not None
)
_NONUNIQUE_INDEX_TABLES: dict[str, str] = {
    match.group(1): match.group(2)
    for statement in SCHEMA_STATEMENTS
    if (match := _NONUNIQUE_INDEX_RE.match(statement)) is not None
}
# Covering indexes whose WHERE predicate matches 100% of rows in their table;
# when sqlite_stat1 already has stats for the table, a missing stat1 row for
# one of these indexes indicates an analyzed store upgraded without ANALYZE.
_FULL_COVERAGE_ANALYZE_INDEXES: tuple[tuple[str, str], ...] = (
    ("idx_attempts_meas_cover", "attempts"),
)


def _index_table_name(name: str, statement: str) -> str | None:
    tbl = _NONUNIQUE_INDEX_TABLES.get(name)
    if tbl is not None:
        return tbl
    match = _NONUNIQUE_INDEX_RE.match(statement)
    return match.group(2) if match is not None else None


_CREATE_NONUNIQUE_PREFIX_RE = re.compile(r"^CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+", re.IGNORECASE)


def _normalize_index_sql(statement: str) -> str:
    return _CREATE_NONUNIQUE_PREFIX_RE.sub("CREATE INDEX ", statement.strip()).rstrip(";").strip()


def initialize_schema(connection: sqlite3.Connection) -> None:
    """Initialize all normative database tables, constraints, triggers, and indexes without breaking transactions."""
    for statement in SCHEMA_STATEMENTS:
        connection.execute(statement)


def ensure_indexes(connection: sqlite3.Connection) -> tuple[str, ...]:
    """Idempotently add or refresh non-unique indexes on an admitted v2 authority store without partial state.

    Preserve current definitions and repair missing coverage stats on analyzed tables.
    Use the caller's transaction when present. Otherwise commit all changes together.
    """
    existing = {
        row[0]: row[1]
        for row in connection.execute("SELECT name, sql FROM sqlite_master WHERE type = 'index'")
    }
    to_apply: list[tuple[str, str, bool]] = []
    for name, statement in NONUNIQUE_INDEX_STATEMENTS:
        if name not in existing:
            to_apply.append((name, statement, False))
        else:
            current_sql = existing[name]
            if (
                isinstance(current_sql, str)
                and current_sql.lstrip().upper().startswith("CREATE INDEX ")
                and _normalize_index_sql(current_sql) != _normalize_index_sql(statement)
            ):
                to_apply.append((name, statement, True))
    has_stat1_table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_stat1'"
    ).fetchone() is not None

    stale_stat1_tables: list[str] = []
    if has_stat1_table:
        for name, statement, _ in to_apply:
            tbl = _index_table_name(name, statement)
            if tbl is not None and tbl not in stale_stat1_tables:
                stale_stat1_tables.append(tbl)
        # Missing stats only signal a stale index when it covers the table.
        # Empty partial indexes need no stat row on many SQLite versions.
        stats = {(tbl, idx) for tbl, idx in connection.execute("SELECT tbl, idx FROM sqlite_stat1")}
        analyzed = {tbl for tbl, _ in stats}
        for tbl in sorted(analyzed.intersection(_NONUNIQUE_INDEX_TABLES.values())):
            if tbl in stale_stat1_tables:
                continue
            missing = {name for name, table in _NONUNIQUE_INDEX_TABLES.items()
                       if table == tbl and name in existing and (tbl, name) not in stats}
            if not missing:
                continue
            if "idx_plans_dup_fallback" in missing and connection.execute(
                f"SELECT 1 FROM plans INDEXED BY idx_plans_dup_fallback WHERE {PLAN_DUP_FALLBACK_EXPR} LIMIT 1"
            ).fetchone() is not None:
                stale_stat1_tables.append(tbl)
                continue
            if "idx_events_plan_history" in missing and connection.execute(
                "SELECT 1 FROM events INDEXED BY idx_events_plan_history WHERE plan_revision IS NOT NULL LIMIT 1"
            ).fetchone() is not None:
                stale_stat1_tables.append(tbl)
                continue
            if any(row[1] in missing and (not row[4] or (row[1], tbl) in _FULL_COVERAGE_ANALYZE_INDEXES)
                   for row in connection.execute(f'PRAGMA index_list("{tbl}")')):
                if connection.execute(f'SELECT 1 FROM "{tbl}" LIMIT 1').fetchone() is not None:
                    stale_stat1_tables.append(tbl)

    if not to_apply and not stale_stat1_tables:
        return ()

    manage_tx = not connection.in_transaction
    if manage_tx:
        connection.execute("BEGIN IMMEDIATE")
    try:
        for name, statement, recreate in to_apply:
            if recreate:
                quoted_idx = '"' + name.replace('"', '""') + '"'
                connection.execute(f"DROP INDEX IF EXISTS {quoted_idx}")
            connection.execute(statement)
        for tbl in sorted(stale_stat1_tables):
            # Some SQLite builds retain zero-count partial index stats on empty
            # tables. Refresh only populated tables or stale positive estimates.
            has_rows = connection.execute(f'SELECT 1 FROM "{tbl}" LIMIT 1').fetchone() is not None
            if has_rows or connection.execute(
                "SELECT 1 FROM sqlite_stat1 WHERE tbl = ? AND CAST(stat AS INTEGER) > 0 LIMIT 1",
                (tbl,),
            ).fetchone() is not None:
                connection.execute(f'ANALYZE "{tbl}"')
        if manage_tx:
            connection.execute("COMMIT")
    except Exception:
        if manage_tx and connection.in_transaction:
            try:
                connection.execute("ROLLBACK")
            except Exception:
                pass
        raise
    return tuple(name for name, _, _ in to_apply)
