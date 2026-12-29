"""Read-only measurements derived from already committed planning evidence."""
from __future__ import annotations

from collections import defaultdict
import json
import sqlite3
import sys
from typing import Any

from adaptive_planning import plans, schema
from adaptive_planning.measurements import timestamp
from adaptive_planning.types import DomainError

_LIVE_STATES = frozenset(plans.LIVE_ATTEMPT_STATES)
_EVENT_CHUNK = 500
_PROOF_PLAN_CHUNK = 10
_INT64_MAX = (1 << 63) - 1
_INDEX_INT_STR_DIGITS_FLOOR = 4300
_ARTIFACT_KEYS = frozenset({"kind", "identity", "version", "digest", "summary"})
_ARTIFACT_KINDS = frozenset({"code", "document", "data", "observation"})
_EVIDENCE_KEYS = frozenset({"summary", "artifact", "workspace_id", "check", "result", "limitations", "blockers"})
_REVIEW_BASIS = (
    "Exact accepted artifact and checkpoint with a distinct recorded reviewer; "
    "model family and team independence are not established by these records."
)
_TIME_BASIS = "Calendar elapsed spans, including pauses; not active work or person time."


def _span(start, end):
    if not start or not end:
        return None
    return max(0, (timestamp(end) - timestamp(start)).total_seconds())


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


def _fetch_attempt_payloads(
    db: sqlite3.Connection,
    keys: list[tuple[str, str]],
    target: dict[tuple[str, str], Any],
) -> None:
    if not keys:
        return
    unique = list(dict.fromkeys(keys))
    for idx in range(0, len(unique), _EVENT_CHUNK):
        chunk = unique[idx:idx + _EVENT_CHUNK]
        for pid, aid, raw in db.execute(
            "SELECT plan_id,attempt_id,payload FROM attempts "
            "WHERE (plan_id, attempt_id) IN ("
            "  SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(?)"
            ")",
            (json.dumps(chunk),),
        ):
            target[(pid, aid)] = raw


