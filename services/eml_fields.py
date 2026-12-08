"""Extract contact fields only within the header, signature or card that owns them."""
from dataclasses import replace
import re

from services.eml_processor import (
    ADDRESS_LINE_RE, CITY_HINTS, COMPANY_RE, FIELD_KEYS, NAME_REJECT, ParsedEml,
    SIG_DELIM, _find_signature, extract_local_fields,
)
from services.keys import EMAIL_RE, name_key, normalize_email, phone_key

_LABELS = {
    "name": "name|full name|contact name|contact person",
    "email": "e-?mail(?: address)?|primary e-?mail",
    "email_secondary": "(?:secondary|alternate|alternative|alt|other) e-?mail|e-?mail 2",
    "phone_primary": r"phone(?: primary)?|primary phone|mobile|mob\.?|cell|tel(?:ephone)?\.?|contact number|direct",
    "phone_secondary": "secondary phone|phone secondary|alternate phone|alt phone|office phone|landline",
    "whatsapp": r"whats\s?app|wa",
    "company": "company(?: name)?|organisation|organization|employer|firm",
    "designation": "designation|job title|title|position|role",
    "address": "address|office address|registered office|mailing address",
    "city": "city|town",
    "pincode": "pin(?:[ -]?code)?|postal code|post code|postcode|zip(?: code)?",
    "website": "website|web site|web|url",
}
_LABEL = re.compile(
    r"^\s*(?:" + "|".join(f"(?P<{field}>{labels})" for field, labels in _LABELS.items())
    + r")\s*:\s*(?P<value>.+?)\s*$", re.I,
)
_PHONE = re.compile(r"\+?[\d(][\d(). \t-]{5,}[\d)]")
_POSTAL = re.compile(r"(?:[\w -]{2,12})\Z")
_ROLE = re.compile(
    r"\b(?:manager|director|engineer|executive|president|head|partner|associate|founder|"
    r"CEO|CTO|CFO|COO|VP|coordinator|officer|analyst|consultant|lead|supervisor|owner|"
    r"proprietor|architect|specialist|representative|buyer|accountant|sales manager)\b", re.I)
_MAILBOX_LABEL = re.compile(
    r"(?:(?:customer|sales|billing|support|help|purchase|purchasing|operations|service|marketing|"
    r"sales team|procurement|info|invoice|admin|archive|no[ -]?reply|notification[s]?)"
    r"(?:\s+(?:team|desk|department|bot|office))?|desk|team)", re.I)
_WEB = re.compile(r"(?:https?://|www\.)[^\s<>|]+", re.I)


def header_identity(display):
    """Only explicit affiliation belongs on a header-only contact."""
    name = display.strip()
    company = designation = None
    parts = re.split(r"\s*\|\s*|\s+(?:[-–—@]|at)\s+", name, maxsplit=1)
    if len(parts) == 1:
        parenthetic = re.fullmatch(r"(.+?)\s+\((.+?)\)", name)
        if parenthetic and (COMPANY_RE.search(parenthetic[2]) or _ROLE.search(parenthetic[2])):
            parts = [parenthetic[1], parenthetic[2]]
    if len(parts) == 2:
        name, qualifier = (part.strip() for part in parts)
        if COMPANY_RE.fullmatch(name) and not COMPANY_RE.fullmatch(qualifier):
            name, company = qualifier, name
        elif _ROLE.search(qualifier) and not COMPANY_RE.search(qualifier):
            designation = qualifier
        else:
            company = qualifier
    elif COMPANY_RE.fullmatch(name):
        company, name = name, ""
    if _MAILBOX_LABEL.fullmatch(name) or NAME_REJECT.search(name):
        name = ""
    return {"name": name or None, "company": company or None, "designation": designation}


def _labelled(line):
    match = _LABEL.match(line)
    if not match:
        return None
    field = next(field for field in _LABELS if match[field] is not None)
    value = match["value"].strip()
    if field in ("phone_primary", "phone_secondary", "whatsapp"):
        numbers = [m.group().strip() for m in _PHONE.finditer(value)
                   if 7 <= len(re.sub(r"\D", "", m.group())) <= 15]
        if not numbers:
            return None
        value = ", ".join(numbers)
    elif field in ("email", "email_secondary"):
        address = EMAIL_RE.search(value)
        if not address:
            return None
        value = normalize_email(address.group())
    elif field == "pincode" and (not _POSTAL.fullmatch(value) or not any(c.isdigit() for c in value)):
        return None
    return field, value


def evidence(value, location, confidence="high"):
    return {"excerpt": value.strip()[:500], "location": location, "confidence": confidence}


def _signature_company(lines):
    """Recognize a legal name, 'Role at Company', or a company directly below a job title."""
    after_role = False
    for line in lines:
        if _LABEL.match(line) or SIG_DELIM.search(line) or EMAIL_RE.search(line) or _WEB.search(line):
            after_role = False
            continue
        # Split the title from the company before looking for a legal suffix.
        parts = [p.strip() for p in re.split(r"\s+at\s+|\s+@\s+|\s*\|\s*|,\s*", line, flags=re.I)]
        for index, part in enumerate(parts):
            if _ROLE.search(part) and index + 1 < len(parts):
                candidate = parts[index + 1]
                if _company_line(candidate):
                    return candidate, line
        if COMPANY_RE.fullmatch(line):
            return line, line
        if after_role and _company_line(line):
            return line, line
        after_role = bool(_ROLE.search(line) and len(line.split()) <= 8)
    return None, None


