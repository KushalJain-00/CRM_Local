# pipeline.py — folder scan, watcher and run-state for CRM_Local.
# Traversal and reporting live here; the extraction lifecycle lives in
# services/extract.py (shared with the upload intake).
import asyncio
import os
import threading
from collections import deque
from datetime import datetime
from email import policy
from email.parser import BytesHeaderParser

import config
import db
from services.extract import process_source
from services.upload_queue import file_result, progress_page

CRM_EXTS = (".xlsx", ".xls", ".csv", ".pdf", ".txt")
EML_EXTS = (".eml",)
# SEC-07 (D-028): the scan path had no limits at all. shortcut: files deeper
# than MAX_SCAN_DEPTH or beyond MAX_SCAN_FILES are silently skipped — raise
# the caps if a legitimate archive needs more.
MAX_SCAN_DEPTH = 12
MAX_SCAN_FILES = 20_000


class RunState:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.running = False
        self.rows = []
        self.paused = False
        self.error = None
        self.which = ""
        self.started_at: str | None = None
        self.finished_at: str | None = None
        self.log: deque = deque(maxlen=400)
        self.stats = {"files": 0, "new": 0, "merged": 0, "skipped": 0, "companies": 0, "duplicates": 0, "errors": 0}
        self.watch_task: asyncio.Task | None = None

    def say(self, level: str, msg: str) -> None:
        self.log.append({
            "time": datetime.now().strftime("%H:%M:%S"),
            "level": level,
            "msg": msg,
        })

    def progress(self, page=1):
        state = ("running" if self.running else "paused" if self.paused else
                 "done" if self.started_at else "empty")
        return {"state": state, **progress_page(self.rows, page), "total": len(self.rows), "error": self.error,
                "started_at": self.started_at, "stats": dict(self.stats)}

    def snapshot(self) -> dict:
        return {
            "running": self.running,
            "which": self.which,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "stats": dict(self.stats),
            "log": list(self.log),
        }


STATE = RunState()


def _files(directory: str, exts: tuple[str, ...]) -> list[str]:
    if not directory or not os.path.isdir(directory):
        return []
    found = []
    base_depth = directory.rstrip(os.sep).count(os.sep)
    app_data = os.path.realpath(config.data_dir())
    for root, dirs, names in os.walk(directory):
        if os.path.realpath(root) == app_data:
            dirs[:] = [d for d in dirs if not d.startswith(("batch-", "intake-"))]
        depth = root.count(os.sep) - base_depth
        if depth < MAX_SCAN_DEPTH:
            dirs[:] = [d for d in dirs if not d.startswith(".")]
        else:
            dirs[:] = []
        for name in names:
            if name.startswith("~$") or name.startswith("."):
                continue
            if name.lower().endswith(exts):
                if len(found) >= MAX_SCAN_FILES:
                    return found
                found.append(os.path.abspath(os.path.join(root, name)))
    return found


def _eml_sort_key(path: str) -> tuple:
    """Order by the email's own Date header; fall back to mtime then name."""
    try:
        with open(path, "rb") as fh:
            # Status polling only needs the envelope. Never read an entire
            # attachment (or an oversized malformed file) just to sort it.
            prefix = fh.read(65536)
        headers = BytesHeaderParser(policy=policy.default).parsebytes(prefix)
        date = headers.get("Date")
        if date:
            parsed = date.datetime if hasattr(date, "datetime") else None
            if parsed:
                return (0, parsed.timestamp(), path)
    except Exception:
        pass
    try:
        return (1, os.path.getmtime(path), path)
    except OSError:
        return (2, 0.0, path)


def _pending(directory: str, which: str, exts: tuple[str, ...]) -> list[str]:
    """Unprocessed files only, in processing order. Read-only — the ledger is
    written by services/extract.py, never here (status polls hit this)."""
    paths = _files(directory, exts)
    con = db.connect(which)
    try:
        pending = []
        for path in paths:
            try:
                st = os.stat(path)
            except OSError:
                continue
            if not db.is_processed(con, path, st.st_size, st.st_mtime):
                pending.append((path, st))
        if which == "eml":
            pending.sort(key=lambda item: _eml_sort_key(item[0]))
        else:
            pending.sort(key=lambda item: os.path.basename(item[0]).lower())
        return [p for p, _ in pending]
    finally:
        con.close()


def pending_counts() -> dict:
    cfg = config.load()
    return {
        "crm": len(_pending(cfg["crm_dir"], "crm", CRM_EXTS)),
        "eml": len(_pending(cfg["eml_dir"], "eml", EML_EXTS)),
    }


