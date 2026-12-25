"""Desktop imports, contact editing, and safe extraction fallback."""
import json
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient

import config
import db
import llm
from app import app
from services.chunking import build_doc_chunks
from services.prompts.contact_extraction import MAX_CONTENT_CHARS


def upload(client, content, name="people.csv", **options):
    response = client.post("/api/intake", data=options, files={"files": (name, content.encode())})
    response.raise_for_status()
    result = response.json()
    assert result["results"][0]["status"] == "OK", result
    return result


def test_automatic_import_preserves_edits_and_skips_conflicts(data_dir):
    with TestClient(app) as client:
        first = upload(client, "Name,Email,City\nAsha Rao,asha@example.com,Pune")
        assert first["counts"]["new"] == 1
        row = client.get("/api/contacts").json()["rows"][0]
        url = f'/api/contacts/{row["id"]}'
        patch = {"fields": {"city": "Mumbai", "company": "Sky Ltd", "phone_primary": "9876543210"}}
        assert client.patch(url, json=patch).is_success
        assert client.patch(url, json={"fields": {"name": ["unsupported"]}}).status_code == 422
        result = upload(client, "Name,Email,City,Role\nAsha Rao,ASHA@example.com,Pune,Founder\n"
                                "Other Person,asha@example.com,Delhi,Director")
        counts = result["counts"]
        assert (counts["new"], counts["merged"], counts["skipped"]) == (0, 1, 1)
        assert any("row 3" in warning for warning in result["results"][0]["warnings"])
        assert client.get("/api/contacts").json()["total"] == 1
        saved = client.get(url).json()
        assert saved["city"] == "Mumbai" and saved["designation"] == "Founder"
        assert saved["phone_key"] == "9876543210" and saved["company_id"]
        assert json.loads(saved["field_origin"])["designation"]["excerpt"] == "Founder"
        assert client.get("/api/status").json()["counts"]["previous_imports"] == 0
        assert client.patch(url, json={"fields": {"company": None}}).is_success
        assert client.get(url).json()["company_id"] is None


def test_repeat_rows_fill_gaps_without_linking_different_people(data_dir):
    with TestClient(app) as client:
        result = upload(client, "Name,Email,Mobile,City\n"
                                "Maya Lee,maya@example.com,9988776655,\n"
                                "Maya Lee,maya@example.com,,Pune\n"
                                "Mira Xu,mira@example.com,9988776655,London\n"
                                "Someone Else,,9988776655,Delhi")
        counts = result["counts"]
        assert (counts["new"], counts["merged"], counts["skipped"]) == (2, 1, 1)
        rows = client.get("/api/contacts").json()["rows"]
        assert {r["name"]: r["city"] for r in rows} == {"Maya Lee": "Pune", "Mira Xu": "London"}


def test_previous_import_is_explicit_and_rechecks_current_identity(data_dir):
    with TestClient(app) as client:
        upload(client, "Name,Email\nNew Person,add@example.org\nOld Person,old@example.org\n"
                       "Do Not Add,no@example.org", policy="review_first")
        assert client.get("/api/contacts").json()["total"] == 0
        assert client.get("/api/status").json()["counts"]["previous_imports"]
        previous = client.get("/api/staged-contacts?q=no@example.org").json()["rows"][0]
        client.post(f'/api/staged-contacts/{previous["id"]}/dismiss').raise_for_status()
        upload(client, "Name,Email\nAnother Owner,old@example.org")
        result = client.post("/api/intake/previous").json()
        assert result == {"new": 1, "merged": 0, "skipped": 1, "companies": 0}
        assert not any(client.post("/api/intake/previous").json().values())
        assert {r["name"] for r in client.get("/api/contacts").json()["rows"]} == {
            "New Person", "Another Owner"}


def test_local_tables_keep_secondary_identity_and_split_names(data_dir):
    with TestClient(app) as client:
        result = upload(client, "First Name,Last Name,Company Name,Email 2,Mobile,WhatsApp\n"
                                "Asha,Rao,Sky Ltd,asha@example.org,9988776655,9012345678\n"
                                ",,Blue Ltd,only@example.org,,\n"
                                "Sam,Ray,Yellow Ltd,,,9123456789")
        assert result["counts"]["new"] == 3
        rows = {r["name"]: r for r in client.get("/api/contacts").json()["rows"]}
        assert rows["Asha Rao"]["phone_primary"] == "9988776655"
        assert rows["Asha Rao"]["whatsapp"] == "9012345678"
        assert rows[None]["company"] == "Blue Ltd" and rows[None]["email_primary"] == "only@example.org"
        assert rows["Sam Ray"]["phone_primary"] == rows["Sam Ray"]["whatsapp"] == "9123456789"


def test_folder_scan_reads_labelled_text_even_with_legacy_saved_policy(data_dir, tmp_path):
    folder = tmp_path / "inbox"
    folder.mkdir()
    (folder / "cards.txt").write_text(
        "Name: Mira Shah\nEmail: mira@example.org\nMobile: 9876543210\nCompany: Sky Ltd\nCity: Pune\n"
        "Name: Jon Doe\nEmail: jon@example.org\nRole: Director\n", encoding="utf-8")
    config.save({"crm_dir": str(folder), "import_policy": "review_first"})
    with TestClient(app) as client:
        stats = client.post("/api/scan?policy=automatic").json()["stats"]
        assert stats["new"] == 2 and not stats["errors"]
        rows = {r["name"]: r for r in client.get("/api/contacts").json()["rows"]}
        assert (rows["Mira Shah"]["city"], rows["Mira Shah"]["phone_primary"]) == ("Pune", "9876543210")
        assert rows["Jon Doe"]["designation"] == "Director" and not rows["Jon Doe"]["company"]
        assert client.post("/api/scan?policy=automatic").json()["stats"]["files"] == 0


