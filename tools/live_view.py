#!/usr/bin/env python3
"""Show each new frame in a browser as it lands: a look-in on the night.

Watches a folder for FITS files. Each new one is binned, stretched so faint
nebula shows, measured (star width and roundness) and served as a page that
refreshes by itself.

  live_view.py ~/frames/tonight            port 8083
  live_view.py FOLDER --port 8083 --bin 4

Open http://<the box>:8083 on a phone or a computer.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
from astropy.io import fits

import focus_page
import stars


def newest(folder: str) -> str | None:
    # Sub-folders too, so one page follows a whole night's folder.
    files = (glob.glob(os.path.join(folder, "**", "*.fits"), recursive=True)
             + glob.glob(os.path.join(folder, "**", "*.fit"), recursive=True))
    return max(files, key=os.path.getmtime) if files else None


def settled(path: str) -> bool:
    size = os.path.getsize(path)
    time.sleep(0.5)
    return size == os.path.getsize(path) and size > 0


def stretch(frame: np.ndarray, binning: int) -> np.ndarray:
    h, w = frame.shape[0] // binning * binning, frame.shape[1] // binning * binning
    small = frame[:h, :w].astype(np.float32).reshape(h // binning, binning, w // binning, binning).mean(axis=(1, 3))
    sky = float(np.median(small))
    noise = 1.4826 * float(np.median(np.abs(small - sky))) or 1.0
    lo = sky - 1.5 * noise
    hi = max(float(np.percentile(small, 99.9)), sky + 30 * noise)
    scaled = np.clip((small - lo) / (hi - lo), 0, 1)
    out = np.arcsinh(scaled * 25.0) / np.arcsinh(25.0)
    return (out * 255).astype(np.uint8)


class View:
    def __init__(self, folder: str, binning: int) -> None:
        self.folder = folder
        self.binning = binning
        self.lock = threading.Lock()
        self.image = b""
        self.state: dict = {"n": 0, "name": "", "message": "waiting for a frame"}
        self.seen = ""
        self.running = True

    def run(self) -> None:
        while self.running:
            try:
                path = newest(self.folder)
                if path and path != self.seen and settled(path):
                    self.show(path)
                    self.seen = path
            except Exception as err:  # keep serving; say why
                with self.lock:
                    self.state = dict(self.state, message=f"error: {err}")
            time.sleep(1)

    def show(self, path: str) -> None:
        with fits.open(path) as hdul:
            header = hdul[0].header
            frame = np.asarray(hdul[0].data)
        image = focus_page.png(stretch(frame, self.binning))
        # Hot pixels measure under 1.8 px wide and would pass for the
        # brightest, tightest "stars" on a narrowband frame; leave them out.
        found = [s for s in stars.find(frame.astype(np.float64), full_scale=65535, limit=200)
                 if s.fwhm > 1.8]
        summary = stars.summary(found) or {}
        with self.lock:
            self.image = image
            self.state = {
                "n": self.state["n"] + 1,
                "name": os.path.relpath(path, self.folder),
                "taken": time.strftime("%H:%M:%S", time.localtime(os.path.getmtime(path))),
                "mtime": os.path.getmtime(path),
                "exposure": header.get("EXPTIME"),
                "filter": header.get("FILTER"),
                "temperature": header.get("CCD-TEMP"),
                "median": int(np.median(frame[::7, ::7])),
                "stars": int(summary.get("stars", 0)),
                "fwhm": round(summary["fwhm"], 2) if summary else None,
                "elongation": round(summary["elongation"], 2) if summary else None,
                "message": "",
            }


PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Live view</title><style>
body{background:#000;color:#c33;font-family:sans-serif;text-align:center;margin:0;padding:6px}
img{max-width:100%;max-height:82vh;border:1px solid #400}
#top{font-size:min(4.4vw,18px);margin:4px}#sub{font-size:min(3.8vw,15px);color:#933;margin:4px}
</style></head><body>
<div id="top">waiting for a frame</div><div id="sub"></div>
<img id="im" alt="">
<script>
let last=-1;
async function tick(){try{const s=await (await fetch('/stats')).json();
 if(s.n&&s.n!==last){last=s.n;document.getElementById('im').src='/latest.png?'+s.n}
 if(s.n){const age=Math.max(0,Math.round(Date.now()/1000-s.mtime));
  document.getElementById('top').textContent=s.name+'  \\u00b7  '+s.taken+' ('+(age<120?age+' s':Math.round(age/60)+' min')+' ago)';
  document.getElementById('sub').textContent=[s.exposure!=null?s.exposure+' s':'',s.filter||'',
   s.temperature!=null?(+s.temperature).toFixed(1)+' C':'','sky '+s.median,
   s.fwhm!=null?'stars '+s.fwhm+' px wide, '+s.elongation+' long/short ('+s.stars+')':'no stars measured',
   s.message||''].filter(x=>x).join('  \\u00b7  ')}
 else document.getElementById('top').textContent=s.message||'waiting for a frame'
 }catch(e){document.getElementById('top').textContent='no answer from the box'}
 setTimeout(tick,2000)}
tick();
</script></body></html>"""


def handler(view: View):
    class Handler(BaseHTTPRequestHandler):
        # A client that stops reading (a phone gone to sleep with the page open)
        # is dropped after this many seconds instead of holding a thread forever.
        timeout = 30

        def log_message(self, *args) -> None:
            pass

        def send(self, kind: str, body: bytes) -> None:
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == "/":
                self.send("text/html; charset=utf-8", PAGE.encode())
            elif self.path == "/stats":
                # Copy under the lock, send after: on 2026-12-19 a send to a
                # stalled client held the lock and froze the page for everyone.
                with view.lock:
                    body = json.dumps(view.state).encode()
                self.send("application/json", body)
            elif self.path.startswith("/latest.png"):
                with view.lock:
                    body = view.image
                self.send("image/png", body)
            else:
                self.send_error(404)
    return Handler


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("folder")
    p.add_argument("--port", type=int, default=8083)
    p.add_argument("--bin", type=int, default=4, help="shrink the picture by this factor")
    a = p.parse_args()
    view = View(os.path.expanduser(a.folder), a.bin)
    threading.Thread(target=view.run, daemon=True).start()
    print(f"live view of {view.folder} on port {a.port}; Ctrl-C to stop", flush=True)
    try:
        ThreadingHTTPServer(("0.0.0.0", a.port), handler(view)).serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