async def scan(which: str = "all", *, policy: str | None = None, watching=False) -> dict:
    """Scan 'crm', 'eml', or 'all'. Idempotent: unchanged files are skipped."""
    if STATE.lock.locked():
        return {"ok": False, "error": "a scan is already running"}
    async with STATE.lock:
        cfg = config.load()
        previous = STATE.progress() if watching else None
        last_rows = STATE.rows
        last_finished = STATE.finished_at
        STATE.running = True
        STATE.rows = []
        STATE.paused = False
        STATE.error = None
        STATE.which = which
        STATE.started_at = datetime.now().isoformat(timespec="seconds")
        STATE.finished_at = None
        STATE.stats = {"files": 0, "new": 0, "merged": 0, "skipped": 0, "companies": 0, "duplicates": 0, "errors": 0}
        STATE.say("info", f"Scan started ({which})")
        targets = ["eml", "crm"] if which == "all" else [which]
        paused = False
        try:
            pending = []
            for silo in targets:
                directory = cfg["eml_dir"] if silo == "eml" else cfg["crm_dir"]
                exts = EML_EXTS if silo == "eml" else CRM_EXTS
                if not directory or not os.path.isdir(directory):
                    STATE.say("warn", f"{silo}: folder not set or missing — skipped")
                    continue
                paths = await asyncio.to_thread(_pending, directory, silo, exts)
                pending.append((silo, paths))
                STATE.rows.extend({"name": os.path.basename(path), "status": "queued"} for path in paths)
            if not pending:
                STATE.error = "No saved folder is available. Check the folders in Settings."
            for silo, paths in pending:
                STATE.say("info", f"{silo}: {len(paths)} new file(s)")
                con = db.connect(silo)
                try:
                    for path in paths:
                        item = STATE.rows[STATE.stats["files"]]
                        item["status"] = "processing"
                        STATE.stats["files"] += 1
                        try:
                            outcome = await process_source(
                                con, path, chain=cfg.get("chain"), cfg=cfg, policy=policy)
                            con.commit()
                            item.update(file_result(outcome))
                            if outcome.status == "OK":
                                STATE.stats["new"] += outcome.imported - outcome.matched
                                STATE.stats["merged"] += outcome.matched
                                STATE.stats["skipped"] += outcome.skipped
                                STATE.stats["companies"] += outcome.companies
                                STATE.stats["duplicates"] += outcome.duplicates
                                summary = f"{outcome.name}: {outcome.imported} imported, {outcome.skipped} skipped"
                                if outcome.warnings:
                                    summary += f" ({len(outcome.warnings)} warning(s))"
                                STATE.say("ok", summary)
                                for w in outcome.warnings[:3]:
                                    STATE.say("warn", f"  {w}")
                            else:
                                STATE.stats["errors"] += 1
                                STATE.say("error", f"{outcome.name}: {outcome.error}")
                                failures = (outcome.error or "").split("; ")
                                if (cfg.get("mode") == "structured_ai" and silo == "eml"
                                        and all(any(reason in failure for reason in
                                                    ("temporarily cooling down", "rate limited", "no provider configured"))
                                                for failure in failures)):
                                    paused = True
                                    item["status"] = "paused"
                                    STATE.say("warn", "AI unavailable. Resume this folder scan after recovery.")
                                    break
                        except Exception as exc:
                            item.update(status="failed", error="Could not process this file")
                            STATE.stats["errors"] += 1
                            STATE.say("error", f"{os.path.basename(path)}: {exc}")
                            try:
                                st = os.stat(path)
                                db.mark_processed(
                                    con, path, st.st_size, st.st_mtime, "error",
                                    str(exc)[:300])
                                con.commit()
                            except Exception:
                                pass
                finally:
                    con.close()
                if paused:
                    break
            if not paused:
                STATE.say("ok", "Scan finished")
        except Exception:
            STATE.error = "Folder scan interrupted. Check the saved folders and run the scan again."
            STATE.say("error", STATE.error)
            paused = True
        finally:
            if previous and not STATE.rows and not STATE.error:
                # An idle watch cycle should not erase the last useful result.
                STATE.rows = last_rows
                STATE.stats = previous["stats"]
                STATE.started_at = previous["started_at"]
                STATE.finished_at = last_finished
                STATE.paused = previous["state"] == "paused"
                STATE.error = previous["error"]
            else:
                STATE.paused = paused
                STATE.finished_at = datetime.now().isoformat(timespec="seconds")
            STATE.running = False
        return {"ok": True, "stats": dict(STATE.stats), "paused": paused}


async def _watch_loop() -> None:
    while True:
        cfg = config.load()
        if not cfg.get("watch"):
            return
        try:
            await scan("all", policy="automatic", watching=True)
        except Exception as exc:
            STATE.say("error", f"watch: {exc}")
        await asyncio.sleep(max(10, int(cfg.get("watch_interval", 30))))


def start_watch() -> None:
    loop = asyncio.get_running_loop()
    if STATE.watch_task is None or STATE.watch_task.done():
        STATE.watch_task = loop.create_task(_watch_loop())


def stop_watch() -> None:
    if STATE.watch_task and not STATE.watch_task.done():
        STATE.watch_task.cancel()
    STATE.watch_task = None


def folder_picker(initial: str = "") -> str:
    """Native folder dialog. Runs in a thread because tkinter blocks."""
    result: dict[str, str] = {}

    def _run():
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            result["path"] = filedialog.askdirectory(initialdir=initial or None) or ""
            root.destroy()
        except Exception as exc:
            result["error"] = str(exc)

    thread = threading.Thread(target=_run)
    thread.start()
    thread.join(timeout=180)
    return result.get("path", "")
