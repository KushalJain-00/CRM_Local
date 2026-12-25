"""Live desktop progress, browser disconnects and durable per-file resume."""
import asyncio
import json
import time
from contextlib import closing
from threading import Event

import pytest
from fastapi.testclient import TestClient

import config
import db
import llm
import pipeline
from app import app, _desktop_session
from services import upload_queue


def post_batch(client, names, total=None, offset=0, token=""):
    files = [("files", (name, f"Name,Email\nPerson {i},p{offset + i}@example.org\n".encode()))
             for i, name in enumerate(names)]
    return client.post("/api/queue", files=files,
                       data={"total": total or len(names), "offset": offset, "token": token})


def wait_for(client, state, endpoint="/api/queue"):
    for _ in range(200):
        response = client.get(endpoint).json()
        if response["state"] == state:
            return response
        time.sleep(.01)
    pytest.fail(f"Did not reach {state}: {response}")


def hold_second(monkeypatch, module):
    started = Event()
    release = Event()
    original = module.process_source
    calls = []

    async def run(*args, **kwargs):
        calls.append(args[1])
        if len(calls) == 2:
            started.set()
            while not release.is_set():
                await asyncio.sleep(.01)
        return await original(*args, **kwargs)

    monkeypatch.setattr(module, "process_source", run)
    return started, release, calls


def test_checkpoint_survives_service_restart_and_never_replays_done_files(data_dir, monkeypatch):
    started, release, calls = hold_second(monkeypatch, upload_queue)
    with TestClient(app) as client:
        response = post_batch(client, ["same.csv", "same.csv", "last.csv"])
        assert response.status_code == 202
        token = response.json()["token"]
        assert started.wait(3)
        current = client.get("/api/queue").json()
        assert [r["status"] for r in current["files"]] == ["done", "processing", "queued"]
        assert current["completed"] == 1 and current["failed"] == 0
        assert client.delete(f"/api/queue/{token}").status_code == 409
        assert client.post(f"/api/queue/{token}/resume").status_code == 409
        assert post_batch(client, ["other.csv"]).status_code == 409
        assert client.get("/api/contacts").json()["total"] == 1
        assert len(list(data_dir.glob("batch-*/*.csv"))) == 2
    release.set()
    with TestClient(app) as client:
        pending = client.get("/api/queue").json()
        assert pending["state"] == "paused"
        assert [f["status"] for f in pending["files"]] == ["done", "queued", "queued"]
        assert client.post(f"/api/queue/{token}/resume").status_code == 202
        done = wait_for(client, "done")
        assert done["completed"] == 3 and not done["failed"]
        assert len(calls) == 4 and calls.count(calls[0]) == 1
        assert not list(data_dir.glob("batch-*"))
        assert client.get("/api/history").json()["total"] == 3
        assert client.get("/api/contacts").json()["total"] == 3
        assert client.get("/api/staged-contacts").json()["total"] == 3
    with TestClient(app) as client:
        assert client.get("/api/queue").json() == done
        assert client.delete(f"/api/queue/{token}").is_success
        assert client.get("/api/queue").json()["state"] == "empty"
        assert client.get("/api/contacts").json()["total"] == 3


def test_checkpoint_rollback_includes_contact_and_ledger(data_dir, monkeypatch):
    save = upload_queue._save
    def interrupt(*args):
        save(*args)
        raise OSError("simulated failure")
    monkeypatch.setattr(upload_queue, "_save", interrupt)
    with TestClient(app) as client:
        token = post_batch(client, ["one.csv"]).json()["token"]
        assert wait_for(client, "paused")["completed"] == 0
        assert client.get("/api/contacts").json()["total"] == 0
        assert client.get("/api/history").json()["total"] == 0
        monkeypatch.setattr(upload_queue, "_save", save)
        client.post(f"/api/queue/{token}/resume").raise_for_status()
        assert wait_for(client, "done")["completed"] == 1
        assert client.get("/api/staged-contacts").json()["total"] == 1


