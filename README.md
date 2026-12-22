# Workfront Document Uploader

Uploads files downloaded from Airtable into Workfront project document folders.
Standalone; no dependency on the migrator or its database.

```
pip install -r requirements.txt
copy config.example.json config.json     # then edit: host, api_version, api_key per environment
python wf_uploader.py --env sb01 --json extract.json --mapping map.csv ^
  --attachments-dir D:\attachments --results-dir results --dry-run
```
Drop `--dry-run` to upload (`--env` is then required; the API key is checked first and the run aborts if it is rejected). Options: `--config` (default `config.json`), `--concurrency 1-5` (default 1),
`--max-attempts` (default 3), `--large-gb` (default 1), `--results-dir` (default `results`).

## Configuration (`config.json`)
Copy [config.example.json](config.example.json) to `config.json` (git-ignored; it holds secrets). It defines `prod`, `preview`, `sb01` and `sb02`, each with `host` (e.g. `https://mycompany.my.adobe.com`), `api_version` (default `v21.0`) and `api_key`. Environments that still hold the placeholder values show as "not configured" and can't be used. The file is re-read on every request, so edits apply without restarting the web server. Result files are named `results_<start>_<env>.csv` and the skip-if-`UPLOADED` check only looks at files of the *same environment*, so a sandbox test never blocks the real upload.

## Behaviour
- Mapping CSV: `airtable_record_id,project_id,document_folder_id` (header optional).
- JSON: array (or `{"attachments":[...]}` / JSON lines) of entries with `record_id, attachment_id, filename, bytes/size, sha256, file`. One entry = one attachment.
- Local file = `<attachment_id><extension of filename>` in `--attachments-dir` (falls back to the downloader's `file` value).
- Document name = JSON `filename` verbatim. Always a new document; duplicates allowed; idempotency keys on attachment ID.
- Every real run (CLI or web) writes `results/results_<batch start YYYYMMDD_HHMMSS>.csv` (append-only, fsynced per row) plus a matching `.manual.csv`. `UPLOADED` attachment IDs in **any** `results_*.csv` in the folder are skipped on later runs; everything else is retried.
- Checks: local size vs JSON `bytes`, local SHA-256 (computed while streaming) vs JSON `sha256` (mismatch = no document created), and Workfront size read-back after create. Read-back mismatch → `UPLOAD_FAILED` + `<results>.manual.csv` (the created `document_id` is in the row; the tool never deletes anything, so clean it up by hand before re-running or you will get a duplicate).
- Files >= `--large-gb` get 2 attempts, then `MANUAL_UPLOAD`. 429/5xx/connection errors back off 2s, 4s, ….
- Streams uploads in 8 MiB chunks, so file size is bounded by Workfront, not memory.
- Dry run makes no network calls and writes no files; exit code 1 if it found problems.

## Still to confirm against the sandbox (1 file)
1. `create_document` payload in `wf_uploader.py` (`POST /document`, `updates` with `name, docObjCode, objID, folderIDs, handle, currentVersion`). Whether `folderIDs` or `folderID` is accepted and whether `currentVersion` is required.
2. Read-back field (`currentVersion:fileSize` vs `docSize`).
3. A real JSON record matches the schema above (PrjDataMigratorTool repo not accessible from this session, so field names come from the spec).

Tests: `pip install pytest && pytest`.

## Web front-end
```
python wf_web.py            # http://127.0.0.1:8765 (localhost only; --port, --results-dir, --no-browser)
```
1. **Setup**: source directory path, upload the mapping CSV and Airtable JSON, environment dropdown (from `config.json`; host and version shown, keys never sent to the browser), "Check API key" button, concurrency, dry-run toggle. A real run re-checks the key automatically and refuses to start if it's rejected.
2. **Live monitor**: status counts, per-file upload progress bars, finished rows streamed as they are written, dry-run report. "Stop" lets in-flight files finish and starts no new ones.
3. **Results**: browse any batch's CSV (filter by status) and download it, or its manual-upload list, at any time, including while a batch runs.

API keys stay on the server: never in logs, API responses or results files. Submitted inputs are copied to `results/inputs_<batch start>/` for audit. Dry runs write no results file.
