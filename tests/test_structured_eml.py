import asyncio
from contextlib import closing

import db
import llm
import pipeline
from services.approval import approve_ids
from services.eml_processor import ParsedEml
from services.extract import process_source
from services.structured_eml import passages, validated_rows


def test_structured_retry_commits_complete_file_once(data_dir, tmp_path, monkeypatch):
    path = tmp_path / "inquiry.eml"
    path.write_text("From: Kim <kim@north.example>\nCc: cc@north.example\nBcc: private@bay.example\n\n"
                    "Contact Ann at ann@elm.example for Elm Works. Customer is Fir Metals.")
    reply = {"rows": [{"name": "Ann", "email_primary": "ann@elm.example", "company_name": "Elm Works"},
                      {"company_name": "Fir Metals"}]}
    outputs = [None, reply]
    async def model(chain, prompt, *, validate_output, **kwargs):
        assert "private@bay.example" in prompt
        result = outputs.pop(0)
        assert result is None or validate_output(result)
        return result, "provider unavailable" if result is None else "model"
    monkeypatch.setattr(llm, "extract", model)
    with closing(db.connect()) as con:
        def run():
            result = asyncio.run(process_source(con, str(path), policy="review_first", cfg={"mode": "structured_ai"}, chain=[{}]))
            con.commit()
            return result
        assert run().status == "ERROR"
        assert con.execute("SELECT count(*) FROM eml_emails").fetchone()[0] == 0
        assert pipeline._pending(str(tmp_path), "eml", (".eml",)) == [str(path)]
        assert run().status == "OK"
        assert not pipeline._pending(str(tmp_path), "eml", (".eml",))
        assert con.execute("SELECT count(*) FROM staged_contacts").fetchone()[0] == 5
        assert con.execute("SELECT company FROM staged_contacts WHERE email='ann@elm.example'").fetchone()[0] == "Elm Works"
        assert con.execute("SELECT count(*) FROM staged_contacts WHERE company='Fir Metals'").fetchone()[0] == 1
        company = con.execute("SELECT id FROM staged_contacts WHERE company='Fir Metals'").fetchone()[0]
        assert approve_ids(con, [company])["approved"] == 1
        assert approve_ids(con, [company])["already_approved"] == 1
        assert con.execute("SELECT count(*) FROM companies WHERE name='Fir Metals'").fetchone()[0] == 1
        assert con.execute("SELECT count(*) FROM contacts").fetchone()[0] == 0


def test_ungrounded_and_db_owned_values_rejected():
    for row in ({"company_name": "Made Up"}, {"id": 7, "name": "Kim"}):
        assert validated_rows({"rows": [row]}, "Kim at Elm", "Message") is None
    source = "Cc: <someone@elm.example>"
    assert validated_rows({"rows": [{"email_primary": "one@elm.example"}]}, source, "Mail headers") is None
    assert validated_rows({"rows": []}, source, "Mail headers") is None
    assert validated_rows({"rows": []}, "Thank you", "Message") == []
    assert validated_rows({"rows": [{"name": "Ann Lee"}]}, "ann.lee@elm.example", "Message") is None
    rows = validated_rows({"rows": [{"company_name": "Elm Pvt Ltd"}]}, "Elm Pvt. Ltd", "Message")
    assert rows[0]["company"] == "Elm Pvt. Ltd"


def test_structured_upload_requires_model_and_preserves_all_roles(data_dir, monkeypatch):
    from fastapi.testclient import TestClient
    from app import app
    with TestClient(app) as client:
        mode = {"mode": "structured_ai", "import_policy": "review_first"}
        assert client.put("/api/settings/mode", json=mode).status_code == 200
        assert client.get("/api/settings/mode").json() == mode
        data = {"files": ("team.eml", b"From: a@elm.example\nCc: b@elm.example\nBcc: b@elm.example\n\nHello")}
        outcome = client.post("/api/intake", files=data).json()["results"][0]
        assert outcome["status"] == "ERROR" and "no provider" in outcome["error"]
        assert client.get("/api/staged-contacts").json()["total"] == 0

        async def model(*args, **kwargs):
            return {"rows": [{"email_primary": "a@elm.example"}]}, "fixture"
        monkeypatch.setattr(llm, "extract", model)
        assert client.post("/api/intake", files=data).json()["results"][0]["status"] == "OK"
        rows = client.get("/api/staged-contacts").json()["rows"]
        assert {r["email"]: r["email_roles"] for r in rows} == {
            "a@elm.example": ["From"], "b@elm.example": ["Cc", "Bcc"]}


def test_long_mail_retries_atomically_and_recovers_quoted_mail(data_dir, tmp_path, monkeypatch):
    path = tmp_path / "quoted.eml"
    path.write_text("From: a@elm.example\nSubject: Elm Works\n\n" + "text " * 1900 +
                    "\n> Write to missing@elm.example")
    calls = []
    async def model(chain, prompt, *, validate_output, **kwargs):
        calls.append(prompt)
        if len(calls) == 3:
            return None, "rate limited"
        result = {"rows": [{"email_primary": "a@elm.example", "company_name": "Elm Works"}]
                  if 'Subject: Elm Works' in prompt else []}
        assert validate_output(result)
        return result, "fixture"
    monkeypatch.setattr(llm, "extract", model)
    with closing(db.connect()) as con:
        def run():
            return asyncio.run(process_source(con, str(path), cfg={"mode": "structured_ai"}, chain=[{}]))
        assert run().status == "ERROR"
        assert con.execute("SELECT count(*) FROM staged_contacts").fetchone()[0] == 0
        assert run().status == "OK"
        assert any("missing@elm.example" in p for p in calls)
        assert con.execute("SELECT count(*) FROM staged_contacts WHERE email='missing@elm.example'").fetchone()[0] == 1


