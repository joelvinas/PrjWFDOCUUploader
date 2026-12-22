#!/usr/bin/env python3
"""Workfront document uploader.

Uploads files downloaded from Airtable (named <attachment_id><ext> in one flat
folder) into Workfront document folders, driven by a 3-column mapping CSV.
See README.md for the full contract.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

import requests

log = logging.getLogger("wf_uploader")

RESULT_FIELDS = [
    "timestamp", "airtable_record_id", "attachment_id", "project_id",
    "document_folder_id", "filename", "local_size_bytes", "local_sha256",
    "document_id", "status", "error",
]
REVIEW_FIELDS = ["airtable_record_id", "attachment_id", "project_id", "document_folder_id",
                 "filename", "local_size_bytes", "document_id", "status", "action", "error",
                 "timestamp"]
# Statuses that need a person, and what to do about each. Written at the end of every run.
ATTENTION = {
    "NO_RECORD": "Record not in the extract: check the mapping CSV / re-export the table, then rerun.",
    "FILE_MISSING": "Local file not found: re-download it into the source folder, then rerun.",
    "UPLOAD_FAILED": "Fix the cause in 'error', then rerun (it is retried automatically).",
    "DOC_CREATE_FAILED": "Fix the cause in 'error' (e.g. blank/invalid project or folder ID), then rerun.",
    "MANUAL_UPLOAD": "Large file failed twice: upload it by hand in Workfront (folder ID above), do not rerun.",
    "SIZE_CHECK_FAILED": "Document exists in Workfront (document_id) but its size is unverified: "
                         "compare it to local_size_bytes, replace by hand if wrong. Reruns skip it.",
}

UPLOADED = "UPLOADED"
SKIPPED_DONE = "SKIPPED_DONE"
FILE_MISSING = "FILE_MISSING"
NO_RECORD = "NO_RECORD"
UPLOAD_FAILED = "UPLOAD_FAILED"
SIZE_CHECK_FAILED = "SIZE_CHECK_FAILED"  # document WAS created; read-back size differs/unreadable
DOC_CREATE_FAILED = "DOC_CREATE_FAILED"
MANUAL_UPLOAD = "MANUAL_UPLOAD"

CHUNK = 8 * 1024 * 1024
TRANSIENT = {429, 500, 502, 503, 504}


# --------------------------------------------------------------------------- config
@dataclass
class Config:
    host: str
    api_version: str
    api_key: str
    json_path: Path
    mapping_path: Path
    attachments_dir: Path
    results_path: Path
    review_path: Path  # end-of-run 'needs attention' report
    dry_run: bool = False
    concurrency: int = 1
    max_attempts: int = 3
    large_bytes: int = 1 * 1024**3  # files >= this get only 2 attempts, then MANUAL_UPLOAD
    backoff_base: float = 2.0
    timeout: tuple = (30, 3600)
    done_paths: list = field(default_factory=list)  # result files consulted for UPLOADED IDs
    environment: str = ""
    on_event: object = None   # callable(dict) for live monitoring (row / start / progress)
    stop: object = None       # threading.Event; set to stop after in-flight files

    def emit(self, **ev):
        if self.on_event:
            self.on_event(ev)

    @property
    def base(self) -> str:
        return f"{self.host.rstrip('/')}/attask/api/v{self.api_version.lstrip('v')}"


class RedactFilter(logging.Filter):
    def __init__(self, secret: str):
        super().__init__()
        self.secret = secret

    def filter(self, record: logging.LogRecord) -> bool:
        if self.secret:
            record.msg = str(record.getMessage()).replace(self.secret, "***")
            record.args = ()
        return True


def scrub(text: object, secret: str) -> str:
    s = str(text)
    return s.replace(secret, "***") if secret else s


# --------------------------------------------------------------------------- environments
ENV_NAME = re.compile(r"^[A-Za-z0-9-]+$")
PLACEHOLDER_KEY = re.compile(r"^\s*$|YOUR|CHANGE|<.*>", re.I)


@dataclass
class Environment:
    name: str
    host: str
    api_version: str
    api_key: str

    @property
    def configured(self) -> bool:
        return bool(self.host and self.api_key and not PLACEHOLDER_KEY.search(self.api_key)
                    and "mycompany" not in self.host)


def load_environments(path: Path) -> dict[str, Environment]:
    """Read config.json: {"environments": {"prod": {"host", "api_version", "api_key"}, ...}}."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise ValueError(f"{path} not found; copy config.example.json to config.json and edit it")
    except json.JSONDecodeError as e:
        raise ValueError(f"{path} is not valid JSON: {e}")
    envs = {}
    for name, e in (data.get("environments") or {}).items():
        if not ENV_NAME.match(name):
            raise ValueError(f"environment name {name!r}: use letters, digits and '-' only")
        envs[name] = Environment(name, str(e.get("host", "")).strip().rstrip("/"),
                                 str(e.get("api_version") or "v21.0").strip(),
                                 str(e.get("api_key", "")).strip())
    if not envs:
        raise ValueError(f"{path} defines no environments")
    return envs


