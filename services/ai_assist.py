# services/ai_assist.py — LLM assist for documents, shared by intake and the
# folder-scan pipeline. Deterministic Layer-1 results are never discarded;
# AI fills gaps. Failures degrade to Layer-1, never to fabricated output.

import re

import llm
from services.chunking import document_batches, merge_extraction
from services.contract import CONTACT_SCALAR_KEYS, validate_extraction_result
from services.keys import EMAIL_RE, normalize_email
from services.validation import validate_record
from services.prompts import store as prompt_store
from services.prompts.contact_extraction import SOURCE_EXTENSIONS

def ai_contacts_to_staged(c: dict) -> dict:
    return {
        "name": c.get("name"),
        "email_primary": c.get("email_primary"),
        "email_secondary": c.get("email_secondary"),
        "phone_primary": c.get("phone_primary"),
        "phone_secondary": c.get("phone_secondary"),
        "whatsapp": c.get("whatsapp"),
        "company": c.get("company_name"),
        "designation": c.get("position"),
        "address": c.get("address"),
        "city": c.get("city"),
        "pincode": c.get("pincode"),
        "website": c.get("website"),
        "field_evidence": {
            {"company_name": "company", "position": "designation"}.get(key, key): value
            for key, value in (c.get("field_evidence") or {}).items()
        },
        "field_origin": {"source": "ai"},
        "confidence": {"high": 0.9, "medium": 0.6, "low": 0.3}.get(
            str(c.get("confidence") or "low").lower(), 0.3),
    }

def _ground_contacts(contacts, rows):
    """Only fill gaps with values printed alongside the same identity.

    The schema checks evidence structure. Check its contents against original
    cells here, excluding headers, prompt text and unrelated people's rows.
    """
    sources = []
    for row in rows:
        text = " ".join(str(v) for k, v in row.items() if not str(k).startswith("_") and v is not None)
        sources.append((" ".join(text.casefold().split()),
                        {normalize_email(m) for m in EMAIL_RE.findall(text)}, row))
    for contact in contacts:
        email = normalize_email(contact["email_primary"])
        phone = contact["phone_primary"]
        if email:
            matches = [(text, row) for text, emails, row in sources if email in emails]
        elif phone:
            matches = [(text, row) for text, _, row in sources if re.search(r"(?<!\d)" + re.escape(phone) + r"(?!\d)", text)]
        else:
            continue
        if len(matches) != 1:
            continue
        source, row = matches[0]
        proof = contact["field_evidence"]
        for key in CONTACT_SCALAR_KEYS:
            value = contact[key]
            if not value:
                continue
            excerpt = " ".join(proof[key]["excerpt"].casefold().split())
            printed = " ".join(value.casefold().split())
            if key.startswith("email_"):
                supported = printed in EMAIL_RE.findall(source)
            else:
                context = EMAIL_RE.sub(" ", source) if key in ("name", "company_name", "position") else source
                supported = re.search(r"(?<!\w)" + re.escape(printed) + r"(?!\w)", context)
            if (not supported or excerpt not in source or printed not in excerpt
                    or validate_record({key: value}, record_type="field")):
                contact[key] = None
                proof.pop(key)
        if contact["email_primary"] or contact["phone_primary"]:
            # Only the application supplies these coordinates, never the model.
            contact["_coordinates"] = (row.get("_sheet") or "", row.get("_row"))
            yield contact


async def assist_document(table: dict, *, name: str, chain: list, cfg: dict,
                          source_type: str = "spreadsheet",
                          say=None) -> tuple[list[dict], list[str]]:
    """Run contract-validated LLM assist over a parsed table.

    Returns (staged-ready contact dicts, warnings). Every failure yields []
    with a warning explaining why — deterministic results are never blocked.
    """
    say = say or (lambda level, msg: None)
    notes: list[str] = []
    chunks = document_batches(table, source_type=source_type,
                              layer1={"mapped": table.get("mapped"),
                                      "confidence": table.get("confidence")})
    results = []
    system = prompt_store.text("contact") + "\n" + SOURCE_EXTENSIONS[source_type]

    def valid(payload):
        return validate_extraction_result(payload, source_type)[0] is not None

    for n, (chunk, rows) in enumerate(chunks, start=1):
        try:
            payload, label = await llm.extract(
                chain, chunk, system=system,
                reliability=cfg.get("reliability"), validate_output=valid)
        except Exception:
            notes.append(f"chunk {n}: AI provider failed. Local values retained.")
            continue
        if payload is None:
            notes.append(f"chunk {n}: AI unavailable ({label})")
            say("warn", f"{name}: AI chunk {n} failed ({label})")
            continue
        data, _ = validate_extraction_result(payload, source_type)
        if data is None:
            notes.append(f"chunk {n}: AI output failed contract validation")
            say("warn", f"{name}: AI chunk {n} failed contract validation")
            continue
        data["contacts"] = list(_ground_contacts(data["contacts"], rows))
        results.append(data)
    if not results:
        notes.append("AI enrichment produced no usable output — deterministic extraction used")
        return [], notes
    merged = merge_extraction(results)
    contacts = []
    for item in merged["contacts"]:
        sheet, number = item["_coordinates"]
        contacts.append({**ai_contacts_to_staged(item), "source_sheet": sheet, "source_row": number})
    return contacts, notes
