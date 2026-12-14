"""Verify a local folder against its source mailbox headers without changing the user's CRM."""
import argparse
from collections import Counter
from contextlib import closing
from email import policy
from email.parser import BytesHeaderParser
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config
import db
from app import app
from services.keys import normalize_email
from services.limits import MAX_FILE_COUNT, MAX_TOTAL_SIZE

ROLES = ("From", "To", "Cc", "Bcc")


def reference(path):
    with path.open("rb") as source:
        headers = BytesHeaderParser(policy=policy.default).parse(source)
    return {role: {normalize_email(a.addr_spec) for field in headers.get_all(role, [])
                   for group in field.groups for a in group.addresses if a.domain and a.username}
            for role in ROLES}


def batches(files):
    batch, size = [], 0
    for index, path in enumerate(files):
        length = path.stat().st_size
        if batch and (len(batch) == MAX_FILE_COUNT or size + length > MAX_TOTAL_SIZE):
            yield batch
            batch, size = [], 0
        batch.append((index, path))
        size += length
    if batch:
        yield batch


def verify(files, root, mode):
    expected = [reference(path) for path in files]
    by_path = {str(path): i for i, path in enumerate(files)}
    totals = Counter()
    distinct = set()
    with tempfile.TemporaryDirectory(prefix="crm-eml-check-") as temp, patch.object(config, "data_dir", return_value=Path(temp)):
        config.save({"watch": False, "chain": [], "mode": "local_only", "import_policy": "review_first",
                     "eml_dir": str(root), "crm_dir": ""})
        with TestClient(app) as client:
            if mode == "upload":
                for batch in batches(files):
                    payload = [("files", (f"{i}.eml", path.read_bytes(), "message/rfc822")) for i, path in batch]
                    result = client.post("/api/intake", files=payload)
                    result.raise_for_status()
                    if any(row["status"] != "OK" for row in result.json()["results"]):
                        raise RuntimeError("One or more supplied messages failed multipart intake")
            else:
                response = client.post("/api/scan")
                response.raise_for_status()
                if response.json()["stats"]["errors"]:
                    raise RuntimeError("One or more supplied messages failed folder scanning")
            with closing(db.connect()) as con:
                messages = con.execute("SELECT id, file_name, file_path FROM eml_emails").fetchall()
                if len(messages) != len(files):
                    raise RuntimeError(f"{mode} saved {len(messages)} of {len(files)} messages")
                for msg in messages:
                    index = int(Path(msg["file_name"]).stem) if mode == "upload" else by_path[msg["file_path"]]
                    contacts = client.get(f'/api/emails/{msg["id"]}').json()["related_contacts"]
                    keys = [normalize_email(c["email"]) for c in contacts if c["email"]]
                    if len(set(keys)) != len(keys):
                        raise RuntimeError(f"{mode} produced a repeated mailbox in message {index + 1}")
                    distinct.update(keys)
                    totals["staged"] += len(contacts)
                    for role, source in expected[index].items():
                        found = {normalize_email(c["email"]) for c in contacts if role in c["roles"]}
                        if found != source:
                            raise RuntimeError(f"{mode} mismatch in message {index + 1} ({role}, missing {len(source - found)}, extra {len(found - source)})")
                        totals[role] += len(found)
                    totals["senders_with_company"] += sum(bool(c["company"]) and "From" in c["roles"] for c in contacts)
                ids = [r[0] for r in con.execute("SELECT id FROM staged_contacts")]
                for offset in range(0, len(ids), 250):
                    rows = ids[offset:offset + 250]
                    response = client.post("/api/staged-contacts/approve", json={"staged_ids": rows, "action": "approve"})
                    response.raise_for_status()
                    if response.json()["approved"] != len(rows):
                        raise RuntimeError("Approval count mismatch")
                totals["contacts"] = con.execute("SELECT count(*) FROM contacts").fetchone()[0]
                totals["companies"] = con.execute("SELECT count(*) FROM companies").fetchone()[0]
                missing_links = con.execute(
                    "SELECT count(*) FROM staged_contacts s WHERE s.source_email_id IS NOT NULL AND NOT EXISTS"
                    " (SELECT 1 FROM contact_emails l WHERE l.email_id=s.source_email_id AND l.contact_id=s.crm_contact_id)"
                ).fetchone()[0]
                if missing_links or con.execute("PRAGMA foreign_key_check").fetchone():
                    raise RuntimeError("CRM relationship integrity failed")
    return {"messages": len(files), **totals, "distinct_mailboxes": len(distinct)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    root = parser.parse_args().folder.resolve()
    files = sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() == ".eml")
    if not files:
        parser.error("The folder contains no EML files")
    uploaded = verify(files, root, "upload")
    scanned = verify(files, root, "scan")
    if uploaded != scanned:
        raise RuntimeError("Upload and folder-scan outcomes differ")
    print("Upload and folder scan both passed offline.", dict(uploaded))
