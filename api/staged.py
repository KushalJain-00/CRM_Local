from pydantic import BaseModel
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, HTTPException, Query

import logging
import math
from contextlib import closing

import db
from services.approval import approve_ids
from services.keys import record_keys
from services.staging import company_only, email_roles

logger = logging.getLogger(__name__)

router = APIRouter()

# ── Schemas ──────────────────────────────────────────────────────────────

class StagedContactIn(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    phone_primary: Optional[str] = None
    phone_secondary: Optional[str] = None
    company: Optional[str] = None
    designation: Optional[str] = None
    address: Optional[str] = None
    city: Optional[str] = None
    pincode: Optional[str] = None
    website: Optional[str] = None
    whatsapp: Optional[str] = None
    position: Optional[str] = None
    files: Optional[str] = None
    email_secondary: Optional[str] = None
    to_emails: Optional[str] = None
    cc_emails: Optional[str] = None
    bcc_emails: Optional[str] = None

class BulkApproveRejectIn(BaseModel):
    staged_ids: List[int]
    action: str  # "approve" or "reject"

# ── DB helper ─────────────────────────────────────────────────────────────

def _exec(con, sql, params=()):
    """Execute SQL with error handling."""
    try:
        cur = con.execute(sql, params)
        con.commit()
        return cur
    except Exception as e:
        con.rollback()
        raise e

def _require_staged_table(con):
    """Live DB is at migration v1 by standing user decision (2026-11-07 board note —
    the v2+ train is gated on an explicit go-ahead). Absent table = actionable 503,
    never a bare 500 and never a fake empty payload."""
    if not con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='staged_contacts'"
    ).fetchone():
        raise HTTPException(
            503,
            "staged_contacts table is not provisioned yet — the staging schema is applied "
            "by the gated migration train (CRM_APPLY_MIGRATIONS=1), which is pending "
            "explicit approval. See docs/INTERFACE_CONTRACTS.md / DECISIONS.md D-030.",
        )

# ── Routes ───────────────────────────────────────────────────────────────

@router.get("/staged-contacts")
async def list_staged_contacts(
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    review_status: Optional[str] = None,
    dedup_status: Optional[str] = None,
    import_status: Optional[str] = None,
    q: Optional[str] = None,
):
    """List staged contacts with optional filtering and pagination."""
    con = db.connect()
    try:
        _require_staged_table(con)
        # Build WHERE clause
        where = "1=1"
        params = []

        if review_status:
            where += " AND review_status = ?"
            params.append(review_status)
        if dedup_status:
            where += " AND dedup_status = ?"
            params.append(dedup_status)
        if import_status:
            where += " AND import_status = ?"
            params.append(import_status)
        if q:
            where += " AND (name LIKE ? OR email LIKE ? OR phone_primary LIKE ? OR company LIKE ?)"
            like = f"%{q}%"
            params.extend([like, like, like, like])

        # Count total
        count_sql = f"SELECT COUNT(*) FROM staged_contacts WHERE {where}"
        total = con.execute(count_sql, params).fetchone()[0]

        # Pagination
        offset = (page - 1) * size
        list_sql = f"""
            SELECT * FROM staged_contacts WHERE {where}
            ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?
        """
        list_params = params + [size, offset]
        rows = con.execute(list_sql, list_params).fetchall()

        contacts = [dict(r) for r in rows]
        for contact in contacts:
            contact["email_roles"] = email_roles(contact["field_evidence"]) if contact["source_type"] == "eml" else []
            contact["company_only"] = company_only(contact)
        return {
            "rows": contacts,
            "total": total,
            "page": page,
            "pageSize": size,
            "totalPages": math.ceil(total / size) if total > 0 else 0,
        }
    finally:
        con.close()

