"""Mailbox identity and evidence must survive parsing, enrichment, review and approval."""
import asyncio
import json
from contextlib import closing
from email.message import EmailMessage

import pytest
from fastapi.testclient import TestClient

import db
import llm
from app import app
from services.adapters.eml import extract_message
from services.eml_processor import FIELD_KEYS, parse_eml_bytes, build_llm_prompt
from services.extract import process_source
from services.staging import email_roles

MESSAGE = b"""From: Mira Shah <mira@north.example>
Organization: North Mill
To: Dev Kumar <dev@river.example>, operations@delta.example
Cc: Team: "Basu, Nila | Harbor Tools" <nila@harbor.example>,
 Dev Kumar <DEV@river.example>;
Cc: =?UTF-8?Q?Jos=C3=A9_Leal?= <jose@works.example>
Bcc: Zoya Khan <zoya@coast.example>; archive@coast.example
Subject: Supplier introductions

Name: Omar Test
Email: omar@example.org
Company: Our Studio
Phone: +1 (212) 555-0198

Name: Zoya Khan
Email: zoya@coast.example
Company: Coast Advisory

Regards,
Mira Shah
Procurement Director
*North Mill Pvt. Ltd.*
Mobile: +91 99876 54321
WhatsApp: +91 99876 54322
Secondary email: mira.office@north.example
District office in Amber Bay.

-----Original Message-----
From: Somebody Else <past@old.example>
Sent: Monday

Company: Wrong Corp
Phone: +1 (212) 555-0155
"""
EXPECTED = {"mira@north.example", "dev@river.example", "operations@delta.example", "nila@harbor.example",
            "jose@works.example", "zoya@coast.example", "archive@coast.example", "omar@example.org"}


def test_each_mailbox_owns_its_evidence():
    parsed = parse_eml_bytes(MESSAGE, "suppliers.eml")
    result = extract_message(parsed)
    contacts = {c.email_primary: c for c in result.contacts}
    assert len(contacts) == len(result.contacts) == len(EXPECTED)
    assert set(contacts) == EXPECTED
    mira = contacts["mira@north.example"]
    assert (mira.company, mira.designation, mira.email_secondary, mira.whatsapp) == (
        "North Mill Pvt. Ltd.", "Procurement Director", "mira.office@north.example", "+91 99876 54322")
    assert contacts["jose@works.example"].name == "José Leal"
    assert (contacts["nila@harbor.example"].name, contacts["nila@harbor.example"].company) == ("Basu, Nila", "Harbor Tools")
    assert contacts["zoya@coast.example"].company == "Coast Advisory"
    assert contacts["omar@example.org"].phone_primary == "+1 (212) 555-0198"
    assert contacts["omar@example.org"].field_evidence["company"]["location"] == "Contact block 1"
    assert email_roles(json.dumps(contacts["dev@river.example"].field_evidence)) == ["To", "Cc"]
    assert contacts["archive@coast.example"].name is None
    assert all(not c.phone_primary and not c.whatsapp for k, c in contacts.items()
               if k not in ("mira@north.example", "omar@example.org"))
    assert "Wrong Corp" in parsed.original_body and "Wrong Corp" not in parsed.body_text


@pytest.mark.parametrize("ai_mode", ["off", "valid", "fabricated", "malformed", "unavailable", "exception"])
def test_ai_cannot_remove_recipients_or_share_sender_fields(data_dir, tmp_path, monkeypatch, ai_mode):
    calls = []
    async def fake_ai(chain, prompt, *, validate_output, **kwargs):
        calls.append(prompt)
        assert all(value not in prompt for value in ("zoya@coast.example", "omar@example.org", "Wrong Corp"))
        if ai_mode == "exception":
            raise RuntimeError("temporary failure")
        if ai_mode == "unavailable":
            return None, "fixture"
        candidate = dict.fromkeys(FIELD_KEYS)
        candidate.update(city="Amber Bay" if ai_mode == "valid" else "Invented City")
        if ai_mode == "malformed":
            candidate["id"] = 73
        assert validate_output(candidate) == (ai_mode == "valid")
        return candidate, "fixture"
    monkeypatch.setattr(llm, "extract", fake_ai)
    path = tmp_path / "suppliers.eml"
    path.write_bytes(MESSAGE)
    with closing(db.connect()) as con:
        outcome = asyncio.run(process_source(con, str(path), chain=[{"provider": "openrouter"}],
                              policy="review_first", cfg={"mode": "local_only" if ai_mode == "off" else "ai_enrichment"}))
        assert outcome.status == "OK" and outcome.staged == len(EXPECTED)
        assert len(calls) == (0 if ai_mode == "off" else 1)
        staged = {r["email"]: dict(r) for r in con.execute("SELECT * FROM staged_contacts")}
        assert set(staged) == EXPECTED
        assert staged["mira@north.example"]["city"] == ("Amber Bay" if ai_mode == "valid" else None)
        assert all(not r["city"] for key, r in staged.items() if key != "mira@north.example")
        for row in staged.values():
            assert row["import_status"] == "NOT_IMPORTED"


