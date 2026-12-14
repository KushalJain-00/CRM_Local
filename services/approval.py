"""Canonical writes for manual and policy-driven staging approval."""
import db
from services.company_lookup import CompanyDirectory
from services.keys import name_key, normalize_email, phone_key, record_keys
from services.staging import company_only, email_roles


_CONTACT_FIELD_MAP = {
    "name": "name", "email": "email_primary", "email_secondary": "email_secondary",
    "phone_primary": "phone_primary", "phone_secondary": "phone_secondary",
    "company": "company", "designation": "designation",
    "address": "address", "city": "city", "pincode": "pincode",
    "website": "website", "whatsapp": "whatsapp",
    "position": "position", "source_file": "source_file",
}

def _canon_keys(sc) -> dict:
    """Dedup keys for a new canonical contact, always from the authoritative
    normalizers — identical to what staged rows were written with."""
    return record_keys(dict(sc))

def _secondary_phone(value):
    return value.split(",", 1)[0].strip() if value else None


def _enrich_existing(con, existing_id: int, sc) -> None:
    """Local-wins merge: only fill fields that are empty in the canonical row.

    Key-bearing columns are recomputed after filling so canonical rows never
    carry NULL keys for populated values."""
    for staged_col, canon_col in _CONTACT_FIELD_MAP.items():
        val = sc[staged_col] if staged_col in sc.keys() else None
        if staged_col == "phone_secondary":
            val = _secondary_phone(val)
        if val is None:
            continue
        existing_val = con.execute(
            f"SELECT {canon_col} FROM contacts WHERE id = ?", (existing_id,)).fetchone()[0]
        if existing_val == "" or existing_val is None:
            con.execute(f"UPDATE contacts SET {canon_col} = ? WHERE id = ?", (val, existing_id))
    # Self-heal: canonical rows never carry NULL keys for populated values.
    row = con.execute(
        "SELECT name, email_primary, phone_primary, company, website FROM contacts WHERE id = ?",
        (existing_id,)).fetchone()
    keys = record_keys(dict(row))
    con.execute(
        "UPDATE contacts SET name_key = ?, email_key = ?, phone_key = ?, company_key = ?, website_key = ?"
        " WHERE id = ?",
        (keys["name_key"], keys["email_key"], keys["phone_key"], keys["company_key"], keys["website_key"],
         existing_id))

def _find_contact_by_identity(con, email, phone, name):
    """Shared identity lookup for approval/merge. Email matches
    case/space-insensitively (legacy rows may predate email_key); phone matches
    through the authoritative key."""
    live = "deleted_at IS NULL" if "deleted_at" in db._table_cols(con, "contacts") else "1=1"
    existing = None
    e = normalize_email(email)
    if e:
        existing = con.execute(
            f"SELECT id FROM contacts WHERE {live} AND lower(trim(email_primary)) = ?"
            " ORDER BY id LIMIT 1", (e,)).fetchone()
    if existing is None:
        pk = phone_key(phone)
        if pk:
            matches = con.execute(
                f"SELECT id, email_primary, name FROM contacts WHERE {live} AND phone_key = ? LIMIT 2",
                (pk,)).fetchall()
            if len(matches) == 1:
                match = matches[0]
                # Office switchboards and family phones are shared. Never
                # collapse two distinct mailbox owners on the phone alone.
                if not ((e and match["email_primary"] and e != normalize_email(match["email_primary"]))
                        or (name and match["name"] and name_key(name) != name_key(match["name"]))):
                    existing = match
    return existing


