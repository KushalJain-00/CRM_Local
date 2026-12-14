"""Live, opt-in corpus check. Sends message text to the providers in the supplied config."""
import argparse
import asyncio
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config
import db
from services.extract import process_source
from services.staging import email_roles
from tools.check_eml_corpus import reference


async def check(files, chain):
    counts = Counter()
    slots = asyncio.Semaphore(3)

    async def one(path):
        async with slots:
            with closing(db.connect()) as con:
                cfg = {"mode": "structured_ai", "reliability": {
                    "attempts": 1, "deadline_s": 100, "timeout_s": 90,
                    "fail_threshold": len(files) + 1}}
                outcome = await process_source(con, str(path), cfg=cfg, chain=chain)
                con.commit()
                counts[outcome.status] += 1
                if outcome.status == "OK":
                    rows = con.execute(
                        "SELECT email, field_evidence FROM staged_contacts WHERE source_email_id = "
                        "(SELECT id FROM eml_emails WHERE file_path=?)", (str(path),)).fetchall()
                    for role, expected in reference(path).items():
                        assert {r["email"] for r in rows if role in email_roles(r["field_evidence"])} == expected
                    counts["staged_rows"] += len(rows)
                    counts["rows_with_ai_fields"] += sum("ai" in json.loads(r["field_evidence"]).get(
                        "field_origin", {}).values() for r in rows)
                else:
                    st = path.stat()
                    assert not db.is_processed(con, str(path), st.st_size, st.st_mtime)
                    message = (outcome.error or "").lower()
                    reason = next((r for r in ("rate limited", "empty text", "invalid or unusable",
                                               "deadline", "timed out", "cooling down") if r in message), "other")
                    counts[reason] += 1
                if (counts["ERROR"] + counts["OK"]) % 5 == 0:
                    print(dict(counts), flush=True)
    await asyncio.gather(*(one(path) for path in files))
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--provider-config", required=True, type=Path)
    args = parser.parse_args()
    files = sorted(p for p in args.folder.resolve().rglob("*") if p.suffix.lower() == ".eml" and p.is_file())
    if not files:
        parser.error("No EML files found")
    chain = json.loads(args.provider_config.read_text())["chain"]
    with tempfile.TemporaryDirectory(prefix="crm-live-eml-") as tmp:
        config.data_dir = lambda: Path(tmp)
        db.init()
        result = asyncio.run(check(files, chain))
    print("Final counts", dict(result))
    sys.exit(bool(result["ERROR"]))
