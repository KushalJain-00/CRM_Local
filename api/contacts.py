# api/contacts.py — canonical contacts list/search/edit (D-032: user-authored
# CRUD only; file intake writes via staging approval, D-007).
import logging
import re
import sqlite3
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response

from export import contacts_to_xlsx, emails_to_xlsx
from pydantic import BaseModel

import db
from services.company_lookup import CompanyDirectory
from services.keys import normalize_email, record_keys
from services.staging import email_roles, read_email_evidence
from services.validation import validate_email

logger = logging.getLogger(__name__)
router = APIRouter()

_SORT_ALLOWLIST = {"id", "name", "email_primary", "phone_primary", "company", "created_at"}
_MAX_SIZE = 1000
_DEFAULT_SIZE = 25
_EDITABLE_FIELDS = {
    "name", "email_primary", "email_secondary", "phone_primary", "phone_secondary",
    "company", "designation", "address", "city", "pincode", "website",
    "whatsapp", "position", "files", "products_misc",
}


class ContactFieldsIn(BaseModel):
    fields: dict[str, str | None]




def _has_deleted_at(con) -> bool:
    return any(r[1] == "deleted_at" for r in con.execute("PRAGMA table_info(contacts)").fetchall())


def _live_clause(con) -> str:
    return "deleted_at IS NULL" if _has_deleted_at(con) else "1=1"


ContactFilter = Literal["", "has_email", "has_phone", "no_company"]
_FILTERS = {
    "": "1=1",
    "has_email": "trim(coalesce(email_primary, '')) <> ''",
    "has_phone": "trim(coalesce(phone_primary, '')) <> ''",
    "no_company": "trim(coalesce(company, '')) = ''",
}
_MAX_EXPORT_ROWS = 100_000


def _contact_query(con, q, filter, sort, direction):
    if sort not in _SORT_ALLOWLIST:
        raise HTTPException(422, f"sort must be one of {sorted(_SORT_ALLOWLIST)}")
    where = f"({_live_clause(con)}) AND ({_FILTERS[filter]})"
    params = []
    if q and q.strip():
        like = f"%{q.strip()}%"
        where += " AND (name LIKE ? OR email_primary LIKE ? OR email_secondary LIKE ? OR phone_primary LIKE ? OR company LIKE ?)"
        params.extend([like] * 5)
    order = f"{sort} {direction}, id {direction}"
    return where, params, order


def _has_staging(con):
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'staged_contacts'"
    ).fetchone() is not None


def _source_aliases(secondary, proof):
    if secondary:
        yield secondary
    extra = proof.get("additional_emails")
    if isinstance(extra, list):
        yield from (a for a in extra if isinstance(a, str))


def _email_sources(con, where, params, *, limit=-1):
    if not _has_staging(con):
        return []
    rows = con.execute(
        """SELECT s.crm_contact_id, s.id AS staged_contact_id, s.source_email_id, s.source_file,
                  s.dedup_status, s.pushed_to_crm, s.created_at, s.field_evidence,
                  COALESCE(s.to_emails, e.to_emails) AS to_emails,
                  COALESCE(s.cc_emails, e.cc_emails) AS cc_emails,
                  COALESCE(s.bcc_emails, e.bcc_emails) AS bcc_emails,
                  s.phone_secondary AS source_secondary_phones, s.email_secondary
           FROM staged_contacts s LEFT JOIN eml_emails e ON e.id = s.source_email_id
           WHERE s.source_type = 'eml' AND s.crm_contact_id IN ("""
        + where + ") ORDER BY s.id DESC LIMIT ?", [*params, limit],
    )
    sources = []
    for row in rows:
        source = dict(row)
        proof = read_email_evidence(source.pop("field_evidence"))
        source["email_role"] = ", ".join(email_roles(proof))
        addresses = _source_aliases(source.pop("email_secondary"), proof)
        source["source_secondary_emails"] = ", ".join(dict.fromkeys(addresses))
        sources.append(source)
    return sources


def _contact_email_fields(con, where, params):
    for primary, secondary in con.execute(
        f"SELECT email_primary, email_secondary FROM contacts WHERE {where}", params
    ):
        yield primary
        yield secondary
    # A linked message can hold more aliases than fit on the contact. Its
    # recipient lists belong to other people and must not bypass the filters.
    if _has_staging(con):
        for secondary, evidence in con.execute(
            f"""SELECT email_secondary, field_evidence FROM staged_contacts
                WHERE source_type = 'eml' AND review_status = 'APPROVED'
                  AND crm_contact_id IN (SELECT id FROM contacts WHERE {where})""", params
        ):
            yield from _source_aliases(secondary, read_email_evidence(evidence))


def _unique_contact_emails(con, where, params):
    addresses = set()
    for field in _contact_email_fields(con, where, params):
        # Manually edited fields can contain lists or display names.
        for token in re.split(r"[\s,;<>]+", field or ""):
            address = normalize_email(token)
            if "@" not in address or address in addresses:
                continue
            if any(issue["category"] == "INVALID" for issue in validate_email(address)):
                continue
            addresses.add(address)
            if len(addresses) > _MAX_EXPORT_ROWS:
                raise HTTPException(422, f"Refine the filter to export at most {_MAX_EXPORT_ROWS:,} unique emails")
    if not addresses:
        raise HTTPException(422, "No email addresses found for these contacts.")
    return sorted(addresses)


