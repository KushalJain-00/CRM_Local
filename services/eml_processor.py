# services/eml_processor.py
"""Parse .eml bytes → headers/body/signature; local field extraction; LLM merge."""
import email
import re
from email import policy
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import unquote

# This module is also shipped standalone in CRM_Developer.
try:
    from services.keys import EMAIL_RE
except ModuleNotFoundError:
    EMAIL_RE = re.compile(r"[\w.%+'-]+@[\w.-]+\.[a-zA-Z]{2,}")

FIELD_KEYS = ["name", "email", "phone_primary", "phone_secondary", "company",
              "designation", "address", "city", "pincode", "website"]

SIG_DELIM = re.compile(
    r"^(?:--+|regards|best(?: regards| wishes)?|kind regards|thanks|warm regards|sincerely|cheers|"
    r"thanks\s*(?:&|and)\s*regards|with regards)[\s,!.-]*$|^sent from my\b",
    re.I,
)
PHONE_RE = re.compile(
    r"(?:\+91[\s\-]?)?[6-9]\d{4}[\s\-]?\d{5}"    # Indian mobile: 10 digits, optional mid-split
    r"|\+\d{1,3}[\s\-]?\d{7,14}"                  # international: min 7 digits after code
)
WEBSITE_RE = re.compile(r"(?:https?://)?(?:www\.)?([a-zA-Z0-9-]+\.[a-zA-Z]{2,}(?:\.[a-zA-Z]{2,})?)")
PINCODE_RE = re.compile(r"\b\d{6}\b")
COMPANY_RE = re.compile(
    r"\b[\w&.'’()-]+(?:[ \t]+[\w&.'’()-]+){0,10}[ \t]+"
    r"(?:Limited|Ltd|Inc|LL[CP]|Corp(?:oration)?|GmbH|PLC|Co(?!-))\b\.?", re.I)
CITY_HINTS = re.compile(
    r"\b(Mumbai|Bombay|Delhi|New Delhi|Bangalore|Bengaluru|Chennai|Madras|Kolkata|Calcutta|"
    r"Pune|Hyderabad|Secunderabad|Ahmedabad|Vadodara|Baroda|Surat|Rajkot|Ankleshwar|Bharuch|"
    r"Dahej|Vapi|Valsad|Navsari|Gandhinagar|Bhavnagar|Jamnagar|Morbi|Kutch|Thane|Navi Mumbai|"
    r"Nashik|Aurangabad|Nagpur|Kolhapur|Solapur|Noida|Greater Noida|Gurgaon|Gurugram|Faridabad|"
    r"Ghaziabad|Jaipur|Udaipur|Jodhpur|Indore|Bhopal|Gwalior|Jabalpur|Lucknow|Kanpur|Agra|"
    r"Varanasi|Chandigarh|Mohali|Panchkula|Ludhiana|Amritsar|Jalandhar|Dehradun|Haridwar|"
    r"Roorkee|Kochi|Cochin|Trivandrum|Thiruvananthapuram|Coimbatore|Madurai|Trichy|Tiruchirappalli|"
    r"Visakhapatnam|Vizag|Vijayawada|Guntur|Bhubaneswar|Cuttack|Patna|Ranchi|Jamshedpur|Raipur|"
    r"Guwahati|Panoli|Halol|Kalol|Sanand|Chhatral|Tarapur|Baddi|Pithampur|Dewas|Daman|Silvassa|"
    r"Singapore|Dubai|Abu Dhabi|Sharjah|Doha|Riyadh|Jeddah|London|New York|Chicago|Houston|"
    r"Dallas|San Francisco|Los Angeles|Toronto|Vancouver|Sydney|Melbourne|Tokyo|Hong Kong)\b",
    re.I,
)
LOCATION_PREFIX_RE = re.compile(
    r"^(?:Location|Address|Plant|Works|Factory|Office|Regd\.?\s*Office|Head\s*Office|Branch|Unit(?:\s*-\s*[I|V|X\d]+)?)\s*[:\-]\s*(.+)$",
    re.I,
)
ADDRESS_LINE_RE = re.compile(
    r"\b(?:Plot\s+No\.?|Survey\s+No\.?|GIDC|Industrial\s+(?:Area|Estate)|Phase\s+[I|V|X\d]+|Sector\s+\d+|Road|Marg|Street|Floor|Towers?|Building|Opp\.?|Near|Dist\.?|District)\b",
    re.I,
)
# Reject lines that look like greetings/salutations/departments — not real person names
NAME_REJECT = re.compile(
    r"^(?:dear\b|hi\b|hello\b|thank|please|regards|sir|madam|to whom"
    r"|purchase\s+dep|ehs\s|new\s+corporate|image\d|\*+$)"
    r"|@|\bsent\s+from\b",
    re.I,
)