def test_html_contact_links_mime_alternatives_and_attachments():
    msg = EmailMessage()
    msg["From"] = "Ava Lee <ava@opal.example>"
    msg["To"] = "undisclosed-recipients:;"
    msg.set_content("")
    msg.add_alternative("""<div>Regards,</div><div>Ava Lee</div><div>Founder</div><div>Opal Studio</div>
        <div>Phone: <a href="tel:+14155550111">Call</a></div>
        <div>Email: <a href="mailto:ava.plus@opal.example?subject=Hi">Write</a></div>
        <div><a href="https://opal.example/work">Visit us</a></div>
        <blockquote><div>Name: Old Person</div><div>Email: old@wrong.example</div></blockquote>""", subtype="html")
    attachment = EmailMessage()
    attachment.set_content("Name: Attached Person\nEmail: attached@wrong.example")
    msg.add_attachment(attachment)
    parsed = parse_eml_bytes(msg.as_bytes(), "html.eml")
    result = extract_message(parsed)
    assert len(result.contacts) == 1
    c = result.contacts[0]
    assert (c.company, c.phone_primary, c.email_secondary, c.website) == (
        "Opal Studio", "+14155550111", "ava.plus@opal.example", "https://opal.example/work")
    assert not parsed.bcc_emails
    assert "old@wrong.example" in parsed.original_body and "old@wrong.example" not in parsed.body_text
    assert "attached@" not in parsed.original_body


def test_absent_or_ambiguous_sender_keeps_recipient_identities():
    for header in (b"", b"From: undeliverable\n", b"From: A <a@a.example>, B <b@b.example>\n"):
        msg = parse_eml_bytes(header + b"To: a@x.example\nBcc: copy@x.example\n\nHello", "edge.eml")
        r = extract_message(msg)
        keys = {c.email_primary for c in r.contacts}
        assert keys == ({"a@x.example", "copy@x.example", "a@a.example", "b@b.example"}
                        if b"b@b.example" in header else {"a@x.example", "copy@x.example"})
        assert r.sender_contact is None


def test_archive_links_companies_search_and_recovery(data_dir):
    with TestClient(app) as client:
        upload = client.post("/api/intake", data={"policy": "review_first"}, files={"files": ("same-name.eml", MESSAGE)}).json()
        assert upload["results"][0]["contacts_found"] == len(EXPECTED)
        batch = client.get("/api/staged-contacts").json()["rows"]
        first_id = batch[0]["source_email_id"]
        detail = client.get(f"/api/emails/{first_id}").json()
        assert "Wrong Corp" in detail["body_text"] and "North Mill" in detail["signature_block"]
        assert {c["email"] for c in detail["related_contacts"]} == EXPECTED
        assert client.get("/api/emails?q=zoya@coast").json()["total"] == 1
        assert client.get("/api/emails/99999").status_code == 404
        assert client.get("/api/companies").json()["total"] == 0
        ids = [s["id"] for s in batch]
        assert client.post("/api/staged-contacts/approve", json={"staged_ids": ids, "action": "approve"}).json()["approved"] == len(ids)
        assert client.post("/api/staged-contacts/approve", json={"staged_ids": ids, "action": "approve"}).json()["already_approved"] == len(ids)
        companies = {r["name"] for r in client.get("/api/companies").json()["rows"]}
        assert companies == {"North Mill Pvt. Ltd.", "Harbor Tools", "Our Studio", "Coast Advisory"}
        person = client.get("/api/contacts?q=zoya@coast").json()["rows"][0]
        source = client.get(f'/api/contacts/{person["id"]}').json()["email_sources"][0]
        assert source["email_role"] == "Bcc" and "zoya@coast.example" in source["bcc_emails"]
        with closing(db.connect()) as con, con:
            assert con.execute("SELECT count(*) FROM contact_emails").fetchone()[0] == len(EXPECTED)
            assert con.execute("SELECT origin FROM contact_emails WHERE contact_id=?", (person["id"],)).fetchone()[0] == "recipient"
            legacy = con.execute("INSERT INTO eml_emails (file_name,to_emails,cc_emails,bcc_emails) VALUES (?,?,?,?)",
                                 ("same-name.eml", "Earlier <old@example.org>", "other@example.org", "OLD@example.org")).lastrowid
        endpoint = "/api/emails/recover-recipients"
        assert client.post(endpoint + "?automatic=false&size=1").json() == {"staged": 0, "examined": 1, "after_id": first_id, "has_more": True}
        assert client.post(endpoint + f"?automatic=false&after_id={first_id}").json()["staged"] == 2
        recovered = client.get(f"/api/emails/{legacy}").json()["related_contacts"]
        old = next(c for c in recovered if c["email"] == "old@example.org")
        assert old["roles"] == ["To", "Bcc"]
        assert client.patch(f'/api/staged-contacts/{old["id"]}', json={"fields": {"email": "edited@example.org"}}).is_success
        assert client.post(f'/api/staged-contacts/{old["id"]}/dismiss').is_success
        assert client.post(endpoint).json()["staged"] == 0
        assert client.get("/api/contacts").json()["total"] == len(EXPECTED)


