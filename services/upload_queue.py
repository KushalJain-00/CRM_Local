"""One resumable desktop upload queue. Each existing extraction_runs row
holds at most one multipart batch. Checkpoints and CRM writes commit together.
Only unfinished source bytes need to survive outside SQLite.
"""
import asyncio
import json
import logging
import re
from contextlib import closing, suppress
from pathlib import Path
from uuid import uuid4

import config
import db
import llm
from services import staging
from services.extract import process_source

log = logging.getLogger(__name__)
ACTIVE = "desktop_queue"
EXTENSIONS = {".xlsx", ".xls", ".csv", ".pdf", ".txt", ".eml"}


def _source(batch, index):
    # Never use a client filename or a supplied path to locate or delete bytes.
    if not re.fullmatch(r"batch-[a-z0-9_]+", batch["folder"]):
        raise ValueError("Invalid upload batch")
    folder = config.data_dir() / batch["folder"]
    suffix = Path(batch["files"][index]["name"]).suffix.lower()
    if folder.is_symlink() or suffix not in EXTENSIONS:
        raise ValueError("Invalid upload source")
    return folder / f"{index}{suffix}"


def _discard(batch, index):
    path = _source(batch, index)
    path.unlink(missing_ok=True)
    with suppress(OSError):
        path.parent.rmdir()  # only when empty


def _save(con, batch, previous):
    # A second desktop process might have resumed the same queue. If the
    # checkpoint moved, roll back this whole file rather than replaying it.
    files = batch["files"]
    cursor = con.execute(
        "UPDATE extraction_runs SET config_snapshot=?, files_processed=?, contacts_found=?"
        " WHERE id=? AND status=? AND config_snapshot=?",
        (json.dumps(batch), sum(f["status"] in ("done", "failed") for f in files),
         sum(f.get("found", 0) for f in files), batch["id"], ACTIVE, json.dumps(previous)))
    if cursor.rowcount != 1:
        raise RuntimeError("Another CRM session changed this queue")


def file_result(outcome):
    if outcome.status != "OK":
        message = (outcome.error or "Extraction failed").replace(outcome.path, outcome.name)
        return {"status": "failed", "error": message[:300]}
    return {"status": "done", "found": outcome.contacts_found,
            "new": outcome.imported - outcome.matched, "merged": outcome.matched,
            "companies": outcome.companies, "skipped": outcome.skipped,
            "warnings": [str(w)[:300] for w in outcome.warnings[:8]]}


