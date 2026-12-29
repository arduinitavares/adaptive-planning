"""Read-only measurements derived from already committed planning evidence."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from functools import lru_cache
import json
import sqlite3
import sys
from typing import Any

from adaptive_planning import plans, schema
from adaptive_planning.measurements import timestamp
from adaptive_planning.types import DomainError

_LIVE_STATES = frozenset(plans.LIVE_ATTEMPT_STATES)
_EVENT_CHUNK = 500
_ATTEMPT_SCAN_CHUNK = 256
_ATTEMPT_PAYLOAD_CHUNK = 16
_PROOF_PLAN_CHUNK = 10
_INDEX_INT_STR_DIGITS_FLOOR = 4300
_ARTIFACT_KEYS = frozenset({"kind", "identity", "version", "digest", "summary"})
_ARTIFACT_KINDS = frozenset({"code", "document", "data", "observation"})
_EVIDENCE_KEYS = frozenset({"summary", "artifact", "workspace_id", "check", "result", "limitations", "blockers"})
_REVIEW_BASIS = (
    "Exact accepted artifact and checkpoint with a distinct recorded reviewer; "
    "model family and team independence are not established by these records."
)
_TIME_BASIS = "Calendar elapsed spans, including pauses; not active work or person time."


@lru_cache(maxsize=4096)
def _cached_timestamp(value: str) -> datetime:
    return timestamp(value)


def _span(start, end):
    if not start or not end:
        return None
    t_end = _cached_timestamp(end) if type(end) is str else timestamp(end)
    t_start = _cached_timestamp(start) if type(start) is str else timestamp(start)
    if t_end <= t_start:
        return 0
    return (t_end - t_start).total_seconds()


def _nonblank(value: Any) -> bool:
    return type(value) is str and bool(value.strip())


def _validate_artifact_dict(val: Any) -> dict[str, Any]:
    if type(val) is not dict or len(val) != 5 or val.keys() != _ARTIFACT_KEYS:
        raise DomainError("invalid", "Accepted output requires a complete artifact reference")
    kind = val["kind"]
    ident = val["identity"]
    ver = val["version"]
    dig = val["digest"]
    summ = val["summary"]
    if (kind not in _ARTIFACT_KINDS
            or type(ident) is not str or not ident.strip()
            or type(ver) is not str or not ver.strip()
            or type(summ) is not str or not summ.strip()
            or (dig is not None and (type(dig) is not str or not dig.strip()))):
        raise DomainError("invalid", "Accepted output requires a complete artifact reference")
    return val


def _is_valid_passing_evidence(items: Any, artifact: dict[str, Any]) -> bool:
    if type(items) is not list or not items:
        return False
    has_artifact = False
    for item in items:
        if type(item) is not dict or len(item) != 7 or item.keys() != _EVIDENCE_KEYS:
            return False
        summ = item["summary"]
        check = item["check"]
        ws_id = item["workspace_id"]
        lims = item["limitations"]
        blks = item["blockers"]
        if (type(summ) is not str or not summ.strip()
                or type(check) is not str or not check.strip()
                or item["result"] != "passed"
                or (ws_id is not None and type(ws_id) is not str)
                or type(lims) is not list or any(type(x) is not str for x in lims)
                or type(blks) is not list or blks):
            return False
        art = item["artifact"]
        if art is not None:
            if type(art) is not dict or art != artifact:
                return False
            has_artifact = True
    return has_artifact


def _in_clause(count: int) -> str:
    return ",".join("?" * count)


def _can_use_json_index_expr() -> bool:
    limit = sys.get_int_max_str_digits()
    return limit == 0 or limit >= _INDEX_INT_STR_DIGITS_FLOOR


def _attempt_rows(db: sqlite3.Connection, plan_ids: list[str]) -> sqlite3.Cursor:
    # The partial index supplies rowid order within each plan without sorting
    # payloads. Old snapshots can still use the same query without the index.
    return db.execute(
        "SELECT plan_id,attempt_id,step_id,assignee,state,definition_version,started_at,stopped_at,payload "
        f"FROM attempts WHERE plan_id IN ({_in_clause(len(plan_ids))}) AND typeof(plan_id) <> 'null' "
        "ORDER BY plan_id, rowid",
        plan_ids,
    )


def _has_attempt_cover_index(db: sqlite3.Connection) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_attempts_meas_cover'"
    ).fetchone() is not None


def _iter_attempt_payloads(db: sqlite3.Connection, rowids: list[int]) -> Iterator[Any]:
    """Yield raw attempt payloads in caller rowid order, retaining at most one small chunk."""
    for idx in range(0, len(rowids), _ATTEMPT_PAYLOAD_CHUNK):
        chunk = rowids[idx:idx + _ATTEMPT_PAYLOAD_CHUNK]
        payloads = dict(db.execute(
            "SELECT rowid,payload FROM attempts WHERE rowid IN (SELECT value FROM json_each(?))",
            (json.dumps(chunk),),
        ))
        for rid in chunk:
            yield payloads.pop(rid)


def _is_utf8_decode_error(exc: sqlite3.OperationalError) -> bool:
    """Return True only for Python sqlite3 column UTF-8 decode errors, never real SQLite engine errors."""
    code = getattr(exc, "sqlite_errorcode", None)
    return not code and "UTF-8" in str(exc)


def _load_attempt_summary_base(
    db: sqlite3.Connection,
    plan_ids: list[str],
    rv_created: dict[tuple[str, str], str],
    complete_step_raw: dict[tuple[str, str], str],
) -> tuple[
    dict[tuple[str, str], tuple[Any, Any]],
    dict[str, int],
    dict[str, list[float]],
    set[tuple[str, str]],
    dict[tuple[str, str], list[tuple[Any, ...]]],
]:
    """Exact insertion-order (plan_id, rowid) fallback scan used on old/fallback/error paths."""
    latest_attempt: dict[tuple[str, str], tuple[Any, Any]] = {}
    attempt_count: dict[str, int] = defaultdict(int)
    closed_by_plan: dict[str, list[float]] = defaultdict(list)
    live_steps: set[tuple[str, str]] = set()
    accepted_candidates: dict[tuple[str, str], list[tuple[Any, ...]]] = defaultdict(list)

    with closing(_attempt_rows(db, plan_ids)) as cursor:
        for pid, aid, sid, assignee, state, def_ver, start, stop, raw in cursor:
            data = json.loads(raw)
            rv = data.get("result_version") if isinstance(data, dict) else None
            step_key = (pid, sid)
            latest_attempt[step_key] = (aid, rv)
            attempt_count[pid] += 1
            rv_key = (pid, rv) if isinstance(rv, str) and rv else None
            end_ts = rv_created[rv_key] if (rv_key is not None and rv_key in rv_created) else stop
            seconds = _span(start, end_ts)
            if seconds is not None:
                closed_by_plan[pid].append(seconds)
            if state in _LIVE_STATES:
                live_steps.add(step_key)
            elif state == "accepted" and step_key in complete_step_raw:
                accepted_candidates[step_key].append((aid, assignee, def_ver, raw))
    return latest_attempt, attempt_count, closed_by_plan, live_steps, accepted_candidates


def _load_attempt_summary(
    db: sqlite3.Connection,
    plan_ids: list[str],
    rv_created: dict[tuple[str, str], str],
    complete_step_raw: dict[tuple[str, str], str],
) -> tuple[
    dict[tuple[str, str], tuple[Any, Any]],
    dict[str, int],
    dict[str, list[float]],
    set[tuple[str, str]],
    dict[tuple[str, str], list[tuple[Any, ...]]],
]:
    """Stream attempt metadata via the covering expression index without reading clean payloads.

    Preserves exact (plan_id, rowid) semantics for latest_attempt, closed_by_plan, and
    corrupt-row error precedence while fetching attempts.payload by integer rowid ONLY for
    NULL-sentinel fallback rows here and ONLY for unique winning accepted rows inside
    _validate_plan_chunk.
    """
    if not plan_ids:
        return {}, defaultdict(int), defaultdict(list), set(), defaultdict(list)

    if not _can_use_json_index_expr() or not _has_attempt_cover_index(db):
        return _load_attempt_summary_base(db, plan_ids, rv_created, complete_step_raw)

    latest_attempt: dict[tuple[str, str], tuple[Any, Any]] = {}
    attempt_count: dict[str, int] = defaultdict(int)
    closed_by_plan: dict[str, list[float]] = defaultdict(list)
    live_steps: set[tuple[str, str]] = set()
    accepted_candidates: dict[tuple[str, str], list[tuple[Any, ...]]] = defaultdict(list)

    unique_plan_ids = list(dict.fromkeys(plan_ids))
    latest_rowid: dict[tuple[str, str], int] = {}
    cur_pid: Any = None
    cur_closed_rids: list[int] = []
    cur_closed_vals: list[float] = []
    prev_closed_rid: int | None = None
    closed_in_order = True

    def flush_closed() -> None:
        nonlocal cur_closed_rids, cur_closed_vals, prev_closed_rid, closed_in_order
        if cur_pid is not None and cur_closed_vals:
            if closed_in_order:
                closed_by_plan[cur_pid].extend(cur_closed_vals)
            else:
                closed_by_plan[cur_pid].extend(
                    sec for _, sec in sorted(zip(cur_closed_rids, cur_closed_vals))
                )
        cur_closed_rids = []
        cur_closed_vals = []
        prev_closed_rid = None
        closed_in_order = True

    cursor = db.execute(
        "SELECT rowid,plan_id,attempt_id,step_id,assignee,state,definition_version,"
        f"started_at,stopped_at,{schema.ATTEMPTS_RESULT_VERSION_EXPR} "
        f"FROM attempts WHERE plan_id IN ({_in_clause(len(unique_plan_ids))}) "
        "AND typeof(attempt_id) <> 'null'",
        unique_plan_ids,
    )
    try:
        with closing(cursor):
            while batch := cursor.fetchmany(_ATTEMPT_SCAN_CHUNK):
                fallback_rowids = [r[0] for r in batch if r[9] is None]
                fallback = _iter_attempt_payloads(db, fallback_rowids) if fallback_rowids else None
                for rid, pid, aid, sid, assignee, state, def_ver, start, stop, rv_enc in batch:
                    if pid != cur_pid:
                        flush_closed()
                        cur_pid = pid
                    if rv_enc is None:
                        obj = json.loads(next(fallback))  # type: ignore[arg-type]
                        is_dict = type(obj) is dict
                        rv = obj.get("result_version") if is_dict else None
                    else:
                        is_dict = True
                        rv = None if type(rv_enc) is int else rv_enc
                    step_key = (pid, sid)
                    prev_rid = latest_rowid.get(step_key)
                    if prev_rid is None or rid > prev_rid:
                        latest_rowid[step_key] = rid
                        latest_attempt[step_key] = (aid, rv)
                    attempt_count[pid] += 1
                    rv_key = (pid, rv) if isinstance(rv, str) and rv else None
                    end_ts = rv_created[rv_key] if (rv_key is not None and rv_key in rv_created) else stop
                    seconds = _span(start, end_ts)
                    if seconds is not None:
                        if prev_closed_rid is not None and rid < prev_closed_rid:
                            closed_in_order = False
                        prev_closed_rid = rid
                        cur_closed_rids.append(rid)
                        cur_closed_vals.append(seconds)
                    if state in _LIVE_STATES:
                        live_steps.add(step_key)
                    elif state == "accepted" and step_key in complete_step_raw:
                        accepted_candidates[step_key].append((aid, assignee, def_ver, rv, is_dict, rid))
    except (DomainError, ValueError, TypeError):
        # Preserve exact (plan_id, rowid) exception precedence on corrupt rows.
        return _load_attempt_summary_base(db, plan_ids, rv_created, complete_step_raw)
    except sqlite3.OperationalError as exc:
        if _is_utf8_decode_error(exc):
            return _load_attempt_summary_base(db, plan_ids, rv_created, complete_step_raw)
        raise
    flush_closed()
    return latest_attempt, attempt_count, closed_by_plan, live_steps, accepted_candidates


def _fetch_events_by_seq(db: sqlite3.Connection, seqs: set[int], target: dict[tuple[str, int], tuple[str, str]]) -> None:
    if not seqs:
        return
    ordered = sorted(seqs)
    for idx in range(0, len(ordered), _EVENT_CHUNK):
        chunk = ordered[idx:idx + _EVENT_CHUNK]
        for ev_pid, ev_seq, ev_kind, ev_raw in db.execute(
            f"SELECT plan_id,sequence,kind,payload FROM events WHERE sequence IN ({_in_clause(len(chunk))})",
            chunk,
        ):
            if ev_pid is not None:
                target[(ev_pid, ev_seq)] = (ev_kind, ev_raw)


def _validate_plan_chunk(
    db: sqlite3.Connection,
    chunk_pids: list[str],
    accepted_by_plan: dict[str, list[dict[str, Any]]],
    complete_step_raw: dict[tuple[str, str], str],
    live_steps: set[tuple[str, str]],
    accepted_attempt_raw: dict[tuple[str, str], list[tuple[Any, ...]]],
    rv_meta: dict[tuple[str, str, str], tuple[str, str, str, str | None]],
    review_counts: dict[str, tuple[int, int]],
) -> None:
    # Resolve the unique producer before fetching payloads or evidence. Older attempts
    # can have large passing records even though they no longer prove a current result.
    # Compact 6-tuple candidates (aid, assignee, def_ver, cand_rv, is_dict, rid) let us
    # fetch and parse attempts.payload by rowid ONCE strictly for unique winners within
    # this bounded plan chunk; legacy 4-tuple candidates remain supported transparently.
    producers: dict[tuple[str, str], tuple[str, str, str, dict[str, Any]]] = {}
    winning_to_fetch: list[tuple[tuple[str, str], int, str, str, str, Any]] = []
    needed_seqs: set[int] = set()
    accepted_seq_candidates: list[tuple[str, int]] = []
    for pid in chunk_pids:
        for step in accepted_by_plan[pid]:
            key = (pid, step["step_id"])
            rv = step.get("result_version")
            candidates = accepted_attempt_raw.pop(key, ())
            if not rv or key in live_steps:
                continue
            if candidates and len(candidates[0]) == 6:
                winner = None
                for aid, assignee, def_ver, cand_rv, is_dict, rid in candidates:
                    if not is_dict:
                        winner = None
                        break
                    if cand_rv == rv:
                        if winner is not None:
                            winner = None
                            break
                        winner = (rid, aid, assignee, def_ver)
                if winner is not None:
                    winning_to_fetch.append((key, winner[0], winner[1], winner[2], winner[3], rv))
            else:
                producer = None
                for aid, assignee, def_ver, raw in candidates:
                    if type(raw) is dict:
                        obj = raw
                    else:
                        try:
                            obj = json.loads(raw)
                        except (ValueError, TypeError):
                            obj = None
                    if type(obj) is not dict:
                        producer = None
                        break
                    if obj.get("result_version") == rv:
                        if producer is not None:
                            producer = None
                            break
                        producer = (aid, assignee, def_ver, obj)
                if producer is not None:
                    producers[key] = producer

    if winning_to_fetch:
        for idx in range(0, len(winning_to_fetch), _ATTEMPT_PAYLOAD_CHUNK):
            sub = winning_to_fetch[idx:idx + _ATTEMPT_PAYLOAD_CHUNK]
            rowids = [item[1] for item in sub]
            payloads = dict(db.execute(
                "SELECT rowid,payload FROM attempts WHERE rowid IN (SELECT value FROM json_each(?))",
                (json.dumps(rowids),),
            ))
            for key, rid, aid, assignee, def_ver, rv in sub:
                raw = payloads.pop(rid, None)
                try:
                    obj = json.loads(raw)
                except (ValueError, TypeError):
                    obj = None
                if type(obj) is dict and obj.get("result_version") == rv:
                    producers[key] = (aid, assignee, def_ver, obj)

    for (pid, _), producer in producers.items():
        for ptr in ("checkpoint_sequence", "review_sequence", "accepted_sequence"):
            val = producer[3].get(ptr)
            if type(val) is int and val >= 1:
                needed_seqs.add(val)
                if ptr == "accepted_sequence":
                    accepted_seq_candidates.append((pid, val))

    checkpoints_by_attempt: dict[tuple[str, str], list[tuple]] = defaultdict(list)
    reviews_by_key: dict[tuple[str, str, str], list[tuple]] = defaultdict(list)
    if producers:
        pairs = json.dumps(list(dict.fromkeys((pid, item[0]) for (pid, _), item in producers.items())))
        bound = "(plan_id, attempt_id) IN (SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(?))"
        # Resolve matching rowids via partial covering index idx_checkpoints_passed first so SQLite
        # skips failed/blocked checkpoints both pre- and post-ANALYZE while validating every passed checkpoint.
        for row in db.execute(
            "SELECT plan_id,attempt_id,sequence,outcome,check_name,evidence,origin_worker,artifact "
            "FROM checkpoints WHERE rowid IN ("
            "  SELECT c.rowid FROM json_each(?) j "
            "  CROSS JOIN checkpoints c "
            "    ON c.plan_id = json_extract(j.value, '$[0]') "
            "   AND c.attempt_id = json_extract(j.value, '$[1]') "
            "  WHERE c.outcome = 'passed'"
            ")",
            (pairs,),
        ):
            checkpoints_by_attempt[(row[0], row[1])].append(row[2:])
            if type(row[2]) is int and row[2] >= 1:
                needed_seqs.add(row[2])

        for row in db.execute(
            "SELECT plan_id,attempt_id,step_id,review_id,reviewer,verdict,evidence,artifact "
            f"FROM reviews WHERE verdict='passed' AND {bound}", (pairs,),
        ):
            reviews_by_key[(row[0], row[1], row[2])].append(row[3:])

    events_by_key: dict[tuple[str, int], tuple[str, str]] = {}
    _fetch_events_by_seq(db, needed_seqs, events_by_key)

    parsed_events: dict[tuple[str, int], tuple[str, dict[str, Any] | None]] = {}
    extra_seqs: set[int] = set()
    for pid, acc_seq in accepted_seq_candidates:
        ev = events_by_key.pop((pid, acc_seq), None)
        if ev is None:
            continue
        ev_kind, ev_raw = ev
        try:
            ev_obj = json.loads(ev_raw)
            if type(ev_obj) is not dict:
                ev_obj = None
        except (ValueError, TypeError):
            ev_obj = None
        parsed_events[(pid, acc_seq)] = (ev_kind, ev_obj)
        if ev_obj is not None:
            for ptr in ("checkpoint_sequence", "review_sequence"):
                val = ev_obj.get(ptr)
                if type(val) is int and val >= 1 and (pid, val) not in events_by_key and (pid, val) not in parsed_events:
                    extra_seqs.add(val)
    _fetch_events_by_seq(db, extra_seqs, events_by_key)

    def get_parsed_event(pid: str, seq: Any) -> tuple[str, dict[str, Any]]:
        if type(seq) is not int or seq < 1:
            raise DomainError("invalid", "Accepted output has an invalid audit pointer")
        key = (pid, seq)
        cached = parsed_events.get(key)
        if cached is not None:
            ev_kind, ev_obj = cached
            if ev_obj is None:
                raise DomainError("invalid", "The accepted output audit event is malformed")
            return ev_kind, ev_obj
        raw_entry = events_by_key.pop(key, None)
        if raw_entry is None:
            raise DomainError("invalid", "Accepted output has a missing scoped audit event")
        ev_kind, ev_raw = raw_entry
        try:
            ev_obj = json.loads(ev_raw)
            if type(ev_obj) is not dict:
                ev_obj = None
        except (ValueError, TypeError):
            ev_obj = None
        parsed_events[key] = (ev_kind, ev_obj)
        if ev_obj is None:
            raise DomainError("invalid", "The accepted output audit event is malformed")
        return ev_kind, ev_obj

    for pid in chunk_pids:
        linked, unresolved = 0, 0
        for step in accepted_by_plan[pid]:
            rv = step.get("result_version")
            if not rv:
                unresolved += 1
                continue
            sid = step["step_id"]
            key = (pid, sid)
            try:
                st_raw = complete_step_raw.pop(key, None)
                if st_raw is None:
                    raise DomainError("invalid", "Missing completed step")
                st_data = json.loads(st_raw)
                definition = st_data["definition"]
                st_evidence = st_data.get("evidence", [])
                if not st_evidence or not all(_nonblank(item) for item in st_evidence):
                    raise DomainError("invalid", "Incomplete prerequisite evidence")
                res_meta = rv_meta.get((pid, sid, rv))
                producer = producers.get(key)
                if res_meta is None or producer is None:
                    raise DomainError("invalid", "No unique coherent producer")
                aid, assignee, def_ver, data = producer
                if data.get("definition") != definition or def_ver != definition["definition_version"]:
                    raise DomainError("invalid", "Definition mismatch")
                artifact = _validate_artifact_dict(data.get("artifact"))
                if res_meta != (artifact["kind"], artifact["identity"], artifact["summary"], artifact["digest"]):
                    raise DomainError("invalid", "Artifact metadata mismatch")

                expected_links = (
                    ("step_id", sid),
                    ("producer_step_id", sid),
                    ("attempt_id", aid),
                    ("result_version", rv),
                    ("definition_version", definition["definition_version"]),
                    ("definition", definition),
                    ("artifact", artifact),
                )
                checked_events: dict[int, tuple[str, dict[str, Any]]] = {}

                def check_audit(seq: Any) -> tuple[str, dict[str, Any]]:
                    if type(seq) is int and seq in checked_events:
                        return checked_events[seq]
                    ev_kind, ev_obj = get_parsed_event(pid, seq)
                    for k, v in expected_links:
                        if k in ev_obj and ev_obj[k] != v:
                            raise DomainError("invalid", "Audit links contradict retained history")
                    checked_events[seq] = (ev_kind, ev_obj)
                    return ev_kind, ev_obj

                valid_checkpoints: set[int] = set()
                for cp_seq, cp_outcome, cp_check, raw_ev, cp_origin, raw_art in checkpoints_by_attempt.get((pid, aid), ()):
                    if cp_outcome != "passed" or cp_origin != assignee or not _nonblank(cp_check):
                        continue
                    try:
                        supplied = json.loads(raw_art)
                        if type(supplied) is not dict or supplied != artifact:
                            continue
                        cp_evidence = json.loads(raw_ev)
                    except (ValueError, TypeError):
                        continue
                    if _is_valid_passing_evidence(cp_evidence, artifact):
                        check_audit(cp_seq)
                        valid_checkpoints.add(cp_seq)
                if not valid_checkpoints:
                    raise DomainError("invalid", "Missing artifact-bound passing checkpoint")

                matched_reviews: dict[str, str] = {}
                for review_id, reviewer, verdict, raw_ev, raw_art in reviews_by_key.get((pid, aid, sid), ()):
                    if verdict != "passed" or not _nonblank(reviewer) or reviewer == assignee:
                        continue
                    try:
                        supplied = json.loads(raw_art)
                        if type(supplied) is not dict or supplied != artifact:
                            continue
                        rev_evidence = json.loads(raw_ev)
                    except (ValueError, TypeError):
                        continue
                    if _is_valid_passing_evidence(rev_evidence, artifact):
                        matched_reviews[review_id] = reviewer
                if definition["review_required"] and not matched_reviews:
                    raise DomainError("invalid", "Missing distinct matching passing review")

                def validate_pointers(source: dict[str, Any]) -> None:
                    if "checkpoint_sequence" in source:
                        cp_s = source["checkpoint_sequence"]
                        check_audit(cp_s)
                        if cp_s not in valid_checkpoints:
                            raise DomainError("invalid", "Checkpoint pointer not in passing checkpoints")
                    if "review_sequence" in source:
                        _, rev_ev = check_audit(source["review_sequence"])
                        rid = rev_ev.get("review_id")
                        if not _nonblank(rid) or rid not in matched_reviews:
                            raise DomainError("invalid", "Review pointer does not match passing review")

                validate_pointers(data)
                if "accepted_sequence" in data:
                    _, accepted_event = check_audit(data["accepted_sequence"])
                    validate_pointers(accepted_event)
                    for name in ("checkpoint_sequence", "review_sequence"):
                        if name in accepted_event and name in data and accepted_event[name] != data[name]:
                            raise DomainError("invalid", "Contradictory audit pointers")
                    if "review_id" in accepted_event and (
                        not _nonblank(accepted_event["review_id"])
                        or accepted_event["review_id"] not in matched_reviews
                    ):
                        raise DomainError("invalid", "Contradictory review link")

                if aid != step.get("attempt_id"):
                    unresolved += 1
                else:
                    selected, rev_seq = data.get("review_id"), data.get("review_sequence")
                    if type(rev_seq) is int and ((pid, rev_seq) in parsed_events or (pid, rev_seq) in events_by_key):
                        ev_kind, review_ev = get_parsed_event(pid, rev_seq)
                        cycle = review_ev.get("cycle") or {}
                        has_event = True
                    else:
                        ev_kind, review_ev, cycle, has_event = None, {}, {}, False
                    if (selected in matched_reviews and has_event and ev_kind == "record_review"
                            and review_ev.get("review_id") == selected
                            and review_ev.get("verdict") == "passed"
                            and cycle.get("kind") == "submission"
                            and cycle.get("attempt_id") == aid
                            and cycle.get("step_id") == sid
                            and cycle.get("checkpoint_sequence") == data.get("checkpoint_sequence")):
                        linked += 1
                    elif selected is not None or rev_seq is not None:
                        unresolved += 1
            except (DomainError, ValueError, TypeError, KeyError):
                unresolved += 1
        review_counts[pid] = (linked, unresolved)


def derive_batch(db: sqlite3.Connection, cases: list[dict[str, Any]], *,
                 preloaded: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Batch-derive canonical lifecycle facts for up to 100 plans with full tamper checks."""
    if not cases:
        return {}

    plan_ids = [case["plan_id"] for case in cases]
    in_plans = _in_clause(len(plan_ids))

    # 1. Steps, attempts, and result_versions (reused from canonical() when provided)
    if preloaded is not None:
        complete_step_raw: dict[tuple[str, str], str] = preloaded["complete_step_raw"]
        attempt_count: dict[str, int] = preloaded["attempt_count"]
        closed_by_plan: dict[str, list[float]] = preloaded["closed_by_plan"]
        live_steps: set[tuple[str, str]] = preloaded["live_steps"]
        accepted_attempt_raw: dict[tuple[str, str], list[tuple[str, str, str, str]]] = preloaded["accepted_attempt_raw"]
        rv_meta: dict[tuple[str, str, str], tuple[str, str, str, str | None]] = preloaded["rv_meta"]
    else:
        complete_step_raw = {
            (pid, sid): raw
            for pid, sid, raw in db.execute(
                f"SELECT plan_id,step_id,payload FROM steps WHERE plan_id IN ({in_plans}) AND state='complete'",
                plan_ids,
            )
        }
        rv_created: dict[tuple[str, str], str] = {}
        rv_meta = {}
        for pid, rv, sid, kind, ident, summ, dig, created in db.execute(
            f"SELECT plan_id,result_version,step_id,artifact_kind,identity,summary,digest,created_at "
            f"FROM result_versions WHERE plan_id IN ({in_plans})",
            plan_ids,
        ):
            rv_created[(pid, rv)] = created
            rv_meta[(pid, sid, rv)] = (kind, ident, summ, dig)

        _, attempt_count, closed_by_plan, live_steps, accepted_attempt_raw = _load_attempt_summary(
            db, plan_ids, rv_created, complete_step_raw,
        )

    # 2. Event counters & min/max timestamps per plan
    counters: dict[str, dict[str, int]] = defaultdict(dict)
    first_at: dict[str, str | None] = {}
    last_at: dict[str, str | None] = {}
    for pid, kind, cnt, min_ts, max_ts in db.execute(
        f"SELECT plan_id,kind,count(*),min(published_at),max(published_at) "
        f"FROM events WHERE plan_id IN ({in_plans}) GROUP BY plan_id, kind",
        plan_ids,
    ):
        counters[pid][kind] = cnt
        if min_ts is not None and (pid not in first_at or first_at[pid] is None or min_ts < first_at[pid]):
            first_at[pid] = min_ts
        if max_ts is not None and (pid not in last_at or last_at[pid] is None or max_ts > last_at[pid]):
            last_at[pid] = max_ts

    # 3. Latest 40 trace events per plan via reverse idx_events_plan seeks (zero temp B-trees)
    traces: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for target_pid in sorted(dict.fromkeys(plan_ids)):
        for pid, seq, kind, at, raw in db.execute(
            "SELECT plan_id,sequence,kind,published_at,payload "
            "FROM events WHERE plan_id=? ORDER BY sequence DESC LIMIT 40",
            (target_pid,),
        ):
            value = json.loads(raw)
            cp = value.get("checkpoint", value)
            reassessment = cp.get("reassessment") or {}
            traces[pid].append({
                "sequence": seq, "kind": kind, "at": at, "step_id": value.get("step_id"),
                "outcome": cp.get("outcome"), "disposition": reassessment.get("disposition"),
            })

    # 4. Checkpoint outcome & reassessment counts (covering index fast path with strict Python fallback)
    outcomes_by_plan: dict[str, dict[str, int]] = {
        pid: {"passed": 0, "failed": 0, "blocked": 0} for pid in plan_ids
    }
    reassessments_by_plan: dict[str, dict[str, int]] = {
        pid: {"material": 0, "unchanged": 0} for pid in plan_ids
    }
    if _can_use_json_index_expr():
        cp_expr = schema.CHECKPOINT_DISPOSITION_EXPR
        fallback_groups: list[tuple[str, str]] = []
        for pid, outcome, disp, cnt in db.execute(
            f"SELECT plan_id,outcome,MIN({cp_expr}),COUNT(*) "
            f"FROM checkpoints WHERE plan_id IN ({in_plans}) "
            f"GROUP BY plan_id, outcome, {cp_expr}",
            plan_ids,
        ):
            plan_outcomes = outcomes_by_plan[pid]
            plan_outcomes[outcome] = plan_outcomes.get(outcome, 0) + cnt
            if disp is None:
                fallback_groups.append((pid, outcome))
            elif disp in ("material", "unchanged"):
                reassessments_by_plan[pid][disp] += cnt
        for pid, outcome in fallback_groups:
            for (raw_reassessment,) in db.execute(
                f"SELECT reassessment FROM checkpoints "
                f"WHERE plan_id=? AND outcome=? AND ({cp_expr}) IS NULL",
                (pid, outcome),
            ):
                value = json.loads(raw_reassessment) if raw_reassessment else {}
                disposition = value.get("disposition") if isinstance(value, dict) else None
                if disposition in ("material", "unchanged"):
                    reassessments_by_plan[pid][disposition] += 1
    else:
        for pid, outcome, raw_reassessment in db.execute(
            f"SELECT plan_id,outcome,reassessment FROM checkpoints WHERE plan_id IN ({in_plans})",
            plan_ids,
        ):
            plan_outcomes = outcomes_by_plan[pid]
            plan_outcomes[outcome] = plan_outcomes.get(outcome, 0) + 1
            value = json.loads(raw_reassessment) if raw_reassessment else {}
            disposition = value.get("disposition") if isinstance(value, dict) else None
            if disposition in ("material", "unchanged"):
                reassessments_by_plan[pid][disposition] += 1

    # 5. Active holds per plan (single scan across all selected plans)
    active_holds: dict[str, int] = dict(db.execute(
        f"SELECT plan_id,count(*) FROM holds WHERE plan_id IN ({in_plans}) AND active=1 GROUP BY plan_id",
        plan_ids,
    ))

    # 6. Validate accepted-step proofs in bounded chunks of plans so peak memory stays small
    accepted_by_plan: dict[str, list[dict[str, Any]]] = {}
    accepted_plan_ids: list[str] = []
    review_counts: dict[str, tuple[int, int]] = {}
    for case in cases:
        pid = case["plan_id"]
        acc_steps = [s for s in case["steps"] if s["state"] == "complete"]
        accepted_by_plan[pid] = acc_steps
        if any(s.get("result_version") for s in acc_steps):
            accepted_plan_ids.append(pid)
        else:
            review_counts[pid] = (0, len(acc_steps))

    for idx in range(0, len(accepted_plan_ids), _PROOF_PLAN_CHUNK):
        chunk_pids = accepted_plan_ids[idx:idx + _PROOF_PLAN_CHUNK]
        _validate_plan_chunk(
            db, chunk_pids, accepted_by_plan, complete_step_raw,
            live_steps, accepted_attempt_raw, rv_meta, review_counts,
        )

    # 7. Assemble per-plan lifecycle dictionaries
    out: dict[str, dict[str, Any]] = {}
    for case in cases:
        pid = case["plan_id"]
        acc_steps = accepted_by_plan[pid]
        linked, unresolved = review_counts.get(pid, (0, 0))
        elapsed = [_span(case["created_at"], s.get("accepted_at")) for s in acc_steps]
        plan_counters = counters.get(pid, {})
        out[pid] = {
            "source": "canonical_records",
            "total_steps": len(case["steps"]),
            "accepted_steps": len(acc_steps),
            "accepted_with_linked_review": linked,
            "unresolved_review_bindings": unresolved,
            "review_basis": _REVIEW_BASIS,
            "checkpoints": outcomes_by_plan[pid],
            "reassessments": reassessments_by_plan[pid],
            "revisions": plan_counters.get("revise_plan", 0),
            "invalidations": plan_counters.get("invalidate_result", 0),
            "attempts": attempt_count.get(pid, 0),
            "active_holds": active_holds.get(pid, 0),
            "closed_attempt_elapsed_seconds": closed_by_plan.get(pid, []),
            "acceptance_elapsed_seconds": [s for s in elapsed if s is not None],
            "time_basis": _TIME_BASIS,
            "event_count": sum(plan_counters.values()),
            "trace": traces.get(pid, []),
            "trace_limit": 40,
            "first_event_at": first_at.get(pid),
            "last_event_at": last_at.get(pid),
        }
    return out


def derive(db: sqlite3.Connection, case: dict[str, Any]) -> dict[str, Any]:
    """Count recorded facts; neither clock spacing nor failed checks imply waste."""
    return derive_batch(db, [case])[case["plan_id"]]
