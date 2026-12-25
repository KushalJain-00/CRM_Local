# services/extract.py — THE extraction lifecycle. One pipeline, two entry points.
#
# Upload (intake) and folder scan (pipeline) both call process_source():
#   adapter parse → deterministic Layer-1 → optional contract-validated AI →
#   normalized contacts → staging and import policy → email/ledger bookkeeping.
# Neither caller re-implements any step; both only decide *which* files and
# report per-file outcomes. Deterministic results are never discarded; the
# AI stage fills gaps and is gated by the crm-extraction.v1 contract.
import asyncio
import json
import os
from dataclasses import dataclass, field

import config
import db
import llm
from services import staging
from services.approval import approve_ids
from services.contract import SCHEMA_VERSION, validate_extraction_result
from services.dedup import UNIQUE
from services.keys import record_keys
from services.adapters import get_adapter, NormalizedContact
from services.eml_processor import FIELD_KEYS, build_llm_prompt
from services.prompts import store as prompt_store
from services.eml_fields import evidence
from services.ai_assist import assist_document
from services.structured_eml import RetryableExtractionError, extract_rows, retain_body_mailboxes
from services.limits import file_size_limit


@dataclass
class FileOutcome:
    path: str                      # absolute
    name: str                      # basename
    status: str                    # "OK" | "ERROR"
    adapter: str = ""
    contacts_found: int = 0
    staged: int = 0
    needs_review: int = 0
    duplicates: int = 0
    imported: int = 0
    matched: int = 0
    companies: int = 0
    skipped: int = 0
    warnings: list[str] = field(default_factory=list)
    error: str | None = None


def _mark_error(con, path: str, exc: Exception, *, ledger_path: str) -> None:
    try:
        st = os.stat(path)
        size, mtime = st.st_size, st.st_mtime
    except OSError:
        size, mtime = 0, 0
    try:
        status = "retry" if isinstance(exc, RetryableExtractionError) else "error"
        db.mark_processed(con, ledger_path, size, mtime, status, str(exc)[:300])
    except Exception:
        pass


def _enrich_documents(contacts, candidates, name, *, match_names=False):
    indexed = {}

    def index(contact):
        keys = record_keys(vars(contact))
        for key in ("email_key", "phone_key", "name_key"):
            if keys[key]:
                indexed.setdefault((key, keys[key]), {})[id(contact)] = contact

    for contact in contacts:
        index(contact)
    for candidate in candidates:
        keys = record_keys(candidate)
        matches = {id(match): match for key in ("email_key", "phone_key")
                   for match in indexed.get((key, keys[key]), {}).values()}
        if match_names:
            if keys["email_key"]:
                matches = indexed.get(("email_key", keys["email_key"]), {}) or {
                    i: c for i, c in matches.items() if not c.email_primary}
            if not matches and keys["name_key"]:
                matches = {i: c for i, c in indexed.get(("name_key", keys["name_key"]), {}).items()
                           if not (keys["email_key"] and c.email_primary)
                           and not (candidate.get("company") and c.company and candidate["company"] != c.company)}
                if len(matches) != 1:
                    matches = {}
        if matches:
            if len(matches) != 1:
                continue
            contact = next(iter(matches.values()))
            previous_email = record_keys(vars(contact))["email_key"]
            if previous_email and keys["email_key"] and previous_email != keys["email_key"]:
                continue
            for key, value in candidate.items():
                if key in ("field_origin", "field_evidence", "confidence", "source_sheet", "source_row") or not value or getattr(contact, key):
                    continue
                setattr(contact, key, value)
                contact.field_origin = {**(contact.field_origin or {}), key: "ai"}
                evidence = candidate["field_evidence"].get(key)
                if evidence:
                    contact.field_evidence = {**(contact.field_evidence or {}), key: evidence}
            index(contact)
        else:
            contact = NormalizedContact(source_file=name, **candidate)
            contacts.append(contact)
            index(contact)


