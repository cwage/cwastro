#!/usr/bin/env python3
"""A live focus page for a phone, for focusing by hand at the scope.

The Pi cannot turn the focuser, but it can measure. This picks a bright
star, reads only a small box round it so frames come quickly, and serves a
page with the star enlarged and its half-flux diameter (HFD) as a big
number that falls as focus improves. With a Bahtinov mask on, ignore the
number and line up the spikes in the picture.

  focus_page.py                       main camera, port 8080
  focus_page.py --camera "ZWO CCD ASI120MC-S"
  focus_page.py --simulate FRAME.fits   no hardware: a star from a real
                                        frame, drifting in and out of focus

Open http://<the box>:8080 on the phone. Ctrl-C (or the page's Stop) puts
the camera back to full frame.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import signal
import struct
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
from astropy.io import fits

import stars

BOX = 256          # side of the box read round the star, pixels
FULL_SCALE = 65535
EXPOSURES = [0.01, 0.03, 0.1, 0.2, 0.5, 1.0, 2.0, 4.0]


# ---------------------------------------------------------------- cameras

class IndiCamera:
    """The real camera, through the INDI server on this box."""

    def __init__(self, name: str, folder: str) -> None:
        import indi
        self.indi = indi
        self.name = name
        self.folder = folder
        os.makedirs(folder, exist_ok=True)
        if not indi.connect(name):
            raise SystemExit(f"cannot connect to {name}")
        self.width = int(float(indi.getprop(f"{name}.CCD_INFO.CCD_MAX_X")))
        self.height = int(float(indi.getprop(f"{name}.CCD_INFO.CCD_MAX_Y")))
        indi.setprop(f"{name}.UPLOAD_MODE.UPLOAD_LOCAL=On")
        indi.setprop(f"{name}.UPLOAD_SETTINGS.UPLOAD_DIR={folder};UPLOAD_PREFIX=focus_XXX")
        indi.setprop(f"{name}.CCD_FRAME_TYPE.FRAME_LIGHT=On")
        self.full_frame()

    def _frame(self, x: int, y: int, w: int, h: int, binning: int) -> None:
        self.indi.setprop(f"{self.name}.CCD_BINNING.HOR_BIN={binning};VER_BIN={binning}")
        self.indi.setprop(f"{self.name}.CCD_FRAME.X={x};Y={y};WIDTH={w};HEIGHT={h}")

    def full_frame(self, binning: int = 1) -> None:
        self._frame(0, 0, self.width, self.height, binning)

    def box(self, x: int, y: int) -> tuple[int, int]:
        """Read only a BOX-sized square centred near (x, y); returns its corner."""
        x0 = int(min(max(x - BOX // 2, 0), self.width - BOX)) // 8 * 8
        y0 = int(min(max(y - BOX // 2, 0), self.height - BOX)) // 2 * 2
        self._frame(x0, y0, BOX, BOX, 1)
        return x0, y0

    def expose(self, seconds: float) -> np.ndarray:
        for old in glob.glob(os.path.join(self.folder, "focus_*.fits")):
            os.remove(old)
        self.indi.setprop(f"{self.name}.CCD_EXPOSURE.CCD_EXPOSURE_VALUE={seconds}")
        end = time.time() + seconds + 30
        while time.time() < end:
            new = glob.glob(os.path.join(self.folder, "focus_*.fits"))
            if new:
                size = -1
                while size != os.path.getsize(new[0]):
                    size = os.path.getsize(new[0])
                    time.sleep(0.05)
                data = fits.getdata(new[0])
                os.remove(new[0])
                return np.asarray(data)
            time.sleep(0.05)
        raise TimeoutError(f"no frame from {self.name}")

    def close(self) -> None:
        self.full_frame()


class SimCamera:
    """A star cut from a real frame, blurred by a focus error that swings
    through zero, with fresh noise each frame. For testing the page."""

    def __init__(self, path: str) -> None:
        full = np.asarray(fits.getdata(path), dtype=np.float64)
        star = stars.brightest(full, 12, FULL_SCALE)
        if star is None:
            raise SystemExit(f"no usable star in {path}")
        self.height, self.width = full.shape
        self.full = full
        self.cx, self.cy = int(star.x), int(star.y)
        self.t0 = time.time()
        self.rng = np.random.default_rng(1)

    def full_frame(self, binning: int = 1) -> None:
        pass

    def box(self, x: int, y: int) -> tuple[int, int]:
        return self.cx - BOX // 2, self.cy - BOX // 2

    def expose(self, seconds: float) -> np.ndarray:
        time.sleep(min(seconds, 0.3))
        if getattr(self, "_whole", False):
            self._whole = False
            return self.full[::4, ::4].copy()
        x0, y0 = self.box(0, 0)
        img = self.full[y0:y0 + BOX, x0:x0 + BOX]
        # Focus error in pixels of blur: 8 -> 0 -> 8 over a minute.
        phase = ((time.time() - self.t0) % 60.0) / 60.0
        sigma = 8.0 * abs(2.0 * phase - 1.0)
        fy = np.fft.fftfreq(BOX)[:, None]
        fx = np.fft.fftfreq(BOX)[None, :]
        blurred = np.real(np.fft.ifft2(
            np.fft.fft2(img) * np.exp(-2 * np.pi ** 2 * sigma ** 2 * (fx ** 2 + fy ** 2))))
        return blurred + self.rng.normal(0, 30, blurred.shape)

    def finder(self) -> None:
        self._whole = True

    def close(self) -> None:
        pass


# ---------------------------------------------------------------- picture

def png(gray: np.ndarray) -> bytes:
    """An 8-bit greyscale PNG, written with the standard library only."""
    h, w = gray.shape
    raw = b"".join(b"\x00" + gray[i].tobytes() for i in range(h))

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 3))
            + chunk(b"IEND", b""))


def picture(frame: np.ndarray, star: stars.Star | None, zoom: int = 3, side: int = 96) -> bytes:
    """The star's neighbourhood, stretched so faint spikes show, enlarged."""
    h, w = frame.shape
    cx = int(round(star.x)) if star else w // 2
    cy = int(round(star.y)) if star else h // 2
    half = side // 2
    cx = min(max(cx, half), w - half)
    cy = min(max(cy, half), h - half)
    crop = frame[cy - half:cy + half, cx - half:cx + half].astype(np.float64)
    bg, noise = stars.sky(crop)
    top = max(float(crop.max()) - bg, 10 * noise)
    scaled = np.clip((crop - bg) / top, 0, 1)
    stretched = np.arcsinh(scaled * 30.0) / np.arcsinh(30.0)
    gray = (stretched * 255).astype(np.uint8)
    return png(np.repeat(np.repeat(gray, zoom, axis=0), zoom, axis=1))


