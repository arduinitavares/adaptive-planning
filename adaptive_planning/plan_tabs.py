"""Dashboard-only filtered index, independent of the unfiltered MCP and HTTP index."""
from __future__ import annotations

import hashlib
import sqlite3

from adaptive_planning import plans, schema
from adaptive_planning.store import store_is_held
from adaptive_planning.types import DomainError

TABS = ("open", "completed", "archived")

_PAUSED_SQL = schema.PLAN_TAB_PAUSED_EXPR.replace("payload", "p.payload")
_UNBLOCKED_SQL = schema.PLAN_TAB_UNBLOCKED_EXPR.replace("payload", "p.payload")


def _members(db: sqlite3.Connection):
    """Read only membership facts for all plans. Hydrate summaries for the current page only.

    The completion predicate mirrors plans._status_kernel, including all-retired
    plans and holds. The historical plans.status column is not authoritative.
    """
    store_held = store_is_held(db)
    rows = db.execute(f"""
        WITH last_action AS (
            SELECT plan_id, MAX(sequence) AS seq FROM events
            WHERE kind IN ('archive_plan', 'restore_plan') GROUP BY plan_id
        )
        SELECT p.rowid, p.plan_id, p.generation, p.ownership_version,
               {_PAUSED_SQL} AS paused,
               CASE WHEN e.kind = 'archive_plan' THEN 'archived'
                    WHEN NOT ?
                         AND {_UNBLOCKED_SQL} = 1
                         AND EXISTS (SELECT 1 FROM steps s WHERE s.plan_id = p.plan_id)
                         AND NOT EXISTS (
                             SELECT 1 FROM steps s
                             WHERE s.plan_id = p.plan_id AND s.state NOT IN ('complete', 'retired')
                         )
                         AND NOT EXISTS (
                             SELECT 1 FROM attempts a
                             WHERE a.plan_id = p.plan_id AND a.state IN ({plans._LIVE_SQL})
                         )
                         AND NOT EXISTS (
                             SELECT 1 FROM holds h
                             WHERE h.plan_id = p.plan_id AND h.active = 1
                         )
                         AND NOT EXISTS (
                             SELECT 1 FROM resource_uses u
                             WHERE u.plan_id = p.plan_id AND u.status != 'released'
                         )
                    THEN 'completed'
                    ELSE 'open' END
        FROM plans p
        LEFT JOIN last_action a ON p.plan_id = a.plan_id
        LEFT JOIN events e ON e.sequence = a.seq
    """, (store_held,)).fetchall()
    rows.sort(key=lambda r: r[0], reverse=True)
    for idx, row in enumerate(rows):
        if row[4] is None:
            # Row failed json_valid(payload): re-evaluate the exact base SQLite predicate
            # on this single row so error/value semantics match base identically.
            rows[idx] = db.execute(f"""
                SELECT p.rowid, p.plan_id, p.generation, p.ownership_version,
                       json_extract(p.payload, '$.draft.stop_reason') IS NOT NULL AS paused,
                       CASE WHEN ? = 'archived' THEN 'archived'
                            WHEN NOT ?
                                 AND json_extract(p.payload, '$.draft.stop_reason') IS NULL
                                 AND json_extract(p.payload, '$.draft.block_reason') IS NULL
                                 AND (
                                     json_type(p.payload, '$.draft.roadmap') IS NULL
                                     OR (json_type(p.payload, '$.draft.roadmap') = 'array'
                                         AND json_array_length(p.payload, '$.draft.roadmap') = 0)
                                 )
                                 AND EXISTS (SELECT 1 FROM steps s WHERE s.plan_id = p.plan_id)
                                 AND NOT EXISTS (
                                     SELECT 1 FROM steps s
                                     WHERE s.plan_id = p.plan_id AND s.state NOT IN ('complete', 'retired')
                                 )
                                 AND NOT EXISTS (
                                     SELECT 1 FROM attempts a
                                     WHERE a.plan_id = p.plan_id AND a.state IN ({plans._LIVE_SQL})
                                 )
                                 AND NOT EXISTS (
                                     SELECT 1 FROM holds h
                                     WHERE h.plan_id = p.plan_id AND h.active = 1
                                 )
                                 AND NOT EXISTS (
                                     SELECT 1 FROM resource_uses u
                                     WHERE u.plan_id = p.plan_id AND u.status != 'released'
                                 )
                            THEN 'completed'
                            ELSE 'open' END
                FROM plans p WHERE p.rowid = ?
            """, (row[5], store_held, row[0])).fetchone()
    return rows


def read_tab(db: sqlite3.Connection, tab: str, after: str | None, before: str | None, limit: int) -> dict:
    if tab not in TABS or type(limit) is not int or not 1 <= limit <= plans.PLAN_INDEX_MAX:
        raise DomainError("invalid", "Unknown plan tab or invalid page size")
    if after is not None and before is not None:
        raise DomainError("invalid", "Choose a single page direction")
    counts = dict.fromkeys(TABS, 0)
    rows = []
    for row in _members(db):
        counts[row[-1]] += 1
        if row[-1] == tab:
            rows.append(row)

    # Bind a cursor to the ordered membership, even if two plans switch
    # tabs at once. Ordinary activity and title edits keep the cursor valid.
    epoch = plans._installation_epoch(db)
    max_id = rows[0][0] if rows else 0
    fence = hashlib.sha256(plans.canonical_bytes([epoch, tab, [r[0] for r in rows]])).hexdigest()
    start, end = 0, limit
    if after is not None or before is not None:
        direction = "after" if after is not None else "before"
        cursor = plans._decode_plan_index_cursor(after if after is not None else before, direction)
        if (cursor["e"], cursor["c"], cursor["m"]) != (fence, len(rows), max_id):
            raise DomainError("conflict", "The plan list changed. Restart from the first page.")
        anchor = next((i for i, r in enumerate(rows) if r[0] == cursor["k"]), None)
        if anchor is None:
            raise DomainError("invalid", "Invalid page boundary")
        if after is not None:
            start, end = anchor + 1, anchor + 1 + limit
        else:
            start, end = max(0, anchor - limit), anchor
        if start >= min(end, len(rows)):
            raise DomainError("invalid", "Empty continuation")

    def boundary(direction, row):
        return plans._encode_plan_index_cursor(direction, fence, len(rows), max_id, row[0])

    page_rows = rows[start:end]
    summaries = plans._plan_summaries(db, [row[1] for row in page_rows])
    items = [
        dict(item, generation=generation, ownership_version=owner_version, paused=bool(paused))
        for item, (_, _, generation, owner_version, paused, _) in zip(summaries, page_rows)
    ]
    return {
        "tab": tab, "counts": counts, "plans": items, "epoch": epoch,
        "collection_fence": {"count": len(rows), "max_rowid": max_id},
        "store_sequence": plans._store_sequence(db),
        "previous_cursor": boundary("before", rows[start]) if start else None,
        "next_cursor": boundary("after", rows[end - 1]) if end < len(rows) else None,
    }
