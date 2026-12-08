"""Stage each identified mailbox once, retaining the evidence for every role."""
from dataclasses import replace
from pathlib import Path

from . import ExtractionResult, NormalizedContact, eml_to_normalized
from services.eml_fields import evidence, extract_contact_fields, header_identity, separate_contact_blocks
from services.eml_processor import parse_eml_bytes
from services.keys import normalize_email
from services.limits import MAX_EML_SIZE, MAX_FILE_SIZE


def header_contacts(participants, source_file):
    contacts = {}
    for role, display, address in participants:
        key = normalize_email(address)
        if key not in contacts:
            contacts[key] = NormalizedContact(
                email_primary=key, source_file=source_file, confidence=1.0,
                field_origin={"email_primary": "local"},
                field_evidence={"email_primary": evidence(address, role), "mailboxes": []})
        contact = contacts[key]
        contact.field_evidence["mailboxes"].append({"role": role, "display": display, "address": address})
        for field, value in header_identity(display).items():
            if value and not getattr(contact, field):
                setattr(contact, field, value)
                contact.field_evidence[field] = evidence(display, role)
                contact.field_origin[field] = "local"
    return contacts


def _add_fields(contact, fields, proof):
    for field, value in fields.items():
        key = "email_primary" if field == "email" else field
        if value and not getattr(contact, key):
            setattr(contact, key, value)
            contact.field_origin[key] = "local"
            if key in proof:
                contact.field_evidence[key] = proof[key]
    if proof.get("additional_emails"):
        current = contact.field_evidence.get("additional_emails", [])
        contact.field_evidence["additional_emails"] = list(dict.fromkeys([*current, *proof["additional_emails"]]))


def extract_message(parsed):
    contacts = header_contacts(parsed.participants, parsed.file_name)
    authors = {normalize_email(a) for role, _, a in parsed.participants if role in ("From", "Reply-To")}
    sender, cards = separate_contact_blocks(parsed)
    warnings = []
    extra = []
    sender_contact = None
    if len(authors) <= 1:
        sender_key = next(iter(authors), "")
        sender_contact = contacts.get(sender_key)
        if sender_contact:
            sender = replace(sender, sender_name=sender_contact.name or "", sender_email=sender_key)
        fields, proof, issues = extract_contact_fields(sender)
        warnings.extend(issues)
        if sender_contact:
            # A company printed in the sender's signature or Organization
            # header is stronger evidence than a shorthand display-name suffix.
            if fields["company"] and "company" in proof:
                sender_contact.company = fields["company"]
                sender_contact.field_evidence["company"] = proof["company"]
                sender_contact.field_origin["company"] = "local"
            _add_fields(sender_contact, fields, proof)
        elif any(fields.get(key) for key in ("name", "email", "phone_primary")):
            sender_contact = eml_to_normalized(fields, None, source_file=parsed.file_name)
            sender_contact.field_evidence = proof
            key = sender_contact.email_primary
            if key and key in contacts:
                _add_fields(contacts[key], fields, proof)
                sender_contact = contacts[key]
            elif key:
                contacts[key] = sender_contact
            else:
                extra.append(sender_contact)
        if sender_contact:
            # The complete envelope is stored once on the email. Keep the
            # legacy sender-row columns without duplicating large lists N times.
            sender_contact.to_emails = parsed.to_emails or None
            sender_contact.cc_emails = parsed.cc_emails or None
            sender_contact.bcc_emails = parsed.bcc_emails or None
    else:
        warnings.append("Multiple From mailboxes. Signature fields require individual attribution.")

    for index, card in enumerate(cards, start=1):
        fields, proof, issues = extract_contact_fields(card, location=f"Contact block {index}")
        warnings.extend(issues)
        key = fields["email"]
        if key and key in contacts:
            _add_fields(contacts[key], fields, proof)
            continue
        contact = eml_to_normalized(fields, None, source_file=parsed.file_name)
        contact.field_evidence = proof
        if key:
            contacts[key] = contact
        else:
            extra.append(contact)
    return ExtractionResult(contacts=[*contacts.values(), *extra], adapter="eml", local_only=True,
                            warnings=warnings, parsed=parsed, sender_context=sender,
                            sender_contact=sender_contact)


class EmlAdapter:
    name = "eml"

    def can_handle(self, file_path: str) -> bool:
        return file_path.lower().endswith(".eml")

    async def extract(self, file_path: str) -> ExtractionResult:
        path = Path(file_path)
        try:
            with path.open("rb") as source:
                raw = source.read(MAX_EML_SIZE + 1)
            if len(raw) > MAX_EML_SIZE:
                raise ValueError(f"file too large (max {MAX_EML_SIZE // (1024 * 1024)} MiB including attachments)")
            return extract_message(parse_eml_bytes(raw, path.name, max_content_bytes=MAX_FILE_SIZE))
        except Exception as exc:
            return ExtractionResult(warnings=[str(exc)], error=str(exc), adapter="eml", local_only=True)