@router.get("/staged-contacts/{staged_id:int}")
async def get_staged_contact(staged_id: int):
    """Get a single staged contact by ID."""
    con = db.connect()
    try:
        _require_staged_table(con)
        row = con.execute("SELECT * FROM staged_contacts WHERE id = ?", (staged_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Staged contact not found")
        return dict(row)
    finally:
        con.close()

# ── Approval core (shared by per-id, bulk and bulk-action endpoints) ────────

def _approve_ids_logged(staged_ids: List[int], *, single: bool = False) -> dict:
    con = db.connect()
    try:
        _require_staged_table(con)
        con.execute("BEGIN IMMEDIATE")
        if single:
            row = con.execute(
                "SELECT review_status FROM staged_contacts WHERE id = ?", (staged_ids[0],)
            ).fetchone()
            if row is None:
                raise HTTPException(404, "staged contact not found")
            if row["review_status"] in ("REJECTED", "DISMISSED"):
                raise HTTPException(409, "contact is closed for review")
        outcome = approve_ids(con, staged_ids)
        con.commit()
        return outcome
    except HTTPException:
        con.rollback()
        raise
    except Exception:
        con.rollback()
        logger.exception("staged approval failed for ids=%s", staged_ids)
        raise HTTPException(500, "could not approve staged contact(s)")
    finally:
        con.close()

@router.post("/staged-contacts/approve")
async def approve_staged_contact(
    body: BulkApproveRejectIn,
):
    """Approve one or more staged contacts (commit to CRM)."""
    if body.action not in ("approve",):
        raise HTTPException(422, "action must be 'approve'")
    outcome = _approve_ids_logged(body.staged_ids)
    return {"ok": True, **outcome}

@router.post("/staged-contacts/bulk-action")
async def bulk_staged_action(
    body: BulkApproveRejectIn,
):
    """Bulk approve or reject staged contacts."""
    if body.action == "approve":
        outcome = _approve_ids_logged(body.staged_ids)
        return {"ok": True, **outcome}
    if body.action in ("reject", "dismiss"):
        con = db.connect()
        try:
            _require_staged_table(con)
            now = db.now_iso()
            for staged_id in body.staged_ids:
                status = "REJECTED" if body.action == "reject" else "DISMISSED"
                import_status = "IMPORT_FAILED" if body.action == "reject" else "NOT_IMPORTED"
                con.execute(
                    "UPDATE staged_contacts SET review_status = ?, import_status = ?, reviewed_at = ?"
                    " WHERE id = ? AND review_status NOT IN ('APPROVED','REJECTED','DISMISSED')",
                    (status, import_status, now, staged_id))
            con.commit()
            return {"ok": True, "action": body.action}
        except HTTPException:
            con.rollback()
            raise
        except Exception:
            con.rollback()
            logger.exception("bulk %s failed for ids=%s", body.action, body.staged_ids)
            raise HTTPException(500, f"could not {body.action} staged contact(s)")
        finally:
            con.close()
    raise HTTPException(422, "action must be 'approve', 'reject' or 'dismiss'")

@router.post("/staged-contacts/{staged_id}/approve")
async def approve_one_staged_contact(staged_id: int):
    """Single-id approve used by the review UI (same core as the bulk endpoint)."""
    outcome = _approve_ids_logged([staged_id], single=True)
    return {"ok": True, **outcome}

def _decide_one(con, staged_id: int, review_status: str, import_status: str) -> bool:
    """Apply a terminal review decision; returns False when the row is missing."""
    now = db.now_iso()
    if review_status == "REJECTED":
        cur = con.execute(
            "UPDATE staged_contacts SET review_status = 'REJECTED', import_status = 'IMPORT_FAILED',"
            " validation_warnings = COALESCE(validation_warnings, '') || '; manually rejected by user',"
            " reviewed_at = ?, updated_at = ? WHERE id = ? AND review_status <> 'APPROVED'",
            (now, now, staged_id))
    elif review_status == "DISMISSED":
        cur = con.execute(
            "UPDATE staged_contacts SET review_status = 'DISMISSED', import_status = 'NOT_IMPORTED',"
            " reviewed_at = ?, updated_at = ? WHERE id = ? AND review_status <> 'APPROVED'",
            (now, now, staged_id))
    else:
        raise AssertionError(f"unhandled decision {review_status}")
    return cur.rowcount > 0

@router.post("/staged-contacts/{staged_id}/reject")
async def reject_staged_contact(
    staged_id: int,
):
    """Reject a staged contact (canonical CRM stays untouched)."""
    con = db.connect()
    try:
        _require_staged_table(con)
        if not _decide_one(con, staged_id, "REJECTED", "IMPORT_FAILED"):
            exists = con.execute(
                "SELECT 1 FROM staged_contacts WHERE id = ?", (staged_id,)).fetchone()
            con.close()
            if exists:
                raise HTTPException(409, "cannot reject an already-approved staged contact")
            raise HTTPException(404, "Staged contact not found")
        con.commit()
        return {"ok": True, "review_status": "REJECTED"}
    finally:
        con.close()

@router.post("/staged-contacts/{staged_id}/dismiss")
async def dismiss_staged_contact(
    staged_id: int,
):
    """Dismiss a staged contact (remove from queue, keep data for audit)."""
    con = db.connect()
    try:
        _require_staged_table(con)
        if not _decide_one(con, staged_id, "DISMISSED", "NOT_IMPORTED"):
            exists = con.execute(
                "SELECT 1 FROM staged_contacts WHERE id = ?", (staged_id,)).fetchone()
            con.close()
            if exists:
                raise HTTPException(409, "cannot dismiss an already-approved staged contact")
            raise HTTPException(404, "Staged contact not found")
        con.commit()
        return {"ok": True, "review_status": "DISMISSED"}
    finally:
        con.close()

_STAGED_EDITABLE = {
    "name", "email", "phone_primary", "phone_secondary", "company",
    "designation", "address", "city", "pincode", "website", "whatsapp",
    "position", "files", "email_secondary", "to_emails", "cc_emails", "bcc_emails",
}

class StagedFieldsIn(BaseModel):
    fields: Dict[str, Any]

def _apply_field_edits(con, staged_id: int, fields: dict) -> bool:
    unknown = sorted(set(fields) - _STAGED_EDITABLE)
    if unknown:
        raise HTTPException(422, f"unknown fields: {', '.join(unknown)}")
    if not fields:
        return False
    fields = {k: v for k, v in fields.items() if v is not None}
    if not fields:
        return False
    _STAGED_KEY = {"name": "name_key", "email": "email_key",
                   "phone_primary": "phone_key", "company": "company_key",
                   "website": "website_key"}
    set_clause = ", ".join(f"{k} = ?" for k in fields)
    vals = list(fields.values()) + [staged_id]
    cur = con.execute(
        f"UPDATE staged_contacts SET {set_clause}, updated_at = datetime('now') WHERE id = ?", vals)
    key_fields = {k for k in fields if k in _STAGED_KEY}
    if key_fields:
        row = con.execute(
            "SELECT name, email, phone_primary, company, website FROM staged_contacts WHERE id = ?",
            (staged_id,)).fetchone()
        keys = record_keys({"name": row[0], "email": row[1], "email_primary": row[1],
                            "phone_primary": row[2], "company": row[3], "website": row[4]})
        for k in key_fields:
            con.execute(f"UPDATE staged_contacts SET {_STAGED_KEY[k]} = ? WHERE id = ?",
                        (keys[_STAGED_KEY[k]], staged_id))
    return cur.rowcount > 0

@router.patch("/staged-contacts/{staged_id}")
async def patch_staged_contact(
    staged_id: int,
    body: StagedFieldsIn,
):
    """Patch a staged contact's fields before approval (frontend edit drawer)."""
    con = db.connect()
    try:
        _require_staged_table(con)
        exists = con.execute(
            "SELECT 1 FROM staged_contacts WHERE id = ?", (staged_id,)).fetchone()
        if not exists:
            raise HTTPException(404, "Staged contact not found")
        if not _apply_field_edits(con, staged_id, body.fields or {}):
            raise HTTPException(422, "no fields to update")
        con.commit()
        return {"ok": True}
    except HTTPException:
        con.close()
        raise
    except Exception:
        con.rollback()
        con.close()
        logger.exception("PATCH staged-contacts/%s failed", staged_id)
        raise HTTPException(500, "could not update staged contact")

@router.post("/staged-contacts/{staged_id}/edit")
async def edit_staged_contact(
    staged_id: int,
    body: StagedContactIn,
):
    """Edit a staged contact's fields before approval."""
    fields = {k: v for k, v in body.model_dump().items() if v is not None}
    con = db.connect()
    try:
        _require_staged_table(con)
        exists = con.execute(
            "SELECT 1 FROM staged_contacts WHERE id = ?", (staged_id,)).fetchone()
        if not exists:
            raise HTTPException(404, "Staged contact not found")
        if not _apply_field_edits(con, staged_id, fields):
            return {"ok": False, "error": "No fields to update"}
        con.commit()
        return {"ok": True}
    finally:
        con.close()

@router.get("/staged-contacts/dedup-check")
async def check_staged_dedup(
    email: Optional[str] = None,
    phone: Optional[str] = None,
    name: Optional[str] = None,
):
    """Check for duplicates among staged contacts and existing CRM contacts."""
    con = db.connect()
    try:
        _require_staged_table(con)
        keys = record_keys({"email": email, "phone_primary": phone, "name": name})
        live = "deleted_at IS NULL" if "deleted_at" in db._table_cols(con, "contacts") else "1=1"
        duplicate_reason = None
        for column, label in (("email_key", "email"), ("phone_key", "phone")):
            value = keys[column]
            if not value:
                continue
            if con.execute(
                f"SELECT 1 FROM contacts WHERE {live} AND {column} = ? LIMIT 1", (value,)
            ).fetchone():
                duplicate_reason = label
                break
            if con.execute(
                f"SELECT 1 FROM staged_contacts WHERE {column} = ? LIMIT 1 OFFSET 1", (value,)
            ).fetchone():
                duplicate_reason = f"{label} (within staged)"
                break

        return {
            "is_duplicate": duplicate_reason is not None,
            "duplicate_reason": duplicate_reason,
        }
    finally:
        con.close()

@router.post("/staged-contacts/{staged_id}/merge")
async def merge_staged_contact(
    staged_id: int,
):
    """Merge a staged contact with existing CRM contact (local-wins semantics)."""
    outcome = _approve_ids_logged([staged_id], single=True)
    if outcome["already_approved"]:
        return {"ok": True, "merged": False, "new": False, "already_approved": True}
    with closing(db.connect()) as con:
        status = con.execute(
            "SELECT import_status FROM staged_contacts WHERE id = ?", (staged_id,)
        ).fetchone()[0]
    return {"ok": True, "merged": status == "EXISTING_CONTACT_ENRICHED",
            "new": status == "NEW_CONTACT_CREATED"}