def _load_attempt_summary(
    db: sqlite3.Connection,
    plan_ids: list[str],
    rv_created: dict[tuple[str, str], str],
    complete_step_raw: dict[tuple[str, str], str],
    *,
    step_rv_override: dict[tuple[str, str], Any] | None = None,
) -> tuple[
    dict[tuple[str, str], tuple[str, Any]],
    dict[str, int],
    dict[str, list[float]],
    set[tuple[str, str]],
    dict[tuple[str, str], list[tuple[str, str, str, Any]]],
]:
    """Scan attempt summaries via covering index without reading payloads for non-winning attempts."""
    in_plans = _in_clause(len(plan_ids))
    latest_attempt: dict[tuple[str, str], tuple[str, Any]] = {}
    attempt_count: dict[str, int] = defaultdict(int)
    closed_by_plan: dict[str, list[float]] = defaultdict(list)
    live_steps: set[tuple[str, str]] = set()
    accepted_attempt_parsed: dict[tuple[str, str], list[tuple[str, str, str, Any]]] = defaultdict(list)

    if not _can_use_json_index_expr():
        for pid, aid, sid, assignee, state, def_ver, start, stop, raw in db.execute(
            f"SELECT plan_id,attempt_id,step_id,assignee,state,definition_version,started_at,stopped_at,payload "
            f"FROM attempts WHERE plan_id IN ({in_plans}) ORDER BY plan_id, rowid",
            plan_ids,
        ):
            data = json.loads(raw)
            rv = data.get("result_version") if isinstance(data, dict) else None
            latest_attempt[(pid, sid)] = (aid, rv)
            attempt_count[pid] += 1
            rv_key = (pid, rv) if isinstance(rv, str) and rv else None
            end_ts = rv_created[rv_key] if (rv_key is not None and rv_key in rv_created) else stop
            seconds = _span(start, end_ts)
            if seconds is not None:
                closed_by_plan[pid].append(seconds)
            if state in _LIVE_STATES:
                live_steps.add((pid, sid))
            elif state == "accepted" and (pid, sid) in complete_step_raw:
                accepted_attempt_parsed[(pid, sid)].append((aid, assignee, def_ver, data))
        return latest_attempt, attempt_count, closed_by_plan, live_steps, accepted_attempt_parsed

    rows = db.execute(
        "SELECT rowid,plan_id,attempt_id,step_id,assignee,state,definition_version,"
        f"started_at,stopped_at,{schema.ATTEMPT_RESULT_VERSION_EXPR} "
        f"FROM attempts WHERE plan_id IN ({in_plans})",
        plan_ids,
    ).fetchall()
    # Preserve exact SQLite `ORDER BY plan_id, rowid` semantics while keeping a 100% covering index scan.
    rows.sort(key=lambda r: (r[1], r[0]))

    fallback_keys = [(r[1], r[2]) for r in rows if r[9] is None]
    raw_by_key: dict[tuple[str, str], Any] = {}
    if fallback_keys:
        _fetch_attempt_payloads(db, fallback_keys, raw_by_key)

    parsed_payloads: dict[tuple[str, str], Any] = {}
    accepted_meta: dict[tuple[str, str], list[tuple[str, str, str, Any, bool]]] = defaultdict(list)

    for _, pid, aid, sid, assignee, state, def_ver, start, stop, rv_enc in rows:
        if rv_enc is None:
            obj = json.loads(raw_by_key[(pid, aid)])
            parsed_payloads[(pid, aid)] = obj
            rv = obj.get("result_version") if isinstance(obj, dict) else None
            was_fallback = True
        else:
            rv = None if type(rv_enc) is int else rv_enc
            was_fallback = False
        latest_attempt[(pid, sid)] = (aid, rv)
        attempt_count[pid] += 1
        rv_key = (pid, rv) if isinstance(rv, str) and rv else None
        end_ts = rv_created[rv_key] if (rv_key is not None and rv_key in rv_created) else stop
        seconds = _span(start, end_ts)
        if seconds is not None:
            closed_by_plan[pid].append(seconds)
        if state in _LIVE_STATES:
            live_steps.add((pid, sid))
        elif state == "accepted" and (pid, sid) in complete_step_raw:
            accepted_meta[(pid, sid)].append((aid, assignee, def_ver, rv, was_fallback))

    to_fetch: list[tuple[str, str]] = []
    pending_winners: list[tuple[tuple[str, str], tuple[str, str, str]]] = []
    for key, cands in accepted_meta.items():
        if key in live_steps:
            continue
        pid, _ = key
        if step_rv_override is not None:
            target_rv = step_rv_override.get(key)
        else:
            cur = latest_attempt.get(key)
            target_rv = cur[1] if cur else None
        if not target_rv:
            continue
        poisoned = False
        matches: list[tuple[str, str, str, bool]] = []
        for aid, assignee, def_ver, cand_rv, was_fallback in cands:
            if was_fallback and type(parsed_payloads[(pid, aid)]) is not dict:
                poisoned = True
                break
            if cand_rv == target_rv:
                matches.append((aid, assignee, def_ver, was_fallback))
        if poisoned or len(matches) != 1:
            continue
        aid, assignee, def_ver, was_fallback = matches[0]
        if was_fallback:
            accepted_attempt_parsed[key].append((aid, assignee, def_ver, parsed_payloads[(pid, aid)]))
        else:
            to_fetch.append((pid, aid))
            pending_winners.append((key, (aid, assignee, def_ver)))

    if to_fetch:
        winner_raw: dict[tuple[str, str], Any] = {}
        _fetch_attempt_payloads(db, to_fetch, winner_raw)
        for key, (aid, assignee, def_ver) in pending_winners:
            raw = winner_raw.get((key[0], aid))
            try:
                obj = json.loads(raw)
            except (ValueError, TypeError):
                obj = None
            accepted_attempt_parsed[key].append((aid, assignee, def_ver, obj))

    return latest_attempt, attempt_count, closed_by_plan, live_steps, accepted_attempt_parsed


