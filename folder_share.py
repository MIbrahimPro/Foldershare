#!/usr/bin/env python3
"""Zero-install LAN folder sharing server.

Place this file in a folder and run it. It serves only that folder, with a
small browser UI for browsing, downloading, and uploading files.
"""

from __future__ import annotations

import html
import json
import mimetypes
import os
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


APP_NAME = "Folder Share"
DEFAULT_PORT = 8765
CHUNK_SIZE = 1024 * 256
ROOT = Path(__file__).resolve().parent
PRINT_LOCK = threading.Lock()
LAN_URL = ""
ACTIVITY_LOCK = threading.Lock()
REQUESTS: list[dict[str, object]] = []
TRANSFERS: dict[str, dict[str, object]] = {}


def human_size(size: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    value = float(size)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{size} B"


def now_label() -> str:
    return time.strftime("%H:%M:%S", time.localtime())


def add_request(client: str, message: str) -> None:
    if "/events" in message:
        return
    with ACTIVITY_LOCK:
        REQUESTS.insert(0, {"time": now_label(), "client": client, "message": message})
        del REQUESTS[80:]


def start_transfer(kind: str, name: str, total: int, client: str) -> str:
    transfer_id = f"{time.time_ns()}-{threading.get_ident()}"
    with ACTIVITY_LOCK:
        TRANSFERS[transfer_id] = {
            "id": transfer_id,
            "kind": kind,
            "name": name,
            "client": client,
            "done": 0,
            "total": total,
            "percent": 0,
            "status": "active",
            "updated": now_label(),
        }
        prune_transfers_locked()
    return transfer_id


def update_transfer(transfer_id: str, done: int, total: int, status: str = "active") -> None:
    percent = round(min(100.0, done * 100 / total), 1) if total > 0 else 0
    with ACTIVITY_LOCK:
        item = TRANSFERS.get(transfer_id)
        if not item:
            return
        item.update({"done": done, "total": total, "percent": percent, "status": status, "updated": now_label()})
        prune_transfers_locked()


def prune_transfers_locked() -> None:
    if len(TRANSFERS) <= 50:
        return
    stale = sorted(TRANSFERS.values(), key=lambda item: str(item.get("updated", "")))[0 : len(TRANSFERS) - 50]
    for item in stale:
        TRANSFERS.pop(str(item["id"]), None)


def activity_snapshot() -> bytes:
    with ACTIVITY_LOCK:
        transfers = sorted(TRANSFERS.values(), key=lambda item: str(item.get("updated", "")), reverse=True)
        payload = {"url": LAN_URL, "requests": list(REQUESTS), "transfers": transfers[:50]}
    return json.dumps(payload).encode("utf-8")


def get_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def is_port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("0.0.0.0", port))
        except OSError:
            return False
        return True


def choose_port(start: int = DEFAULT_PORT) -> int:
    for port in range(start, start + 100):
        if is_port_free(port):
            return port
    raise RuntimeError("No free port found")


def safe_path(rel: str) -> Path:
    rel = urllib.parse.unquote(rel or "")
    candidate = (ROOT / rel.replace("\\", "/").lstrip("/")).resolve()
    try:
        candidate.relative_to(ROOT)
    except ValueError:
        raise PermissionError("Path escapes shared folder")
    return candidate


def rel_url(path: Path) -> str:
    if path == ROOT:
        return ""
    return urllib.parse.quote(path.relative_to(ROOT).as_posix())


def unique_upload_path(directory: Path, filename: str) -> Path:
    clean = Path(filename).name.strip() or "upload.bin"
    target = directory / clean
    if not target.exists():
        return target
    stem = target.stem
    suffix = target.suffix
    for i in range(1, 10_000):
        candidate = directory / f"{stem} ({i}){suffix}"
        if not candidate.exists():
            return candidate
    raise RuntimeError("Could not create unique upload filename")


def terminal_progress(label: str, name: str, done: int, total: int, force: bool = False) -> None:
    if total <= 0:
        return
    now = time.monotonic()
    key = f"_{label}_{threading.get_ident()}_last"
    last = getattr(terminal_progress, key, 0.0)
    if not force and now - last < 0.35 and done < total:
        return
    setattr(terminal_progress, key, now)
    pct = min(100.0, done * 100 / total)
    with PRINT_LOCK:
        print(f"\r{label} {name}: {pct:5.1f}% {human_size(done)} / {human_size(total)}", end="", flush=True)
        if done >= total:
            print(" complete")


