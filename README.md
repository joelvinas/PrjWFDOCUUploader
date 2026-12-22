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
Copy [config.example.json](config.example.json) to `config.json` (git-ignored; it holds secrets). It defines `prod`, `preview`, `sb01` and `sb02`, each with `host` (e.g. `https://mycompany.my.workfront.adobe.com`; preview/sandbox hosts replace `my` with `preview`, `sb01` or `sb02`; each environment has its own API key), `api_version` (default `v21.0`) and `api_key`. Environments that still hold the placeholder values show as "not configured" and can't be used. The file is re-read on every request, so edits apply without restarting the web server. Result files are named `results_<start>_<env>.csv` and the skip-if-`UPLOADED` check only looks at files of the *same environment*, so a sandbox test never blocks the real upload.

## End-of-run review report
Every real run finishes by writing `results_<start>_<env>.review.csv`: one row per attachment *from that batch* that needs a person (`NO_RECORD`, `FILE_MISSING`, `UPLOAD_FAILED`, `DOC_CREATE_FAILED`, `MANUAL_UPLOAD`, `SIZE_CHECK_FAILED`), grouped by status, with an `action` column saying what to do next, plus the record/attachment/project/folder IDs, filename, size, `document_id` (when a document exists) and the error. It is written even when the run is stopped, and is header-only when everything succeeded. The web page shows the count and a download link when the run ends, and the command line prints the path.

## Behaviour
- Mapping CSV: `airtable_record_id,project_id,document_folder_id` (header optional).
- JSON: the downloader's `{tablename}.attachments.json`: header fields (`format, base_id, table_id, captured_at, folder, complete`) then an `attachments` array whose entries carry `record_id, attachment_id, filename, bytes, sha256, file, ...`. One entry = one attachment. If the header says `complete: false` the run warns that the extract may be partial. (A bare array or JSON lines also load.)
- Local file = `<attachment_id><extension of filename>` in `--attachments-dir` (falls back to the downloader's `file` value).
- Document name = JSON `filename` verbatim. Always a new document; duplicates allowed; idempotency keys on attachment ID.
- Every real run (CLI or web) writes `results/results_<batch start YYYYMMDD_HHMMSS>.csv` (append-only, fsynced per row) plus, at the end of the run, `results_<…>.review.csv` (see below). `UPLOADED` attachment IDs in **any** `results_*.csv` in the folder are skipped on later runs; everything else is retried.
- Checks: local size vs JSON `bytes` and local SHA-256 (computed while streaming) vs JSON `sha256` (either mismatch = `UPLOAD_FAILED`, no document created). After create, the Workfront size is read back: a mismatch or unreadable size is **`SIZE_CHECK_FAILED`**, a distinct status meaning *the document exists* but is unverified. It is never deleted, it appears in the review report with its `document_id`, and later runs skip it (`SKIPPED_DONE` with a note) so no duplicate is created.
- Files >= `--large-gb` get 2 attempts, then `MANUAL_UPLOAD`. 429/5xx/connection errors back off 2s, 4s, ….
- Streams uploads in 8 MiB chunks, so file size is bounded by Workfront, not memory.
- Dry run makes no network calls and writes no files; exit code 1 if it found problems.

## Confirmed / assumptions
- Create-document payload (`POST /document`, `updates` with `name, docObjCode, objID, folderIDs, handle, currentVersion`) is accepted as-is; verify on the first sandbox file.
- Size read-back reads `currentVersion:fileSize` (falls back to `docSize`).
- The `folder` header in the extract is not used; the source directory is whatever you give the tool.

Tests: `pip install pytest && pytest`.

## Web front-end
Windows: double-click `start.bat` (or `start.bat 9000` for another port). First run it creates `.venv`, installs requirements and creates `config.json` from the example for you to edit; later runs just start the server and open the browser.
```
python wf_web.py            # http://127.0.0.1:8765 (localhost only; --port, --results-dir, --no-browser)
```
1. **Setup**: source directory path, upload the mapping CSV and Airtable JSON, environment dropdown (from `config.json`; host and version shown, keys never sent to the browser), "Check API key" button, concurrency, dry-run toggle. A real run re-checks the key automatically and refuses to start if it's rejected.
2. **Live monitor**: status counts, per-file upload progress bars, finished rows streamed as they are written, dry-run report. "Stop" lets in-flight files finish and starts no new ones.
3. **Results**: browse any batch's CSV (filter by status) and download it, or its review report, at any time, including while a batch runs.

API keys stay on the server: never in logs, API responses or results files. Submitted inputs are copied to `results/inputs_<batch start>/` for audit. Dry runs write no results file.