def test_two_people_sharing_an_office_phone_survive_approval(data_dir):
    payload = b"Name,Email,Phone,Company\nOne Person,one@example.org,9876543210,One Studio\nTwo Person,two@example.org,9876543210,One Studio"
    with TestClient(app) as client:
        client.post("/api/intake", files={"files": ("people.csv", payload)})
        ids = [r["id"] for r in client.get("/api/staged-contacts").json()["rows"]]
        client.post("/api/staged-contacts/approve", json={"staged_ids": ids, "action": "approve"}).raise_for_status()
        rows = client.get("/api/contacts").json()["rows"]
        assert {r["email_primary"] for r in rows} == {"one@example.org", "two@example.org"}
        assert len({r["company_id"] for r in rows}) == 1 and rows[0]["company_id"]
        assert client.get("/api/companies").json()["total"] == 1


def test_long_headers_and_multibyte_prompt_caps():
    addresses = [f"person{i}@example.org" for i in range(400)]
    raw = (f"From: a@b.example\nSubject: {'界' * 250}\nCc: " + ",\n ".join(addresses) + "\n\nHi").encode()
    parsed = parse_eml_bytes(raw, "large-list.eml")
    result = extract_message(parsed)
    assert {c.email_primary for c in result.contacts} == {"a@b.example", *addresses}
    assert all(c.cc_emails is None for c in result.contacts if c.email_primary != "a@b.example")
    sent = build_llm_prompt(result.sender_context)
    subject = next(line for line in sent.splitlines() if line.startswith("Subject: "))[9:]
    assert len(subject.encode()) <= 200 and addresses[0] not in sent


def test_attachment_allowance_applies_only_to_ignored_mime_bodies():
    msg = EmailMessage()
    msg["From"] = "Ava <ava@opal.example>"
    msg.set_content("Regards,\nAva")
    msg.add_attachment(b"x" * 12_000, maintype="application", subtype="pdf", filename="sample.pdf")
    raw = msg.as_bytes()
    assert len(raw) > 1500
    parsed = parse_eml_bytes(raw, "large.eml", max_content_bytes=1500)
    assert parsed.sender_email == "ava@opal.example" and "xxxx" not in parsed.original_body
    with pytest.raises(ValueError, match="too large"):
        parse_eml_bytes(b"From: ava@opal.example\n\n" + b"x" * 2000, "large.eml", max_content_bytes=1500)


def test_prior_company_row_with_similar_legal_name_is_disambiguated(data_dir):
    from services.company_lookup import CompanyDirectory
    with closing(db.connect()) as con, con:
        directory = CompanyDirectory(con)
        a = directory.resolve("North Mill Ltd", "north.example", now=db.now_iso())
        b = directory.resolve("North Mill LLP", "other.example", now=db.now_iso())
        assert a != b
        assert directory.resolve("NORTH MILL LTD", now=db.now_iso()) == a
        assert directory.resolve("North Mill Limited", "www.north.example", now=db.now_iso()) == a
        c = directory.resolve("North Mill Ltd", "different.example", now=db.now_iso())
        assert c != a and c != b
        assert directory.resolve("North Mill Ltd", now=db.now_iso()) is None
        assert directory.resolve("North Mill Ltd", "north.example", now=db.now_iso()) == a


def test_international_headers_and_all_labelled_aliases_survive_approval(data_dir):
    raw = """From: José Díaz <josé@river.example>
To: नम्रता <team@bay.example>
Subject: Contact details

Regards,
José Díaz
Email: josé@river.example, personal@river.example
Secondary email: office@river.example; second.office@river.example
""".encode()
    with TestClient(app) as client:
        result = client.post("/api/intake", data={"policy": "review_first"}, files={"files": ("utf8.eml", raw)}).json()
        assert result["results"][0]["contacts_found"] == 2
        staged = client.get("/api/staged-contacts").json()["rows"]
        assert {c["name"] for c in staged} == {"José Díaz", "नम्रता"}
        sender = next(c for c in staged if c["name"] == "José Díaz")
        assert sender["email"] == "josé@river.example" and sender["email_secondary"] == "office@river.example"
        assert set(json.loads(sender["field_evidence"])["additional_emails"]) == {
            "personal@river.example", "second.office@river.example"}
        approved = client.post("/api/staged-contacts/approve", json={"staged_ids": [sender["id"]], "action": "approve"})
        assert approved.json()["approved"] == 1
        person = client.get("/api/contacts?q=office@river.example").json()["rows"][0]
        source = client.get(f'/api/contacts/{person["id"]}').json()["email_sources"][0]
        assert set(source["source_secondary_emails"].split(", ")) == {
            "office@river.example", "personal@river.example", "second.office@river.example"}