def render_page(current: Path) -> bytes:
    rel = "" if current == ROOT else current.relative_to(ROOT).as_posix()
    parent_rel = rel_url(current.parent) if current != ROOT else ""
    parts = [] if not rel else rel.split("/")
    crumbs = ['<a href="/?path=">Home</a>']
    accum = []
    for part in parts:
        accum.append(part)
        crumbs.append(f'<a href="/?path={urllib.parse.quote("/".join(accum))}">{html.escape(part)}</a>')

    rows = []
    try:
        entries = sorted(current.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError as exc:
        entries = []
        rows.append(f'<div class="empty">Could not read folder: {html.escape(str(exc))}</div>')

    for item in entries:
        if item.name == Path(__file__).name:
            continue
        try:
            stat = item.stat()
        except OSError:
            continue
        item_rel = rel_url(item)
        name = html.escape(item.name)
        modified = time.strftime("%d %b %Y, %H:%M", time.localtime(stat.st_mtime))
        if item.is_dir():
            href = f"/?path={item_rel}"
            rows.append(f"""
            <a class="row" href="{href}">
              <span class="icon folder">Folder</span>
              <span class="name">{name}</span>
              <span class="meta">Folder</span>
              <span class="date">{modified}</span>
            </a>""")
        else:
            href = f"/download?path={item_rel}"
            rows.append(f"""
            <a class="row" href="{href}">
              <span class="icon file">File</span>
              <span class="name">{name}</span>
              <span class="meta">{human_size(stat.st_size)}</span>
              <span class="date">{modified}</span>
            </a>""")

    if not rows:
        rows.append('<div class="empty">This folder is empty.</div>')

    payload = {
        "path": rel,
        "uploadUrl": f"/upload?dir={urllib.parse.quote(rel)}",
    }
    qr_card = ""
    if LAN_URL:
        safe_url = html.escape(LAN_URL, quote=True)
        qr_card = f"""
    <section class="share-card">
      <div>
        <div class="share-title">Scan to open on another device</div>
        <a class="share-link" href="{safe_url}">{safe_url}</a>
      </div>
      <a class="qr-box" href="/qr" title="Open larger QR code"><img src="/qr.svg" alt="QR code for {safe_url}"></a>
    </section>"""

    body = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{APP_NAME}</title>
  <style>
    :root {{ color-scheme: light; --bg:#f5f5f7; --panel:rgba(255,255,255,.82); --line:#d7d7dc; --text:#1d1d1f; --muted:#707076; --blue:#007aff; --green:#34c759; }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; min-height:100vh; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; background:radial-gradient(circle at 20% 0%, #fff 0, var(--bg) 34rem); color:var(--text); }}
    .shell {{ max-width:980px; margin:0 auto; padding:28px 18px 44px; }}
    .top {{ display:flex; align-items:flex-end; justify-content:space-between; gap:16px; margin-bottom:18px; }}
    h1 {{ margin:0; font-size:34px; letter-spacing:-.04em; }}
    .sub {{ color:var(--muted); margin-top:5px; font-size:14px; }}
    .toolbar {{ display:flex; flex-wrap:wrap; gap:10px; align-items:center; }}
    button, .button {{ appearance:none; border:1px solid var(--line); background:var(--panel); color:var(--text); border-radius:999px; padding:10px 15px; font-weight:650; text-decoration:none; cursor:pointer; box-shadow:0 8px 24px rgba(0,0,0,.06); }}
    .primary {{ background:var(--blue); color:white; border-color:var(--blue); }}
    .share-card {{ display:flex; align-items:center; justify-content:space-between; gap:16px; padding:16px; background:#fff; border:1px solid var(--line); border-radius:24px; box-shadow:0 16px 44px rgba(0,0,0,.07); margin-bottom:14px; }}
    .share-title {{ font-weight:760; font-size:18px; letter-spacing:-.02em; margin-bottom:5px; }}
    .share-link {{ color:var(--blue); text-decoration:none; font-weight:650; word-break:break-all; }}
    .qr-box {{ display:block; width:132px; height:132px; flex:0 0 auto; padding:10px; background:white; border:1px solid var(--line); border-radius:20px; }}
    .qr-box img {{ width:100%; height:100%; display:block; image-rendering:pixelated; }}
    .crumbs {{ display:flex; flex-wrap:wrap; gap:7px; align-items:center; padding:12px 14px; background:var(--panel); border:1px solid var(--line); border-radius:18px; backdrop-filter:blur(18px); margin-bottom:14px; }}
    .crumbs a {{ color:var(--blue); text-decoration:none; font-weight:600; }}
    .crumbs a:not(:last-child)::after {{ content:"/"; color:var(--muted); margin-left:7px; }}
    .drop {{ border:1.5px dashed #b8b8bf; background:rgba(255,255,255,.58); border-radius:24px; padding:18px; margin-bottom:14px; text-align:center; color:var(--muted); transition:.18s ease; }}
    .drop.drag {{ border-color:var(--blue); background:#eaf4ff; color:var(--text); transform:scale(.995); }}
    .panel {{ overflow:hidden; border:1px solid var(--line); border-radius:24px; background:var(--panel); box-shadow:0 24px 70px rgba(0,0,0,.08); backdrop-filter:blur(18px); }}
    .row {{ display:grid; grid-template-columns:78px minmax(0,1fr) 110px 160px; align-items:center; gap:12px; min-height:64px; padding:0 18px; border-bottom:1px solid rgba(215,215,220,.75); color:var(--text); text-decoration:none; }}
    .row:hover {{ background:rgba(0,122,255,.07); }}
    .row:last-child {{ border-bottom:0; }}
    .icon {{ width:54px; height:38px; border-radius:12px; display:grid; place-items:center; font-size:0; position:relative; }}
    .icon::after {{ font-size:25px; }}
    .folder {{ background:linear-gradient(#8fd3ff,#0a84ff); color:white; }} .folder::after {{ content:"DIR"; font-size:12px; font-weight:800; letter-spacing:.08em; }}
    .file {{ background:linear-gradient(#fff,#ececf2); border:1px solid #d8d8de; color:#6e6e73; }} .file::after {{ content:"FILE"; font-size:11px; font-weight:800; letter-spacing:.05em; }}
    .name {{ overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-weight:650; }}
    .meta, .date {{ color:var(--muted); font-size:14px; text-align:right; }}
    .empty {{ padding:38px 18px; text-align:center; color:var(--muted); }}
    .progress-list {{ display:grid; gap:10px; margin:14px 0; }}
    .progress-card {{ background:white; border:1px solid var(--line); border-radius:18px; padding:12px 14px; box-shadow:0 10px 28px rgba(0,0,0,.05); }}
    .progress-head {{ display:flex; justify-content:space-between; gap:10px; font-size:14px; margin-bottom:8px; }}
    .bar {{ height:9px; background:#e9e9ed; border-radius:999px; overflow:hidden; }}
    .fill {{ height:100%; width:0%; background:linear-gradient(90deg,var(--blue),var(--green)); border-radius:inherit; transition:width .12s linear; }}
    input[type=file] {{ display:none; }}
    @media (max-width:720px) {{ .top {{ display:block; }} .toolbar {{ margin-top:14px; }} .share-card {{ align-items:flex-start; }} .qr-box {{ width:104px; height:104px; }} .row {{ grid-template-columns:56px minmax(0,1fr) 82px; padding:0 12px; }} .date {{ display:none; }} h1 {{ font-size:30px; }} }}
  </style>
</head>
<body>
  <main class="shell">
    <section class="top">
      <div><h1>{APP_NAME}</h1><div class="sub">Sharing: {html.escape(str(ROOT))}</div></div>
      <div class="toolbar">
        {'<a class="button" href="/?path=' + parent_rel + '">Up</a>' if current != ROOT else ''}
        <label class="button primary" for="fileInput">Upload Files</label>
        <button onclick="location.reload()">Refresh</button>
      </div>
    </section>
    {qr_card}
    <nav class="crumbs">{' '.join(crumbs)}</nav>
    <section id="drop" class="drop">Drop files here to upload into this folder</section>
    <input id="fileInput" type="file" multiple>
    <section id="progress" class="progress-list"></section>
    <section class="panel">{''.join(rows)}</section>
  </main>
  <script id="config" type="application/json">{json.dumps(payload)}</script>
  <script>
    const cfg = JSON.parse(document.getElementById('config').textContent);
    const input = document.getElementById('fileInput');
    const drop = document.getElementById('drop');
    const progress = document.getElementById('progress');

    function uploadFile(file) {{
      const card = document.createElement('div');
      card.className = 'progress-card';
      card.innerHTML = `<div class="progress-head"><strong>${{file.name}}</strong><span>0%</span></div><div class="bar"><div class="fill"></div></div>`;
      progress.prepend(card);
      const pct = card.querySelector('span');
      const fill = card.querySelector('.fill');
      const xhr = new XMLHttpRequest();
      xhr.open('POST', cfg.uploadUrl + '&name=' + encodeURIComponent(file.name));
      xhr.setRequestHeader('Content-Type', 'application/octet-stream');
      xhr.upload.onprogress = (event) => {{
        if (!event.lengthComputable) return;
        const value = Math.round(event.loaded * 100 / event.total);
        pct.textContent = value + '%';
        fill.style.width = value + '%';
      }};
      xhr.onload = () => {{
        if (xhr.status >= 200 && xhr.status < 300) {{ pct.textContent = 'Done'; fill.style.width = '100%'; setTimeout(() => location.reload(), 500); }}
        else {{ pct.textContent = 'Failed'; card.style.borderColor = '#ff3b30'; }}
      }};
      xhr.onerror = () => {{ pct.textContent = 'Network error'; card.style.borderColor = '#ff3b30'; }};
      xhr.send(file);
    }}

    function uploadFiles(files) {{ Array.from(files).forEach(uploadFile); }}
    input.addEventListener('change', () => uploadFiles(input.files));
    ['dragenter','dragover'].forEach(name => drop.addEventListener(name, event => {{ event.preventDefault(); drop.classList.add('drag'); }}));
    ['dragleave','drop'].forEach(name => drop.addEventListener(name, event => {{ event.preventDefault(); drop.classList.remove('drag'); }}));
    drop.addEventListener('drop', event => uploadFiles(event.dataTransfer.files));
  </script>
</body>
</html>"""
    return body.encode("utf-8")


def render_dashboard() -> bytes:
    safe_url = html.escape(LAN_URL, quote=True)
    body = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{APP_NAME} Dashboard</title>
  <style>
    :root {{ color-scheme: light; --bg:#f5f5f7; --panel:#fff; --line:#dadade; --text:#1d1d1f; --muted:#6e6e73; --blue:#007aff; --green:#34c759; }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; min-height:100vh; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; color:var(--text); background:radial-gradient(circle at top left,#fff 0,#f5f5f7 520px); }}
    .shell {{ max-width:1120px; margin:0 auto; padding:28px 18px 44px; }}
    .hero {{ display:grid; grid-template-columns:minmax(0,1fr) 380px; gap:18px; align-items:stretch; }}
    .card {{ background:rgba(255,255,255,.88); border:1px solid var(--line); border-radius:28px; box-shadow:0 24px 70px rgba(0,0,0,.08); backdrop-filter:blur(18px); }}
    .intro {{ padding:26px; }}
    h1 {{ margin:0; font-size:42px; letter-spacing:-.05em; }}
    h2 {{ margin:0 0 14px; font-size:22px; letter-spacing:-.03em; }}
    .muted {{ color:var(--muted); }}
    .url {{ display:block; margin:18px 0; padding:14px 16px; border-radius:18px; background:#f2f7ff; color:var(--blue); text-decoration:none; font-weight:750; word-break:break-all; }}
    .actions {{ display:flex; flex-wrap:wrap; gap:10px; margin-top:18px; }}
    .button {{ display:inline-flex; align-items:center; justify-content:center; min-height:42px; padding:0 16px; border-radius:999px; border:1px solid var(--line); color:var(--text); background:white; text-decoration:none; font-weight:750; }}
    .primary {{ background:var(--blue); border-color:var(--blue); color:white; }}
    .qr-card {{ padding:18px; display:grid; place-items:center; }}
    .qr-card img {{ width:min(100%,340px); height:auto; display:block; image-rendering:pixelated; background:white; border-radius:20px; }}
    .grid {{ display:grid; grid-template-columns:1fr 1fr; gap:18px; margin-top:18px; }}
    .section {{ padding:20px; min-height:260px; }}
    .list {{ display:grid; gap:10px; }}
    .item {{ border:1px solid #ececf0; background:#fbfbfd; border-radius:18px; padding:12px 14px; }}
    .row {{ display:flex; justify-content:space-between; gap:12px; align-items:center; }}
    .name {{ font-weight:750; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
    .small {{ color:var(--muted); font-size:13px; }}
    .bar {{ height:9px; background:#e9e9ed; border-radius:999px; overflow:hidden; margin-top:10px; }}
    .fill {{ height:100%; width:0%; background:linear-gradient(90deg,var(--blue),var(--green)); }}
    .request {{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:13px; overflow-wrap:anywhere; }}
    .empty {{ color:var(--muted); padding:20px 0; }}
    @media (max-width:860px) {{ .hero,.grid {{ grid-template-columns:1fr; }} h1 {{ font-size:34px; }} .qr-card img {{ width:min(100%,300px); }} }}
  </style>
</head>
<body>
  <main class="shell">
    <section class="hero">
      <div class="card intro">
        <h1>{APP_NAME}</h1>
        <p class="muted">Scan this QR from another device on the same Wi-Fi, or type the network link.</p>
        <a class="url" href="{safe_url}">{safe_url}</a>
        <div class="muted">Sharing: {html.escape(str(ROOT))}</div>
        <div class="actions">
          <a class="button primary" href="/">Open Files UI</a>
          <a class="button" href="/qr.svg">Open QR SVG</a>
        </div>
      </div>
      <div class="card qr-card"><img src="/qr.svg" alt="QR code for {safe_url}"></div>
    </section>
    <section class="grid">
      <div class="card section">
        <h2>Transfers</h2>
        <div id="transfers" class="list"><div class="empty">No transfers yet.</div></div>
      </div>
      <div class="card section">
        <h2>Requests</h2>
        <div id="requests" class="list"><div class="empty">No requests yet.</div></div>
      </div>
    </section>
  </main>
  <script>
    const transfersEl = document.getElementById('transfers');
    const requestsEl = document.getElementById('requests');
    function size(n) {{
      const units = ['B','KB','MB','GB','TB'];
      let value = Number(n || 0);
      let i = 0;
      while (value >= 1024 && i < units.length - 1) {{ value /= 1024; i++; }}
      return i === 0 ? Math.round(value) + ' ' + units[i] : value.toFixed(1) + ' ' + units[i];
    }}
    function renderTransfers(items) {{
      if (!items.length) {{ transfersEl.innerHTML = '<div class="empty">No transfers yet.</div>'; return; }}
      transfersEl.innerHTML = items.map(item => `
        <div class="item">
          <div class="row"><div class="name">${{item.kind}}: ${{item.name}}</div><strong>${{item.percent || 0}}%</strong></div>
          <div class="small">${{item.status}} - ${{size(item.done)}} / ${{size(item.total)}} - ${{item.client}} - ${{item.updated}}</div>
          <div class="bar"><div class="fill" style="width:${{item.percent || 0}}%"></div></div>
        </div>`).join('');
    }}
    function renderRequests(items) {{
      if (!items.length) {{ requestsEl.innerHTML = '<div class="empty">No requests yet.</div>'; return; }}
      requestsEl.innerHTML = items.slice(0, 30).map(item => `
        <div class="item request"><strong>${{item.time}}</strong> ${{item.client}}<br>${{item.message}}</div>`).join('');
    }}
    async function refresh() {{
      try {{
        const response = await fetch('/events', {{cache:'no-store'}});
        const data = await response.json();
        renderTransfers(data.transfers || []);
        renderRequests(data.requests || []);
      }} catch (err) {{}}
    }}
    refresh();
    setInterval(refresh, 750);
  </script>
</body>
</html>"""
    return body.encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    server_version = "FolderShare/1.0"

    def log_message(self, fmt: str, *args: object) -> None:
        message = fmt % args
        add_request(self.client_address[0], message)
        if "/events" in message:
            return
        with PRINT_LOCK:
            print(f"{self.client_address[0]} - {message}")

    def parse(self) -> tuple[str, dict[str, list[str]]]:
        parsed = urllib.parse.urlparse(self.path)
        return parsed.path, urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

    def reject(self, code: int, message: str) -> None:
        payload = message.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def send_payload(self, payload: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        path, query = self.parse()
        if path == "/qr":
            self.send_payload(render_dashboard(), "text/html; charset=utf-8")
            return
        if path == "/qr.svg":
            try:
                self.send_payload(qr_svg(LAN_URL), "image/svg+xml")
            except ValueError as exc:
                self.reject(500, str(exc))
            return
        if path == "/events":
            self.send_payload(activity_snapshot(), "application/json")
            return
        if path == "/" or path == "":
            try:
                current = safe_path(query.get("path", [""])[0])
            except PermissionError:
                self.reject(403, "Forbidden path")
                return
            if not current.exists() or not current.is_dir():
                self.reject(404, "Folder not found")
                return
            payload = render_page(current)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if path == "/download":
            self.handle_download(query)
            return
        self.reject(404, "Not found")

    def do_POST(self) -> None:
        path, query = self.parse()
        if path == "/upload":
            self.handle_upload(query)
            return
        self.reject(404, "Not found")

    def handle_download(self, query: dict[str, list[str]]) -> None:
        try:
            target = safe_path(query.get("path", [""])[0])
        except PermissionError:
            self.reject(403, "Forbidden path")
            return
        if not target.exists() or not target.is_file():
            self.reject(404, "File not found")
            return
        total = target.stat().st_size
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        quoted = urllib.parse.quote(target.name)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(total))
        self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quoted}")
        self.end_headers()
        sent = 0
        transfer_id = start_transfer("Download", target.name, total, self.client_address[0])
        try:
            with target.open("rb") as fh:
                while True:
                    chunk = fh.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    sent += len(chunk)
                    update_transfer(transfer_id, sent, total)
                    terminal_progress("Download", target.name, sent, total)
            update_transfer(transfer_id, total, total, "complete")
            terminal_progress("Download", target.name, total, total, force=True)
        except (BrokenPipeError, ConnectionResetError):
            update_transfer(transfer_id, sent, total, "cancelled")
            with PRINT_LOCK:
                print(f"\nDownload {target.name}: cancelled at {human_size(sent)} / {human_size(total)}")

    def handle_upload(self, query: dict[str, list[str]]) -> None:
        try:
            directory = safe_path(query.get("dir", [""])[0])
        except PermissionError:
            self.reject(403, "Forbidden path")
            return
        if not directory.exists() or not directory.is_dir():
            self.reject(404, "Upload folder not found")
            return
        filename = query.get("name", ["upload.bin"])[0]
        target = unique_upload_path(directory, urllib.parse.unquote(filename))
        try:
            total = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            total = 0
        received = 0
        transfer_id = start_transfer("Upload", target.name, total, self.client_address[0])
        try:
            with target.open("xb") as fh:
                remaining = total
                while remaining > 0:
                    chunk = self.rfile.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    received += len(chunk)
                    remaining -= len(chunk)
                    update_transfer(transfer_id, received, total)
                    terminal_progress("Upload", target.name, received, total)
            update_transfer(transfer_id, received, total, "complete")
            terminal_progress("Upload", target.name, received, total, force=True)
        except Exception as exc:
            update_transfer(transfer_id, received, total, "failed")
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
            self.reject(500, f"Upload failed: {exc}")
            return
        response = json.dumps({"ok": True, "name": target.name, "size": received}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)


# Tiny QR encoder for byte-mode, QR version 2-L. It is intentionally limited
# because the server URL is short, but it produces real scannable QR SVG images.
def qr_matrix(text: str) -> list[list[bool]]:
    data = text.encode("utf-8")
    if len(data) > 32:
        raise ValueError("URL is too long for the built-in tiny QR encoder")
    size = 25
    modules: list[list[bool | None]] = [[None] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    def set_mod(x: int, y: int, value: bool, res: bool = True) -> None:
        if 0 <= x < size and 0 <= y < size:
            modules[y][x] = value
            if res:
                reserved[y][x] = True

    def finder(x: int, y: int) -> None:
        for dy in range(-1, 8):
            for dx in range(-1, 8):
                xx, yy = x + dx, y + dy
                if not (0 <= xx < size and 0 <= yy < size):
                    continue
                dark = 0 <= dx <= 6 and 0 <= dy <= 6 and (dx in (0, 6) or dy in (0, 6) or (2 <= dx <= 4 and 2 <= dy <= 4))
                set_mod(xx, yy, dark)

    finder(0, 0)
    finder(size - 7, 0)
    finder(0, size - 7)
    for i in range(8, size - 8):
        set_mod(i, 6, i % 2 == 0)
        set_mod(6, i, i % 2 == 0)
    set_mod(8, size - 8, True)

    # Alignment patterns for version 2 use centers 6 and 18; skip overlaps.
    for cx, cy in ((18, 18),):
        for dy in range(-2, 3):
            for dx in range(-2, 3):
                set_mod(cx + dx, cy + dy, max(abs(dx), abs(dy)) != 1)

    for i in range(9):
        if i != 6:
            reserved[8][i] = True
            reserved[i][8] = True
    for i in range(8):
        reserved[8][size - 1 - i] = True
    for i in range(7):
        reserved[size - 1 - i][8] = True
    reserved[size - 8][8] = True

    bits: list[int] = []
    def append(value: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((value >> shift) & 1)

    append(0b0100, 4)
    append(len(data), 8)
    for byte in data:
        append(byte, 8)
    data_codewords = 34
    capacity = data_codewords * 8
    append(0, min(4, capacity - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    pads = [0xEC, 0x11]
    pad_idx = 0
    while len(bits) < capacity:
        append(pads[pad_idx % 2], 8)
        pad_idx += 1
    codewords = [int("".join(str(b) for b in bits[i:i + 8]), 2) for i in range(0, len(bits), 8)]
    codewords += reed_solomon(codewords, 10)
    stream = []
    for cw in codewords:
        stream.extend((cw >> shift) & 1 for shift in range(7, -1, -1))

    i = 0
    upward = True
    x = size - 1
    while x > 0:
        if x == 6:
            x -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for y in rows:
            for xx in (x, x - 1):
                if not reserved[y][xx]:
                    bit = stream[i] if i < len(stream) else 0
                    mask = (xx + y) % 2 == 0
                    modules[y][xx] = bool(bit) ^ mask
                    i += 1
        upward = not upward
        x -= 2

    # Format bits for EC level L and mask 0: BCH encoded value 0x77c4.
    fmt = 0x77C4
    fmt_bits = [(fmt >> i) & 1 for i in range(15)]
    coords1 = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8), (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
    coords2 = [(size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8), (size - 5, 8), (size - 6, 8), (size - 7, 8), (size - 8, 8), (8, size - 7), (8, size - 6), (8, size - 5), (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1)]
    for bit, (x1, y1), (x2, y2) in zip(fmt_bits, coords1, coords2):
        set_mod(x1, y1, bool(bit))
        set_mod(x2, y2, bool(bit))

    return [[bool(cell) for cell in row] for row in modules]


def qr_svg(text: str) -> bytes:
    matrix = qr_matrix(text)
    border = 4
    scale = 12
    module_count = len(matrix) + border * 2
    pixel_size = module_count * scale
    rects = [f'<rect width="{pixel_size}" height="{pixel_size}" fill="#fff"/>']
    for y, row in enumerate(matrix):
        for x, dark in enumerate(row):
            if dark:
                rects.append(f'<rect x="{(x + border) * scale}" y="{(y + border) * scale}" width="{scale}" height="{scale}" fill="#000"/>')
    svg = f'''<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="{pixel_size}" height="{pixel_size}" viewBox="0 0 {pixel_size} {pixel_size}" shape-rendering="crispEdges">
{''.join(rects)}
</svg>'''
    return svg.encode("utf-8")


def reed_solomon(data: list[int], degree: int) -> list[int]:
    exp = [0] * 512
    log = [0] * 256
    x = 1
    for i in range(255):
        exp[i] = x
        log[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        exp[i] = exp[i - 255]

    def mul(a: int, b: int) -> int:
        return 0 if a == 0 or b == 0 else exp[log[a] + log[b]]

    gen = [1]
    for i in range(degree):
        nxt = [0] * (len(gen) + 1)
        for j, coef in enumerate(gen):
            nxt[j] ^= coef
            nxt[j + 1] ^= mul(coef, exp[i])
        gen = nxt

    rem = [0] * degree
    for byte in data:
        factor = byte ^ rem[0]
        rem = rem[1:] + [0]
        for j in range(degree):
            rem[j] ^= mul(gen[j + 1], factor)
    return rem


def main() -> int:
    global LAN_URL
    port = choose_port()
    lan_ip = get_lan_ip()
    local_url = f"http://127.0.0.1:{port}/"
    dashboard_url = f"http://127.0.0.1:{port}/qr"
    LAN_URL = f"http://{lan_ip}:{port}/"
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"\n{APP_NAME} started")
    print(f"Sharing: {ROOT}")
    print(f"Local:   {local_url}")
    print(f"Network: {LAN_URL}")
    print(f"Dashboard: {dashboard_url}")
    print("\nThe browser dashboard opens automatically and shows the QR code, requests, uploads, and downloads.")
    print("\nPress Ctrl+C to stop.\n")
    try:
        webbrowser.open(dashboard_url)
    except Exception:
        pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server...")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
