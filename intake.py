# intake.py — Universal file intake for CRM_Local.
# Upload channel: spool/limits/validation here; the extraction lifecycle
# lives in services/extract.py (shared with the folder scan).
import asyncio
import os
import re
import logging

import config
import db
import llm
from services import staging
from services.extract import process_source
from services.limits import MAX_TOTAL_SIZE

logger = logging.getLogger(__name__)

_SPOOL_RE = re.compile(r"^\d+~\d+~")


def _display_name(path: str) -> str:
    # Spool files arrive as "<pid>~<i>~<original>" — show the original.
    return _SPOOL_RE.sub("", os.path.basename(path))


async def universal_intake(files, chain=None, options=None, *, cfg=None, source_names=None, job=None):
    """Process a batch of mixed-format files through the unified extraction pipeline."""
    chain = chain or []
    options = options or {}
    results = []
    pause = None
    counts = {"new": 0, "duplicate": 0, "merged": 0, "companies": 0, "error": 0, "skipped": 0}
    total_size = 0

    con = db.connect("crm")
    total_contacts = 0
    run_id = None
    try:
        run_id = staging.open_extraction_run(con, files_processed=len(files))
        con.commit()
        for index, uf_path in enumerate(files):
            if job is not None and job["state"] == "cancelling":
                break
            name = source_names[index] if source_names is not None else _display_name(uf_path)
            structured_mail = (cfg or {}).get("mode") == "structured_ai" and name.lower().endswith(".eml")
            if structured_mail:
                pause = llm.provider_pause(chain, cfg.get("reliability"))
                if pause:
                    break
            try:
                # A bare filename is relative to the data directory (a client
                # that has no full path may send one).
                data_dir = os.path.realpath(str(config.data_dir()))
                if not (os.path.sep in uf_path or (os.path.altsep and os.path.altsep in uf_path)):
                    uf_path = os.path.join(data_dir, uf_path)
                if not os.path.exists(uf_path):
                    raise ValueError(f"file not found: {name}")
                size = os.path.getsize(uf_path)
                total_size += size
                if total_size > MAX_TOTAL_SIZE:
                    raise ValueError(f"total upload size exceeds {MAX_TOTAL_SIZE // (1024 * 1024)}MB")

                outcome = await process_source(
                    con, uf_path, chain=chain,
                    extraction_run_id=run_id, source_name=name, cfg=cfg,
                    policy=options.get("policy"), uploaded=source_names is not None)

                if outcome.status == "OK":
                    total_contacts += outcome.staged
                    counts["new"] += outcome.imported - outcome.matched
                    counts["merged"] += outcome.matched
                    counts["companies"] += outcome.companies
                    counts["duplicate"] += outcome.duplicates
                    counts["skipped"] += outcome.skipped
                    results.append({
                        "file": name,
                        "status": "OK",
                        "contacts_found": outcome.contacts_found,
                        "warnings": outcome.warnings,
                        "adapter": outcome.adapter,
                        "imported": outcome.imported,
                        "matched": outcome.matched,
                        "companies": outcome.companies,
                        "skipped": outcome.skipped,
                    })
                else:
                    if structured_mail:
                        pause = llm.provider_pause(chain, cfg.get("reliability"))
                        if pause:
                            break
                    counts["error"] += 1
                    results.append({"file": name, "status": "ERROR", "error": outcome.error})
            except Exception as exc:
                counts["error"] += 1
                results.append({"file": name, "status": "ERROR", "error": str(exc)})
                try:
                    size = os.path.getsize(uf_path) if os.path.exists(uf_path) else 0
                    db.mark_processed(con, uf_path, size,
                                      os.path.getmtime(uf_path) if os.path.exists(uf_path) else 0,
                                      "error", str(exc)[:300])
                except Exception:
                    pass

            finally:
                con.commit()
                if job is not None:
                    job["completed"] = len(results)
                    job["errors"] = counts["error"]
            await asyncio.sleep(0)
        if pause:
            pause["waiting"] = len(files) - len(results)
            if job is not None:
                job["pause"] = pause
        if run_id is not None:
            con.execute("UPDATE extraction_runs SET files_processed=? WHERE id=?", (len(results), run_id))
            staging.close_extraction_run(
                con, run_id, total_contacts,
                status=("cancelled" if job is not None and job["state"] == "cancelling"
                        else "paused" if pause
                        else "completed" if counts["error"] == 0 else "completed_with_errors"))
        con.commit()
    finally:
        con.close()

    # Top-level ok means "request handled"; per-file failures are reported in
    # results[].status == "ERROR" (frontend contract — see tests/test_intake.py).
    if pause:
        for index in range(len(results), len(files)):
            name = source_names[index] if source_names is not None else _display_name(files[index])
            results.append({"file": name, "status": "PAUSED", "error": "Waiting for an available AI provider."})
        return {"ok": True, "results": results, "counts": counts, "pause": pause}
    return {"ok": True, "results": results, "counts": counts}