def progress_page(files, page):
    """Keep polling payloads small, with totals for the entire queue."""
    page = min(page, max(1, (len(files) + 29) // 30))
    first = (page - 1) * 30
    counts = dict(new=0, merged=0, companies=0, skipped=0)
    completed = failed = size = 0
    current = None
    for item in files:
        size += item.get("size", 0)
        if item["status"] == "processing":
            current = item["name"]
        elif item["status"] == "failed":
            failed += 1
        elif item["status"] == "done":
            completed += 1
            for key in counts:
                counts[key] += item[key]
    return {"files": files[first:first + 30], "page": page, "received": len(files),
            "completed": completed, "failed": failed, "current": current, "counts": counts, "bytes": size}


class UploadQueue:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.task = None
        self.current = None
        self.pause = None
        self.error = None
        self.batches = []
        with closing(db.connect()) as con:
            for row in con.execute(
                    "SELECT id,config_snapshot FROM extraction_runs WHERE status=? ORDER BY id", (ACTIVE,)):
                batch = json.loads(row["config_snapshot"])
                batch["id"] = row["id"]
                self.batches.append(batch)
                for i, item in enumerate(batch["files"]):
                    if item["status"] == "done":
                        # A crash can occur after commit but before unlink.
                        with suppress(OSError):
                            _discard(batch, i)

    @property
    def token(self):
        return self.batches[0]["token"] if self.batches else None

    @property
    def running(self):
        return self.task is not None and not self.task.done()

    @property
    def received(self):
        return sum(len(b["files"]) for b in self.batches)

    def snapshot(self, page=1):
        if not self.batches:
            return {"state": "empty", "files": []}
        files = [item for batch in self.batches for item in batch["files"]]
        if self.current is not None:
            files[self.current] = dict(files[self.current], status="processing")
        total = self.batches[0]["total"]
        if self.running:
            state = "running"
        elif len(files) < total:
            state = "uploading"
        elif self.pause or self.error or any(f["status"] == "queued" for f in files):
            state = "paused"
        else:
            state = "done"
        return {"token": self.token, "state": state, "total": total,
                "mode": self.batches[0]["mode"], "pause": self.pause, "error": self.error,
                **progress_page(files, page)}

    def append(self, folder, files, total, cfg):
        batch = {"token": self.token or uuid4().hex, "folder": folder, "total": total,
                 "mode": cfg["mode"], "files": files}
        with closing(db.connect()) as con, con:
            batch["id"] = staging.open_extraction_run(con)
            con.execute("UPDATE extraction_runs SET status=?, config_snapshot=? WHERE id=?",
                        (ACTIVE, json.dumps(batch), batch["id"]))
        self.batches.append(batch)
        if self.received == total:
            self.start(cfg)

    def resume(self, cfg, retry_index=None):
        # A disconnected browser may have delivered only some multipart batches.
        with closing(db.connect()) as con, con:
            first = dict(self.batches[0], total=self.received, mode=cfg["mode"])
            _save(con, first, self.batches[0])
        self.batches[0].update(first)
        self.start(cfg, retry_index)

    def start(self, cfg, retry_index=None):
        self.error = self.pause = None
        self.task = asyncio.create_task(self._run(cfg, retry_index))

    async def _run(self, cfg, retry_index):
        try:
            offset = 0
            with closing(db.connect()) as con:
                for batch in self.batches:
                    for i, item in enumerate(batch["files"]):
                        index = offset + i
                        if item["status"] == "done" or (retry_index is not None and index != retry_index):
                            continue
                        self.current = index
                        path = _source(batch, i)
                        mail_ai = cfg["mode"] == "structured_ai" and path.suffix == ".eml"
                        if mail_ai:
                            self.pause = llm.provider_pause(cfg["chain"], cfg.get("reliability"))
                            if self.pause:
                                return
                        # BEGIN is deferred. No write lock is held across parsing or network calls.
                        con.execute("BEGIN")
                        if path.is_symlink() or not path.is_file() or path.stat().st_size != item["size"]:
                            result = {"status": "failed", "error": "Source unavailable. Select the file again."}
                        else:
                            outcome = await process_source(
                                con, str(path), source_name=item["name"], uploaded=True,
                                chain=cfg["chain"], cfg=cfg, policy="automatic", extraction_run_id=batch["id"])
                            if mail_ai and outcome.status != "OK":
                                self.pause = llm.provider_pause(cfg["chain"], cfg.get("reliability"))
                                if self.pause:
                                    con.commit()
                                    return
                            result = file_result(outcome)
                        updated = {**batch, "files": list(batch["files"])}
                        updated["files"][i] = {"name": item["name"], "size": item["size"], **result}
                        _save(con, updated, batch)
                        con.commit()
                        batch.update(updated)
                        self.current = None
                        if result["status"] == "done":
                            with suppress(OSError):
                                _discard(batch, i)
                        await asyncio.sleep(0)
                    offset += len(batch["files"])
        except Exception:
            log.exception("Desktop upload paused")
            self.error = "Extraction interrupted. Check local storage and resume."
        finally:
            self.current = None

    def clear(self):
        for batch in self.batches:
            for index in range(len(batch["files"])):
                _discard(batch, index)
        with closing(db.connect()) as con, con:
            for batch in self.batches:
                files = batch["files"]
                status = "completed" if all(f["status"] == "done" for f in files) else "cancelled"
                con.execute("UPDATE extraction_runs SET status=?,completed_at=?,config_snapshot=NULL WHERE id=?",
                            (status, db.now_iso(), batch["id"]))
        self.batches.clear()
        self.pause = self.error = None

    async def stop(self):
        if self.running:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