def test_partial_batch_recovery_rejects_stale_append_and_duplicate_retry(data_dir):
    with TestClient(app) as client:
        ack = post_batch(client, ["one.csv"], total=3).json()
        assert ack["received"] == 1
    with TestClient(app) as client:
        assert client.get("/api/queue").json()["state"] == "uploading"
        assert post_batch(client, ["two.csv"], 3, 0, ack["token"]).status_code == 409
        assert post_batch(client, ["two.csv"], 3, 1, ack["token"]).is_success
        assert client.post(f'/api/queue/{ack["token"]}/resume').is_success
        done = wait_for(client, "done")
        assert done["completed"] == done["total"] == 2
        assert client.post(f'/api/queue/{ack["token"]}/resume').is_success
        assert wait_for(client, "done")["completed"] == 2
        assert client.get("/api/staged-contacts").json()["total"] == 2


def test_failed_file_retry_and_clear_are_scoped(data_dir):
    with TestClient(app) as client:
        assert post_batch(client, ["unsupported.ini"]).status_code == 422
        assert post_batch(client, ["f.csv"] * 51).status_code == 400
        assert not list(data_dir.glob("batch-*"))
        token = post_batch(client, ["good.csv", "bad.xlsx"]).json()["token"]
        done = wait_for(client, "done")
        assert done["failed"] == done["completed"] == 1
        assert done["files"][1]["error"]
        assert len(list(data_dir.glob("batch-*/*"))) == 1
        assert client.post(f"/api/queue/{token}/resume?index=2").status_code == 422
        assert client.post(f"/api/queue/{token}/resume?index=1").is_success
        assert wait_for(client, "done")["failed"] == 1
        assert client.get("/api/staged-contacts").json()["total"] == 1
        assert client.delete(f"/api/queue/{token}").is_success
        assert not list(data_dir.glob("batch-*"))


def test_provider_pause_keeps_unfinished_bytes_and_no_secrets(data_dir, monkeypatch):
    config.save({"mode": "structured_ai", "chain": [{"provider": "ollama", "api_key": "private-fixture"}]})
    monkeypatch.setattr(llm, "provider_pause", lambda *a: {"retry_at": 2000000000, "rate_limited": True})
    with TestClient(app) as client:
        token = client.post("/api/queue", data={"total": 2}, files=[
            ("files", ("one.csv", b"Email\nfirst@example.org")),
            ("files", ("test.eml", b"From: a@elm.example\n\nHello"))]).json()["token"]
        result = wait_for(client, "paused")
        assert result["completed"] == 1 and result["pause"]["rate_limited"]
        assert "private-fixture" not in json.dumps(result)
        with closing(db.connect()) as con:
            assert "private-fixture" not in con.execute("SELECT config_snapshot FROM extraction_runs").fetchone()[0]
        config.save({"mode": "local_only"})
        client.post(f"/api/queue/{token}/resume").raise_for_status()
        assert wait_for(client, "done")["completed"] == 2
        assert client.get("/api/contacts").json()["total"] == 2


def test_background_scan_shows_current_and_outstanding_files(data_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "STATE", pipeline.RunState())
    started, release, calls = hold_second(monkeypatch, pipeline)
    folder = tmp_path / "sources"
    folder.mkdir()
    for i in range(3):
        (folder / f"{i}.csv").write_text(f"Email\np{i}@example.org")
    config.save({"crm_dir": str(folder)})
    with TestClient(app) as client:
        assert client.post("/api/scan?background=true").is_success
        assert started.wait(3)
        progress = client.get("/api/scan/progress").json()
        assert [r["status"] for r in progress["files"]] == ["done", "processing", "queued"]
        assert client.post("/api/scan?background=true").status_code == 409
        release.set()
        assert wait_for(client, "done", "/api/scan/progress")["stats"]["new"] == 3
        assert client.post("/api/scan").json()["stats"]["files"] == 0
        assert len(calls) == 3


