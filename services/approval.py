"""Canonical writes for manual and policy-driven staging approval."""
import json

import db
from services import dedup, staging, validation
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
    current = dict(con.execute("SELECT * FROM contacts WHERE id=?", (existing_id,)).fetchone())
    changes = {}
    source = staging.read_email_evidence(sc["field_evidence"])
    proof = staging.read_email_evidence(current["field_origin"])
    origins = staging.read_email_evidence(proof.get("field_origin"))
    incoming = staging.read_email_evidence(source.get("field_origin"))
    for staged_col, canon_col in _CONTACT_FIELD_MAP.items():
        value = sc[staged_col]
        if staged_col == "phone_secondary":
            value = _secondary_phone(value)
        if not value or current[canon_col]:
            continue
        changes[canon_col] = value
        if canon_col in source:
            proof[canon_col] = source[canon_col]
        origin = incoming.get(canon_col) or incoming.get("source")
        if origin:
            origins[canon_col] = origin
    if changes:
        if origins:
            proof["field_origin"] = origins
        if proof:
            changes["field_origin"] = json.dumps(proof)
        changes["updated_at"] = db.now_iso()
    changes.update(record_keys({**current, **changes}))
    columns = ", ".join(f"{key} = ?" for key in changes)
    con.execute(f"UPDATE contacts SET {columns} WHERE id = ?", [*changes.values(), existing_id])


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

def _automatic_target(con, sc):
    """Return (eligible, existing contact). Recheck inside the write transaction.

    Earlier rows of this same file may already have changed the match set.
    Never choose arbitrarily between multiple owners of a mailbox or phone.
    """
    if sc["pushed_to_crm"] or sc["crm_contact_id"] or sc["import_status"] != "NOT_IMPORTED":
        return False, None
    if company_only(sc):
        return not validation.validate_record(dict(sc), record_type="company"), None
    if sc["validation_status"] != "VALID" or sc["validation_warnings"]:
        return False, None
    record = dict(sc)
    record["email_primary"] = record.pop("email")
    keys = record_keys(record)
    if not (keys["email_key"] or keys["phone_key"]) or validation.validate_record(record):
        return False, None
    band, ids = staging._dedup_vs_canonical(con, record)
    if not ids:
        return band == dedup.UNIQUE, None
    matches = [con.execute("SELECT * FROM contacts WHERE id=?", (cid,)).fetchone() for cid in ids]
    if keys["email_key"]:
        owners = [r for r in matches if normalize_email(r["email_primary"]) == keys["email_key"]]
        if len(owners) == 1 and dedup.compare(record, dict(owners[0]))["band"] == dedup.EXACT_DUPLICATE:
            if (keys["company_key"] and owners[0]["company_key"]
                    and keys["company_key"] != owners[0]["company_key"]):
                return False, None
            # Don't add another person's phone to an existing contact.
            if (not owners[0]["phone_key"] and keys["phone_key"]
                    and any(r["phone_key"] == keys["phone_key"] for r in matches)):
                return False, None
            return True, owners[0]
        if owners:
            return False, None
        # Distinct named mailbox owners may share an office switchboard.
        if all(r["email_key"] and r["name_key"] and keys["name_key"]
               and r["name_key"] != keys["name_key"] for r in matches):
            return True, None
    if len(matches) == 1 and band == dedup.EXACT_DUPLICATE:
        match = matches[0]
        if not (keys["email_key"] and match["email_primary"]):
            return True, match
    return False, None


def approve_ids(con, staged_ids: list[int], *, automatic=False) -> dict:
    """Approve staged rows into canonical contacts. Returns per-row outcomes."""
    approved = already = failed = 0
    created = matched = company_count = 0
    companies = CompanyDirectory(con)
    for staged_id in staged_ids:
        sc = con.execute("SELECT * FROM staged_contacts WHERE id = ?", (staged_id,)).fetchone()
        if sc is None or sc["review_status"] in ("REJECTED", "DISMISSED"):
            failed += 1
            continue
        if sc["review_status"] == "APPROVED":
            already += 1  # replay-safe: never double-commit
            continue
        if automatic:
            eligible, existing = _automatic_target(con, sc)
            if not eligible:
                con.execute(
                    "UPDATE staged_contacts SET review_status='NEEDS_REVIEW',"
                    " validation_warnings=coalesce(validation_warnings, ?) WHERE id=?",
                    (json.dumps(["Automatic import skipped: ambiguous or invalid identity"]), staged_id))
                failed += 1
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
            company_count += 1
            continue
        if not automatic:
            existing = _find_contact_by_identity(con, sc["email"], sc["phone_primary"], sc["name"])

        if existing:
            matched += 1
            _enrich_existing(con, existing["id"], sc)
            contact_id = existing["id"]
            import_status = "EXISTING_CONTACT_ENRICHED"
        else:
            created += 1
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
    if automatic:
        return {"new": created, "merged": matched, "companies": company_count, "skipped": failed + already}
    return {"approved": approved, "already_approved": already, "failed": failed}
