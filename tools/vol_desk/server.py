#!/usr/bin/env python3
"""Vol Desk — the IV data behind /control's Markets tab, laid out for a big screen.

    python tools/vol_desk/server.py                 # http://127.0.0.1:8787
    python tools/vol_desk/server.py --interval 60 --no-browser

/control is built for a phone. This runs on the desktop and reads the same
commodity_agent_runs rows the tiles chart, plus the fields those tiles never
show (skew, term structure, ADX, IV percentile, expected move, PCR, stress,
the latest strike smile).

Data path: a background thread pipes vm_export.py to the VM over
`gcloud compute ssh` (your own gcloud login — no admin token lives on this PC,
and nothing new is exposed on the public server), merges the new rows into
.cache/series.json, and bumps a version the page polls. The first sync pulls
the full history once; after that each sync is only the rows since the last.
Stdlib only; binds to localhost.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
WEB = HERE / "web"
EXPORT = HERE / "vm_export.py"
CACHE = HERE / ".cache" / "series.json"
BEGIN, END = "@@VOLDESK-BEGIN@@", "@@VOLDESK-END@@"
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
}


class Store:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cache: dict = {"cols": None, "series": {}, "latest": {}, "recs": {}}
        self.version = 0            # 0 = nothing to show yet
        self.syncing = False
        self.last_ok: float | None = None
        self.last_error: str | None = None
        self.duration: float | None = None
        self._payload: tuple = (None, b"", b"")

    def load(self) -> None:
        if not CACHE.exists():
            return
        try:
            self.cache = json.loads(CACHE.read_text(encoding="utf-8"))
            self.version = 1
            self.last_ok = self.cache.get("synced_at")
        except (OSError, ValueError) as exc:
            print(f"[vol-desk] ignoring unreadable cache: {exc}")

    def since(self) -> dict:
        with self.lock:
            return {s: b.get("last_raw", "") for s, b in self.cache["series"].items()}

    def merge(self, payload: dict, full: bool, sig: str) -> int:
        added = 0
        with self.lock:
            c = self.cache
            if full:     # export script changed shape: replace, don't append
                c.update(cols=payload["cols"], series={}, export_sig=sig)
            changed = full
            for s, blk in payload["series"].items():
                ser = c["series"].setdefault(s, {"rows": [], "last_raw": ""})
                if blk["rows"]:
                    ser["rows"].extend(blk["rows"])
                    ser["last_raw"] = blk["last_raw"]
                    added += len(blk["rows"])
                    changed = True
            for key in ("latest", "recs"):
                if c.get(key) != payload[key]:
                    c[key] = payload[key]
                    changed = True
            c["vm_time"] = payload["vm_time"]
            c["synced_at"] = time.time()
            if changed or self.version == 0:
                self.version += 1
            snapshot = json.dumps(c, separators=(",", ":"))
        CACHE.parent.mkdir(exist_ok=True)
        tmp = CACHE.with_suffix(".tmp")
        tmp.write_text(snapshot, encoding="utf-8")
        os.replace(tmp, CACHE)
        return added

    def payload(self) -> tuple:
        with self.lock:
            if self._payload[0] != self.version:
                c = self.cache
                raw = json.dumps({
                    "version": self.version, "cols": c.get("cols"), "vm_time": c.get("vm_time"),
                    "series": {s: b["rows"] for s, b in c["series"].items()},
                    "latest": c.get("latest") or {}, "recs": c.get("recs") or {},
                }, separators=(",", ":")).encode()
                self._payload = (self.version, raw, gzip.compress(raw, 5))
            return self._payload

    def status(self, interval: int) -> dict:
        with self.lock:
            series = self.cache.get("series") or {}
            return {
                "version": self.version, "syncing": self.syncing, "last_ok": self.last_ok,
                "last_error": self.last_error, "duration": self.duration, "interval": interval,
                "vm_time": self.cache.get("vm_time"),
                "rows": {s: len(b["rows"]) for s, b in series.items()},
            }


def run_export(args: argparse.Namespace, since: dict) -> dict:
    gcloud = shutil.which("gcloud")
    if not gcloud:
        raise RuntimeError("gcloud CLI not found on PATH")
    # The script travels inside --command as gzip+base64: no quotes, pipes or
    # percent signs that cmd.exe (gcloud is a .cmd on Windows) could mangle.
    packed = base64.b64encode(gzip.compress(EXPORT.read_bytes())).decode()
    arg = base64.b64encode(json.dumps({"since": since}).encode()).decode()
    remote = f"echo {packed} | base64 -d | gunzip | python3 - {arg}"
    cmd = [gcloud, "compute", "ssh", args.vm, f"--zone={args.zone}",
           f"--project={args.project}", "--quiet", f"--command={remote}"]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=args.timeout,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    out = proc.stdout or ""
    if BEGIN not in out or END not in out:
        tail = [ln for ln in (proc.stderr or out).strip().splitlines() if ln.strip()][-3:]
        raise RuntimeError(f"ssh exit {proc.returncode}: " + " | ".join(tail))
    blob = "".join(out.split(BEGIN, 1)[1].split(END, 1)[0].split())
    return json.loads(gzip.decompress(base64.b64decode(blob)))


def sync_once(store: Store, args: argparse.Namespace) -> None:
    with store.lock:
        if store.syncing:
            return
        store.syncing = True
    t0 = time.time()
    try:
        sig = hashlib.sha1(EXPORT.read_bytes()).hexdigest()
        full = store.cache.get("export_sig") != sig
        payload = run_export(args, {} if full else store.since())
        added = store.merge(payload, full, sig)
        store.last_ok, store.last_error = time.time(), None
        print(f"[vol-desk] sync ok in {time.time() - t0:.1f}s · +{added} rows · "
              f"VM {payload['vm_time']} · v{store.version}")
    except Exception as exc:     # keep serving the cache; the page shows the error
        store.last_error = str(exc)[:600]
        print(f"[vol-desk] sync failed: {store.last_error}")
    finally:
        store.duration = time.time() - t0
        store.syncing = False


def make_handler(store: Store, trigger: threading.Event, args: argparse.Namespace):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a) -> None:     # quiet: the page polls every few seconds
            pass

        def _send(self, code: int, body: bytes, ctype: str, gz: bool = False) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            if gz:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj: dict) -> None:
            self._send(200, json.dumps(obj).encode(), "application/json")

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/api/status":
                self._json(store.status(args.interval))
            elif path == "/api/data":
                _, raw, packed = store.payload()
                if "gzip" in (self.headers.get("Accept-Encoding") or ""):
                    self._send(200, packed, "application/json", gz=True)
                else:
                    self._send(200, raw, "application/json")
            elif path in STATIC:
                name, ctype = STATIC[path]
                self._send(200, (WEB / name).read_bytes(), ctype)
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self) -> None:
            if self.path.split("?", 1)[0] == "/api/sync":
                trigger.set()
                self._json({"ok": True})
            else:
                self._send(404, b"not found", "text/plain")

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--interval", type=int, default=120, help="seconds between VM syncs")
    ap.add_argument("--timeout", type=int, default=300, help="ssh timeout, seconds")
    ap.add_argument("--vm", default="tv-zerodha-bot")
    ap.add_argument("--zone", default="asia-south1-a")
    ap.add_argument("--project", default="tv-zerodha-bot")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    store = Store()
    store.load()
    trigger = threading.Event()

    def loop() -> None:
        while True:
            sync_once(store, args)
            trigger.wait(args.interval)
            trigger.clear()

    threading.Thread(target=loop, daemon=True, name="vm-sync").start()
    server = ThreadingHTTPServer((args.host, args.port), make_handler(store, trigger, args))
    url = f"http://{args.host}:{args.port}/"
    print(f"[vol-desk] serving {url} · syncing {args.vm} every {args.interval}s")
    if not args.no_browser:
        threading.Timer(1.0, webbrowser.open, (url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