def test_multiple_batches_and_paged_progress(data_dir):
    with TestClient(app) as client:
        ack = post_batch(client, [f"{i}.csv" for i in range(50)], total=52).json()
        assert ack["received"] == 50
        response = post_batch(client, ["last.csv", "broken.xlsx"], 52, 50, ack["token"])
        assert response.status_code == 202
        first = wait_for(client, "done")
        assert len(first["files"]) == 30
        assert first["total"] == first["received"] == 52
        assert first["counts"]["new"] == first["completed"] == 51
        assert first["failed"] == 1
        second = client.get("/api/queue?page=2").json()
        assert len(second["files"]) == 22
        assert second["files"][-1]["name"] == "broken.xlsx"
        assert second["counts"] == first["counts"]
        assert client.get("/api/queue?page=0").status_code == 422
        assert client.delete(f'/api/queue/{ack["token"]}').is_success


def test_folder_scan_ignores_unfinished_uploads_in_app_directory(data_dir):
    config.save({"crm_dir": str(data_dir)})
    with TestClient(app) as client:
        ack = post_batch(client, ["waiting.csv"], total=2).json()
        assert client.post("/api/scan").json()["stats"]["files"] == 0
        assert client.get("/api/contacts").json()["total"] == 0
        assert client.delete(f'/api/queue/{ack["token"]}').is_success


def test_watch_idle_cycle_keeps_last_results(data_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "STATE", pipeline.RunState())
    folder = tmp_path / "watch"
    folder.mkdir()
    (folder / "entry.csv").write_text("Email\nwatch@example.org")
    config.save({"crm_dir": str(folder)})
    asyncio.run(pipeline.scan(watching=True))
    previous = pipeline.STATE.progress()
    assert previous["completed"] == 1
    asyncio.run(pipeline.scan(watching=True))
    assert pipeline.STATE.progress() == previous


def test_desktop_relaunch_reuses_active_server_and_ignores_stale_port(data_dir, monkeypatch):
    monkeypatch.setenv("PORT", "12345")
    with _desktop_session() as first:
        assert first == (12345, True)
        monkeypatch.setenv("PORT", "8123")
        with _desktop_session() as reopened:
            assert reopened == (12345, False)
    with _desktop_session() as restarted:
        assert restarted == (8123, True)


def test_process_death_during_file_commit(data_dir):
    """Force an unclean exit after the second checkpoint update but before COMMIT."""
    import subprocess
    import sys
    from pathlib import Path

    folder = data_dir / "batch-crashtest"
    folder.mkdir()
    for index in range(3):
        (folder / f"{index}.csv").write_text(f"Email\np{index}@example.org\n")
    child = """
import asyncio, os, sys
from pathlib import Path
import config
config.data_dir = lambda: Path(sys.argv[1])
from services import upload_queue

save = upload_queue._save
def crash_at_second(con, batch, previous):
    save(con, batch, previous)
    if batch["files"][1]["status"] == "done":
        os._exit(42)

async def start():
    upload_queue._save = crash_at_second
    queue = upload_queue.UploadQueue()
    folder = config.data_dir() / 'batch-crashtest'
    files = [dict(name=p.name, size=p.stat().st_size, status="queued")
             for p in sorted(folder.glob("*.csv"))]
    queue.append(folder.name, files, 3, config.load())
    await queue.task

asyncio.run(start())
"""
    result = subprocess.run([sys.executable, "-c", child, str(data_dir)],
                            cwd=Path(__file__).resolve().parents[1], timeout=30)
    assert result.returncode == 42
    with TestClient(app) as client:
        pending = client.get("/api/queue").json()
        assert pending["state"] == "paused"
        assert [f["status"] for f in pending["files"]] == ["done", "queued", "queued"]
        assert client.get("/api/contacts").json()["total"] == 1
        client.post(f'/api/queue/{pending["token"]}/resume').raise_for_status()
        assert wait_for(client, "done")["counts"]["new"] == 3
        assert client.get("/api/history").json()["total"] == 3
        assert client.get("/api/staged-contacts").json()["total"] == 3
        assert client.get("/api/contacts").json()["total"] == 3
        assert not folder.exists()
