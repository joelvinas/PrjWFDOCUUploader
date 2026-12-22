#!/usr/bin/env python3
"""Local web front-end for the Workfront document uploader (stdlib server, localhost only).

Run:  python wf_web.py [--port 8765] [--results-dir results]
The API key typed into the page is kept in memory for the running batch only.
Every batch still writes results_<batch start>.csv to the results folder.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import threading
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import wf_uploader as w

MAX_BODY = 512 * 1024 * 1024  # mapping/JSON extracts only; the big files are read from disk
SAFE_NAME = re.compile(r"^results_\d{8}_\d{6}(_[A-Za-z0-9-]+)?(\.review)?\.csv$")


class Batch:
    """One run, observed by the browser through /api/status."""

    def __init__(self, cfg: w.Config, dry: bool):
        self.cfg, self.dry = cfg, dry
        self.started = datetime.now()
        self.state = "running"
        self.lock = threading.Lock()
        self.events: list[dict] = []   # finished-row log + dry-run report lines
        self.active: dict[str, dict] = {}
        self.counts: dict[str, int] = {}
        self.stop = threading.Event()
        cfg.stop, cfg.on_event = self.stop, self.on_event
        self.error = ""
        self.review_file, self.review_count = "", None

    def on_event(self, ev: dict):
        with self.lock:
            t, aid = ev.get("type"), ev.get("attachment_id")
            if t == "start":
                self.active[aid] = {"attachment_id": aid, "filename": ev["filename"],
                                    "size": ev["size"], "sent": 0}
            elif t == "progress":
                if aid in self.active:
                    self.active[aid]["sent"] = ev["sent"]
            elif t == "report":
                self.review_file, self.review_count = ev["file"], ev["count"]
            elif t == "row":
                self.active.pop(aid, None)
                st = ev.get("status", "")
                self.counts[st] = self.counts.get(st, 0) + 1
                self.events.append({k: ev.get(k, "") for k in w.RESULT_FIELDS})

    def out(self, line: str):
        with self.lock:
            self.events.append({"line": str(line)})

    def run(self):
        try:
            rc = w.run(self.cfg, self.out)
            self.state = "stopped" if self.stop.is_set() else ("done" if rc == 0 else "done_with_issues")
        except Exception as e:  # bad input files etc.
            logging.exception("batch failed")
            self.error = w.scrub(f"{type(e).__name__}: {e}", self.cfg.api_key)
            self.state = "error"
        finally:
            self.cfg.api_key = ""  # drop the secret once the batch is over

    def snapshot(self, since: int) -> dict:
        with self.lock:
            return {"state": self.state, "dry_run": self.dry, "error": self.error,
                    "started": self.started.isoformat(timespec="seconds"),
                    "environment": self.cfg.environment,
                    "review_file": self.review_file, "review_count": self.review_count,
                    "results_file": self.cfg.results_path.name if not self.dry else "",
                    "counts": dict(self.counts), "active": list(self.active.values()),
                    "events": self.events[since:], "next": len(self.events)}


class App:
    def __init__(self, results_dir: Path, config_path: Path = Path("config.json")):
        self.results_dir, self.config_path = results_dir, config_path
        self.batch: Batch | None = None
        self.lock = threading.Lock()

    def environments(self) -> dict[str, w.Environment]:
        return w.load_environments(self.config_path)  # re-read each time: edits apply without restart

    def env_list(self) -> list[dict]:
        """Names and hosts only; keys never leave the server."""
        return [{"name": e.name, "host": e.host, "api_version": e.api_version,
                 "configured": e.configured} for e in self.environments().values()]

    def _env_cfg(self, name: str) -> w.Config:
        env = self.environments().get(name)
        if env is None:
            raise ValueError(f"unknown environment {name!r}")
        if not env.configured:
            raise ValueError(f"environment {name!r} still has placeholder values in {self.config_path}")
        return w.Config(host=env.host, api_version=env.api_version, api_key=env.api_key,
                        environment=env.name, json_path=Path(), mapping_path=Path(),
                        attachments_dir=Path(), results_path=Path(), review_path=Path())

    def verify(self, name: str) -> dict:
        cfg = self._env_cfg(name)
        try:
            who = w.WorkfrontClient(cfg).check_key()
        except w.WFError as e:
            raise ValueError(w.scrub(e, cfg.api_key))
        return {"ok": True, "environment": name, "host": cfg.host, "user": who}

    def start(self, d: dict) -> Batch:
        with self.lock:
            if self.batch and self.batch.state == "running":
                raise ValueError("a batch is already running")
            dry = bool(d.get("dry_run"))
            src = Path(str(d.get("source_dir", "")).strip().strip('"'))
            if not src.is_dir():
                raise ValueError(f"source directory not found: {src}")
            if not d.get("mapping_text") or not d.get("json_text"):
                raise ValueError("upload both the mapping CSV and the Airtable JSON")
            envname = str(d.get("environment", "")).strip()
            if not envname:
                raise ValueError("choose an environment")
            ec = self._env_cfg(envname)
            if not dry:
                self.verify(envname)  # fail fast on a bad key/host before anything is pushed
            self.results_dir.mkdir(parents=True, exist_ok=True)
            started = datetime.now()
            res, man = w.batch_paths(self.results_dir, started, envname)
            inputs = self.results_dir / f"inputs_{res.stem.removeprefix('results_')}"
            inputs.mkdir(exist_ok=True)  # audit copy of what was submitted (no secrets)
            (inputs / "mapping.csv").write_text(d["mapping_text"], encoding="utf-8")
            (inputs / "extract.json").write_text(d["json_text"], encoding="utf-8")
            cfg = w.Config(
                host=ec.host, api_version=ec.api_version, api_key=ec.api_key, environment=envname,
                json_path=inputs / "extract.json", mapping_path=inputs / "mapping.csv",
                attachments_dir=src, results_path=res, review_path=man, dry_run=dry,
                concurrency=max(1, min(5, int(d.get("concurrency") or 1))),
                done_paths=w.result_files(self.results_dir, envname))
            b = Batch(cfg, dry)
            self.batch = b
            threading.Thread(target=b.run, daemon=True).start()
            return b

    def files(self) -> list[dict]:
        out = []
        for p in sorted(self.results_dir.glob("results_*.csv"), reverse=True):
            if SAFE_NAME.match(p.name):
                out.append({"name": p.name, "bytes": p.stat().st_size,
                            "review": p.name.endswith(".review.csv")})
        return out

    def read_rows(self, name: str) -> list[dict]:
        if not SAFE_NAME.match(name):
            raise ValueError("bad file name")
        with (self.results_dir / name).open(newline="", encoding="utf-8-sig") as f:
            return list(csv.DictReader(f))


def make_handler(app: App):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # keep request noise (and any query strings) out of the console
            pass

        def _send(self, code, body, ctype="application/json", extra=None):
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _local_only(self) -> bool:
            host = (self.headers.get("Host") or "").split(":")[0]
            if host not in ("127.0.0.1", "localhost", "[::1]"):
                self._send(403, {"error": "forbidden"})
                return False
            return True

        def do_GET(self):
            if not self._local_only():
                return
            u = urlparse(self.path)
            q = parse_qs(u.query)
            try:
                if u.path == "/":
                    return self._send(200, PAGE.encode(), "text/html; charset=utf-8")
                if u.path == "/api/status":
                    b = app.batch
                    since = int(q.get("since", ["0"])[0])
                    return self._send(200, b.snapshot(since) if b else {"state": "idle"})
                if u.path == "/api/environments":
                    return self._send(200, app.env_list())
                if u.path == "/api/files":
                    return self._send(200, app.files())
                if u.path == "/api/rows":
                    return self._send(200, app.read_rows(q["file"][0]))
                if u.path == "/api/download":
                    name = q["file"][0]
                    if not SAFE_NAME.match(name) or not (app.results_dir / name).is_file():
                        return self._send(404, {"error": "not found"})
                    return self._send(200, (app.results_dir / name).read_bytes(), "text/csv",
                                      {"Content-Disposition": f'attachment; filename="{name}"'})
                self._send(404, {"error": "not found"})
            except (KeyError, ValueError, OSError) as e:
                self._send(400, {"error": str(e)})

        def do_POST(self):
            if not self._local_only():
                return
            if "application/json" not in (self.headers.get("Content-Type") or ""):
                return self._send(415, {"error": "JSON only"})
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                return self._send(413, {"error": "too large"})
            try:
                data = json.loads(self.rfile.read(n) or b"{}")
                if self.path == "/api/start":
                    app.start(data)
                    return self._send(200, {"ok": True})
                if self.path == "/api/verify":
                    return self._send(200, app.verify(str(data.get("environment", ""))))
                if self.path == "/api/stop":
                    if app.batch:
                        app.batch.stop.set()
                    return self._send(200, {"ok": True})
                self._send(404, {"error": "not found"})
            except (ValueError, KeyError, OSError) as e:
                self._send(400, {"error": str(e)})

    return H


PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Workfront Document Uploader</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#f6f7f9;--card:#fff;--ink:#1c2430;--mute:#667085;--line:#dde1e7;--acc:#2358d6;--ok:#1a7f4b;--bad:#c0392b;--warn:#b26a00}
*{box-sizing:border-box}body{margin:0;font:14px/1.45 system-ui,Segoe UI,sans-serif;background:var(--bg);color:var(--ink)}
header{padding:14px 24px;background:#fff;border-bottom:1px solid var(--line)}h1{margin:0;font-size:18px}
main{max-width:1200px;margin:0 auto;padding:16px 24px;display:grid;gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:16px}
h2{margin:0 0 12px;font-size:15px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}
label{display:block;font-size:12px;color:var(--mute);margin-bottom:3px}
input[type=text],input[type=password],input[type=number],select{width:100%;padding:7px 9px;border:1px solid var(--line);border-radius:6px;font:inherit}
input[type=file]{width:100%}
button{padding:8px 14px;border:1px solid var(--acc);background:var(--acc);color:#fff;border-radius:6px;font:inherit;cursor:pointer}
button.sec{background:#fff;color:var(--acc)}button:disabled{opacity:.5;cursor:default}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:12px}
.pill{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;background:#eef0f4}
.UPLOADED{background:#dff3e8;color:var(--ok)}.SKIPPED_DONE{background:#eef0f4}
.FILE_MISSING,.NO_RECORD,.MANUAL_UPLOAD{background:#fdf0d8;color:var(--warn)}.UPLOAD_FAILED,.DOC_CREATE_FAILED{background:#fbe3df;color:var(--bad)}.SIZE_CHECK_FAILED{background:#f3e3fb;color:#7a2fa0}
table{width:100%;border-collapse:collapse;font-size:12.5px}th,td{text-align:left;padding:5px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{position:sticky;top:0;background:#fff}.scroll{max-height:380px;overflow:auto}
.bar{height:8px;background:#e6e9ef;border-radius:4px;overflow:hidden;min-width:120px}.bar>i{display:block;height:100%;background:var(--acc)}
pre{margin:0;white-space:pre-wrap;font-size:12.5px}.err{color:var(--bad)}.mute{color:var(--mute)}
.counts{display:flex;gap:8px;flex-wrap:wrap}
</style></head><body>
<header><h1>Workfront Document Uploader</h1></header>
<main>
<section class="card"><h2>1. Setup</h2>
<div class="grid">
 <div><label>Source directory (folder with the downloaded files, on this machine)</label><input type="text" id="src" placeholder="D:\attachments"></div>
 <div><label>Mapping CSV (airtable_record_id, project_id, document_folder_id)</label><input type="file" id="map" accept=".csv,text/csv"></div>
 <div><label>Airtable JSON extract</label><input type="file" id="json" accept=".json,application/json"></div>
 <div><label>Environment (from config.json)</label><select id="env"></select>
  <div class="mute" id="envinfo" style="margin-top:3px"></div></div>
 <div><label>Concurrency (1–5)</label><input type="number" id="conc" min="1" max="5" value="1"></div>
</div>
<div class="row">
 <label style="margin:0"><input type="checkbox" id="dry" checked> Dry run (no uploads, no Workfront calls)</label>
 <button class="sec" id="verify">Check API key</button><button id="go">Start</button><button id="stop" class="sec" disabled>Stop after current files</button>
 <span id="msg" class="err"></span></div>
</section>

<section class="card"><h2>2. Live monitor <span id="state" class="pill">idle</span></h2>
<div class="counts" id="counts"></div>
<div class="row mute" id="runinfo"></div>
<div id="review" style="margin-top:8px"></div>
<h2 style="margin-top:14px">In flight</h2>
<table><thead><tr><th>Attachment</th><th>File</th><th>Progress</th><th>Size</th></tr></thead><tbody id="active"></tbody></table>
<pre id="report" style="margin-top:12px"></pre>
<h2 style="margin-top:14px">Finished (newest first)</h2>
<div class="scroll"><table><thead><tr><th>Time</th><th>Status</th><th>Record</th><th>Attachment</th><th>File</th><th>Document</th><th>Error</th></tr></thead><tbody id="live"></tbody></table></div>
</section>

<section class="card"><h2>3. Results</h2>
<div class="row" style="margin-top:0">
 <select id="files" style="max-width:340px"></select>
 <select id="filter" style="max-width:200px"><option value="">All statuses</option></select>
 <button class="sec" id="dl">Download selected</button><button class="sec" id="dlm">Download review report</button>
 <button class="sec" id="refresh">Refresh</button></div>
<div class="scroll" style="margin-top:10px"><table><thead id="rh"></thead><tbody id="rb"></tbody></table></div>
<p class="mute">Each batch is also saved on disk as <code>results_&lt;batch start&gt;.csv</code> in the results folder. Downloads here are independent of a running batch.</p>
</section>
</main>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fmt=n=>{n=+n||0;const u=['B','KB','MB','GB','TB'];let i=0;while(n>=1024&&i<4){n/=1024;i++}return n.toFixed(i?1:0)+' '+u[i]};
let since=0,poll=null,counts={};
const pill=s=>`<span class="pill ${esc(s)}">${esc(s)}</span>`;
const read=f=>new Promise((res,rej)=>{const r=new FileReader();r.onload=()=>res(r.result);r.onerror=rej;r.readAsText(f)});
async function api(p,body){const r=await fetch(p,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{});
  const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);return j}
$('go').onclick=async()=>{
  $('msg').textContent='';
  try{
    if(!$('map').files[0]||!$('json').files[0])throw new Error('Choose the mapping CSV and the JSON extract');
    if(!$('env').value)throw new Error('Choose an environment');
    if(!$('dry').checked&&!confirm('Start a REAL upload to '+$('env').value.toUpperCase()+' ('+$('envinfo').dataset.host+')?'))return;
    $('go').disabled=true;
    const body={source_dir:$('src').value,mapping_text:await read($('map').files[0]),json_text:await read($('json').files[0]),
      environment:$('env').value,concurrency:$('conc').value,dry_run:$('dry').checked};
    since=0;$('live').innerHTML='';$('report').textContent='';counts={};
    $('msg').textContent=$('dry').checked?'':'Checking API key…';await api('/api/start',body);$('msg').textContent='';startPoll();
  }catch(e){$('msg').textContent=e.message;$('go').disabled=false}
};
let envs=[];
async function loadEnvs(){
  try{envs=await api('/api/environments')}catch(e){$('msg').textContent=e.message;return}
  $('env').innerHTML=envs.map(e=>`<option value="${esc(e.name)}">${esc(e.name)}${e.configured?'':' (not configured)'}</option>`).join('');showEnv()}
function showEnv(){const e=envs.find(x=>x.name===$('env').value);if(!e)return;
  $('envinfo').textContent=e.host+' · '+e.api_version;$('envinfo').dataset.host=e.host}
$('env').onchange=showEnv;
$('verify').onclick=async()=>{$('msg').className='err';$('msg').textContent='Checking…';
  try{const r=await api('/api/verify',{environment:$('env').value});$('msg').className='UPLOADED pill';$('msg').textContent='Key valid for '+r.environment+(r.user?' (as '+r.user+')':'')}
  catch(e){$('msg').className='err';$('msg').textContent=e.message}};
$('stop').onclick=()=>api('/api/stop',{});
function startPoll(){if(!poll)poll=setInterval(tick,1000);tick()}
async function tick(){
  let s;try{s=await api('/api/status?since='+since)}catch(e){return}
  if(s.state==='idle')return;
  since=s.next;
  const running=s.state==='running';
  $('state').textContent=s.state.replace(/_/g,' ');$('state').className='pill '+(running?'':(s.state==='done'?'UPLOADED':'UPLOAD_FAILED'));
  $('go').disabled=running;$('stop').disabled=!running;
  $('runinfo').textContent=`Environment ${s.environment} · batch started ${s.started}`+(s.results_file?` · writing ${s.results_file}`:' · dry run')+(s.error?` · ${s.error}`:'');
  if(s.review_file)$('review').innerHTML=(s.review_count?`<b class="err">${s.review_count} file(s) need attention.</b> `:'<b style="color:var(--ok)">Nothing needs attention.</b> ')+`<a href="/api/download?file=${encodeURIComponent(s.review_file)}">Download review report (${esc(s.review_file)})</a>`;else $('review').innerHTML='';
  $('counts').innerHTML=Object.entries(s.counts).map(([k,v])=>pill(k)+' '+v).join('&nbsp;&nbsp;');
  $('active').innerHTML=s.active.map(a=>{const p=a.size?Math.min(100,100*a.sent/a.size):0;
    return `<tr><td>${esc(a.attachment_id)}</td><td>${esc(a.filename)}</td><td><div class="bar"><i style="width:${p}%"></i></div></td><td>${fmt(a.sent)} / ${fmt(a.size)}</td></tr>`}).join('')||'<tr><td colspan="4" class="mute">Nothing in flight</td></tr>';
  let rows='',lines='';
  for(const e of s.events){ if(e.line!==undefined)lines+=e.line+'\n';
    else rows=`<tr><td>${esc(e.timestamp.slice(11,19))}</td><td>${pill(e.status)}</td><td>${esc(e.airtable_record_id)}</td><td>${esc(e.attachment_id)}</td><td>${esc(e.filename)}</td><td>${esc(e.document_id)}</td><td class="err">${esc(e.error)}</td></tr>`+rows}
  if(rows)$('live').insertAdjacentHTML('afterbegin',rows);
  if(lines)$('report').textContent+=lines;
  if(!running){clearInterval(poll);poll=null;await loadFiles(true)}
}
async function loadFiles(selectNewest){
  const fs=await api('/api/files');const cur=$('files').value;
  $('files').innerHTML=fs.filter(f=>!f.review).map(f=>`<option value="${esc(f.name)}">${esc(f.name)} (${fmt(f.bytes)})</option>`).join('');
  if(!selectNewest&&cur)$('files').value=cur;
  await loadRows();
}
async function loadRows(){
  const f=$('files').value;if(!f){$('rh').innerHTML='';$('rb').innerHTML='';return}
  const rows=await api('/api/rows?file='+encodeURIComponent(f));
  const st=[...new Set(rows.map(r=>r.status))].sort(),cur=$('filter').value;
  $('filter').innerHTML='<option value="">All statuses</option>'+st.map(s=>`<option ${s===cur?'selected':''}>${esc(s)}</option>`).join('');
  const sel=$('filter').value,show=rows.filter(r=>!sel||r.status===sel).reverse();
  const cols=["timestamp","status","airtable_record_id","attachment_id","project_id","document_folder_id","filename","local_size_bytes","document_id","error"];
  $('rh').innerHTML='<tr>'+cols.map(c=>`<th>${c}</th>`).join('')+'</tr>';
  $('rb').innerHTML=show.map(r=>'<tr>'+cols.map(c=>`<td>${c==='status'?pill(r[c]):esc(r[c])}</td>`).join('')+'</tr>').join('');
}
$('files').onchange=loadRows;$('filter').onchange=loadRows;$('refresh').onclick=()=>loadFiles(false);
$('dl').onclick=()=>{if($('files').value)location='/api/download?file='+encodeURIComponent($('files').value)};
$('dlm').onclick=()=>{const f=$('files').value;if(f)location='/api/download?file='+encodeURIComponent(f.replace('.csv','.review.csv'))};
loadEnvs();loadFiles(true);tick().then(()=>{if(since>0||$('state').textContent==='running')startPoll()});
</script></body></html>
"""


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--results-dir", type=Path, default=Path("results"))
    p.add_argument("--config", type=Path, default=Path("config.json"))
    p.add_argument("--no-browser", action="store_true")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    app = App(a.results_dir, a.config)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(app))
    url = f"http://127.0.0.1:{a.port}/"
    print(f"Serving {url}  (results in {a.results_dir.resolve()})  Ctrl+C to quit")
    if not a.no_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