def _company_line(line):
    return (1 < len(line) <= 100 and len(line.split()) <= 10 and any(c.isalpha() for c in line)
            and not (NAME_REJECT.search(line) or _ROLE.search(line) or _PHONE.search(line)
                     or CITY_HINTS.fullmatch(line) or ADDRESS_LINE_RE.search(line) or ":" in line
                     or line.endswith(("!", "?"))))


def extract_contact_fields(parsed, *, location="Signature"):
    """Read ONE person's evidence. Contacts from other people have already been separated."""
    zone = parsed.signature_block or parsed.body_text
    lines = [line.strip() for line in zone.splitlines() if line.strip()]
    fields = extract_local_fields(parsed) if parsed.signature_block else dict.fromkeys(FIELD_KEYS)
    fields.update(email_secondary=None, whatsapp=None)
    proof = {}
    warnings = []
    company, company_line = _signature_company(lines) if parsed.has_signature else (None, None)
    fields["company"] = company
    if company:
        proof["company"] = evidence(company_line, location, "medium")

    explicit = {}
    for line in lines:
        item = _labelled(line)
        if item:
            field, value = item
            explicit.setdefault(field, {}).setdefault(value, line)
    if not parsed.signature_block and len(explicit) < 2:
        explicit.clear()
    for field, values in explicit.items():
        if len(values) > 1:
            fields[field] = None
            proof.pop(field, None)
            warnings.append(f"Conflicting values for {field.replace('_', ' ')} in {location}")
            continue
        value, line = next(iter(values.items()))
        fields[field] = value
        proof[field] = evidence(line, location)
    if fields["phone_primary"] and ", " in fields["phone_primary"]:
        first, rest = fields["phone_primary"].split(", ", 1)
        fields["phone_primary"] = first
        fields["phone_secondary"] = ", ".join(filter(None, (rest, fields["phone_secondary"])))
    if fields["phone_secondary"]:
        seen = {phone_key(fields["phone_primary"])}
        extras = []
        for value in fields["phone_secondary"].split(", "):
            key = phone_key(value)
            if key and key not in seen:
                extras.append(value)
                seen.add(key)
        fields["phone_secondary"] = ", ".join(extras) or None

    header = header_identity(parsed.sender_name)
    if header["name"] and "name" not in explicit:
        fields["name"] = header["name"]
    elif fields["name"] and (_LABEL.match(fields["name"]) or _MAILBOX_LABEL.fullmatch(fields["name"])
                             or _ROLE.search(fields["name"]) or fields["name"] == fields["company"]):
        fields["name"] = None
    if parsed.sender_email:
        sender = normalize_email(parsed.sender_email)
        if fields["email"] and fields["email"] != sender and "email" in explicit and not fields["email_secondary"]:
            fields["email_secondary"] = fields["email"]
            if "email" in proof:
                proof["email_secondary"] = proof["email"]
        fields["email"] = sender
        proof.pop("email", None)
    if not fields["company"] and "company" not in explicit:
        fields["company"] = parsed.organization or header["company"]
        if parsed.organization:
            proof["company"] = evidence(parsed.organization, "Organization")
    if not fields["designation"] and "designation" not in explicit:
        fields["designation"] = header["designation"]
    if "pincode" not in explicit and fields["pincode"]:
        if not any(fields["pincode"] in line and (ADDRESS_LINE_RE.search(line)
                   or (_labelled(line) or (None,))[0] == "address") for line in lines):
            fields["pincode"] = None
    if "website" not in explicit and parsed.has_signature:
        url = _WEB.search(zone)
        if url:
            fields["website"] = url.group().rstrip(".,;)>")
    for field, value in fields.items():
        if not value or field in proof:
            continue
        needle = value.split(", ", 1)[0] if field == "phone_secondary" else value
        line = next((line for line in lines if needle.casefold() in line.casefold()), None)
        if line:
            proof[field] = evidence(line, location, "medium")
    return fields, {("email_primary" if k == "email" else k): v for k, v in proof.items()}, warnings


def separate_contact_blocks(parsed):
    """Keep explicitly labelled, independently identifiable body cards out of the sender's fields."""
    lines = parsed.body_text.splitlines()
    kept = list(lines)
    cards = []
    start = None
    items = {}

    def finish(end):
        if start is None:
            return
        card_email = items.get("email")
        card_name = items.get("name")
        if not ((card_email and len(items) >= 2)
                or (card_name and (items.get("phone_primary") or items.get("company")))):
            return
        if ((card_email and normalize_email(card_email) == normalize_email(parsed.sender_email))
                or (card_name and name_key(card_name) == name_key(header_identity(parsed.sender_name)["name"]))):
            return
        # Without an explicit person, an alternate address inside the sender's
        # own signature is not evidence of a second person.
        block = "\n".join(lines[start:end]).strip()
        if not card_name and parsed.sender_email and block in parsed.signature_block:
            return
        cards.append(ParsedEml(body_text=block, file_name=parsed.file_name))
        kept[start:end] = [""] * (end - start)

    for index, line in enumerate(lines):
        item = _labelled(line)
        if item:
            field, value = item
            if field == "name" and "name" in items:
                finish(index)
                start, items = None, {}
            if start is None:
                start = index
            items[field] = value
        elif line.strip():
            finish(index)
            start, items = None, {}
    finish(len(lines))
    active = "\n".join(kept).strip()
    sig = parsed.signature_block
    if cards:
        _, sig = _find_signature(active)
    sender = replace(parsed, body_text=active, has_signature=bool(sig), signature_block=sig,
                     receiver_name="", receiver_email="", participants=[], original_body="")
    return sender, cards
