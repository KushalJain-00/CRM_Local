# DECISIONS

Append-only decision register. Format: ID, date, decision, rationale, decider.

- **D-001 | 2026-11-07 | Master brief is the single source of truth; existing audit docs are hypotheses.**
  Rationale: `docs/LOCAL_PRODUCT_STATUS.md` contains at least one provably false claim (`services/extraction.py`), so all prior status must be re-verified against source before being relied on. Decider: crm-orchestrator.

- **D-002 | 2026-11-07 | PRODUCT.md written by inference from the brief, no interview.**
  Rationale: user explicitly instructed autonomous execution with no permission-asking between phases; impeccable's autonomy directive permits inference after the user directs proceeding. All inferred facts are labeled `[inferred]` in PRODUCT.md. Decider: crm-orchestrator.

- **D-003 | 2026-11-07 | Coordination files at repo root; three of the six boards deferred.**
  Rationale: brief mandates six boards, but empty ceremony files carry no information — INTERFACE_CONTRACTS.md, DEPENDENCIES.md, SKILL_USAGE.md are created when their first real content exists (Phase 1 contracts / packaging assessment / design phase). Decider: crm-orchestrator.

- **D-004 | 2026-11-07 | Round-1 concurrency = 3 read-only investigators.**
  Rationale: brief §14.3 caps concurrency at 2–3 productive specialists on the free-model pool. Decider: crm-orchestrator.

- **D-005 | 2026-11-07 | The two "supplied database diagrams" are not present in this session or the repos (pending image search result).**
  Rationale: must not fabricate schema — spec §3 field tables are treated as the authoritative field source unless diagrams are located. Decider: crm-orchestrator.

## Round-1 open questions resolved (2026-11-07) — all decided by crm-orchestrator from the master brief

