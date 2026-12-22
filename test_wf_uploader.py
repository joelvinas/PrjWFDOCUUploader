import csv
import hashlib
import json

import pytest

import wf_uploader as w


class FakeClient:
    def __init__(self, fail_create=False, size_delta=0):
        self.docs, self.fail_create, self.size_delta, self.n = {}, fail_create, size_delta, 0

    bad_key = False

    def check_key(self):
        if self.bad_key:
            raise w.WFError("API key rejected by h (HTTP 401)")
        return "Tester"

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
                   results_path=tmp_path / "r.csv", review_path=tmp_path / "man.csv")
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
    rep = rows(cfg.review_path)
    assert [(x["status"], x["attachment_id"] or x["airtable_record_id"]) for x in rep] == [
        ("NO_RECORD", "recZ"), ("FILE_MISSING", "attC")]
    assert all(x["action"] for x in rep)
    w.run(cfg)
    assert len(client.docs) == 2
    assert sum(r["status"] == "SKIPPED_DONE" for r in rows(cfg.results_path)) == 2


def test_size_mismatch_is_distinct_and_not_retried(env):
    cfg, client = env
    client.size_delta = 1
    w.run(cfg)
    r = [x for x in rows(cfg.results_path) if x["attachment_id"] in ("attA", "attB")]
    assert {x["status"] for x in r} == {"SIZE_CHECK_FAILED"}
    assert all(x["document_id"] for x in r)          # document kept and referenced
    rep = rows(cfg.review_path)
    sc = [x for x in rep if x["status"] == "SIZE_CHECK_FAILED"]
    assert len(sc) == 2 and all(x["document_id"] and "size" in x["action"] for x in sc)
    assert set(w.load_done(cfg.results_path)) == {"attA", "attB"}
    w.run(cfg)                                       # rerun must not create duplicates
    assert len(client.docs) == 2


def test_wrapped_extract_with_header(tmp_path, capsys):
    j = tmp_path / "Table.attachments.json"
    j.write_text(json.dumps({"format": 1, "base_id": "app1", "table_id": "tbl1", "complete": False,
                             "captured_at": "2026-01-01", "folder": "x",
                             "attachments": [{"record_id": "r", "attachment_id": "attZ", "filename": "a.b.pdf"}]}))
    assert w.load_index(j)["r"][0].filename == "a.b.pdf"
    assert w.read_header(j)["complete"] is False
    cfg = w.Config(host="", api_version="v21.0", api_key="", json_path=j, mapping_path=tmp_path / "m.csv",
                   attachments_dir=tmp_path, results_path=tmp_path / "r.csv", review_path=tmp_path / "x.csv",
                   dry_run=True)
    (tmp_path / "m.csv").write_text("r,P,F\n")
    w.run(cfg)
    assert "complete=false" in capsys.readouterr().out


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
    conf = tmp_path / "config.json"
    conf.write_text(json.dumps({"environments": {
        "sb01": {"host": "https://acme.example.com", "api_version": "v21.0", "api_key": "SECRET"},
        "prod": {"host": "https://mycompany.my.workfront.adobe.com", "api_key": "YOUR_PROD_API_KEY"}}}))
    app = wf_web.App(tmp_path / "res", conf)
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
                json_text=cfg.json_path.read_text(), environment="sb01")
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
    name = next(f["name"] for f in app.files() if not f["review"])
    assert b"UPLOADED" in get("/api/download?file=" + name)
    with pytest.raises(urllib.error.HTTPError):  # path traversal / arbitrary files refused
        get("/api/download?file=../../x.csv")
    assert "_sb01.csv" in name
    envs = json.loads(get("/api/environments"))
    assert [(e["name"], e["configured"]) for e in envs] == [("sb01", True), ("prod", False)]
    assert "SECRET" not in json.dumps(envs) and envs[0]["api_version"] == "v21.0"
    assert post("/api/verify", {"environment": "sb01"})["user"] == "Tester"
    # unconfigured env and bad key both block a real push
    with pytest.raises(urllib.error.HTTPError):
        post("/api/start", dict(body, environment="prod"))
    client.bad_key = True
    with pytest.raises(urllib.error.HTTPError) as ei:
        post("/api/start", body)
    assert b"rejected" in ei.value.read()
    srv.shutdown()


def test_done_is_scoped_per_environment(tmp_path):
    a, _ = w.batch_paths(tmp_path, env="sb01")
    b, _ = w.batch_paths(tmp_path, env="prod")
    a.write_text("attachment_id,status\nattA,UPLOADED\n")
    b.write_text("attachment_id,status\n")
    assert set(w.load_done(w.result_files(tmp_path, "sb01"))) == {"attA"}
    assert set(w.load_done(w.result_files(tmp_path, "prod"))) == set()


def test_load_environments(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"environments": {"sb02": {"host": "https://a.b/", "api_key": "k"}}}))
    e = w.load_environments(p)["sb02"]
    assert (e.host, e.api_version, e.configured) == ("https://a.b", "v21.0", True)
    with pytest.raises(ValueError):
        w.load_environments(tmp_path / "missing.json")


def test_check_key_request_and_responses():
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("apiKey")))
            good = self.headers.get("apiKey") == "GOOD"
            self.send_response(200 if good else 401)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"data": [{"ID": "u1"}]} if good else
                                        {"error": {"message": "bad key"}}).encode())

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def client(key):
        return w.WorkfrontClient(w.Config(
            host=f"http://127.0.0.1:{srv.server_port}", api_version="v21.0", api_key=key,
            json_path=None, mapping_path=None, attachments_dir=None, results_path=None, review_path=None))

    assert client("GOOD").check_key() == "user u1"
    assert seen[0] == ("/attask/api/v21.0/user/search?ID=$$USER.ID&fields=ID", "GOOD")
    with pytest.raises(w.WFError, match="rejected"):
        client("BAD").check_key()
    srv.shutdown()