def _fetch_events_by_seq(db: sqlite3.Connection, seqs: set[int], target: dict[tuple[str, int], tuple[str, str]]) -> None:
    if not seqs:
        return
    ordered = sorted(seq for seq in seqs if 1 <= seq <= _INT64_MAX)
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
    accepted_attempt_parsed: dict[tuple[str, str], list[tuple[str, str, str, Any]]],
    rv_meta: dict[tuple[str, str, str], tuple[str, str, str, str | None]],
    review_counts: dict[str, tuple[int, int]],
) -> None:
    # Resolve the unique producer before fetching evidence. Older attempts can have
    # large passing records even though they no longer prove a current result.
    producers: dict[tuple[str, str], tuple[str, str, str, dict[str, Any]]] = {}
    needed_seqs: set[int] = set()
    accepted_seq_candidates: list[tuple[str, int]] = []
    for pid in chunk_pids:
        for step in accepted_by_plan[pid]:
            key = (pid, step["step_id"])
            rv = step.get("result_version")
            candidates = accepted_attempt_parsed.pop(key, ())
            if not rv or key in live_steps:
                continue
            producer = None
            for aid, assignee, def_ver, obj in candidates:
                if type(obj) is not dict:
                    producer = None
                    break
                if obj.get("result_version") == rv:
                    if producer is not None:
                        producer = None
                        break
                    producer = (aid, assignee, def_ver, obj)
            if producer is None:
                continue
            producers[key] = producer
            for ptr in ("checkpoint_sequence", "review_sequence", "accepted_sequence"):
                val = producer[3].get(ptr)
                if type(val) is int and val >= 1:
                    needed_seqs.add(val)
                    if ptr == "accepted_sequence":
                        accepted_seq_candidates.append((pid, val))

    checkpoints_by_attempt: dict[tuple[str, str], list[tuple]] = defaultdict(list)
    reviews_by_key: dict[tuple[str, str, str], list[tuple]] = defaultdict(list)
    if producers:
        pk_triples: list[tuple[str, str, int]] = []
        fallback_pairs: list[tuple[str, str]] = []
        for (pid, _), item in producers.items():
            aid, _, _, data = item
            cp_seq = data.get("checkpoint_sequence") if "checkpoint_sequence" in data else None
            if type(cp_seq) is int and 1 <= cp_seq <= _INT64_MAX:
                pk_triples.append((pid, aid, cp_seq))
            else:
                fallback_pairs.append((pid, aid))

        if pk_triples:
            triples_json = json.dumps(list(dict.fromkeys(pk_triples)))
            bound3 = (
                "(plan_id, attempt_id, sequence) IN ("
                "SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]'), json_extract(value, '$[2]') "
                "FROM json_each(?))"
            )
            for row in db.execute(
                "SELECT plan_id,attempt_id,sequence,outcome,check_name,evidence,origin_worker,artifact "
                f"FROM checkpoints WHERE outcome='passed' AND {bound3}",
                (triples_json,),
            ):
                checkpoints_by_attempt[(row[0], row[1])].append(row[2:])
                if type(row[2]) is int and row[2] >= 1:
                    needed_seqs.add(row[2])

        if fallback_pairs:
            fb_json = json.dumps(list(dict.fromkeys(fallback_pairs)))
            bound2 = (
                "(plan_id, attempt_id) IN ("
                "SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') "
                "FROM json_each(?))"
            )
            for row in db.execute(
                "SELECT plan_id,attempt_id,sequence,outcome,check_name,evidence,origin_worker,artifact "
                f"FROM checkpoints WHERE outcome='passed' AND {bound2}",
                (fb_json,),
            ):
                checkpoints_by_attempt[(row[0], row[1])].append(row[2:])
                if type(row[2]) is int and row[2] >= 1:
                    needed_seqs.add(row[2])

        pairs = json.dumps(list(dict.fromkeys((pid, item[0]) for (pid, _), item in producers.items())))
        bound = "(plan_id, attempt_id) IN (SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(?))"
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
        rv_meta: dict[tuple[str, str, str], tuple[str, str, str, str | None]] = preloaded["rv_meta"]
        if "accepted_attempt_parsed" in preloaded:
            accepted_attempt_parsed: dict[tuple[str, str], list[tuple[str, str, str, Any]]] = preloaded["accepted_attempt_parsed"]
        else:
            accepted_attempt_parsed = defaultdict(list)
            for key, raw_cands in preloaded.get("accepted_attempt_raw", {}).items():
                for aid, assignee, def_ver, raw in raw_cands:
                    try:
                        obj = json.loads(raw)
                    except (ValueError, TypeError):
                        obj = None
                    accepted_attempt_parsed[key].append((aid, assignee, def_ver, obj))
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

        step_rv_override = {
            (case["plan_id"], step["step_id"]): step.get("result_version")
            for case in cases
            for step in case["steps"]
            if step["state"] == "complete"
        }
        _, attempt_count, closed_by_plan, live_steps, accepted_attempt_parsed = _load_attempt_summary(
            db, plan_ids, rv_created, complete_step_raw, step_rv_override=step_rv_override,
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
            live_steps, accepted_attempt_parsed, rv_meta, review_counts,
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