def _grounded_eml(payload, parsed):
    if not isinstance(payload, dict) or set(payload) != set(FIELD_KEYS):
        return False
    sender = f"{parsed.sender_name[:100]} {parsed.sender_email[:254]}"
    source = " ".join((parsed.signature_block or parsed.body_text or "")[:2500].casefold().split())
    sender = " ".join(sender.casefold().split())
    fields = {}
    proof = {}
    for key, value in payload.items():
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip() or len(value) > 500:
            return False
        values = value.split(",") if key == "phone_secondary" else [value]
        context = f"{sender} {source}" if key in ("name", "email") else source
        if any(not part.strip() or " ".join(part.casefold().split()) not in context for part in values):
            return False
        field = {"email": "email_primary", "company": "company_name", "designation": "position"}.get(key, key)
        fields[field] = value
        proof[field] = evidence(value, "Sender enrichment", "low")
    # Preserve the editable ten-field sender prompt while admitting its
    # result through the same evidence contract as all other model output.
    contact = {**fields, "field_evidence": proof, "confidence": "low"}
    document = {"schema_version": SCHEMA_VERSION, "source_type": "eml", "contacts": [contact],
                "companies": [], "emails": [], "call_logs": [], "warnings": [], "unmapped_fields": []}
    return validate_extraction_result(document, "eml")[0] is not None


async def _enrich_sender(result, chain, cfg, warnings):
    sender = result.sender_context
    contact = result.sender_contact
    if contact is None or sender is None:
        return

    def valid(payload):
        return _grounded_eml(payload, sender)

    try:
        ai, label = await llm.extract(
            chain, build_llm_prompt(sender), system=prompt_store.text("eml"),
            reliability=cfg.get("reliability"), validate_output=valid)
    except Exception:
        warnings.append("Sender AI enrichment failed. Local contacts were retained.")
        return
    if not valid(ai):
        warnings.append(f"LLM skipped ({label}) — local fields only")
        return
    for key, value in ai.items():
        field = "email_primary" if key == "email" else key
        if value and not getattr(contact, field):
            setattr(contact, field, value.strip())
            contact.field_origin[field] = "ai"
            contact.field_evidence[field] = evidence(value, "Sender enrichment", "low")


