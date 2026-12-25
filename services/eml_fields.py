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
    "email": "e-?mail(?: address)?|primary e-?mail|mail|e",
    "email_secondary": "(?:secondary|alternate|alternative|alt|other) e-?mail|e-?mail 2",
    "phone_primary": r"phone(?: primary)?|primary phone|mobile|mob\.?|cell|tel(?:ephone)?\.?|contact number|direct|m",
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
_DEPARTMENT = re.compile(
    r"(?:dept\.?\s*(?:of\s+)?)?(?:EHS|HSE|EH&S|HR|IT|Q[AC]|admin|operations|procurement|"
    r"purchas(?:e|ing)|sales|marketing|finance|engineering|maintenance|production|"
    r"health\s*(?:and|&)\s*safety|human resources|quality(?: assurance| control)?)"
    r"(?:\s+(?:dept\.?|department|team))?", re.I)
_BUSINESS_NOUN = re.compile(
    r"\b(?:industries|enterprises|associates|consultancy|consultants|laboratories|systems|"
    r"technologies|solutions|manufacturing|traders|engineering works|association|chamber|group)\b", re.I)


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
        elif _company_line(qualifier) and not _DEPARTMENT.fullmatch(qualifier):
            company = qualifier
    elif COMPANY_RE.fullmatch(name):
        company, name = name, ""
    if _MAILBOX_LABEL.fullmatch(name) or NAME_REJECT.search(name):
        name = ""
    return {"name": name or None, "company": company or None, "designation": designation}


def labelled_field(line):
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


def _signature_company(lines, sender_name, sender_email):
    """Recognize a legal name, 'Role at Company', or a company directly below a job title."""
    candidates = []
    domain = normalize_email(sender_email).partition("@")[2].partition(".")[0]
    for original in lines:
        line = " ".join(original.strip(" \t*,_").split())
        if re.match(r"^(?:disclaimer|confidentiality notice|formerly known as)\b", line, re.I):
            break
        if line.startswith("(") and line.endswith(")"):
            line = re.sub(r"^(?:a\s+)?div(?:ision)?\.?\s+of\s+", "", line[1:-1], flags=re.I)
        if _LABEL.match(line) or SIG_DELIM.search(line) or EMAIL_RE.search(line) or _WEB.search(line):
            candidates.append(("", original))
            continue
        candidates.append((line, original))
    # A printed legal name takes precedence over nearby divisions and role labels.
    for line, original in candidates:
        for part in re.split(r"\s+at\s+|\s+@\s+|\s*\|\s*|,\s*", line, flags=re.I):
            legal = COMPANY_RE.match(part)
            if legal and _company_line(legal.group()) and not _ROLE.search(legal.group()):
                return legal.group().strip(), original
    after_role = False
    for line, original in candidates:
        if not line:
            after_role = False
            continue
        parts = [p.strip() for p in re.split(r"\s+at\s+|\s+@\s+|\s*\|\s*|,\s*", line, flags=re.I)]
        for index, part in enumerate(parts):
            if _ROLE.search(part) and index + 1 < len(parts):
                candidate = parts[index + 1].rstrip(".")
                if _company_line(candidate):
                    return candidate, original
        if _company_line(line) and name_key(line) != name_key(sender_name):
            printed = re.sub(r"[\W_]+", "", line.casefold())
            if after_role or _BUSINESS_NOUN.search(line) or (len(domain) >= 4 and printed == domain):
                return line, original
        after_role = bool(_ROLE.search(line) and len(line.split()) <= 8)
    return None, None


def _company_line(line):
    return (1 < len(line) <= 100 and len(line.split()) <= 10 and any(c.isalpha() for c in line)
            and not (NAME_REJECT.search(line) or _ROLE.search(line) or _PHONE.search(line)
                     or _DEPARTMENT.fullmatch(line) or CITY_HINTS.fullmatch(line) or ADDRESS_LINE_RE.search(line)
                     or any(c in line for c in ":/@<>[]") or line.count("(") != line.count(")")
                     or line.endswith(("!", "?"))))


def extract_contact_fields(parsed, *, location="Signature"):
    """Read ONE person's evidence. Contacts from other people have already been separated."""
    zone = parsed.signature_block or parsed.body_text
    lines = [line.strip() for line in zone.splitlines() if line.strip()]
    fields = extract_local_fields(parsed) if parsed.signature_block else dict.fromkeys(FIELD_KEYS)
    fields.update(email_secondary=None, whatsapp=None)
    proof = {}
    warnings = []
    company, company_line = (_signature_company(lines, parsed.sender_name, parsed.sender_email)
                             if parsed.has_signature else (None, None))
    fields["company"] = company
    if company:
        proof["company"] = evidence(company_line, location, "medium")

    explicit = {}
    labelled_emails = {}
    for line in lines:
        item = labelled_field(line)
        if item:
            field, value = item
            explicit.setdefault(field, {}).setdefault(value, line)
            if field in ("email", "email_secondary"):
                for match in EMAIL_RE.finditer(_LABEL.match(line)["value"]):
                    labelled_emails.setdefault(normalize_email(match.group()), line)
    if not parsed.signature_block and len(explicit) < 2:
        explicit.clear()
        labelled_emails.clear()
    for field, values in explicit.items():
        if len(values) > 1 and field not in ("email", "email_secondary"):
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
        fields["email"] = sender
        proof.pop("email", None)
    if labelled_emails:
        other = [address for address in labelled_emails if address != fields["email"]]
        if fields["email_secondary"] not in other:
            fields["email_secondary"] = next(iter(other), None)
        secondary = fields["email_secondary"]
        if secondary:
            proof["email_secondary"] = evidence(labelled_emails[secondary], location)
        else:
            proof.pop("email_secondary", None)
        overflow = [a for a in other if a != secondary]
        if overflow:
            proof["additional_emails"] = overflow
    if not fields["company"] and "company" not in explicit:
        fields["company"] = parsed.organization or header["company"]
        if parsed.organization:
            proof["company"] = evidence(parsed.organization, "Organization")
    if not fields["designation"] and "designation" not in explicit:
        fields["designation"] = header["designation"]
    if "pincode" not in explicit and fields["pincode"]:
        if not any(fields["pincode"] in line and (ADDRESS_LINE_RE.search(line)
                   or (labelled_field(line) or (None,))[0] == "address") for line in lines):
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
    signature = " ".join(parsed.signature_block.split())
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
        if not card_name and parsed.sender_email and " ".join(block.split()) in signature:
            return
        cards.append(ParsedEml(body_text=block, file_name=parsed.file_name))
        kept[start:end] = [""] * (end - start)

    for index, line in enumerate(lines):
        item = labelled_field(line)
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
