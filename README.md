# Workfront Document Uploader

Uploads files downloaded from Airtable into Workfront project document folders.
Standalone; no dependency on the migrator or its database.

```
pip install -r requirements.txt
set WF_API_KEY=...            # env var only, never a CLI arg, never logged
python wf_uploader.py --host https://acme.my.workfront.com --json extract.json ^
  --mapping map.csv --attachments-dir D:\attachments --results results.csv --dry-run
```
Drop `--dry-run` to upload. Options: `--concurrency 1-5` (default 1), `--api-version` (default 15.0),
`--max-attempts` (default 3), `--large-gb` (default 1), `--manual-list`.

## Behaviour
- Mapping CSV: `airtable_record_id,project_id,document_folder_id` (header optional).
- JSON: array (or `{"attachments":[...]}` / JSON lines) of entries with `record_id, attachment_id, filename, bytes/size, sha256, file`. One entry = one attachment.
- Local file = `<attachment_id><extension of filename>` in `--attachments-dir` (falls back to the downloader's `file` value).
- Document name = JSON `filename` verbatim. Always a new document; duplicates allowed; idempotency keys on attachment ID.
- `results.csv` is append-only and fsynced per row; `UPLOADED` attachment IDs are skipped on rerun. Everything else is retried.
- Checks: local size vs JSON `bytes`, local SHA-256 (computed while streaming) vs JSON `sha256` (mismatch = no document created), and Workfront size read-back after create. Read-back mismatch → `UPLOAD_FAILED` + `<results>.manual.csv` (the created `document_id` is in the row; the tool never deletes anything, so clean it up by hand before re-running or you will get a duplicate).
- Files >= `--large-gb` get 2 attempts, then `MANUAL_UPLOAD`. 429/5xx/connection errors back off 2s, 4s, ….
- Streams uploads in 8 MiB chunks, so file size is bounded by Workfront, not memory.
- Dry run makes no network calls and writes no files; exit code 1 if it found problems.

## Still to confirm against the sandbox (1 file)
1. `create_document` payload in `wf_uploader.py` (`POST /document`, `updates` with `name, docObjCode, objID, folderIDs, handle, currentVersion`). Whether `folderIDs` or `folderID` is accepted and whether `currentVersion` is required.
2. Read-back field (`currentVersion:fileSize` vs `docSize`).
3. A real JSON record matches the schema above (PrjDataMigratorTool repo not accessible from this session, so field names come from the spec).

Tests: `pip install pytest && pytest`.