def _insert_contact(con, sc) -> int:
    keys = _canon_keys(sc)
    now = db.now_iso()
    cur = con.execute(
        """INSERT INTO contacts (
            name, email_primary, email_secondary, phone_primary, phone_secondary,
            company, designation, address, city, pincode, website, whatsapp,
            position, files, email_key, phone_key, name_key, company_key,
            website_key, source_file, source_row, extraction_run_id, field_origin,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            sc["name"], sc["email"], sc["email_secondary"], sc["phone_primary"],
            _secondary_phone(sc["phone_secondary"]), sc["company"], sc["designation"], sc["address"],
            sc["city"], sc["pincode"], sc["website"], sc["whatsapp"],
            sc["position"], sc["files"], keys["email_key"], keys["phone_key"],
            keys["name_key"], keys["company_key"], keys["website_key"],
            sc["source_file"], sc["source_row"], sc["extraction_run_id"],
            # contacts.field_origin ← staged.field_evidence: the v4 backfill copies
            # eml_contacts.field_origin (per-field "ai"/"local" JSON) into field_evidence;
            # for native-staged rows this carries whatever provenance the adapter had.
            sc["field_evidence"], now, now,
        ),
    )
    return int(cur.lastrowid)

def approve_ids(con, staged_ids: list[int]) -> dict:
    """Approve staged rows into canonical contacts. Returns per-row outcomes."""
    approved = already = failed = 0
    companies = CompanyDirectory(con)
    for staged_id in staged_ids:
        sc = con.execute("SELECT * FROM staged_contacts WHERE id = ?", (staged_id,)).fetchone()
        if sc is None or sc["review_status"] in ("REJECTED", "DISMISSED"):
            failed += 1
            continue
        if sc["review_status"] == "APPROVED":
            already += 1  # replay-safe: never double-commit
            continue
        if company_only(sc):
            now = db.now_iso()
            company_id = companies.resolve(sc["company"], sc["website"], now=now)
            if company_id is None:
                failed += 1
                continue
            # import_status describes contact creation. A standalone company
            # has no associated person and must never create a blank contact.
            con.execute(
                "UPDATE staged_contacts SET review_status='APPROVED', pushed_to_crm=1,"
                " field_evidence=json_set(field_evidence, '$.company_id', ?),"
                " reviewed_at=?, updated_at=? WHERE id=?", (company_id, now, now, staged_id))
            approved += 1
            continue
        existing = _find_contact_by_identity(con, sc["email"], sc["phone_primary"], sc["name"])

        if existing:
            _enrich_existing(con, existing["id"], sc)
            contact_id = existing["id"]
            import_status = "EXISTING_CONTACT_ENRICHED"
        else:
            contact_id = _insert_contact(con, sc)
            import_status = "NEW_CONTACT_CREATED"

        now = db.now_iso()
        contact = con.execute("SELECT company_id, company, website FROM contacts WHERE id = ?",
                              (contact_id,)).fetchone()
        if contact["company"] and not contact["company_id"]:
            site = contact["website"] if contact["company"] == sc["company"] else None
            company_id = companies.resolve(contact["company"], site, now=now)
            con.execute("UPDATE contacts SET company_id = ? WHERE id = ?", (company_id, contact_id))
        if sc["source_type"] == "eml":
            roles = set(email_roles(sc["field_evidence"]))
            origin = ("sender" if roles & {"From", "Reply-To"} else
                      "recipient" if roles & {"To", "Cc", "Bcc"} else "staged")
            con.execute(
                "INSERT OR IGNORE INTO contact_emails (contact_id, email_id, origin, created_at)"
                " SELECT ?, id, ?, ? FROM eml_emails WHERE id = ? OR id IN"
                " (SELECT email_id FROM email_staged_links WHERE staged_contact_id = ?)",
                (contact_id, origin, now, sc["source_email_id"], staged_id))
        con.execute(
            "UPDATE staged_contacts SET review_status = 'APPROVED', import_status = ?,"
            " crm_contact_id = ?, pushed_to_crm = 1, reviewed_at = ?, updated_at = ? WHERE id = ?",
            (import_status, contact_id, now, now, staged_id))
        approved += 1
    return {"approved": approved, "already_approved": already, "failed": failed}
