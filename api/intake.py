"""Multipart intake and folder scans."""
import asyncio
import ntpath
import shutil
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from typing import Literal

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile

import config
import db
import pipeline
from services.approval import approve_ids
from services.staging import PREVIOUS_IMPORTS
from services.upload_queue import EXTENSIONS, UploadQueue
from api import jobs
from intake import universal_intake as _universal_intake
from services.limits import MAX_FILE_COUNT, MAX_TOTAL_SIZE, file_size_limit

router = APIRouter()
ImportPolicy = Literal["automatic", "review_first", "always_stage", "smart_import"]


async def _spool_uploads(files, directory):
    paths, names = [], []
    total = 0
    for index, upload in enumerate(files):
        name = ntpath.basename(upload.filename or "") or f"upload_{index}.bin"
        suffix = Path(name).suffix.lower()
        if suffix not in EXTENSIONS:
            suffix = ".bin"
        path = Path(directory) / f"{index}{suffix}"
        size = 0
        with path.open("wb") as out:
            while chunk := await upload.read(64 * 1024):
                size += len(chunk)
                total += len(chunk)
                if size > file_size_limit(name) or total > MAX_TOTAL_SIZE:
                    raise HTTPException(413, "Upload exceeds the per-file or batch size limit")
                out.write(chunk)
        paths.append(str(path))
        names.append(name)
    return paths, names


@router.post("/intake")
async def universal_intake(
    files: list[UploadFile] = File(None),
    policy: ImportPolicy | None = Form(None),
):
    """Stage uploaded files and keep the existing synchronous result shape."""
    if not files:
        raise HTTPException(400, "No files provided")
    if len(files) > MAX_FILE_COUNT:
        raise HTTPException(400, f"Too many files (max {MAX_FILE_COUNT})")
    if (any((file.size or 0) > file_size_limit(file.filename) for file in files)
            or sum(file.size or 0 for file in files) > MAX_TOTAL_SIZE):
        raise HTTPException(413, "Upload exceeds the per-file or batch size limit")

    cfg = config.load()
    with TemporaryDirectory(prefix="intake-", dir=config.data_dir()) as directory:
        paths, names = await _spool_uploads(files, directory)
        job = jobs.start("intake", len(paths))
        try:
            result = await _universal_intake(
                paths, chain=cfg["chain"], cfg=cfg, source_names=names,
                options={"policy": policy}, job=job,
            )
        finally:
            jobs.finish(job, succeeded=job["completed"] == len(paths))
    return {**result, "job_id": job["job_id"], "state": job["state"]}


def _queue(request):
    state = request.app.state
    if getattr(state, "upload_queue", None) is None:
        state.upload_queue = UploadQueue()
    return state.upload_queue


@router.get("/queue")
async def queue_status(request: Request, page: int = Query(1, ge=1)):
    return _queue(request).snapshot(page)


@router.post("/queue", status_code=202)
async def queue_files(request: Request, files: list[UploadFile] = File(...),
                      token: str = Form(""), offset: int = Form(0, ge=0),
                      total: int = Form(..., ge=1), policy: Literal["automatic"] = Form("automatic")):
    """Accept bounded batches, then run independently of the browser connection."""
    if not 1 <= len(files) <= MAX_FILE_COUNT or offset + len(files) > total:
        raise HTTPException(400, "Invalid upload batch size")
    names = [ntpath.basename(file.filename or "") for file in files]
    if any(Path(name).suffix.lower() not in EXTENSIONS or len(name) > 255 for name in names):
        raise HTTPException(422, "Unsupported file type or filename")
    queue = _queue(request)
    async with queue.lock:
        cfg = config.load()
        if (queue.running or token != (queue.token or "") or offset != queue.received
                or (queue.batches and (queue.batches[0]["total"] != total or
                                       queue.batches[0]["mode"] != cfg["mode"]))):
            raise HTTPException(409, "The upload queue changed. Reconnect before continuing.")
        folder = Path(mkdtemp(prefix="batch-", dir=config.data_dir()))
        try:
            paths, names = await _spool_uploads(files, folder)
            items = [{"name": name, "size": Path(path).stat().st_size, "status": "queued"}
                     for name, path in zip(names, paths)]
            queue.append(folder.name, items, total, cfg)
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        return {"token": queue.token, "received": queue.received}


@router.post("/queue/{token}/resume", status_code=202)
async def resume_queue(request: Request, token: str, index: int | None = Query(None, ge=0)):
    queue = _queue(request)
    async with queue.lock:
        if not queue.token or token != queue.token:
            raise HTTPException(404, "Queue not found")
        if queue.running:
            raise HTTPException(409, "Extraction is already running")
        if index is not None and index >= queue.received:
            raise HTTPException(422, "Unknown file")
        queue.resume(config.load(), index)
        return {"token": queue.token}


@router.delete("/queue/{token}")
async def clear_queue(request: Request, token: str):
    queue = _queue(request)
    async with queue.lock:
        if not queue.token or token != queue.token:
            raise HTTPException(404, "Queue not found")
        if queue.running:
            raise HTTPException(409, "Extraction is still running")
        queue.clear()
        return {"ok": True}


@router.post("/scan")
async def scan(request: Request, policy: ImportPolicy | None = None, background: bool = False):
    if not background:
        return await pipeline.scan(policy=policy)
    task = getattr(request.app.state, "scan_task", None)
    if pipeline.STATE.running or (task and not task.done()):
        raise HTTPException(409, "A folder scan is already running")
    request.app.state.scan_task = asyncio.create_task(pipeline.scan(policy=policy))
    await asyncio.sleep(0)
    return {"ok": True}


@router.get("/scan/progress")
async def scan_progress(page: int = Query(1, ge=1)):
    return pipeline.STATE.progress(page)


@router.post("/intake/previous")
def import_previous():
    """Recover eligible records from past runs only on explicit user action."""
    with closing(db.connect()) as con, con:
        con.execute("BEGIN IMMEDIATE")
        rows = con.execute(f"SELECT id FROM staged_contacts WHERE {PREVIOUS_IMPORTS} ORDER BY id")
        return approve_ids(con, [row[0] for row in rows], automatic=True)