# --------------------------------------------------------------------------- inputs
@dataclass
class Attachment:
    record_id: str
    attachment_id: str
    filename: str
    file: str = ""        # on-disk name recorded by the downloader, if any
    size: int | None = None
    sha256: str = ""


def _iter_json_entries(path: Path) -> Iterator[dict]:
    """Accept a JSON array, {"attachments"|"records"|"items": [...]}, or JSON lines."""
    text = path.read_text(encoding="utf-8-sig")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        for line in text.splitlines():
            if line.strip():
                yield json.loads(line)
        return
    if isinstance(data, dict):
        for key in ("attachments", "records", "items", "data"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            data = [data]
    for e in data:
        yield e


def read_header(path: Path) -> dict:
    """Extract-level fields (format, base_id, table_id, captured_at, folder, complete, ...)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError:
        return {}
    return {k: v for k, v in data.items() if k != "attachments"} if isinstance(data, dict) else {}


def load_index(path: Path) -> dict[str, list[Attachment]]:
    """record_id -> attachments. One JSON entry == one attachment."""
    index: dict[str, list[Attachment]] = {}
    for e in _iter_json_entries(path):
        rid, aid = e.get("record_id"), e.get("attachment_id")
        if not rid or not aid:
            continue
        size = e.get("bytes", e.get("size"))
        index.setdefault(rid, []).append(Attachment(
            record_id=rid, attachment_id=aid, filename=e.get("filename") or "",
            file=e.get("file") or "", sha256=(e.get("sha256") or "").lower(),
            size=int(size) if isinstance(size, (int, float)) or str(size).isdigit() else None,
        ))
    return index


def load_mapping(path: Path) -> list[tuple[str, str, str]]:
    rows = []
    with path.open(newline="", encoding="utf-8-sig") as f:
        for i, r in enumerate(csv.reader(f)):
            if not r or not any(c.strip() for c in r):
                continue
            r = [c.strip() for c in r] + ["", "", ""]
            if i == 0 and r[0].lower() == "airtable_record_id":
                continue  # header
            rows.append((r[0], r[1], r[2]))
    return rows


def local_path(cfg: Config, att: Attachment) -> Path | None:
    """<attachment_id><ext of original filename>; fall back to the downloader's `file`."""
    ext = Path(att.filename).suffix
    candidates = [att.attachment_id + ext]
    if att.file:
        candidates.append(Path(att.file).name)
    for name in candidates:
        p = cfg.attachments_dir / name
        if p.is_file():
            return p
    return None


# --------------------------------------------------------------------------- results log
class ResultsLog:
    """Append-only CSV, flushed + fsynced after each row."""

    def __init__(self, path: Path, fields: list[str], listener=None):
        self.path, self.fields, self.listener = path, fields, listener
        self.lock = threading.Lock()
        new = not path.exists() or path.stat().st_size == 0
        self.f = path.open("a", newline="", encoding="utf-8")
        self.w = csv.DictWriter(self.f, fieldnames=fields)
        if new:
            self.w.writeheader()
            self._sync()

    def _sync(self):
        self.f.flush()
        os.fsync(self.f.fileno())

    def append(self, **row):
        row.setdefault("timestamp", datetime.now(timezone.utc).isoformat(timespec="seconds"))
        with self.lock:
            self.w.writerow({k: row.get(k, "") for k in self.fields})
            self._sync()
        if self.listener:
            self.listener(dict(row, type="row"))

    def close(self):
        self.f.close()


def batch_paths(results_dir: Path, start: datetime | None = None, env: str = "") -> tuple[Path, Path]:
    """results_<batch start>_<env>.csv and its end-of-run review report (.review.csv)."""
    stamp = (start or datetime.now()).strftime("%Y%m%d_%H%M%S") + (f"_{env}" if env else "")
    return results_dir / f"results_{stamp}.csv", results_dir / f"results_{stamp}.review.csv"


def result_files(results_dir: Path, env: str = "") -> list[Path]:
    """Results CSVs of one environment (oldest first), excluding review reports.

    Scoped per environment so an UPLOADED in a sandbox never suppresses the real upload to prod.
    """
    suffix = f"_{env}.csv" if env else ".csv"
    return sorted(p for p in results_dir.glob("results_*.csv")
                  if p.name.endswith(suffix) and not p.name.endswith(".review.csv"))


DONE_STATUSES = {UPLOADED, SIZE_CHECK_FAILED}  # a Workfront document exists for these


def load_done(paths) -> dict[str, str]:
    """attachment_id -> status for every attachment that already has a Workfront document.

    SIZE_CHECK_FAILED counts: the document exists (never deleted by this tool), so retrying
    would create a duplicate. It is also in the end-of-run review report.
    """
    if isinstance(paths, (str, Path)):
        paths = [paths]
    done: dict[str, str] = {}
    for path in paths:
        path = Path(path)
        if not path.exists():
            continue
        with path.open(newline="", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                if r.get("status") in DONE_STATUSES and r.get("attachment_id"):
                    if done.get(r["attachment_id"]) != UPLOADED:
                        done[r["attachment_id"]] = r["status"]
    return done


# --------------------------------------------------------------------------- Workfront client
class WFError(Exception):
    def __init__(self, msg: str, transient: bool = False):
        super().__init__(msg)
        self.transient = transient


class _HashingFile:
    """File-like that hashes bytes as requests streams them."""

    def __init__(self, path: Path, progress=None):
        self.f = path.open("rb")
        self.h = hashlib.sha256()
        self.progress, self.sent = progress, 0

    def read(self, n=-1):
        b = self.f.read(CHUNK if n is None or n < 0 else n)
        self.h.update(b)
        self.sent += len(b)
        if self.progress and b:
            self.progress(self.sent)
        return b

    def close(self):
        self.f.close()


class WorkfrontClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.s = requests.Session()
        self.s.headers["apiKey"] = cfg.api_key

    def _check(self, r: requests.Response) -> dict:
        if r.status_code in TRANSIENT:
            raise WFError(f"HTTP {r.status_code}", transient=True)
        try:
            body = r.json()
        except ValueError:
            raise WFError(f"HTTP {r.status_code}: non-JSON response")
        if r.status_code >= 400 or (isinstance(body, dict) and "error" in body):
            msg = (body.get("error") or {}).get("message", "") if isinstance(body, dict) else ""
            raise WFError(f"HTTP {r.status_code}: {msg}"[:500])
        return body

    def check_key(self) -> str:
        """Cheap authenticated read; raises WFError with a plain-English reason."""
        try:
            r = self.s.get(f"{self.cfg.base}/user/search?ID=$$USER.ID&fields=ID",
                           timeout=(10, 20))
        except requests.RequestException as e:
            raise WFError(f"cannot reach {self.cfg.host}: {type(e).__name__}")
        if r.status_code in (401, 403):
            raise WFError(f"API key rejected by {self.cfg.host} (HTTP {r.status_code})")
        try:
            body = r.json()
        except ValueError:
            raise WFError(f"{self.cfg.host} did not return API JSON (HTTP {r.status_code}); "
                          "check host and API version")
        if r.status_code >= 400 or "error" in body:
            msg = (body.get("error") or {}).get("message", f"HTTP {r.status_code}")
            raise WFError(f"API key check failed: {msg}"[:300])
        rows = body.get("data") or []
        if not rows or not rows[0].get("ID"):
            raise WFError("API key check returned no user; the key may not be valid")
        return f"user {rows[0]['ID']}"

    def upload(self, path: Path, filename: str, progress=None) -> tuple[str, str]:
        """Stream the file as multipart/form-data. Returns (handle, sha256 of bytes sent)."""
        size = path.stat().st_size
        boundary = uuid.uuid4().hex
        safe = filename.replace('"', "%22").replace("\r", "").replace("\n", "")
        head = (f'--{boundary}\r\nContent-Disposition: form-data; name="uploadedFile"; '
                f'filename="{safe}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode("utf-8")
        tail = f"\r\n--{boundary}--\r\n".encode()
        hf = _HashingFile(path, progress)

        def body():
            yield head
            while chunk := hf.read(CHUNK):
                yield chunk
            yield tail

        try:
            try:
                r = self.s.post(
                    f"{self.cfg.base}/upload", data=body(), timeout=self.cfg.timeout,
                    headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                             "Content-Length": str(len(head) + size + len(tail))})
            except requests.RequestException as e:
                raise WFError(f"{type(e).__name__}: {e}", transient=True)
            data = self._check(r).get("data") or {}
            handle = data.get("handle")
            if not handle:
                raise WFError("upload response had no handle")
            return handle, hf.h.hexdigest()
        finally:
            hf.close()

    def create_document(self, name: str, handle: str, project_id: str, folder_id: str) -> str:
        # TO CONFIRM against sandbox (see README): payload shape for POST /document.
        payload = {
            "name": name,
            "docObjCode": "PROJ",
            "objID": project_id,
            "folderIDs": [folder_id],
            "handle": handle,
            "currentVersion": {"version": "v1.0", "fileName": name},
        }
        try:
            r = self.s.post(f"{self.cfg.base}/document", json={"updates": payload},
                            timeout=self.cfg.timeout)
        except requests.RequestException as e:
            raise WFError(f"{type(e).__name__}: {e}", transient=True)
        doc_id = (self._check(r).get("data") or {}).get("ID")
        if not doc_id:
            raise WFError("create response had no document ID")
        return doc_id

    def document_size(self, doc_id: str) -> int:
        try:
            r = self.s.get(f"{self.cfg.base}/document/{doc_id}",
                           params={"fields": "currentVersion:fileSize,docSize"},
                           timeout=self.cfg.timeout)
        except requests.RequestException as e:
            raise WFError(f"{type(e).__name__}: {e}", transient=True)
        d = self._check(r).get("data") or {}
        size = (d.get("currentVersion") or {}).get("fileSize", d.get("docSize"))
        if size is None:
            raise WFError("read-back returned no size")
        return int(size)


def with_retry(cfg: Config, attempts: int, fn):
    for n in range(1, attempts + 1):
        try:
            return fn()
        except WFError as e:
            if not e.transient or n == attempts:
                raise
            delay = cfg.backoff_base ** n
            log.warning("transient error (%s); retry %d/%d in %.0fs", e, n, attempts - 1, delay)
            time.sleep(delay)


# --------------------------------------------------------------------------- processing
@dataclass
class Job:
    att: Attachment
    project_id: str
    folder_id: str


def process(cfg: Config, client: WorkfrontClient, results: ResultsLog,
            job: Job, path: Path) -> str:
    att = job.att
    size = path.stat().st_size
    base = dict(airtable_record_id=att.record_id, attachment_id=att.attachment_id,
                project_id=job.project_id, document_folder_id=job.folder_id,
                filename=att.filename, local_size_bytes=size)
    large = size >= cfg.large_bytes
    attempts = 2 if large else cfg.max_attempts
    sk = cfg.api_key
    cfg.emit(type="start", attachment_id=att.attachment_id, filename=att.filename,
             size=size, project_id=job.project_id, document_folder_id=job.folder_id)
    last = [0.0]

    def progress(sent):
        now = time.monotonic()
        if now - last[0] > 0.5 or sent >= size:
            last[0] = now
            cfg.emit(type="progress", attachment_id=att.attachment_id, sent=sent, size=size)

    def fail(status, err, sha="", doc_id=""):
        err = scrub(err, sk)
        if large and status in (UPLOAD_FAILED, DOC_CREATE_FAILED):
            status = MANUAL_UPLOAD
        results.append(**base, local_sha256=sha, document_id=doc_id, status=status, error=err)
        log.error("%s %s (%s): %s", status, att.attachment_id, att.filename, err)
        return status

    if att.size is not None and att.size != size:
        return fail(UPLOAD_FAILED, f"local size {size} != JSON bytes {att.size}")

    try:
        handle, sha = with_retry(cfg, attempts, lambda: client.upload(path, att.filename, progress))
    except WFError as e:
        return fail(UPLOAD_FAILED, e)
    if att.sha256 and att.sha256 != sha:
        return fail(UPLOAD_FAILED, "local sha256 differs from JSON sha256; document not created", sha)

    try:
        doc_id = with_retry(cfg, attempts, lambda: client.create_document(
            att.filename, handle, job.project_id, job.folder_id))
    except WFError as e:
        return fail(DOC_CREATE_FAILED, e, sha)

    try:
        remote = with_retry(cfg, attempts, lambda: client.document_size(doc_id))
    except WFError as e:
        return fail(SIZE_CHECK_FAILED, f"document {doc_id} created but size read-back failed: {e}",
                    sha, doc_id)
    if remote != size:
        return fail(SIZE_CHECK_FAILED,
                    f"document {doc_id} created but Workfront size {remote} != local {size}",
                    sha, doc_id)

    results.append(**base, local_sha256=sha, document_id=doc_id, status=UPLOADED, error="")
    log.info("UPLOADED %s -> doc %s", att.attachment_id, doc_id)
    return UPLOADED


def dry_run(cfg: Config, rows, index, done, print=print) -> int:
    tot_att = tot_present = tot_bytes = 0
    blanks, missing, no_rec = [], [], []
    for n, (rid, pid, fid) in enumerate(rows, 2):
        if not pid or not fid:
            blanks.append((n, rid, pid, fid))
        atts = index.get(rid)
        if atts is None:
            no_rec.append(rid)
            print(f"row {n}: {rid}: record NOT FOUND")
            continue
        present = b = 0
        for a in atts:
            p = local_path(cfg, a)
            if p:
                present += 1
                b += p.stat().st_size
            else:
                missing.append((rid, a.attachment_id, a.filename))
        tot_att += len(atts); tot_present += present; tot_bytes += b
        print(f"row {n}: {rid}: found, {len(atts)} attachment(s), {present} present locally, "
              f"{b:,} bytes, {sum(a.attachment_id in done for a in atts)} already UPLOADED")
    print(f"\nCSV rows: {len(rows)}  records not found: {len(no_rec)}")
    print(f"Attachments: {tot_att}  present locally: {tot_present}  total bytes: {tot_bytes:,} "
          f"({tot_bytes / 1024**3:.2f} GiB)")
    print(f"Rows with blank project/folder ID: {len(blanks)}")
    for n, rid, pid, fid in blanks:
        print(f"  row {n}: {rid} project_id={pid!r} folder_id={fid!r}")
    print(f"Attachments with no local file: {len(missing)}")
    for rid, aid, fn in missing:
        print(f"  {rid} {aid} {fn}")
    return 1 if (blanks or missing or no_rec) else 0


def write_review_report(cfg: Config) -> int:
    """End-of-run CSV of every attachment from THIS batch that needs a person. Returns row count."""
    rows = []
    if cfg.results_path.exists():
        with cfg.results_path.open(newline="", encoding="utf-8-sig") as f:
            rows = [r for r in csv.DictReader(f) if r["status"] in ATTENTION]
    rows.sort(key=lambda r: (list(ATTENTION).index(r["status"]), r["airtable_record_id"]))
    with cfg.review_path.open("w", newline="", encoding="utf-8") as f:
        wr = csv.DictWriter(f, fieldnames=REVIEW_FIELDS, extrasaction="ignore")
        wr.writeheader()
        for r in rows:
            wr.writerow(dict(r, action=ATTENTION[r["status"]]))
    cfg.emit(type="report", file=cfg.review_path.name, count=len(rows))
    return len(rows)


def run(cfg: Config, out=print) -> int:
    index = load_index(cfg.json_path)
    rows = load_mapping(cfg.mapping_path)
    done = load_done(cfg.done_paths or [cfg.results_path])
    log.info("%d mapping row(s), %d record(s) in JSON, %d attachment(s) already have documents",
             len(rows), len(index), len(done))
    hdr = read_header(cfg.json_path)
    if hdr.get("complete") is False:
        out("WARNING: extract header says complete=false; the download may be partial "
            f"(captured_at={hdr.get('captured_at')}). Records may be missing.")
    if cfg.dry_run:
        return dry_run(cfg, rows, index, done, out)

    results = ResultsLog(cfg.results_path, RESULT_FIELDS, cfg.on_event)
    client = WorkfrontClient(cfg)
    jobs: list[tuple[Job, Path]] = []
    seen: set[str] = set()
    counts: dict[str, int] = {}

    def tally(s):
        counts[s] = counts.get(s, 0) + 1

    for rid, pid, fid in rows:
        atts = index.get(rid)
        if atts is None:
            results.append(airtable_record_id=rid, project_id=pid, document_folder_id=fid,
                           status=NO_RECORD, error="record_id not in JSON")
            tally(NO_RECORD)
            continue
        for a in atts:
            base = dict(airtable_record_id=rid, attachment_id=a.attachment_id, project_id=pid,
                        document_folder_id=fid, filename=a.filename)
            if a.attachment_id in done or a.attachment_id in seen:
                if a.attachment_id in done:
                    note = ("document exists; earlier size check failed, review manually"
                            if done[a.attachment_id] == SIZE_CHECK_FAILED else "")
                    results.append(**base, status=SKIPPED_DONE, error=note)
                    tally(SKIPPED_DONE)
                continue
            seen.add(a.attachment_id)
            if not pid or not fid:
                results.append(**base, status=DOC_CREATE_FAILED, error="blank project_id or folder_id")
                tally(DOC_CREATE_FAILED)
                continue
            p = local_path(cfg, a)
            if p is None:
                results.append(**base, status=FILE_MISSING, error="no local file for attachment ID")
                tally(FILE_MISSING)
                continue
            jobs.append((Job(a, pid, fid), p))

    def work(item):
        job, p = item
        if cfg.stop is not None and cfg.stop.is_set():
            return "STOPPED"
        try:
            return process(cfg, client, results, job, p)
        except Exception as e:  # one bad file never stops the batch
            log.exception("unexpected error on %s", job.att.attachment_id)
            results.append(airtable_record_id=job.att.record_id, attachment_id=job.att.attachment_id,
                           project_id=job.project_id, document_folder_id=job.folder_id,
                           filename=job.att.filename, status=UPLOAD_FAILED,
                           error=scrub(f"{type(e).__name__}: {e}", cfg.api_key))
            return UPLOAD_FAILED

    with ThreadPoolExecutor(max_workers=max(1, cfg.concurrency)) as ex:
        for s in ex.map(work, jobs):
            tally(s)
    results.close()
    n = write_review_report(cfg)
    out(f"Review report: {n} file(s) need attention -> {cfg.review_path}" if n else
        f"Review report: nothing needs attention -> {cfg.review_path}")
    out("Summary: " + (", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "nothing to do"))
    return 0 if not {UPLOAD_FAILED, DOC_CREATE_FAILED, MANUAL_UPLOAD, SIZE_CHECK_FAILED} & counts.keys() else 1


def parse_args(argv=None) -> Config:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", type=Path, default=Path("config.json"),
                   help="environments file (see config.example.json)")
    p.add_argument("--env", help="environment name from the config, e.g. sb01 (required unless --dry-run)")
    p.add_argument("--json", required=True, type=Path, help="Airtable extract JSON")
    p.add_argument("--mapping", required=True, type=Path, help="record_id,project_id,folder_id CSV")
    p.add_argument("--attachments-dir", required=True, type=Path)
    p.add_argument("--results-dir", type=Path, default=Path("results"),
                   help="each run writes results_<batch start>.csv here; UPLOADED IDs in any "
                        "results_*.csv in this folder are skipped")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--concurrency", type=int, default=1, choices=range(1, 6), metavar="1-5")
    p.add_argument("--max-attempts", type=int, default=3)
    p.add_argument("--large-gb", type=float, default=1.0,
                   help="files this big or bigger get 2 attempts, then MANUAL_UPLOAD")
    a = p.parse_args(argv)
    env = None
    if a.env or not a.dry_run:
        if not a.env:
            p.error("--env is required for a real upload")
        try:
            env = load_environments(a.config).get(a.env)
        except ValueError as e:
            p.error(str(e))
        if env is None:
            p.error(f"environment {a.env!r} is not in {a.config}")
        if not env.configured:
            p.error(f"environment {a.env!r} still has placeholder host/key values in {a.config}")
    a.results_dir.mkdir(parents=True, exist_ok=True) if not a.dry_run else None
    name = env.name if env else ""
    results_path, review_path = batch_paths(a.results_dir, env=name)
    return Config(
        host=env.host if env else "", api_version=env.api_version if env else "v21.0",
        api_key=env.api_key if env else "", environment=name, json_path=a.json,
        mapping_path=a.mapping, attachments_dir=a.attachments_dir, results_path=results_path,
        review_path=review_path, done_paths=result_files(a.results_dir, name), dry_run=a.dry_run,
        concurrency=a.concurrency, max_attempts=a.max_attempts,
        large_bytes=int(a.large_gb * 1024**3))


def main(argv=None) -> int:
    cfg = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for h in logging.getLogger().handlers:
        h.addFilter(RedactFilter(cfg.api_key))
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    if not cfg.dry_run:
        try:
            who = WorkfrontClient(cfg).check_key()
        except WFError as e:
            print(f"Key check failed for {cfg.environment}: {scrub(e, cfg.api_key)}", file=sys.stderr)
            return 2
        log.info("API key valid for %s (%s)", cfg.environment, who)
    return run(cfg)


if __name__ == "__main__":
    sys.exit(main())