def test_recipient_recovery_links_once(data_dir):
    with closing(db.connect()) as con, con:
        con.execute("INSERT INTO eml_emails(file_name,to_emails) VALUES ('before.eml','jon@example.org')")
    with TestClient(app) as client:
        endpoint = "/api/emails/recover-recipients?automatic=true"
        assert client.post(endpoint).json()["new"] == 1
        assert client.post(endpoint).json()["new"] == 0
        assert client.get("/api/contacts").json()["total"] == 1


def test_ai_cannot_transfer_details_between_rows_or_invent_people(data_dir, monkeypatch):
    def record(**fields):
        return {**fields, "confidence": "high", "field_evidence": {
            key: {"excerpt": value, "confidence": "high"} for key, value in fields.items()}}

    async def provider(*args, **kwargs):
        return {"schema_version": "crm-extraction.v1", "source_type": "csv",
                "companies": [], "emails": [], "call_logs": [], "unmapped_fields": [], "warnings": [],
                "contacts": [record(email_primary="a@example.org", city="Mumbai", position="Founder"),
                             record(email_primary="fake@example.org", name="Fake Person")]}, "fixture"

    monkeypatch.setattr(llm, "extract", provider)
    config.save({"mode": "ai_enrichment", "chain": [{"provider": "ollama"}]})
    with TestClient(app) as client:
        result = upload(client, "Name,Email,Notes\nMira,a@example.org,Founder\nJon,b@example.org,Mumbai")
        assert result["counts"]["new"] == 2
        rows = {r["name"]: r for r in client.get("/api/contacts").json()["rows"]}
        assert rows["Mira"]["designation"] == "Founder" and not rows["Mira"]["city"]


def test_provider_exception_preserves_local_results(data_dir, monkeypatch):
    async def broken_provider(*args, **kwargs):
        raise RuntimeError("sensitive upstream diagnostics")

    monkeypatch.setattr(llm, "extract", broken_provider)
    config.save({"mode": "ai_enrichment", "chain": [{"provider": "ollama"}]})
    with TestClient(app) as client:
        result = upload(client, "Name,Email\nAsha Rao,asha@example.org")
        assert result["counts"]["new"] == 1
        assert result["results"][0]["warnings"] and "sensitive" not in str(result)


def test_wide_row_is_bounded_and_following_rows_survive():
    prompts = build_doc_chunks({"rows": [{str(i): "x" * 100 for i in range(200)}, {"Name": "Next"}]})
    assert all(len(prompt) <= MAX_CONTENT_CHARS for prompt in prompts)
    assert "Name=Next" in prompts[-1]


def test_desktop_edit_does_not_close_its_own_drawer():
    static = Path(__file__).resolve().parents[1] / "static"
    js = (static / "app.js").read_text("utf-8")
    html = (static / "index.html").read_text("utf-8")
    assert 'id="view-staged"' not in html and 'href="#/staged"' not in html
    assert "closeDrawer(); editContact(" not in js
    assert "clearTimeout(drawerCloseTimer)" in js
    assert "fd.append('policy', 'automatic')" in js


def test_invalid_rows_and_unkeyed_legacy_mailboxes(data_dir):
    with closing(db.connect()) as con, con:
        con.execute("INSERT INTO contacts (name, email_primary) VALUES ('Asha Rao',' ASHA@example.org ')")
    with TestClient(app) as client:
        result = upload(client, "Name,Email,City\nAsha Rao,asha@example.org,Pune\nMissing,invalid,London")
        counts = result["counts"]
        assert (counts["new"], counts["merged"], counts["skipped"]) == (0, 1, 1)
        assert client.get("/api/contacts").json()["total"] == 1
        row = client.get("/api/contacts").json()["rows"][0]
        assert row["city"] == "Pune" and row["email_key"] == "asha@example.org"


def test_grounded_model_recovers_unmapped_row_once(data_dir, monkeypatch):
    async def provider(*args, **kwargs):
        return {"schema_version": "crm-extraction.v1", "source_type": "csv",
                "companies": [], "emails": [], "call_logs": [], "unmapped_fields": [], "warnings": [],
                "contacts": [{"email_primary": "a@example.org", "confidence": "high",
                              "field_evidence": {"email_primary": {
                                  "excerpt": "a@example.org", "confidence": "high"}}}]}, "fixture"

    monkeypatch.setattr(llm, "extract", provider)
    config.save({"mode": "ai_enrichment", "chain": [{"provider": "ollama"}]})
    with TestClient(app) as client:
        result = upload(client, "Person,Notes\nMira,write to a@example.org\nNo address,unknown")
        counts = result["counts"]
        assert counts["new"] == 1 and counts["skipped"] == 1
        row = client.get("/api/contacts").json()["rows"][0]
        assert row["email_primary"] == "a@example.org" and row["source_row"] == 2