def test_many_participants_and_capped_subject():
    parsed = ParsedEml(subject="界" * 120, participants=[("Bcc", "", f"b{i}@elm.example") for i in range(32)])
    parts = list(passages(parsed))
    assert len(parts) == 4
    assert all(len(source) <= 8000 for _, source in parts)
    assert sum(source.count("@elm.example") for _, source in parts) == 32
    assert "界" * 67 not in parts[-1][1]


def test_archive_resume_selects_only_failed_or_unseen_files(data_dir, tmp_path):
    folder = tmp_path / "archive"
    folder.mkdir()
    with closing(db.connect()) as con:
        for n in range(10000):
            path = folder / f"{n}.eml"
            path.touch()
            if n != 9999:
                db.mark_processed(con, str(path), 0, path.stat().st_mtime, "retry" if n == 4000 else "ok")
        con.commit()
    assert set(pipeline._pending(str(folder), "eml", (".eml",))) == {
        str(folder / "4000.eml"), str(folder / "9999.eml")}


def test_scan_pauses_on_quota_and_resumes_without_duplicates(data_dir, tmp_path, monkeypatch):
    import config
    folder = tmp_path / "mail"
    folder.mkdir()
    for i in range(3):
        (folder / f"{i}.eml").write_text(f"From: a{i}@elm.example\n\nHello")
    config.save({"eml_dir": str(folder), "mode": "structured_ai", "chain": [{}]})
    requests = []
    async def model(chain, prompt, **kwargs):
        requests.append(prompt)
        if len(requests) == 2:
            return None, "rate limited"
        return {"rows": [{"email_primary": prompt.split("<")[1].split(">")[0]}]}, "fixture"
    monkeypatch.setattr(llm, "extract", model)
    monkeypatch.setattr(pipeline, "STATE", pipeline.RunState())
    first = asyncio.run(pipeline.scan())
    assert first["paused"] and first["stats"]["files"] == 2
    second = asyncio.run(pipeline.scan())
    assert not second["paused"] and second["stats"]["files"] == 2
    assert requests[1] == requests[2]
    assert asyncio.run(pipeline.scan())["stats"]["files"] == 0
    with closing(db.connect()) as con:
        assert con.execute("SELECT count(*) FROM staged_contacts").fetchone()[0] == 3


def test_nvidia_structured_mode_turns_off_reasoning_only_for_extraction():
    import providers
    entry = dict(provider="openrouter", model="nvidia/nemotron-3.5-lightning:free")
    standard = providers.build_request(entry, "system", "prompt")[2]
    structured = providers.build_request(dict(entry, structured_eml=True), "system", "prompt")[2]
    assert "reasoning" not in standard
    assert structured["reasoning"] == {"effort": "none"}
    assert structured["max_tokens"] >= 8192


def test_quota_pauses_upload_without_six_failed_files(data_dir, monkeypatch):
    from fastapi.testclient import TestClient
    from app import app
    import config
    import time

    config.save({"mode": "structured_ai", "chain": [
        {"provider": "openrouter", "model": "one"},
        {"provider": "openrouter", "model": "two"},
    ]})
    calls = []
    limited = True

    async def provider(entry, system, prompt, timeout):
        calls.append(entry["model"])
        if limited:
            wait = 7200 if entry["model"] == "one" else 3600
            raise llm.ProviderError("transient", "HTTP 429", "rate limited", retry_after=wait)
        return '{"rows":[{"email_primary":"a@elm.example"}]}'

    monkeypatch.setattr(llm, "_BREAKER_STATE", {})
    monkeypatch.setattr(llm, "_one_attempt", provider)
    files = [("files", (f"{i}.eml", b"From: a@elm.example\n\nHello")) for i in range(6)]
    with TestClient(app) as client:
        now = time.time()
        response = client.post("/api/intake", files=files).json()
        assert response["state"] == "paused" and response["counts"]["error"] == 0
        assert response["pause"]["waiting"] == 6
        assert 3599 <= response["pause"]["retry_at"] - now <= 3603
        assert response["pause"]["rate_limited"]
        assert [row["status"] for row in response["results"]] == ["PAUSED"] * 6
        job = client.get(f'/api/jobs/{response["job_id"]}').json()
        assert job["completed"] == job["errors"] == 0
        assert job["state"] == "paused"
        assert client.get("/api/settings/mode").json()["pause"]["retry_at"] == response["pause"]["retry_at"]
        assert client.post("/api/intake", files=files).json()["state"] == "paused"
        assert calls == ["one", "two"]
        with closing(db.connect()) as con:
            assert con.execute("SELECT count(*) FROM processed_files").fetchone()[0] == 1
            assert con.execute("SELECT count(*) FROM eml_emails").fetchone()[0] == 0
            assert con.execute("SELECT count(*) FROM staged_contacts").fetchone()[0] == 0
            assert con.execute("SELECT sum(files_processed) FROM extraction_runs").fetchone()[0] == 0
        limited = False
        llm.breaker_reset()
        assert "pause" not in client.get("/api/settings/mode").json()
        resumed = client.post("/api/intake", files=files).json()
        assert resumed["state"] == "done" and resumed["counts"]["new"] == 1
        assert resumed["counts"]["merged"] == 5
        assert client.get("/api/staged-contacts").json()["total"] == 6
