# api/emails.py — eml_emails listing with per-email extracted-contact counts.
# contact_count = contacts the pipeline extracted from that email (email_staged_links).
import json
from contextlib import closing
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Query

import config
import db
from services.approval import approve_ids
from services import staging
from services.adapters.eml import header_contacts
from services.eml_processor import header_mailboxes
from services.keys import normalize_email

router = APIRouter()

_MAX_SIZE = 500
_DEFAULT_SIZE = 25

def _link_table(con) -> Optional[str]:
    for table in ("email_staged_links", "contact_emails"):
        if con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            return table
    return None

@router.get("/emails")
async def list_emails(
    page: int = Query(1, ge=1),
    size: int = Query(_DEFAULT_SIZE, ge=1, le=_MAX_SIZE),
    q: Optional[str] = None,
    sort: Literal["date", "subject", "sender_name", "contact_count"] = "date",
    dir: Literal["asc", "desc"] = "desc",
):
    con = db.connect()
    try:
        where, params = "1=1", []
        if q and q.strip():
            like = f"%{q.strip()}%"
            where = ("(subject LIKE ? OR sender_name LIKE ? OR sender_email LIKE ? OR receiver_name LIKE ?"
                     " OR to_emails LIKE ? OR cc_emails LIKE ? OR bcc_emails LIKE ?)")
            params = [like] * 7
        link_table = _link_table(con)
        if link_table:
            count_sql = f"(SELECT COUNT(*) FROM {link_table} l WHERE l.email_id = e.id)"
        else:  # pre-v3 schema: no link tables yet — 0, never a fabricated number
            count_sql = "0"
        total = con.execute(
            f"SELECT count(*) FROM eml_emails WHERE {where}", params).fetchone()[0]
        rows = con.execute(
            f"SELECT e.id, e.subject, e.sender_name, e.sender_email, e.date,"
            f"       e.file_name, e.processed_at, e.to_emails, e.cc_emails, e.bcc_emails, {count_sql} AS contact_count"
            f" FROM eml_emails e WHERE {where}"
            f" ORDER BY ({sort} IS NULL), {sort} {dir}, e.id {dir} LIMIT ? OFFSET ?",
            params + [size, (page - 1) * size],
        ).fetchall()
        return {"rows": [dict(r) for r in rows], "total": total, "page": page,
                "pageSize": size,
                "totalPages": (total + size - 1) // size if total else 0}
    finally:
        con.close()


@router.get("/emails/{email_id:int}")
def email_detail(email_id: int):
    with closing(db.connect()) as con:
        message = con.execute(
            "SELECT id, file_name, date, subject, sender_name, sender_email, to_emails, cc_emails,"
            " bcc_emails, body_text, signature_block FROM eml_emails WHERE id = ?", (email_id,)).fetchone()
        if message is None:
            raise HTTPException(404, "Email not found")
        rows = con.execute(
            "SELECT s.id, s.name, s.email, s.company, s.review_status, s.crm_contact_id, s.field_evidence"
            " FROM email_staged_links l JOIN staged_contacts s ON s.id = l.staged_contact_id"
            " WHERE l.email_id = ? ORDER BY s.id", (email_id,))
        contacts = []
        for row in rows:
            contact = dict(row)
            contact["roles"] = staging.email_roles(contact.pop("field_evidence"))
            contacts.append(contact)
        return {**dict(message), "related_contacts": contacts}


def _recover_recipients(con, message):
    participants = []
    for role, column in (("To", "to_emails"), ("Cc", "cc_emails"), ("Bcc", "bcc_emails")):
        if message[column]:
            participants.extend(header_mailboxes(role, message[column]))
    candidates = header_contacts(participants, message["file_name"])
    if not candidates:
        return []
    rows = con.execute(
        "SELECT email, raw_source_data FROM staged_contacts WHERE source_email_id = ?"
        " OR id IN (SELECT staged_contact_id FROM email_staged_links WHERE email_id = ?)",
        (message["id"], message["id"]))
    for row in rows:
        candidates.pop(normalize_email(row["email"]), None)
        # Respect edits and dismissals. The original mailbox can differ from
        # the address now displayed on a reviewed row.
        try:
            raw = json.loads(row["raw_source_data"] or "{}")
            original = raw.get("email_primary") or raw.get("email")
            if isinstance(original, str):
                candidates.pop(normalize_email(original), None)
        except (ValueError, AttributeError, TypeError):
            pass
    if not candidates:
        return []
    result = staging.stage_contacts(
        con, [vars(contact) for contact in candidates.values()], source_type="eml",
        source_file=message["file_name"], source_email_id=message["id"])
    return result["ids"]


@router.post("/emails/recover-recipients")
def recover_recipients(after_id: int = Query(0, ge=0), size: int = Query(50, ge=1, le=100),
                       automatic: bool | None = None):
    """Recover only missing staged mailboxes from saved envelopes, in replay-safe batches."""
    with closing(db.connect()) as con, con:
        con.execute("BEGIN IMMEDIATE")
        messages = con.execute(
            "SELECT id, file_name, to_emails, cc_emails, bcc_emails FROM eml_emails"
            " WHERE id > ? ORDER BY id LIMIT ?", (after_id, size + 1)).fetchall()
        batch = messages[:size]
        ids = [sid for message in batch for sid in _recover_recipients(con, message)]
        result = {"examined": len(batch), "staged": len(ids), "has_more": len(messages) > size,
                  "after_id": batch[-1]["id"] if batch else after_id}
        if automatic is None:
            automatic = config.load()["import_policy"] == "automatic"
        if automatic:
            result.update(approve_ids(con, ids, automatic=True))
        return result