- **D-006 | Unified staging model:** new `staged_contacts` table for all 6 formats; `eml_contacts` becomes a read-compat VIEW; all writes redirected in the same release; dual-write forbidden. (resolves parity-Q2, staged-Q1, extraction-Q1)
- **D-007 | Single canonical write path:** ALL direct canonical upserts from `intake.py`/`pipeline.py` are deleted; canonical contacts/companies are written only via staging approval or the Smart Import policy gate (which is programmatic approval). Companies resolve/create at approval time only. (parity-Q6, Q7; extraction-Q4)
- **D-008 | Default import policy:** Review First (brief's safe default). Flip to Smart Import only after Phase 7 proves validation + dedup safeguards. Reversible. (parity-Q5)
- **D-009 | Intake transport:** multipart upload (`python-multipart` approved as dependency); native folder dialogs and folder scan retained; the broken dropzone (bare file names → `os.path.exists` fail) is fixed by this. (parity-Q1)
- **D-010 | Router split:** routes move into an `api/` package (reference pattern); the same change updates `CRM_Local.spec` hiddenimports and the CI test paths; owner = backend engineer. (parity-Q3)
- **D-011 | Settings surface:** `/api/settings` becomes the single config surface; `/api/config` is retired; the confirmed secrets leak (`chain[].api_key` → browser JS, `app.py:106-112`) is fixed by this. (parity-Q4)
- **D-012 | Analytics view:** deleted — its `chart-*` ids violate the brief's no-charts rule; useful textual summaries fold into Dashboard / Reports & Exports. (parity-Q9)
- **D-013 | New dependencies:** approve `reportlab` (PDF export); VCF and ZIP use Python stdlib (`zipfile`) — no JSZip, no CDN. (parity-Q8)
- **D-014 | Undo scope:** soft-delete contacts (`deleted_at`) + merge-audit table with field before-images (enables merge undo); import undo via staging/import history; bulk-change undo where feasible. Decided before staging schema freeze. (parity-Q10)
- **D-015 | Historical push state (47/47 rows with `pushed_to_crm=1`, NULL `crm_contact_id`):** backfill `NOT_IMPORTED` + validation warning; never auto-classify; dedup surfaces them for human review. (staged-Q2)
- **D-016 | Migration train:** `contacts` rebuild (v6) happens NOW with step-0 backup + before/after count verification; `position` backfilled from `designation` (designation kept as read-compat column); `extraction_runs` opened per intake/pipeline batch; intake also writes the `processed_files` ledger (idempotent skip by path/size/mtime; explicit reprocess in Processing History bypasses it). (staged-Q3, Q4, Q7, Q8)
- **D-017 | Raw-row storage:** `staged_contacts.raw_source_data` is the primary raw store (satisfies spec §3.6 "or equivalent"); the import-session header table gains real writers for Import Center / Processing History; the `records` table is dropped after verifying zero readers (currently empty, zero writers). (staged-Q9)
- **D-018 | Legacy "second contact person / extra comms" fields:** no such columns exist in either repo — nothing to migrate. `email_secondary`/`phone_secondary`/fax/whatsapp/landline cover additional comms; documented in the field matrix. (staged-Q6)
- **D-019 | products_misc → companies.product:** per-session mapping (the 25-type mechanism) feeds `companies.product` at approval with company-level local-wins; `products_misc` stays as a preserved contact-level passthrough. (staged-Q5)
- **D-020 | FTS5:** deferred to Phase 5 (global search), as its own migration; tokenizer decided then with a runtime capability check (trigram preferred for phone-substring search). (staged-Q10)
- **D-021 | Contract `contact_indices`:** EML-only (email↔contact linkage). Spreadsheet/PDF linkage uses field evidence `location` + staging `source_row`/`source_sheet` — no JSON contract change. (extraction-Q2)
- **D-022 | `receiver_name`/`receiver_email`:** add real columns to the emails table (spec §3.4 requires them; parser already computes them at `eml_processor.py:64-65`). (extraction-Q3)
- **D-023 | 25-type mapping detection:** server-side. Backend owns detection, the single mapping table, and session-persisted mappings; the UI is confirmatory. The `keyword`→designation conflict is resolved by porting the reference's header synonyms (clear title/designation headers auto-detect as `position`) with user override in the mapping UI. (extraction-Q5, Q6)
- **D-024 | Acceptance scenarios A–G:** saved verbatim to `docs/ACCEPTANCE_SCENARIOS.md`; authoritative for QA and extraction test plans. (extraction-Q7)
- **D-025 | Call-log fixtures:** none exist in either repo. QA creates a synthetic structured-call CSV per spec §3.5/§6-D shape; the extraction gate stays "explicitly structured only"; check the reference repo for fixtures during Phase 3. (extraction-Q8)
- **D-026 | AI Layer-2 budget:** provider-manager `timeout_s` per attempt (default 45s, matching the reference) + a per-batch AI cap + graceful degradation (deterministic Layer-1 results are never blocked by AI failures); exact defaults set in Phase 1. (extraction-Q9)
- **D-027 | phone_secondary multi-value:** canonical stores the FIRST additional number (dialable, dedup-clean); ALL extra numbers are preserved on the linked staged record (evidence + raw_source_data) — documented preservation, not silent truncation. (extraction-Q10)

## Round-2 results absorbed (2026-11-07) — orchestrator decisions

- **D-028 | Security P0 set adopted into Phase 1 scope (next dispatch):** (a) SEC-01 widened — mask/omit `api_key` on ALL FOUR config/settings endpoints (`GET/POST /api/config`, `GET/POST /api/settings`, `app.py:106-112,125,160-172`), not just `/api/config`; (b) SEC-02 — add a server-side `esc()`/DOMPurify-style sanitizer stopgap for `innerHTML` sinks (`app.js:253,268,86,124`) now, CSP in Phase 6; (c) SEC-03 — Origin/Host validation middleware for loopback (blocks cross-site simple POSTs + DNS-rebinding key reads). Also in the same batch: fix `intake.py:78` NameError, tighten `config.json` perms to 0600, enforce intake/scan size caps. SEC-10 (header caps in `services/eml_processor.py`) must be mirrored to CRM_Developer in the same change (byte-identical shared file). Decider: crm-orchestrator, per docs/SECURITY_REVIEW.md.
- **D-029 | Adopt QA's fix-ratchet:** every confirmed-but-unfixed bug (key leak, `intake.py:78`, broken dropzone, undefined `filterContacts`/`exportContacts`) gets an `xfail(strict=True)` test the moment it is triaged, removed on fix — the green suite must stop hiding known defects. Adopted from docs/QA_ACCEPTANCE_PLAN.md (P0-7). Decider: crm-orchestrator.
- **D-030 | Migration train split (modifies D-016 timing):** Phase 1 ships only the ADDITIVE subset — v5c status backfills + warnings, v6 `contacts` rebuild (FK + dedup keys, backup + count verification), new `staged_contacts` + relationship tables + indexes + CHECK enums, `receiver_name`/`receiver_email` columns (D-022). v7 (`eml_contacts` → VIEW) is DEFERRED to Phase 2 and must ship in the same release as the write-path redirection (B's risk #1: DDL alone breaks three write paths). FTS5 (v8) stays Phase 5. Decider: crm-orchestrator.
- **D-031 | Design direction accepted as Phase 6 input:** Swiss-minimal data-dense shell — warm neutrals `#F7F7F5`/`#1C1C1A`, single accent `#2563EB`, semantic status colors (all ≥4.5:1 both themes), self-hosted Inter + IBM Plex Mono, 4/8px spacing, border-first elevation, self-hosted Lucide icons, feedback-only motion, zero third-party requests (docs/DESIGN_RESEARCH.md). Final visual world still gets written to DESIGN.md in Phase 6 (new-work flow). Decider: crm-orchestrator.
- **D-032 | INTERFACE_CONTRACTS open questions Q1–Q8 resolved (contract assumptions ratified):** **Q1** — D-007 governs *import* paths only (intake/pipeline); user-authored CRUD (`POST/PATCH/DELETE /api/contacts` via the UI) is a permitted separate canonical write path, never reachable from file intake. The Phase-3 single-writer static gate checks intake/pipeline, not user CRUD. **Q2** — drop `which` outright in Phase 3; `static/app.js` updated in the same PR (same pattern as every breaking shape change). **Q3** — job registry in-memory + capped `GET /api/jobs`; P1-8 tests written against that. **Q4** — `approve-all-safe` = `review_status=READY AND dedup_status=UNIQUE`; `NOT_CHECKED` is never "safe". **Q5** — `/api/notes`, `/api/tags`, `/api/views`, `/api/follow-ups` are first-class resources; schema frozen by the db owner before Phase 3 routing (Phase 2 window), `call_logs.next_action_date` kept. **Q6** — raw rows live on `staged_contacts.raw_source_data` + `processed_files` per D-017; `records`/`session_data` stay dropped/unrouted, no legacy import-session UI. **Q7** — `GET/POST /api/config` return hard **410**, no compatibility alias, frontend updated in same PR. **Q8** — export stays synchronous with 100k-row cap for v1; promote to the job model only if a measured run exceeds ~5s. Decider: crm-orchestrator, doc: docs/INTERFACE_CONTRACTS.md §7.

## EML import limits (2026-12-08)

- **D-033 | Attachment-heavy mail.** Upload and folder scan accept serialized EML files up to 25 MiB. Headers, MIME framing and inline text retain the 10 MiB limit. The allowance covers ignored attachment payloads. Each upload request accepts up to 50 files and 100 MiB total. The browser batches larger selections.


## Automatic contact imports

- **D-034 | Remove the desktop review step (supersedes D-008).** At the user's request, uploads, scans, watched folders and recipient recovery save validated contacts through the existing approval service. Exact, unambiguous matches fill empty fields only. Preserve source rows, email links, validation warnings and the legacy API. Import eligible previous results only on explicit request. D-007, D-015 and the startup migration gate remain in force.

- **D-035 | Desktop recovery after browser interruptions.** At the user's request, the desktop processes accepted uploads independently of Chrome and displays live file outcomes. Keep bounded batch checkpoints in existing `extraction_runs` rows and commit each result with its CRM writes. Retain unfinished upload copies locally for explicit resume or clearing. Reuse the running desktop server on relaunch. Folder scans resume through the existing file ledger. The D-032 job registry remains in memory. No startup migration or automatic provider replay is required.
