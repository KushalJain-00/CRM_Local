"""Resolve explicitly named employers against the local company directory."""
from collections import defaultdict

from services.keys import company_key, website_key


class CompanyDirectory:
    def __init__(self, conn):
        self.conn = conn
        self.by_name = None

    def resolve(self, name, website=None, *, now):
        if not name or not name.strip():
            return None
        name = name.strip()
        key = company_key(name)
        if self.by_name is None:
            self.by_name = defaultdict(list)
            for row in self.conn.execute("SELECT id, name, website FROM companies WHERE name IS NOT NULL"):
                self.by_name[company_key(row["name"])].append(tuple(row))
        candidates = self.by_name[key]
        site = website_key(website)
        exact = [row for row in candidates if row[1].casefold().strip() == name.casefold()]
        # A legal-suffix variant by itself can describe a different business.
        same_site = [row for row in candidates if site and website_key(row[2]) == site]
        compatible = [row for row in exact if not site or not website_key(row[2])]
        matching = [row for row in exact if row in same_site] or same_site or compatible
        if len(matching) == 1:
            return matching[0][0]
        if matching:
            return None  # Keep the printed name when the existing directory is ambiguous.
        cur = self.conn.execute(
            "INSERT INTO companies (name, website, website_key, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (name, website, site, now, now))
        candidates.append((cur.lastrowid, name, website))
        return cur.lastrowid
