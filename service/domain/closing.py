"""Post-close handover summaries from the usher desk to the night shift.

The closing number (``closing_id`` / 闭场号) is the durable key of a handover
batch.  A batch carries every problem ticket (问题单) from the closing,
including the access-controlled forfeiture tickets (失权单).

Hard rules enforced here:

* The headline total always covers the whole manifest (``total``), even when
  only a subset of the originals is readable (``readable``).
* Forfeiture original text (``content``) is stored for intake traceability but
  is never projected into a summary, the night-shift checklist or dispatch
  views.
* A forfeiture ticket whose permission has been restored (权限恢复) or whose
  receipt expired before the closing cutoff (回执过期) is a re-adjudicated
  ticket (改判单) and is placed on the night-shift checklist.  A review-closed
  ticket knocked back by an expired receipt is reclassified from completed to
  pending so the four headline counts stay consistent.
* Summaries are versioned per closing.  Replaying the same state reuses the
  current version (rerunning a closing never produces a second summary); a
  failed rebuild rolls back and the last published version remains readable.
"""
from collections.abc import Mapping
import json
import re
import secrets
import unicodedata

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import releases

#: A closing/ticket number may contain Unicode word characters (so Chinese
#: closing numbers work) plus the punctuation commonly used in ticket numbers.
CLOSING_PATTERN = re.compile(r"[\w][\w.:\-#/]{0,63}\Z", re.UNICODE)
TICKET_PATTERN = re.compile(r"[\w][\w.\-:/#]{0,63}\Z", re.UNICODE)
CREW_PATTERN = re.compile(r"[\w][\w .\-:：、/组班]{0,63}\Z", re.UNICODE)

MAX_TICKETS = 1000
MAX_TEXT = 8192