def finder(frame: np.ndarray, width: int = 480) -> bytes:
    """The whole view, shrunk to about `width` pixels, for aiming."""
    h, w = frame.shape
    f = max(1, int(np.ceil(w / width)))
    hh, ww = h // f * f, w // f * f
    small = frame[:hh, :ww].astype(np.float64).reshape(hh // f, f, ww // f, f).mean(axis=(1, 3))
    lo, hi = np.percentile(small, [1.0, 99.8])
    if hi <= lo:
        hi = lo + 1.0
    gray = np.sqrt(np.clip((small - lo) / (hi - lo), 0, 1))
    return png((gray * 255).astype(np.uint8))


# ---------------------------------------------------------------- the loop

class Focus:
    def __init__(self, camera, exposure: float) -> None:
        self.camera = camera
        self.exposure = exposure
        self.lock = threading.Lock()
        self.running = True
        self.want_new_star = True
        self.n = 0
        self.image = b""
        self.history: list[float] = []
        self.best = None
        self.state: dict = {"n": 0, "message": "starting", "exposure": exposure}

    def pick_star(self) -> None:
        """A full frame, binned for speed, to choose the star to watch."""
        self.say("looking for a star")
        if isinstance(self.camera, SimCamera):
            self.camera.finder()
        self.camera.full_frame(binning=4)
        frame = self.camera.expose(self.exposure)
        star = stars.brightest(frame, 6, FULL_SCALE)
        saturated = float(frame.max()) >= stars.SATURATED * FULL_SCALE
        with self.lock:
            # Show the whole view while hunting, so the scope can be aimed.
            self.n += 1
            self.image = finder(frame)
            self.state = {"n": self.n, "mode": "finder", "hfd": None, "fwhm": None,
                          "best": None, "history": [], "exposure": self.exposure,
                          "saturated": saturated, "message": "whole view: looking for a star"}
        if star is None:
            self.say("whole view shown, no usable star: everything bright is saturated, "
                     "pick a shorter exposure" if saturated else
                     "whole view shown, no star in it: aim at a bright point, or a longer exposure")
            self.camera.full_frame()
            time.sleep(2)
            return
        self.camera.box(int(star.x * 4), int(star.y * 4))
        with self.lock:
            self.history.clear()
            self.best = None
            self.want_new_star = False

    def say(self, message: str) -> None:
        with self.lock:
            self.state = dict(self.state, message=message, exposure=self.exposure)

    def run(self) -> None:
        while self.running:
            try:
                if self.want_new_star:
                    self.pick_star()
                    continue
                frame = self.camera.expose(self.exposure)
                star = stars.brightest(frame, 60, None, margin=62)
                image = picture(frame, star)
                peak = float(frame.max())
                with self.lock:
                    self.n += 1
                    self.image = image
                    if star:
                        self.history.append(round(star.hfd, 2))
                        del self.history[:-120]
                        self.best = star.hfd if self.best is None else min(self.best, star.hfd)
                    self.state = {
                        "n": self.n,
                        "mode": "star",
                        "hfd": round(star.hfd, 2) if star else None,
                        "fwhm": round(star.fwhm, 2) if star else None,
                        "best": round(self.best, 2) if self.best else None,
                        "history": list(self.history),
                        "exposure": self.exposure,
                        "saturated": peak >= stars.SATURATED * FULL_SCALE,
                        "message": "" if star else "star lost: tap New star",
                    }
            except Exception as err:  # keep serving; show the reason on the page
                self.say(f"camera error: {err}")
                time.sleep(2)


PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Focus</title><style>
body{background:#000;color:#c33;font-family:sans-serif;text-align:center;margin:0 auto;padding:8px;max-width:520px}
#hfd{font-size:min(22vw,110px);line-height:1;font-weight:bold}
#sub,#msg{font-size:min(4.5vw,18px);margin:4px}
#msg{min-height:1.4em;color:#f66}
img{width:100%;image-rendering:pixelated;border:1px solid #400;display:none}
canvas{width:100%;height:80px}
button{background:#200;color:#c33;border:1px solid #600;font-size:min(4.5vw,18px);padding:8px 12px;margin:3px;border-radius:8px}
button.on{background:#600;color:#fbb}
</style></head><body>
<div id="hfd">--</div><div id="sub">half-flux diameter, px &nbsp; best <span id="best">--</span></div>
<div id="msg"></div>
<img id="star" alt=""><canvas id="plot" width="480" height="80"></canvas>
<div id="exp"></div>
<div><button onclick="act('newstar')">New star</button>
<button onclick="act('reset')">Reset best</button>
<button onclick="act('stop')">Stop</button></div>
<script>
const EXP=__EXPOSURES__;let last=-1;
function act(a){fetch('/do?'+a)}
function draw(h){const c=document.getElementById('plot'),g=c.getContext('2d');
 g.clearRect(0,0,c.width,c.height);if(h.length<2)return;
 const lo=Math.min(...h),hi=Math.max(...h),s=(hi-lo)||1;g.strokeStyle='#c33';g.beginPath();
 h.forEach((v,i)=>{const x=i*c.width/(h.length-1),y=c.height-4-(v-lo)/s*(c.height-8);i?g.lineTo(x,y):g.moveTo(x,y)});g.stroke()}
async function tick(){try{const s=await (await fetch('/stats')).json();
 document.getElementById('msg').textContent=(s.saturated&&s.mode==='star'?'SATURATED: shorten the exposure. ':'')+(s.message||'');
 document.getElementById('exp').innerHTML=EXP.map(e=>'<button class="'+(e==s.exposure?'on':'')+'" onclick="act(\\'exp='+e+'\\')">'+e+' s</button>').join('');
 if(s.n&&s.n!==last){last=s.n;
  const el=document.getElementById('hfd');el.textContent=(s.hfd===null||s.hfd===undefined)?'--':s.hfd.toFixed(1);
  el.style.color=(s.hfd!=null&&s.best!=null&&s.hfd<=s.best*1.05)?'#3c3':'#c33';
  document.getElementById('best').textContent=(s.best==null)?'--':s.best.toFixed(1);
  const im=document.getElementById('star');im.src='/star.png?'+s.n;im.style.display='block';
  im.style.imageRendering=s.mode==='finder'?'auto':'pixelated';draw(s.history||[])}
 }catch(e){document.getElementById('msg').textContent='no answer from the box'}
 setTimeout(tick,500)}
tick();
</script></body></html>"""


def handler(focus: Focus, server_box: list):
    class Handler(BaseHTTPRequestHandler):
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
                page = PAGE.replace("__EXPOSURES__", json.dumps(EXPOSURES))
                self.send("text/html; charset=utf-8", page.encode())
            elif self.path == "/stats":
                with focus.lock:
                    self.send("application/json", json.dumps(focus.state).encode())
            elif self.path.startswith("/star.png"):
                with focus.lock:
                    self.send("image/png", focus.image)
            elif self.path.startswith("/do?"):
                what = self.path[4:]
                if what == "newstar":
                    focus.want_new_star = True
                elif what == "reset":
                    with focus.lock:
                        focus.best = None
                        focus.history.clear()
                elif what.startswith("exp="):
                    value = float(what[4:])
                    if value in EXPOSURES:
                        focus.exposure = value
                elif what == "stop":
                    focus.running = False
                    threading.Thread(target=server_box[0].shutdown, daemon=True).start()
                self.send("text/plain", b"ok")
            else:
                self.send_error(404)
    return Handler


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--camera", default="ZWO CCD ASI1600MM Pro")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--exposure", type=float, default=0.5)
    p.add_argument("--folder", default=os.path.expanduser("~/frames/focus"))
    p.add_argument("--simulate", metavar="FITS", help="use a star from this frame, no hardware")
    a = p.parse_args()

    camera = SimCamera(a.simulate) if a.simulate else IndiCamera(a.camera, a.folder)
    focus = Focus(camera, a.exposure)
    box: list = []
    server = ThreadingHTTPServer(("0.0.0.0", a.port), handler(focus, box))
    box.append(server)
    worker = threading.Thread(target=focus.run, daemon=True)
    worker.start()
    # Stopped as a service (SIGTERM), clean up as for Ctrl-C, so the camera is
    # not left reading a small box.
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    print(f"focus page on port {a.port}; Ctrl-C to stop", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        focus.running = False
        worker.join(timeout=10)
        camera.close()
        print("stopped; camera back to full frame", flush=True)


if __name__ == "__main__":
    main()