async def process_source(con, path: str, *, chain: list | None = None,
                         cfg: dict | None = None, extraction_run_id: int | None = None,
                         source_name: str | None = None, policy: str | None = None,
                         uploaded: bool = False) -> FileOutcome:
    """Run the full lifecycle for one file. Never raises for per-file faults;
    the outcome carries status/error (a batch must survive a bad file).

    source_name overrides the display/ledger name for spooled uploads
    (e.g. "<pid>~<i>~original.csv" displays as "original.csv")."""
    cfg = cfg if cfg is not None else config.load()
    path = os.path.abspath(path)
    name = source_name or os.path.basename(path)
    ledger_path = path
    if uploaded:
        ledger_path = os.path.join(os.path.dirname(path), os.path.basename(path) + "-source", name)
    ext = os.path.splitext(name)[1].lower()

    if cfg.get("mode", "local_only") not in ("ai_enrichment", "structured_ai"):
        chain = []
    policy = policy or cfg.get("import_policy", config.DEFAULTS["import_policy"])
    writing = False
    try:
        size_limit = file_size_limit(name)
        if os.path.getsize(path) > size_limit:
            raise ValueError(f"file too large (max {size_limit // (1024 * 1024)} MiB)")

        adapter = get_adapter(path)
        if adapter is None:
            raise ValueError(f"no adapter for {ext}")

        # Adapters do synchronous decoding internally. Keep the HTTP event loop
        # available for status and cancellation while a file is being parsed.
        result = await asyncio.to_thread(lambda: asyncio.run(adapter.extract(path)))
        if result.error:
            raise ValueError(result.error)
        warnings = list(result.warnings)
        contacts = list(result.contacts)
        adapter_name = result.adapter or getattr(adapter, "name", "") or "unknown"

        # ── EML: email row + local/AI merge ──────────────────────────────
        source_email_id = None
        parsed = None
        if ext == ".eml":
            parsed = getattr(result, "parsed", None)
            if parsed is None:
                # Adapter kept the failure; surface it, never stage half an email.
                raise ValueError(warnings[0] if warnings else "eml parse failed")
            if cfg.get("mode") == "structured_ai":
                candidates = await extract_rows(parsed, chain, cfg)
                _enrich_documents(contacts, candidates, name, match_names=True)
                retain_body_mailboxes(contacts, parsed, name)
                for nc in contacts:
                    nc.field_evidence = {**(nc.field_evidence or {}), "extraction_mode": "structured_ai"}
            elif chain:
                await _enrich_sender(result, chain, cfg, warnings)
            for nc in contacts:
                nc.source_file = name

        # ── Documents (.csv/.xlsx/.xls/.pdf/.txt): deterministic + AI gap-fill ──
        elif chain:
            table = getattr(result, "table", None)
            if table is not None:
                ai_contacts, ai_notes = await assist_document(
                    table, name=name, chain=chain, cfg=cfg,
                    source_type="spreadsheet" if ext in (".xls", ".xlsx") else ext[1:])
                warnings.extend(ai_notes)
                _enrich_documents(contacts, ai_contacts, name)

        skipped_rows = result.skipped_rows.difference(
            (nc.source_sheet or "", nc.source_row) for nc in contacts)
        if skipped_rows:
            examples = ", ".join(f"{sheet} row {row}".strip()
                                 for sheet, row in sorted(skipped_rows, key=str)[:5])
            warnings.append(f"{len(skipped_rows)} row(s) without a usable email or phone ({examples})")

        con.execute("SAVEPOINT extract_file")
        writing = True
        if parsed is not None:
            source_email_id = db.insert_email(con, parsed, None if uploaded else path, source_name=name)

        # ── Preserve evidence before applying the import policy ───────────────
        staged = staging.stage_contacts(
            con, [vars(nc) for nc in contacts],
            source_type=ext.lstrip(".") or "txt",
            source_file=name,
            source_email_id=source_email_id,
            extraction_run_id=extraction_run_id,
            preserve_repeats=policy == "automatic",
        )

        ids = staged["ids"]
        imported = matched = companies = 0
        skipped = staged["batch_duplicates"] + len(skipped_rows)
        if policy == "automatic":
            summary = approve_ids(con, ids, automatic=True)
            matched = summary["merged"]
            companies = summary["companies"]
            imported = summary["new"] + matched
            skipped += summary["skipped"]
            if summary["skipped"]:
                warnings.append(f'{summary["skipped"]} skipped due to validation issues or ambiguous matches')
                # IDs were allocated together under this file's write lock.
                problems = con.execute(
                    "SELECT source_sheet, source_row, validation_warnings FROM staged_contacts"
                    " WHERE id BETWEEN ? AND ? AND review_status='NEEDS_REVIEW' ORDER BY id LIMIT 5",
                    (ids[0], ids[-1]))
                for sheet, row, issues in problems:
                    location = f"{sheet or ''} row {row}".strip() if row else "Source contact"
                    reason = json.loads(issues)[0] if issues else "Ambiguous match"
                    warnings.append(f"{location} — {reason}")
        elif policy == "smart_import":
            for sid in ids:
                row = con.execute(
                    "SELECT * FROM staged_contacts WHERE id = ?", (sid,)
                ).fetchone()
                if (row["review_status"] == "READY" and row["dedup_status"] == UNIQUE
                        and not row["duplicate_candidate_ids"] and (row["email_key"] or row["phone_key"])
                        and not row["validation_warnings"]
                        and not any(value == "ai" for value in
                                    json.loads(row["field_evidence"]).get("field_origin", {}).values())
                        and staging._dedup_vs_canonical(con, dict(row))[1] == []):
                    imported += approve_ids(con, [sid])["approved"]

            skipped += len(ids) - imported

        st = os.stat(path)
        detail = (f"{imported - matched} new, {matched} matched, {companies} companies, {skipped} skipped"
                  if policy == "automatic" else None)
        db.mark_processed(con, ledger_path, st.st_size, st.st_mtime, "ok", detail,
                          contacts_found=staged["staged"])
        con.execute("RELEASE extract_file")
        writing = False
        return FileOutcome(path=path, name=name, status="OK", adapter=adapter_name,
                           contacts_found=len(contacts), staged=staged["staged"],
                           needs_review=staged["needs_review"],
                           duplicates=staged["duplicates"], imported=imported, matched=matched,
                           companies=companies, skipped=skipped, warnings=warnings)

    except Exception as exc:
        if writing:
            con.execute("ROLLBACK TO extract_file")
            con.execute("RELEASE extract_file")
        _mark_error(con, path, exc, ledger_path=ledger_path)
        return FileOutcome(path=path, name=name, status="ERROR", error=str(exc))