FORFEITURE_KINDS = {
    "forfeiture", "forfeit", "loss_of_rights", "rights_lost", "rights-loss",
    "失权单", "失权",
}
PROBLEM_KINDS = {"problem", "ticket", "issue", "normal", "问题单", "问题"}
COMPLETED_TOKENS = {
    "completed", "closed", "done", "resolved", "finished", "complete",
    "办结", "已办结", "已完结", "已完成",
}
PENDING_TOKENS = {
    "pending", "open", "todo", "new", "waiting", "待处理", "未办结", "待办", "处理中",
}
DISPATCH_STATUSES = {"assigned", "accepted", "done", "cancelled"}
DISPATCH_STATUS_TOKENS = {
    "assigned": {"assigned", "dispatched", "issued", "已派工", "已派", "派工", "待接单"},
    "accepted": {"accepted", "accepted_by_crew", "已接单", "已受理"},
    "done": {"done", "completed", "finished", "已完成", "办结"},
    "cancelled": {"cancelled", "canceled", "已取消", "取消"},
}
PERMISSION_TOKENS = {
    "restricted": {"restricted", "sealed", "locked", "denied", "blocked", "无权限", "受限", "已封存", "封档"},
    "granted": {"granted", "open", "readable", "allowed", "有权限", "已授权", "可读取"},
    "restored": {"restored", "recovered", "permission_restored", "access_restored", "权限恢复", "已恢复权限", "权限已恢复"},
}


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS closing_batches (
        closing_id TEXT PRIMARY KEY,
        venue TEXT NOT NULL DEFAULT '',
        closed_at INTEGER,
        source_digest TEXT NOT NULL DEFAULT '',
        current_version INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS closing_tickets (
        closing_id TEXT NOT NULL REFERENCES closing_batches(closing_id),
        ticket_id TEXT NOT NULL,
        seq INTEGER NOT NULL DEFAULT 0,
        kind TEXT NOT NULL CHECK(kind IN ('problem','forfeiture')),
        status TEXT NOT NULL CHECK(status IN ('pending','completed')),
        review_closed INTEGER NOT NULL DEFAULT 0,
        permission TEXT NOT NULL CHECK(permission IN ('restricted','granted','restored')),
        verdict TEXT NOT NULL DEFAULT 'normal',
        re_verdict TEXT,
        readable INTEGER NOT NULL DEFAULT 1,
        receipt_id TEXT,
        receipt_expires_at INTEGER,
        receipt_expired INTEGER NOT NULL DEFAULT 0,
        content TEXT NOT NULL DEFAULT '',
        content_digest TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(closing_id, ticket_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS closing_dispatches (
        dispatch_id TEXT PRIMARY KEY,
        closing_id TEXT NOT NULL REFERENCES closing_batches(closing_id),
        ticket_id TEXT NOT NULL,
        crew TEXT NOT NULL,
        seq INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL CHECK(status IN ('assigned','accepted','done','cancelled')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(closing_id, ticket_id) REFERENCES closing_tickets(closing_id, ticket_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS closing_summary_versions (
        closing_id TEXT NOT NULL REFERENCES closing_batches(closing_id),
        version INTEGER NOT NULL,
        state_digest TEXT NOT NULL,
        total INTEGER NOT NULL,
        completed INTEGER NOT NULL,
        pending INTEGER NOT NULL,
        dispatched INTEGER NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(closing_id, version)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_closing_tickets_closing "
               "ON closing_tickets(closing_id, kind, status)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_closing_dispatches_closing "
               "ON closing_dispatches(closing_id, ticket_id)")


# ---------------------------------------------------------------------------
# Input normalization
# ---------------------------------------------------------------------------

def _pick(raw, names, default=None):
    for name in names:
        if name in raw and raw[name] is not None:
            return raw[name]
    return default


def _clean_token(value):
    return unicodedata.normalize("NFC", str(value)).strip().lower()


def closing_number(value):
    if not isinstance(value, str):
        raise ValueError("closing_id must be a string")
    name = unicodedata.normalize("NFC", value).strip()
    if not CLOSING_PATTERN.fullmatch(name):
        raise ValueError("Expected a closing number of 1–64 word characters, "
                         "dots, colons, slashes, '#' or dashes")
    return name


def ticket_number(value):
    if not isinstance(value, str):
        raise ValueError("ticket id must be a string")
    name = unicodedata.normalize("NFC", value).strip()
    if not TICKET_PATTERN.fullmatch(name):
        raise ValueError("Expected a ticket number of 1–64 word characters and "
                        "punctuation such as '-', ':', '/' or '#'")
    return name


def _bounded_int(value, name, lower=0, upper=2**63 - 1):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"{name} must be an integer between {lower} and {upper}")
    return value


def _bool(value, name, default):
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def _normalize_kind(raw):
    if raw.get("is_forfeiture") is True or raw.get("forfeiture") is True:
        return "forfeiture"
    value = _pick(raw, ("kind", "type", "category", "ticket_kind", "类别", "类型"))
    if value is None:
        return "problem"
    if isinstance(value, bool):
        raise ValueError("ticket kind must be a string")
    token = _clean_token(value)
    raw_token = unicodedata.normalize("NFC", str(value)).strip()
    if token in FORFEITURE_KINDS or raw_token in {"失权单", "失权"}:
        return "forfeiture"
    if token in PROBLEM_KINDS or raw_token in {"问题单", "问题"}:
        return "problem"
    raise ValueError(f"Unknown ticket kind: {value!r}")


def _normalize_status(raw):
    value = _pick(raw, ("status", "state", "handover_status", "stage", "状态"))
    if value is None:
        done = _pick(raw, ("completed", "is_completed", "is_done", "done", "closed",
                           "is_closed", "finished", "handed_over", "已办结", "办结"))
        if isinstance(done, bool):
            return "completed" if done else "pending"
        return "pending"
    if isinstance(value, bool):
        raise ValueError("ticket status must be a string")
    token = _clean_token(value)
    raw_token = unicodedata.normalize("NFC", str(value)).strip()
    if token in COMPLETED_TOKENS or raw_token in {"办结", "已办结", "已完结", "已完成"}:
        return "completed"
    if token in PENDING_TOKENS or raw_token in {"待处理", "未办结", "待办", "处理中"}:
        return "pending"
    raise ValueError(f"Unknown ticket status: {value!r}")


def _normalize_permission(raw, readable):
    value = _pick(raw, ("permission", "access", "access_state", "permission_state", "权限"))
    if value is None:
        return "restricted" if not readable else "granted"
    token = _clean_token(value)
    for state, tokens in PERMISSION_TOKENS.items():
        if token in tokens:
            return state
    raise ValueError(f"Unknown permission state: {value!r}")


def _normalize_receipt(raw, closed_at):
    receipt = raw.get("receipt")
    rid = _pick(raw, ("receipt_id", "receipt_no", "receipt_number", "回执号", "回执编号"))
    issued_at = _pick(raw, ("receipt_issued_at", "issued_at", "回执时刻"))
    expires_at = _pick(raw, ("receipt_expires_at", "expires_at", "receipt_expiry",
                            "expiry_at", "expires", "回执过期时刻"))
    explicit_expired = _pick(raw, ("receipt_expired", "receipt_expired_flag", "回执过期",
                                  "回执已过期"))
    if isinstance(receipt, Mapping):
        rid = rid or _pick(receipt, ("id", "receipt_id", "receipt_no"))
        if issued_at is None:
            issued_at = _pick(receipt, ("issued_at", "issued"))
        if expires_at is None:
            expires_at = _pick(receipt, ("expires_at", "expiry_at", "expires", "expiry"))
        if explicit_expired is None:
            explicit_expired = _pick(receipt, ("expired", "receipt_expired"))
    if rid is not None and not isinstance(rid, str):
        raise ValueError("receipt id must be a string")
    if issued_at is not None:
        issued_at = _bounded_int(issued_at, "receipt issued_at")
    if expires_at is not None:
        expires_at = _bounded_int(expires_at, "receipt expires_at")
    if explicit_expired is not None and not isinstance(explicit_expired, bool):
        raise ValueError("receipt_expired must be a boolean")
    expired = (bool(explicit_expired)
               if explicit_expired is not None
               else expires_at is not None and closed_at is not None and expires_at <= closed_at)
    return {
        "id": rid.strip() if isinstance(rid, str) and rid.strip() else None,
        "issued_at": issued_at,
        "expires_at": expires_at,
        "expired": bool(expired),
    }


def _normalize_text(value, name, maximum=MAX_TEXT):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    text = unicodedata.normalize("NFC", value).strip()
    if len(text) > maximum:
        raise ValueError(f"{name} is too long (max {maximum} characters)")
    if any(unicodedata.category(char) in {"Cc", "Cs"} and char not in "\n\r\t" for char in text):
        raise ValueError(f"{name} contains control characters")
    return text


def normalize_ticket(raw, index, closed_at):
    if not isinstance(raw, Mapping):
        raise ValueError(f"Ticket #{index} must be an object")
    ticket_id = ticket_number(_pick(raw, ("ticket_id", "id", "number", "ticket_no",
                                         "ticket_number", "问题单号", "单号")))
    kind = _normalize_kind(raw)
    status = _normalize_status(raw)
    status_explicit = _pick(raw, ("status", "state", "handover_status", "stage", "状态")) is not None
    review_closed = _bool(_pick(raw, ("review_closed", "reviewed_closed", "final_review_closed",
                                      "复核办结", "已复核办结")), "review_closed", False)
    review_status = _pick(raw, ("review_status", "review_state", "复核状态"))
    if isinstance(review_status, str) and _clean_token(review_status) in COMPLETED_TOKENS:
        review_closed = True
    if not status_explicit and review_closed:
        # A ticket whose final review closed without an explicit handover state
        # is handed over as completed; the receipt/permission rules may still
        # reclassify it onto the night-shift list.
        status = "completed"
    readable = _bool(_pick(raw, ("readable", "can_read", "read_available", "original_readable",
                                 "可读", "可读取")), "readable", True)
    permission = _normalize_permission(raw, readable)
    if permission == "restored":
        readable = True
    verdict_value = _pick(raw, ("verdict", "original_verdict", "ruling", "裁定", "原判定"))
    if verdict_value is None:
        verdict = "forfeit" if kind == "forfeiture" else "normal"
    else:
        token = _clean_token(verdict_value)
        verdict = "forfeit" if token in FORFEITURE_KINDS or token in {"forfeit", "失权"} else (
            "normal" if token in {"normal", "upheld", "正常", "维持"} else token[:32])
    re_verdict = _pick(raw, ("reverdict", "re_verdict", "rejudged_verdict",
                             "changed_verdict", "改判结论", "改判"))
    if _bool(_pick(raw, ("rejudged", "is_rejudged", "改判")), "rejudged", False) and not re_verdict:
        re_verdict = "rejudged"
    if re_verdict is not None:
        if not isinstance(re_verdict, str):
            raise ValueError("re_verdict must be a string")
        re_verdict = unicodedata.normalize("NFC", re_verdict).strip()[:32] or None
    receipt = _normalize_receipt(raw, closed_at)
    content = _normalize_text(_pick(raw, ("content", "text", "original_text", "body",
                                          "original", "原文", "问题原文")), "ticket content")
    return {
        "ticket_id": ticket_id,
        "kind": kind,
        "status": status,
        "review_closed": review_closed,
        "permission": permission,
        "verdict": verdict,
        "re_verdict": re_verdict,
        "readable": readable,
        "receipt": receipt,
        "content": content,
        "seq": index,
    }


def normalize_dispatch(raw, *, closing_id=None, index=0):
    if not isinstance(raw, Mapping):
        raise ValueError(f"Dispatch #{index} must be an object")
    cid = closing_id or closing_number(_pick(raw, ("closing_id", "closing", "closing_no",
                                                   "close_id", "闭场号")))
    tid = ticket_number(_pick(raw, ("ticket_id", "ticket", "ticket_no", "ticket_number", "问题单号")))
    crew = _pick(raw, ("crew", "assignee", "assigned_to", "team", "worker", "handler",
                       "派工对象", "班组", "派工班组", "负责人"))
    if not isinstance(crew, str) or not crew.strip():
        raise ValueError("A dispatch needs a non-empty crew/assignee")
    crew = unicodedata.normalize("NFC", crew).strip()
    if not CREW_PATTERN.fullmatch(crew) or len(crew) > 64:
        raise ValueError("Crew/assignee must be 1–64 characters")
    dispatch_id = _pick(raw, ("dispatch_id", "id", "dispatch_no", "dispatch_number", "派工号", "派工编号"))
    if dispatch_id is not None:
        if not isinstance(dispatch_id, str) or not re.fullmatch(r"[\w][\w.:\-]{0,63}\Z",
                                                                unicodedata.normalize("NFC", dispatch_id).strip(),
                                                                re.UNICODE):
            raise ValueError("dispatch id must be 1–64 word/punctuation characters")
        dispatch_id = unicodedata.normalize("NFC", dispatch_id).strip()
    status_value = _pick(raw, ("status", "dispatch_status", "派工状态"), "assigned")
    token = _clean_token(status_value)
    status = "assigned"
    for state, tokens in DISPATCH_STATUS_TOKENS.items():
        if token in tokens:
            status = state
            break
    else:
        raise ValueError(f"Unknown dispatch status: {status_value!r}")
    created_at = _pick(raw, ("at", "created_at", "dispatched_at", "派工时刻"))
    if created_at is not None:
        created_at = _bounded_int(created_at, "dispatch at")
    return {
        "dispatch_id": dispatch_id,
        "closing_id": cid,
        "ticket_id": tid,
        "crew": crew,
        "status": status,
        "at": created_at,
    }


def normalize_manifest(data, *, tickets_required):
    if not isinstance(data, Mapping):
        raise ValueError("Expected a JSON object")
    closing = closing_number(_pick(data, ("closing_id", "closing", "closing_no", "close_id",
                                          "closing_number", "闭场号", "闭场编号")))
    closed_at = _pick(data, ("closed_at", "close_at", "closing_clock", "closing_time", "闭场时刻"))
    if closed_at is not None:
        closed_at = _bounded_int(closed_at, "closed_at")
    venue = _pick(data, ("venue", "venue_name", "hall", "场馆", "剧场"))
    if venue is not None:
        venue = _normalize_text(venue, "venue", maximum=64)
    raw_tickets = _pick(data, ("tickets", "items", "records", "ticket_list", "问题单"))
    tickets = None
    if raw_tickets is not None:
        if not isinstance(raw_tickets, list):
            raise ValueError("tickets must be a list")
        if not 1 <= len(raw_tickets) <= MAX_TICKETS:
            raise ValueError(f"Provide between 1 and {MAX_TICKETS} tickets")
        seen = set()
        tickets = []
        for index, raw in enumerate(raw_tickets):
            ticket = normalize_ticket(raw, index, closed_at)
            if ticket["ticket_id"] in seen:
                raise ValueError(f"Duplicate ticket number in closing {closing}: {ticket['ticket_id']}")
            seen.add(ticket["ticket_id"])
            tickets.append(ticket)
    elif tickets_required:
        raise ValueError("A closing handover needs a non-empty tickets list")
    raw_dispatches = _pick(data, ("dispatches", "dispatch_orders", "dispatch_list", "派工", "派工单"))
    dispatches = []
    if raw_dispatches is not None:
        if not isinstance(raw_dispatches, list) or len(raw_dispatches) > MAX_TICKETS:
            raise ValueError("dispatches must be a list of at most %d entries" % MAX_TICKETS)
        for index, raw in enumerate(raw_dispatches):
            dispatches.append(normalize_dispatch(raw, closing_id=closing, index=index))
    return {"closing_id": closing, "closed_at": closed_at, "venue": venue or "",
            "tickets": tickets, "dispatches": dispatches}


# ---------------------------------------------------------------------------
# Persistence and derivation
# ---------------------------------------------------------------------------

def _get_batch(db, closing, required=True):
    row = db.execute("SELECT * FROM closing_batches WHERE closing_id=?", (closing,)).fetchone()
    if row is None and required:
        raise ServiceError(404, "closing_unknown", f"No closing batch named {closing}")
    return dict(row) if row is not None else None


def _new_dispatch_id():
    return "DP-" + secrets.token_hex(8)


def _dispatch_projection(row):
    return {
        "dispatch_id": row["dispatch_id"],
        "id": row["dispatch_id"],
        "closing_id": row["closing_id"],
        "ticket_id": row["ticket_id"],
        "crew": row["crew"],
        "status": row["status"],
        "created_at": row["created_at"],
    }


def _receipt_expired(ticket, closed_at):
    if ticket["receipt_expired"]:
        return True
    expires_at = ticket["receipt_expires_at"]
    return expires_at is not None and closed_at is not None and expires_at <= closed_at


def _night_item(ticket, closed_at, dispatch_rows):
    """Redacted night-shift projection for one re-adjudicated forfeiture."""
    triggers = []
    if ticket["permission"] == "restored":
        triggers.append("permission_restored")
    if _receipt_expired(ticket, closed_at):
        triggers.append("receipt_expired")
    if ticket["kind"] != "forfeiture" or not triggers:
        return None
    linked = [_dispatch_projection(d) for d in dispatch_rows]
    receipt = None
    if ticket["receipt_id"] is not None or ticket["receipt_expires_at"] is not None:
        receipt = {
            "id": ticket["receipt_id"],
            "expires_at": ticket["receipt_expires_at"],
            "expired": _receipt_expired(ticket, closed_at),
        }
    return {
        "ticket_id": ticket["ticket_id"],
        "kind": "forfeiture",
        "status": ticket["status"],
        "review_closed": bool(ticket["review_closed"]),
        "permission": ticket["permission"],
        "readable": bool(ticket["readable"]),
        "verdict": ticket["verdict"],
        "re_verdict": ticket["re_verdict"] or "rejudged",
        "triggers": triggers,
        "reasons": triggers,
        "receipt": receipt,
        "dispatch_ids": [d["dispatch_id"] for d in linked],
        "dispatch_id": linked[0]["dispatch_id"] if linked else None,
        "dispatches": linked,
    }


def _assemble(db, closing):
    batch = _get_batch(db, closing)
    ticket_rows = db.execute(
        "SELECT * FROM closing_tickets WHERE closing_id=? ORDER BY seq, ticket_id",
        (closing,)).fetchall()
    dispatch_rows = db.execute(
        "SELECT * FROM closing_dispatches WHERE closing_id=? ORDER BY seq, rowid",
        (closing,)).fetchall()
    tickets = [dict(row) for row in ticket_rows]
    dispatches = [dict(row) for row in dispatch_rows]
    by_ticket = {}
    for dispatch in dispatches:
        by_ticket.setdefault(dispatch["ticket_id"], []).append(dispatch)

    night_items = []
    for ticket in tickets:
        item = _night_item(ticket, batch["closed_at"], by_ticket.get(ticket["ticket_id"], []))
        if item is not None:
            night_items.append(item)
    night_ids = {item["ticket_id"] for item in night_items}

    total = len(tickets)
    forfeiture = sum(1 for t in tickets if t["kind"] == "forfeiture")
    readable = sum(1 for t in tickets if t["readable"])
    raw_completed = sum(1 for t in tickets if t["status"] == "completed")
    bumped = sum(1 for t in tickets
                 if t["status"] == "completed" and t["ticket_id"] in night_ids)
    completed = raw_completed - bumped
    pending = total - completed
    dispatch_count = len(dispatches)
    dispatched_tickets = len({d["ticket_id"] for d in dispatches})

    payload = {
        "schema": "closing-summary/v1",
        "closing_id": closing,
        "venue": batch["venue"],
        "closed_at": batch["closed_at"],
        # The four headline numbers required by the handover entry.
        "total": total,
        "total_count": total,
        "completed": completed,
        "completed_count": completed,
        "pending": pending,
        "pending_count": pending,
        "dispatched": dispatch_count,
        "dispatch_count": dispatch_count,
        "counts": {
            "total": total,
            "completed": completed,
            "pending": pending,
            "dispatched": dispatch_count,
        },
        "tickets": {
            "total": total,
            "problem": total - forfeiture,
            "forfeiture": forfeiture,
            "readable": readable,
            "unreadable": total - readable,
        },
        # Raw desk state before re-adjudication reclassification.
        "completed_raw": raw_completed,
        "pending_raw": total - raw_completed,
        "reclassified_to_pending": bumped,
        "night_shift": {
            "count": len(night_items),
            "ticket_ids": [item["ticket_id"] for item in night_items],
            "items": night_items,
        },
        "dispatches": {
            "count": dispatch_count,
            "ticket_count": dispatched_tickets,
            "items": [_dispatch_projection(d) for d in dispatches],
        },
        "redaction": {
            "forfeiture_original_included": False,
            "excluded_keys": ["content", "text", "original", "原文"],
        },
    }
    state = {
        "closed_at": batch["closed_at"],
        "tickets": [[
            t["ticket_id"], t["kind"], t["status"], int(t["review_closed"]),
            t["permission"], int(t["readable"]), t["verdict"], t["re_verdict"],
            t["receipt_id"], t["receipt_expires_at"], int(t["receipt_expired"]),
        ] for t in tickets],
        "dispatches": [[d["dispatch_id"], d["ticket_id"], d["crew"], d["status"]]
                       for d in dispatches],
    }
    return batch, payload, payload_hash(state)


def _publish(db, closing):
    """Compute the current summary and store a new version only when state changed."""
    _batch, payload, digest = _assemble(db, closing)
    latest = db.execute(
        "SELECT version, state_digest, payload FROM closing_summary_versions "
        "WHERE closing_id=? ORDER BY version DESC LIMIT 1", (closing,)).fetchone()
    if latest is not None and latest["state_digest"] == digest:
        return json.loads(latest["payload"]), True
    version = (latest["version"] if latest is not None else 0) + 1
    generated_at = db.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0]
    document = dict(payload)
    document["version"] = version
    document["generated_at"] = generated_at
    db.execute(
        "INSERT INTO closing_summary_versions(closing_id,version,state_digest,total,"
        "completed,pending,dispatched,payload) VALUES(?,?,?,?,?,?,?,?)",
        (closing, version, digest, document["total"], document["completed"],
         document["pending"], document["dispatched"], encode(document)))
    db.execute("UPDATE closing_batches SET current_version=?, updated_at=CURRENT_TIMESTAMP "
               "WHERE closing_id=?", (version, closing))
    return document, False


def _ingest(db, manifest):
    closing = manifest["closing_id"]
    existing = _get_batch(db, closing, required=False)
    digest = payload_hash({
        "closing_id": closing,
        "closed_at": manifest["closed_at"],
        "venue": manifest["venue"],
        "tickets": manifest["tickets"],
        "dispatches": manifest["dispatches"],
    })
    replayed = existing is not None and existing["source_digest"] == digest
    db.execute(
        "INSERT INTO closing_batches(closing_id,venue,closed_at,source_digest) "
        "VALUES(?,?,?,?) "
        "ON CONFLICT(closing_id) DO UPDATE SET "
        "venue=CASE WHEN excluded.venue<>'' THEN excluded.venue ELSE closing_batches.venue END, "
        "closed_at=COALESCE(excluded.closed_at, closing_batches.closed_at), "
        "source_digest=excluded.source_digest, updated_at=CURRENT_TIMESTAMP",
        (closing, manifest["venue"], manifest["closed_at"], digest))
    for ticket in manifest["tickets"]:
        receipt = ticket["receipt"]
        db.execute(
            "INSERT INTO closing_tickets(closing_id,ticket_id,seq,kind,status,review_closed,"
            "permission,verdict,re_verdict,readable,receipt_id,receipt_expires_at,"
            "receipt_expired,content,content_digest) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(closing_id,ticket_id) DO UPDATE SET seq=excluded.seq, kind=excluded.kind, "
            "status=excluded.status, review_closed=excluded.review_closed, "
            "permission=excluded.permission, verdict=excluded.verdict, re_verdict=excluded.re_verdict, "
            "readable=excluded.readable, receipt_id=excluded.receipt_id, "
            "receipt_expires_at=excluded.receipt_expires_at, receipt_expired=excluded.receipt_expired, "
            "content=excluded.content, content_digest=excluded.content_digest",
            (closing, ticket["ticket_id"], ticket["seq"], ticket["kind"], ticket["status"],
             int(ticket["review_closed"]), ticket["permission"], ticket["verdict"],
             ticket["re_verdict"], int(ticket["readable"]), receipt["id"],
             receipt["expires_at"], int(receipt["expired"]), ticket["content"],
             payload_hash(ticket["content"])))
    for dispatch in manifest["dispatches"]:
        dispatch_id = dispatch["dispatch_id"] or _new_dispatch_id()
        ticket_exists = db.execute(
            "SELECT 1 FROM closing_tickets WHERE closing_id=? AND ticket_id=?",
            (closing, dispatch["ticket_id"])).fetchone()
        if ticket_exists is None:
            raise ServiceError(422, "dispatch_ticket_unknown",
                               f"Dispatch references unknown ticket {dispatch['ticket_id']}")
        seq_row = db.execute(
            "SELECT COALESCE(MAX(seq),-1)+1 FROM closing_dispatches WHERE closing_id=?",
            (closing,)).fetchone()[0]
        db.execute(
            "INSERT INTO closing_dispatches(dispatch_id,closing_id,ticket_id,crew,seq,status) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(dispatch_id) DO UPDATE SET "
            "ticket_id=excluded.ticket_id,crew=excluded.crew,status=excluded.status",
            (dispatch_id, closing, dispatch["ticket_id"], dispatch["crew"], seq_row,
             dispatch["status"]))
    return {"closing_id": closing, "ingested": len(manifest["tickets"]),
            "forfeiture": sum(1 for t in manifest["tickets"] if t["kind"] == "forfeiture"),
            "readable": sum(1 for t in manifest["tickets"] if t["readable"]),
            "dispatches": len(manifest["dispatches"]), "replayed": replayed}


# ---------------------------------------------------------------------------
# Operator actions (db, data) -> result dict
# ---------------------------------------------------------------------------

def ingest_handover(db, data):
    """Persist a desk handover manifest for one closing number."""
    manifest = normalize_manifest(data, tickets_required=True)
    return _ingest(db, manifest)


def build_summary(db, data):
    """Ingest an optional manifest and (re)publish the closing summary.

    The entry point that returns 总单 / 已办结 / 待处理 / 派工数.  Calling it
    again with the same closing state reuses the same summary version.
    """
    manifest = normalize_manifest(data, tickets_required=False)
    closing = manifest["closing_id"]
    if manifest["tickets"] is not None:
        _ingest(db, manifest)
    else:
        batch = _get_batch(db, closing, required=False)
        if batch is None:
            raise ServiceError(404, "closing_unknown",
                               f"Closing {closing} has no handover tickets yet")
        if manifest["closed_at"] is not None or manifest["venue"]:
            db.execute("UPDATE closing_batches SET closed_at=COALESCE(?, closed_at), "
                       "venue=CASE WHEN ?<>'' THEN ? ELSE venue END, updated_at=CURRENT_TIMESTAMP "
                       "WHERE closing_id=?",
                       (manifest["closed_at"], manifest["venue"], manifest["venue"], closing))
    document, replayed = _publish(db, closing)
    return dict(document) | {"replayed": replayed}


def get_summary(db, data):
    """Read the current (or a numbered) published summary by closing number."""
    releases.fields(data, ("closing_id",), ("version",))
    closing = closing_number(data["closing_id"])
    version = data.get("version")
    if version is not None:
        version = releases.integer(version, 1)
        row = db.execute(
            "SELECT payload FROM closing_summary_versions WHERE closing_id=? AND version=?",
            (closing, version)).fetchone()
        if row is None:
            raise ServiceError(404, "closing_version_unknown",
                               f"Closing {closing} has no summary version {version}")
        return json.loads(row["payload"])
    row = db.execute(
        "SELECT v.payload FROM closing_batches b "
        "JOIN closing_summary_versions v ON v.closing_id=b.closing_id AND v.version=b.current_version "
        "WHERE b.closing_id=?", (closing,)).fetchone()
    if row is None:
        raise ServiceError(404, "closing_summary_unknown",
                           f"No published closing summary for {closing}")
    return json.loads(row["payload"])


def list_night_shift(db, data):
    """Return the redacted night-shift checklist (改判单) for a closing."""
    releases.fields(data, ("closing_id",))
    closing = closing_number(data["closing_id"])
    _batch, payload, _digest = _assemble(db, closing)
    night = payload["night_shift"]
    return {"closing_id": closing, "count": night["count"], "ticket_ids": night["ticket_ids"],
            "items": night["items"]}


def dispatch_ticket(db, data):
    """Create a dispatch order (派工) for a closing ticket; the dispatch stays queryable."""
    dispatch = normalize_dispatch(data)
    closing = dispatch["closing_id"]
    _get_batch(db, closing)
    ticket = db.execute("SELECT ticket_id FROM closing_tickets WHERE closing_id=? AND ticket_id=?",
                        (closing, dispatch["ticket_id"])).fetchone()
    if ticket is None:
        raise ServiceError(404, "closing_ticket_unknown",
                           f"Ticket {dispatch['ticket_id']} is not on closing {closing}")
    if dispatch["dispatch_id"] is not None:
        previous = db.execute("SELECT * FROM closing_dispatches WHERE dispatch_id=?",
                              (dispatch["dispatch_id"],)).fetchone()
        if previous is not None:
            prev = dict(previous)
            if (prev["closing_id"], prev["ticket_id"], prev["crew"]) != (
                    closing, dispatch["ticket_id"], dispatch["crew"]):
                raise ServiceError(409, "dispatch_conflict",
                                   "Dispatch identifier was already used for another assignment")
            projection = _dispatch_projection(prev)
            _document, replayed = _publish(db, closing)
            return dict(projection) | {"replayed": True, "summary": _counts(_document)}
    dispatch_id = dispatch["dispatch_id"] or _new_dispatch_id()
    seq = db.execute("SELECT COALESCE(MAX(seq),-1)+1 FROM closing_dispatches WHERE closing_id=?",
                    (closing,)).fetchone()[0]
    db.execute("INSERT INTO closing_dispatches(dispatch_id,closing_id,ticket_id,crew,seq,status) "
               "VALUES(?,?,?,?,?,?)",
               (dispatch_id, closing, dispatch["ticket_id"], dispatch["crew"], seq,
                dispatch["status"]))
    row = db.execute("SELECT * FROM closing_dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone()
    document, _replayed = _publish(db, closing)
    return dict(_dispatch_projection(dict(row))) | {
        "replayed": False, "summary": _counts(document)}


def list_dispatches(db, data):
    """List dispatch orders for a closing, optionally filtered by ticket or status."""
    releases.fields(data, ("closing_id",), ("ticket_id", "status"))
    closing = closing_number(data["closing_id"])
    _get_batch(db, closing)
    sql = "SELECT * FROM closing_dispatches WHERE closing_id=?"
    params = [closing]
    ticket_id = data.get("ticket_id")
    if ticket_id is not None:
        ticket_id = ticket_number(ticket_id)
        sql += " AND ticket_id=?"
        params.append(ticket_id)
    status = data.get("status")
    if status is not None:
        token = _clean_token(status)
        mapped = None
        for state, tokens in DISPATCH_STATUS_TOKENS.items():
            if token in tokens:
                mapped = state
                break
        if mapped is None:
            raise ValueError(f"Unknown dispatch status: {status!r}")
        sql += " AND status=?"
        params.append(mapped)
    sql += " ORDER BY seq, rowid"
    rows = db.execute(sql, params).fetchall()
    items = [_dispatch_projection(dict(row)) for row in rows]
    return {"closing_id": closing, "count": len(items), "dispatches": items, "items": items}


def restore_permission(db, data):
    """Record a permission restoration (权限恢复) for forfeiture tickets.

    Restored tickets become readable and immediately qualify as 改判单 on the
    night-shift checklist; the summary is republished atomically.
    """
    releases.fields(data, ("closing_id",), ("ticket_ids", "actor", "operator", "note"))
    closing = closing_number(data["closing_id"])
    _get_batch(db, closing)
    raw_ids = data.get("ticket_ids")
    if raw_ids is not None:
        if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= MAX_TICKETS:
            raise ValueError("ticket_ids must be a non-empty list")
        target_ids = [ticket_number(value) for value in raw_ids]
        for tid in target_ids:
            row = db.execute(
                "SELECT kind FROM closing_tickets WHERE closing_id=? AND ticket_id=?",
                (closing, tid)).fetchone()
            if row is None:
                raise ServiceError(404, "closing_ticket_unknown",
                                   f"Ticket {tid} is not on closing {closing}")
    else:
        target_ids = [r["ticket_id"] for r in db.execute(
            "SELECT ticket_id FROM closing_tickets WHERE closing_id=? AND kind='forfeiture' "
            "AND permission='restricted' ORDER BY seq, ticket_id", (closing,)).fetchall()]
    restored = []
    for tid in target_ids:
        cursor = db.execute(
            "UPDATE closing_tickets SET permission='restored', readable=1 "
            "WHERE closing_id=? AND ticket_id=? AND permission<>'restored'",
            (closing, tid))
        if cursor.rowcount:
            restored.append(tid)
    document, replayed = _publish(db, closing)
    result = {"closing_id": closing, "restored": restored, "changed": len(restored),
              "replayed": replayed, "summary": _counts(document)}
    for key in ("version", "total", "completed", "pending", "dispatched", "night_shift"):
        result[key] = document[key]
    return result


def _counts(document):
    return {key: document[key] for key in ("version", "total", "completed", "pending",
                                          "dispatched", "night_shift")}
