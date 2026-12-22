import csv
import hashlib
import json

import pytest

import wf_uploader as w


class FakeClient:
    def __init__(self, fail_create=False, size_delta=0):
        self.docs, self.fail_create, self.size_delta, self.n = {}, fail_create, size_delta, 0

    def upload(self, path, filename, progress=None):
        data = path.read_bytes()
        return f"h{len(data)}", hashlib.sha256(data).hexdigest()

    def create_document(self, name, handle, project_id, folder_id):
        if self.fail_create:
            raise w.WFError("HTTP 400: bad")
        self.n += 1
        self.docs[str(self.n)] = (name, int(handle[1:]), project_id, folder_id)
        return str(self.n)

    def document_size(self, doc_id):
        return self.docs[doc_id][1] + self.size_delta


@pytest.fixture
def env(tmp_path, monkeypatch):
    att = tmp_path / "att"
    att.mkdir()
    (att / "attA.pdf").write_bytes(b"hello")
    (att / "attB.pdf").write_bytes(b"world!")  # same original name as A
    entries = [
        {"record_id": "rec1", "attachment_id": "attA", "filename": "Report.pdf", "bytes": 5},
        {"record_id": "rec1", "attachment_id": "attB", "filename": "Report.pdf"},
        {"record_id": "rec1", "attachment_id": "attC", "filename": "gone.txt"},
    ]
    (tmp_path / "x.json").write_text(json.dumps(entries))
    (tmp_path / "m.csv").write_text("airtable_record_id,project_id,document_folder_id\n"
                                    "rec1,P1,F1\nrecZ,P2,F2\n")
    cfg = w.Config(host="h", api_version="15.0", api_key="SECRET", json_path=tmp_path / "x.json",
                   mapping_path=tmp_path / "m.csv", attachments_dir=att,
                   results_path=tmp_path / "r.csv", manual_path=tmp_path / "man.csv")
    client = FakeClient()
    monkeypatch.setattr(w, "WorkfrontClient", lambda c: client)
    return cfg, client


def rows(p):
    return list(csv.DictReader(open(p, newline="")))


def test_upload_and_idempotent_rerun(env):
    cfg, client = env
    w.run(cfg)
    st = {r["attachment_id"] or r["airtable_record_id"]: r["status"] for r in rows(cfg.results_path)}
    assert st == {"attA": "UPLOADED", "attB": "UPLOADED", "attC": "FILE_MISSING", "recZ": "NO_RECORD"}
    # duplicate names are both created, with the original filename, in the right folder
    assert sorted(v[0] for v in client.docs.values()) == ["Report.pdf", "Report.pdf"]
    assert all(v[2:] == ("P1", "F1") for v in client.docs.values())
    w.run(cfg)
    assert len(client.docs) == 2
    assert sum(r["status"] == "SKIPPED_DONE" for r in rows(cfg.results_path)) == 2


def test_size_mismatch_goes_manual(env):
    cfg, client = env
    client.size_delta = 1
    w.run(cfg)
    assert {r["status"] for r in rows(cfg.results_path) if r["attachment_id"] in ("attA", "attB")} == {"UPLOAD_FAILED"}
    assert len(rows(cfg.manual_path)) == 2
    assert w.load_done(cfg.results_path) == set()


def test_large_file_failure_is_manual(env):
    cfg, client = env
    cfg.large_bytes, client.fail_create = 1, True
    w.run(cfg)
    assert any(r["status"] == "MANUAL_UPLOAD" for r in rows(cfg.results_path))


def test_dry_run_writes_nothing(env, capsys):
    cfg, _ = env
    cfg.dry_run = True
    assert w.run(cfg) == 1
    assert not cfg.results_path.exists()
    out = capsys.readouterr().out
    assert "2 present locally" in out and "gone.txt" in out


def test_secret_scrubbed():
    assert "SECRET" not in w.scrub("bad SECRET here", "SECRET")


# ------------------------------------------------------------------ web front-end
def test_web_batch_and_download(env, monkeypatch, tmp_path):
    import threading, time, urllib.request, urllib.error
    from http.server import ThreadingHTTPServer
    import wf_web
    cfg, client = env
    app = wf_web.App(tmp_path / "res")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), wf_web.make_handler(app))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"

    def post(path, d):
        req = urllib.request.Request(base + path, json.dumps(d).encode(),
                                     {"Content-Type": "application/json"})
        return json.load(urllib.request.urlopen(req))

    def get(path):
        return urllib.request.urlopen(base + path).read()

    body = dict(source_dir=str(cfg.attachments_dir), mapping_text=cfg.mapping_path.read_text(),
                json_text=cfg.json_path.read_text(), host="https://x", api_key="SECRET")
    post("/api/start", dict(body, dry_run=True))
    for _ in range(50):
        s = json.loads(get("/api/status?since=0"))
        if s["state"] != "running":
            break
        time.sleep(0.1)
    assert any("present locally" in e.get("line", "") for e in s["events"])
    assert app.files() == []  # dry run writes no results file

    post("/api/start", body)
    for _ in range(50):
        s = json.loads(get("/api/status?since=0"))
        if s["state"] != "running":
            break
        time.sleep(0.1)
    assert s["counts"]["UPLOADED"] == 2 and s["results_file"].startswith("results_")
    assert "SECRET" not in json.dumps(s)
    name = next(f["name"] for f in app.files() if not f["manual"])
    assert b"UPLOADED" in get("/api/download?file=" + name)
    with pytest.raises(urllib.error.HTTPError):  # path traversal / arbitrary files refused
        get("/api/download?file=../../x.csv")
    srv.shutdown()