@router.get("/contacts")
async def list_contacts(
    page: int = Query(1, ge=1),
    size: int = Query(_DEFAULT_SIZE, ge=1, le=_MAX_SIZE),
    q: Optional[str] = None,
    sort: str = Query("id"),
    dir: Literal["asc", "desc"] = Query("desc"),
    filter: ContactFilter = Query(""),
):
    con = db.connect()
    try:
        where, params, order = _contact_query(con, q, filter, sort, dir)
        total = con.execute(f"SELECT count(*) FROM contacts WHERE {where}", params).fetchone()[0]
        rows = con.execute(
            f"SELECT * FROM contacts WHERE {where} ORDER BY {order}"
            " LIMIT ? OFFSET ?",
            params + [size, (page - 1) * size],
        ).fetchall()
        contacts = [_public(r) for r in rows]
        return {"rows": contacts, "total": total, "page": page,
                "pageSize": size,
                "totalPages": (total + size - 1) // size if total else 0}
    finally:
        con.close()


@router.get("/contacts/export")
def export_contacts(
    q: str | None = None,
    filter: ContactFilter = "",
    sort: str = "id",
    dir: Literal["asc", "desc"] = "desc",
    emails_only: bool = False,
):
    con = db.connect()
    try:
        where, params, order = _contact_query(con, q, filter, sort, dir)
        con.execute("BEGIN")
        if emails_only:
            addresses = _unique_contact_emails(con, where, params)
        else:
            total = con.execute(f"SELECT count(*) FROM contacts WHERE {where}", params).fetchone()[0]
            if total > _MAX_EXPORT_ROWS:
                raise HTTPException(422, "Refine the filter to export at most 100,000 contacts")
            rows = con.execute(
                f"SELECT * FROM contacts WHERE {where} ORDER BY {order}", params
            ).fetchall()
            sources = _email_sources(con, f"SELECT id FROM contacts WHERE {where}", params, limit=_MAX_EXPORT_ROWS + 1)
            if len(sources) > _MAX_EXPORT_ROWS:
                raise HTTPException(422, "Refine the filter to export at most 100,000 email sources")
    finally:
        con.close()
    if emails_only:
        filename, data = "emails.xlsx", emails_to_xlsx(addresses)
    else:
        filename = "contacts.xlsx"
        data = contacts_to_xlsx([dict(row) for row in rows], email_sources=sources)
    return Response(
        data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/contacts/{contact_id}")
async def get_contact(contact_id: int):
    con = db.connect()
    try:
        live = _live_clause(con)
        row = con.execute(
            f"SELECT * FROM contacts WHERE id = ? AND {live}", (contact_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "contact not found")
        return {**_public(row),
                "email_sources": _email_sources(con, "SELECT ?", (contact_id,))}
    finally:
        con.close()


@router.patch("/contacts/{contact_id}")
async def update_contact(contact_id: int, body: ContactFieldsIn):
    fields = body.fields or {}
    unknown = sorted(set(fields) - _EDITABLE_FIELDS)
    if unknown:
        raise HTTPException(422, f"unknown fields: {', '.join(unknown)}")
    if not fields:
        raise HTTPException(422, "no fields to update")
    con = db.connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        live = _live_clause(con)
        row = con.execute(
            f"SELECT id, company, company_id FROM contacts WHERE id = ? AND {live}", (contact_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "contact not found")
        sets, vals = ["updated_at = ?"], [db.now_iso()]
        for key, val in fields.items():
            sets.append(f"{key} = ?")
            vals.append(val)
        contact_cols = {r[1] for r in con.execute("PRAGMA table_info(contacts)").fetchall()}
        keys = record_keys(fields)
        for source, col in (("email_primary", "email_key"), ("phone_primary", "phone_key"),
                            ("name", "name_key"), ("company", "company_key"), ("website", "website_key")):
            if source in fields and col in contact_cols:
                sets.append(f"{col} = ?")
                vals.append(keys[col])
        if "company" in fields and (fields["company"] != row["company"] or not row["company_id"]):
            sets.append("company_id = ?")
            vals.append(CompanyDirectory(con).resolve(str(fields["company"] or ""),
                                                      fields.get("website"), now=db.now_iso()))
        vals.append(contact_id)
        con.execute(f"UPDATE contacts SET {', '.join(sets)} WHERE id = ?", vals)
        con.commit()
        updated = con.execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
        return {"ok": True, "contact": _public(updated)}
    except HTTPException:
        raise
    except sqlite3.Error:
        con.rollback()
        logger.exception("contacts PATCH failed for id=%s", contact_id)
        raise HTTPException(500, "could not update contact")
    finally:
        con.close()


@router.delete("/contacts/{contact_id}")
async def delete_contact(contact_id: int):
    """D-014: soft-delete (deleted_at), never a hard DELETE of the row."""
    con = db.connect()
    try:
        if not _has_deleted_at(con):
            raise HTTPException(409, "soft-delete column missing — run the migration train first")
        cur = con.execute(
            "UPDATE contacts SET deleted_at = datetime('now')"
            " WHERE id = ? AND deleted_at IS NULL",
            (contact_id,))
        if cur.rowcount == 0:
            exists = con.execute(
                "SELECT 1 FROM contacts WHERE id = ? AND deleted_at IS NULL", (contact_id,)).fetchone()
            if exists:
                raise HTTPException(409, "contact already deleted")
            raise HTTPException(404, "contact not found")
        con.commit()
        return {"ok": True, "deleted": contact_id}
    finally:
        con.close()


def _public(row: sqlite3.Row) -> dict:
    d = dict(row)
    d.pop("deleted_at", None)  # soft-delete bookkeeping is not API surface
    return d
