# CRM Local — User Guide

The normal workflow, start to finish.

## 1. Install

Run `CRM_Local-Setup.exe`. If you downloaded the portable `CRM_Local.exe`,
put it anywhere and double-click it. No administrator rights are required
for the per-user install. Accept the desktop shortcut if you want one.

## 2. Launch

The app starts a small local server and opens your default browser at
`http://127.0.0.1:<port>`. Local mode keeps processing on this machine.

Your local database and configuration live in:

- **Windows:** `%APPDATA%\CRM_Local\`
- **Linux/macOS:** `~/.crm_local/`

Keep this folder private. `crm.db` holds contacts and extraction progress.
`config.json` contains settings and provider keys. Temporary `batch-…` folders
hold unfinished uploads. CRM Local removes each copy after a successful
import. **Clear queue** discards remaining copies and keeps saved contacts.

## 3. Optional: configure AI providers

Local extraction works offline. Both AI modes send document rows to your
configured providers. Sender enrichment uses sender details, while full-message
mode sends email headers including Bcc, message text and quoted replies.
Choose **Local only** to keep this data on your computer.

In **Settings → AI providers**:

1. Pick a provider (OpenAI, OpenRouter, Groq, Gemini, Anthropic, DeepSeek,
   Ollama for local models, or a custom OpenAI-compatible endpoint).
2. Paste your API key. Keys are stored on this machine only and are masked
   in every screen and diagnostic.
3. Use **Test** to check it, **Discover models** to list models, or type a
   model name manually.
4. Reorder providers with the arrows — requests try them top to bottom.
   Disabled providers are never called.

Leave the chain empty to run fully offline with local extraction only.

Extraction prompts: **Settings → Prompts** lets you view/edit the two master
prompts (Contact documents and Email/EML). Saving validates the required
output contract; **Reset** restores the built-in default. Edits survive
restarts.

## 4. Import documents and emails

Go to **Extract** and drop files (or use the file picker):

| Format | Notes |
|---|---|
| CSV | Delimiter and encoding auto-detected |
| XLSX / XLS | All sheets, merged cells, multi-row headers |
| PDF | Text and tables; scanned images without OCR text are not supported |
| TXT | Structured lists and contact-shaped blocks |
| EML | Whole email: sender, recipients, signature, body |

Large spreadsheets are processed in bounded chunks; spreadsheet rows keep
their `row N` provenance.

**Extract** shows the current filename, counts for completed, failed and waiting
files, and the results for each file. Open **History** for past attempts.

### If Chrome or CRM Local closes

- Keep Chrome open until the transfer finishes. If it closes earlier, choose
  **Process received files** for any saved batches. Select only missing originals
  for the next upload. If no batch arrived, select the original files again.
- Once extraction starts, CRM Local keeps working while Chrome is closed.
  Launch the desktop app again and open **Extract** to check progress.
- If CRM Local also stopped, choose **Resume extraction**. The interrupted file
  starts again using your current settings. Completed files are skipped.
- Use the retry button beside a failed upload or **Retry failed files** for all
  failures. For a provider pause, wait until the displayed retry time or
  update Settings, then resume.
- For a saved folder, run **Scan saved folders** again. CRM Local skips
  unchanged completed files. Check errors in **History** and correct the
  original file before rescanning.

## 5. Find imported contacts

**Extract** saves valid contacts automatically. After an upload or folder scan,
check the summary.

- **New** counts contacts added to the CRM.
- **Matched** counts records linked to an existing contact. The importer fills
  empty fields and preserves your edits. A repeat import can show zero new
  contacts and several matches.
- **Skipped** includes invalid records and ambiguous matches. Correct the source
  data and upload the file again. **History** keeps a summary for each file.

If you used the old review screen, **Extract → Import previous results** appears
when earlier local records qualify. Confirm once to import them. The app checks
current contacts again and excludes rejected, dismissed and previously saved
records. For older AI-assisted results, reimport the source files.

## 6. Search and manage contacts

**Contacts** lists, searches, sorts and filters your CRM. Select the pencil in a row or **Edit** inside a profile, then choose **Save changes**. Deleting a contact hides it from the list. Companies are matched
by normalized website/domain keys where possible.

For a mailing list, go to **Contacts → Export emails only**. Clear the search
and choose **All contacts** for the entire CRM, or leave a filter in place
to export just the matching contacts across all pages.

`emails.xlsx` has one **Email** column. It includes primary and alternate
addresses and extra aliases from approved email imports. Addresses are
lowercased, sorted and listed once. Blank and invalid entries are skipped.
If there are more than 100,000 unique addresses, narrow the search.

**Customer Profiles** shows people grouped by company.

## 7. Emails, History, Data Quality, Analytics

- **Emails** — every imported EML with subject, date, sender, and how many
  contacts came from it.
- **History** — per-file ledger: status, contacts found, when. Re-importing
  the same file links clear matches to existing contacts.
- **Data Quality** — counts of invalid emails/phones, duplicates, and
  incomplete records, plus the rule catalogue the server enforces.
- **Analytics** — summaries and tables only (no charts, by design).

## 8. Back up and restore

See **docs/BACKUP_AND_RECOVERY.md**. Short version: stop the app, copy
`%APPDATA%\CRM_Local\crm.db` somewhere safe (optionally `config.json` too),
or use the backup instructions in that document for a live-copy backup.
Restore by replacing the file while the app is closed, or with
`db.restore_database(backup, dest)` in a Python session.

## 9. Uninstall

Windows: Settings → Apps → CRM Local → Uninstall. Your data in
`%APPDATA%\CRM_Local\` is **not** deleted by the uninstaller — remove that
folder manually if you want a full wipe.