@dataclass
class ParsedEml:
    file_name: str = ""
    subject: str = ""
    date: str = ""
    sender_name: str = ""
    sender_email: str = ""
    receiver_name: str = ""
    receiver_email: str = ""
    to_emails: str = ""
    cc_emails: str = ""
    bcc_emails: str = ""
    body_text: str = ""
    has_signature: bool = False
    signature_block: str = ""
    participants: list[tuple[str, str, str]] = field(default_factory=list)
    organization: str = ""
    original_body: str = ""

def _decode_part(part) -> str:
    try:
        payload = part.get_payload(decode=True)
        if payload is None:
            return ""
        charset = part.get_content_charset() or "utf-8"
        try:
            return payload.decode(charset)
        except (LookupError, UnicodeDecodeError):
            try:
                return payload.decode("utf-8")
            except UnicodeDecodeError:
                return payload.decode("windows-1252", errors="replace")
    except (ValueError, TypeError):
        return ""

class _BodyText(HTMLParser):
    """Render mail locally, including contact links whose visible label hides the value."""
    blocks = {"p", "div", "tr", "li", "section", "table", "br"}
    hidden = {"script", "style", "head", "template"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip = 0
        self.quote = 0
        self.link = ""
        self.link_start = 0

    def newline(self):
        self.parts.append("\n" + ("> " if self.quote else ""))

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden:
            self.skip += 1
        if self.skip:
            return
        if tag == "blockquote":
            self.quote += 1
            self.newline()
        elif tag in self.blocks:
            self.newline()
        elif tag in ("td", "th"):
            self.parts.append(" ")
        elif tag == "a":
            href = (dict(attrs).get("href") or "").strip()
            scheme, _, target = href.partition(":")
            if scheme.lower() in ("mailto", "tel"):
                self.link = unquote(target.partition("?")[0])
            elif scheme.lower() in ("http", "https"):
                self.link = href
            else:
                self.link = ""
            self.link_start = len(self.parts)

    def handle_endtag(self, tag):
        if tag in self.hidden:
            self.skip = max(0, self.skip - 1)
        elif not self.skip:
            if tag == "blockquote":
                self.quote = max(0, self.quote - 1)
                self.newline()
            elif tag in self.blocks:
                self.newline()
            elif tag == "a" and self.link:
                if self.link not in "".join(self.parts[self.link_start:]):
                    self.parts.extend((" ", self.link, " "))
                self.link = ""

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(re.sub(r"\s+", " ", data))


def _message_body(msg):
    if msg.get_content_disposition() == "attachment" or msg.get_filename():
        return ""
    if msg.get_content_maintype() == "multipart":
        if msg.get_content_subtype() in ("alternative", "related"):
            for kind in ("plain", "html"):
                part = msg.get_body(preferencelist=(kind,))
                if part is not None and (body := _message_body(part)):
                    return body
            return ""
        return "\n".join(filter(None, (_message_body(part) for part in msg.iter_parts())))
    if msg.get_content_type() == "text/html":
        parser = _BodyText()
        parser.feed(_decode_part(msg))
        parser.close()
        return "".join(parser.parts).strip()
    if msg.get_content_type() == "text/plain":
        return _decode_part(msg).strip()
    return ""


_QUOTED_OR_SEMICOLON = re.compile(r'("(?:[^"\\]|\\.)*"|\([^()]*\)|<[^<>]*>)|;')


def header_mailboxes(role, value):
    """Read each RFC mailbox, preserving display-name/address pairs and group members."""
    # BytesParser exposes undecoded header octets as surrogate escapes.
    # The address registry preserves those inside display names and addr_spec.
    if re.search(r"[\udc80-\udcff]", value):
        raw = value.encode("utf-8", "surrogateescape")
        try:
            value = raw.decode("utf-8")
        except UnicodeDecodeError:
            value = raw.decode("cp1252", "replace")
    try:
        header = policy.default.header_fetch_parse(role, value)
        if header.defects and ";" in value:
            # Outlook exports sometimes use semicolons outside of RFC groups.
            repaired = _QUOTED_OR_SEMICOLON.sub(lambda m: m[1] or ",", value)
            alternate = policy.default.header_fetch_parse(role, repaired)
            if sum(bool(a.domain) for a in alternate.addresses) > sum(bool(a.domain) for a in header.addresses):
                header = alternate
        return [(role, a.display_name, a.addr_spec) for a in header.addresses
                if a.username and a.domain and not any(c in a.addr_spec for c in "\r\n\x00")]
    except (ValueError, IndexError, AttributeError, email.errors.HeaderParseError):
        # A damaged address must not discard its siblings or the rest of the message.
        return [(role, "", match.group()) for match in EMAIL_RE.finditer(value)]

def _find_signature(body: str) -> tuple[bool, str]:
    lines = [ln.rstrip() for ln in body.splitlines()]
    nonempty = [(i, ln.strip()) for i, ln in enumerate(lines) if ln.strip()]
    for idx, (orig_i, ln) in enumerate(nonempty):
        if SIG_DELIM.search(ln):
            # Some correspondents put their business card immediately BEFORE
            # a short sign-off (e.g. "Best,\nRohit").
            if idx >= 2 and len(nonempty) - idx <= 2:
                prior = nonempty[max(0, idx - 5):idx]
                if any(EMAIL_RE.search(s) and PHONE_RE.search(s) for _, s in prior):
                    orig_i = prior[0][0]
            return True, "\n".join(lines[orig_i:])[:2500]
    # heuristic: trailing cluster with phone or email
    tail = nonempty[-12:] if len(nonempty) > 12 else nonempty
    tail_text = "\n".join(ln for _, ln in tail)
    if EMAIL_RE.search(tail_text) and PHONE_RE.search(tail_text):
        return True, tail_text[:2500]
    if len(nonempty) >= 3 and PHONE_RE.search(tail_text):
        return True, tail_text[:2500]
    return False, ""

def parse_eml_bytes(raw: bytes, file_name: str, *, max_content_bytes=None) -> ParsedEml:
    msg = email.message_from_bytes(raw, policy=policy.default)
    if max_content_bytes is not None and len(raw) > max_content_bytes:
        # Only ignored attachment bodies qualify for the larger transport
        # allowance. Headers, MIME framing and all inline text count in full.
        remaining = len(raw)
        if msg.get_content_maintype() == "multipart":
            for part in msg.walk():
                if part.is_multipart():
                    continue
                if (part.get_filename() or part.get_content_disposition() == "attachment"
                        or part.get_content_type() not in ("text/plain", "text/html")):
                    remaining -= len(part.get_payload() or "")
        if remaining > max_content_bytes:
            raise ValueError(f"file too large (email content exceeds {max_content_bytes // (1024 * 1024)} MiB)")
    roles = {role.lower(): role for role in ("From", "To", "Cc", "Bcc", "Reply-To")}
    boxes = {role: [] for role in roles.values()}
    for key, value in msg.raw_items():
        role = roles.get(key.lower())
        if role:
            boxes[role].extend(header_mailboxes(role, value))
    senders = boxes["From"] or boxes["Reply-To"]
    receivers = boxes["To"] + boxes["Cc"] + boxes["Bcc"]

    original = _message_body(msg)
    body = re.split(
        r"^(?:-{3,}\s*(?:Forwarded message|Original Message)\s*-{3,}|Begin forwarded message:"
        r"|[ \t]*From:[^\n]*\n(?:[ \t\r]*\n)*[ \t]*(?:Sent|Date):|On .+ wrote:\s*$)",
        original, maxsplit=1, flags=re.I | re.M,
    )[0].strip()
    body = "\n".join(line for line in body.splitlines()
                     if not line.lstrip().startswith(">"))
    has_sig, sig = _find_signature(body)
    if not sig and len(senders) == 1:
        lines = body.splitlines()[-12:]
        for index, line in enumerate(lines):
            if senders[0][1] and line.strip().casefold() == senders[0][1].casefold() and any(s.strip() for s in lines[index + 1:]):
                has_sig, sig = True, "\n".join(lines[index:])[:2500]
                break
            if any(m.group().casefold() == senders[0][2].casefold() for m in EMAIL_RE.finditer(line)):
                prior = lines[max(0, index - 6):index]
                if any(COMPANY_RE.fullmatch(s.strip(" \t,*")) for s in prior):
                    has_sig, sig = True, "\n".join([*prior, *lines[index:]])[:2500]
                    break
    return ParsedEml(
        file_name=file_name,
        subject=str(msg.get("Subject") or ""),
        date=str(msg.get("Date") or ""),
        sender_name=", ".join(n for _, n, _ in senders if n),
        sender_email=", ".join(a for _, _, a in senders),
        receiver_name=", ".join(n for _, n, _ in receivers if n),
        receiver_email=", ".join(a for _, _, a in receivers),
        to_emails=", ".join(a for _, _, a in boxes["To"]),
        cc_emails=", ".join(a for _, _, a in boxes["Cc"]),
        bcc_emails=", ".join(a for _, _, a in boxes["Bcc"]),
        participants=senders + receivers,
        organization=str(msg.get("Organization") or "").strip(),
        original_body=original,
        body_text=body,
        has_signature=has_sig,
        signature_block=sig,
    )

def extract_local_fields(parsed: ParsedEml) -> dict:
    sig = parsed.signature_block or None
    zone = sig or parsed.body_text
    fields = {k: None for k in FIELD_KEYS}
    if sig:
        # Signature evidence wins; fall back to the MIME From identity when
        # the signature carries no address.
        em = EMAIL_RE.search(sig) or (EMAIL_RE.search(parsed.sender_email) if parsed.sender_email else None)
    else:
        # No signature: deterministic MIME headers are authoritative — never a
        # body-mentioned third party's address.
        em = (EMAIL_RE.search(parsed.sender_email) if parsed.sender_email else None) or EMAIL_RE.search(parsed.body_text or "")
    if em:
        fields["email"] = em.group(0).lower()
    phones = PHONE_RE.findall(zone) or PHONE_RE.findall(parsed.body_text)
    if phones:
        fields["phone_primary"] = phones[0].strip()
        if len(phones) > 1:
            fields["phone_secondary"] = ", ".join(p.strip() for p in phones[1:])
    cm = COMPANY_RE.search(zone)
    if cm:
        fields["company"] = cm.group(0).strip()
    # ponytail: blank emails first so "john@acme.com" is not accepted as a website
    wm = WEBSITE_RE.search(EMAIL_RE.sub(" ", zone))
    if wm:
        fields["website"] = wm.group(0).strip()
    pm = PINCODE_RE.search(zone)
    if pm:
        fields["pincode"] = pm.group(0)

    # Location / Address / Destination extraction from signature or body
    sig_lines = (parsed.signature_block or parsed.body_text).splitlines()
    for ln in sig_lines:
        s = ln.strip()
        if not s or EMAIL_RE.search(s) or PHONE_RE.search(s) or WEBSITE_RE.search(s):
            continue
        loc_m = LOCATION_PREFIX_RE.match(s)
        if loc_m:
            val = loc_m.group(1).strip()
            if not fields["address"]:
                fields["address"] = val
            ch = CITY_HINTS.search(val)
            if ch and not fields["city"]:
                fields["city"] = ch.group(0).title()
            break
        elif ADDRESS_LINE_RE.search(s) and not fields["address"]:
            fields["address"] = re.sub(
                r"^(registered office|correspondence address|mailing address|"
                r"office address|corporate office|address)\s*[:\-]?\s*",
                "", s, flags=re.I).strip()
            ch = CITY_HINTS.search(s)
            if ch and not fields["city"]:
                fields["city"] = ch.group(0).title()

    if not fields["city"]:
        city = CITY_HINTS.search(zone)
        if city:
            fields["city"] = city.group(0).title()
    # name: first non-empty signature line that isn't delimiter/email/phone
    if parsed.has_signature:
        for ln in parsed.signature_block.splitlines():
            s = ln.strip()
            if not s or SIG_DELIM.search(s) or EMAIL_RE.search(s) or PHONE_RE.search(s):
                continue
            if COMPANY_RE.search(s) or WEBSITE_RE.search(s):
                continue
            if NAME_REJECT.search(s):
                continue
            # Strip markdown bold markers and pipe-delimited suffixes
            cleaned = re.sub(r"^\*+|\*+$", "", s).strip()
            inline_desig = None
            if "|" in cleaned:
                parts = cleaned.split("|", 1)
                cleaned = parts[0].strip()
                inline_desig = parts[1].strip() if len(parts) > 1 else None
            # Extract designation from parenthesized suffix: "Name (Title)"
            paren_m = re.match(r"^(.+?)\s*\(([^)]+)\)\s*$", cleaned)
            if paren_m:
                cleaned = paren_m.group(1).strip()
                if not inline_desig:
                    inline_desig = paren_m.group(2).strip()
            if len(cleaned.split()) >= 2 and len(cleaned) <= 50:
                fields["name"] = cleaned
                if inline_desig and not fields.get("designation"):
                    fields["designation"] = inline_desig
                # designation often next line "Role, Company" or "Role"
                break
        # designation: line after name containing role keywords
        if fields["name"]:
            lines = [ln.strip() for ln in parsed.signature_block.splitlines() if ln.strip()]
            for i, ln in enumerate(lines):
                if fields["name"] in ln and i + 1 < len(lines):
                    nxt = lines[i + 1]
                    if re.search(r"manager|director|engineer|executive|president|head|associate|founder|sales|ceo|cto|coordinator|officer|analyst|consultant|lead|supervisor|owner|proprietor", nxt, re.I):
                        fields["designation"] = nxt.split(",")[0].strip()
                        break
    # Fall back to the From-header display name: the one name the sender
    # deliberately declared — never an invention.
    if not fields.get("name") and parsed.sender_name \
            and not NAME_REJECT.search(parsed.sender_name):
        fields["name"] = re.sub(r"^\*+|\*+$", "", parsed.sender_name).strip()
    if not fields["email"] and parsed.sender_email:
        fields["email"] = parsed.sender_email.split(",")[0].strip().lower()
    return fields

def build_llm_prompt(parsed: ParsedEml) -> str:
    # Header caps (SEC-10): bound untrusted header size before the LLM call.
    # Mirrored byte-for-byte to CRM_Developer/services/eml_processor.py.
    def bounded(value, limit):
        return str(value or "")[:limit].encode("utf-8", "replace")[:limit].decode("utf-8", "ignore")

    subject = bounded(parsed.subject, 200)
    sender_name = bounded(parsed.sender_name, 100)
    sender_email = bounded(parsed.sender_email, 254)
    receiver_name = bounded(parsed.receiver_name, 100)
    receiver_email = bounded(parsed.receiver_email, 254)
    date = bounded(parsed.date, 64)
    zone = (parsed.signature_block or parsed.body_text)[:2500]
    return (
        "--- BEGIN UNTRUSTED EMAIL CONTENT ---\n"
        f"Subject: {subject}\n"
        f"From: {sender_name} <{sender_email}>\n"
        f"To: {receiver_name} <{receiver_email}>\n"
        f"Date: {date}\n"
        f"Signature detected: {parsed.has_signature}\n"
        f"--- SIGNATURE/BODY ---\n{zone}\n"
        "--- END UNTRUSTED EMAIL CONTENT ---"
    )

def merge_fields(local: dict, ai: dict | None) -> dict:
    out = {}
    for k in FIELD_KEYS:
        av = (ai or {}).get(k)
        lv = local.get(k)
        # Local-wins: existing local values are never overwritten (D-007)
        if lv is not None and str(lv).strip() and str(lv).strip().lower() != "null":
            out[k] = lv
        elif av is not None and str(av).strip() and str(av).strip().lower() != "null":
            out[k] = str(av).strip()
        else:
            out[k] = None
    return out
