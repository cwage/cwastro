#!/usr/bin/env python3
"""A polar alignment page for a phone, by plate solving. No view of Polaris needed.

The main camera looks wherever the scope points. Each frame is plate-solved,
which gives the camera's full orientation on the sky. Turn the RA axis
between two or three frames ("points") and the one direction that did not
move is the RA axis. Its distance from the celestial pole, split into
altitude and azimuth, is the polar alignment error.

After that the camera rides on the mount, so the axis keeps a fixed place in
the camera's own frame: every new solve says where the axis points now, and
the page shows the error falling as the altitude and azimuth bolts are
turned. Do not turn the RA or Dec axes by hand during that part (tracking
may run: it turns the scope about the very axis being measured).

  polar_page.py --lat 36.2 --lon -86.7        main camera, port 8081
  polar_page.py --solve FRAME.fits            solve one full-size frame and exit

Open http://<the box>:8081 on the phone:
  1. Take point. Turn RA by 30 degrees or more (clutch or motor). Take point.
     A third point after another turn checks the first two.
  2. Start adjusting, and turn the bolts until both numbers are near zero.

Altitude and azimuth here are those of the axis itself, with refraction
allowed for, against the true pole. The site only has to be right to a
degree or so: an error in it moves the pole and the axis together.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import numpy as np
from astropy import units as u
from astropy.coordinates import AltAz, EarthLocation, SkyCoord
from astropy.io import fits
from astropy.time import Time
from astropy.utils import iers
from astropy.wcs import WCS

import focus_page
import note

# The box may be offline in the field, and the bundled Earth-rotation table
# ends before tonight. Without it UT1 is taken as UTC: under a second, which
# moves nothing here by more than a few arcseconds.
iers.conf.auto_download = False
iers.conf.auto_max_age = None
iers.conf.iers_degraded_accuracy = "ignore"

SCALE = 1.82          # arcsec per unbinned pixel, AT72EDII + ASI1600
BINNING = 4
EXPOSURES = [0.5, 1.0, 2.0, 4.0, 8.0]
MIN_TURN = 8.0        # degrees of RA turn between two points before they count


# ------------------------------------------------------------------ solving

@dataclass
class Solution:
    when: float            # unix time of the frame
    matrix: np.ndarray     # camera axes (columns x, y, boresight) in the horizon frame
    ra: float              # field centre, ICRS degrees
    dec: float
    alt: float             # field centre, degrees
    az: float
    seconds: float         # how long the solve took


def solve_field(path: str, pixel_scale: float, hint: tuple[float, float] | None,
                cpulimit: int = 40) -> WCS | None:
    tmp = tempfile.mkdtemp(prefix="polar-", dir="/dev/shm" if os.path.isdir("/dev/shm") else None)
    try:
        cmd = ["solve-field", "--overwrite", "--no-plots", "--no-tweak", "--crpix-center",
               "--scale-units", "arcsecperpix",
               "--scale-low", f"{pixel_scale * 0.94:.3f}", "--scale-high", f"{pixel_scale * 1.06:.3f}",
               "--cpulimit", str(cpulimit), "--dir", tmp, "--new-fits", "none", "--rdls", "none",
               "--match", "none", "--corr", "none", "--index-xyls", "none", "--solved", "none"]
        if hint:
            cmd += ["--ra", f"{hint[0]:.4f}", "--dec", f"{hint[1]:.4f}", "--radius", "8"]
        try:
            subprocess.run(cmd + [path], capture_output=True, text=True, timeout=cpulimit + 45)
        except subprocess.TimeoutExpired:
            return None   # the solver's own limit is on CPU time and can be overrun
        found = [f for f in os.listdir(tmp) if f.endswith(".wcs")]
        if not found:
            return None
        return WCS(fits.getheader(os.path.join(tmp, found[0])))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def horizon_vectors(coords: SkyCoord, when: float, site: EarthLocation) -> np.ndarray:
    """Unit vectors (north, east, up) of sky positions as seen from the site."""
    frame = AltAz(obstime=Time(when, format="unix"), location=site,
                  pressure=1000 * u.hPa, temperature=5 * u.deg_C,
                  relative_humidity=0.5, obswl=0.55 * u.micron)
    aa = coords.transform_to(frame)
    alt, az = aa.alt.rad, aa.az.rad
    return np.stack([np.cos(alt) * np.cos(az), np.cos(alt) * np.sin(az), np.sin(alt)], axis=-1)


def orientation(wcs: WCS, shape: tuple[int, int], when: float, site: EarthLocation) -> Solution:
    h, w = shape
    cx, cy, d = (w - 1) / 2.0, (h - 1) / 2.0, min(h, w) / 3.0
    sky = wcs.pixel_to_world([cx, cx + d, cx], [cy, cy, cy + d])
    v0, vx, vy = horizon_vectors(sky, when, site)
    ex = vx - v0 * np.dot(vx, v0)
    ey = vy - v0 * np.dot(vy, v0)
    raw = np.stack([ex / np.linalg.norm(ex), ey / np.linalg.norm(ey), v0], axis=1)
    # The nearest matrix with exactly perpendicular columns (it may be a
    # mirror image; that is the same for every frame, so it cancels).
    uu, _, vt = np.linalg.svd(raw)
    centre = sky[0].icrs
    return Solution(when, uu @ vt, float(centre.ra.deg), float(centre.dec.deg),
                    math.degrees(math.asin(v0[2])),
                    math.degrees(math.atan2(v0[1], v0[0])) % 360.0, 0.0)


def solve_wcs(frame: np.ndarray, pixel_scale: float,
              hint: tuple[float, float] | None, quick: bool = False) -> WCS | None:
    """Solve an array without requiring the observation time or observing site."""
    fd, path = tempfile.mkstemp(suffix=".fits", dir="/dev/shm" if os.path.isdir("/dev/shm") else None)
    os.close(fd)
    try:
        fits.writeto(path, np.ascontiguousarray(frame), overwrite=True)
        wcs = solve_field(path, pixel_scale, hint, cpulimit=(8 if quick else 15) if hint else 60)
        if wcs is None and hint and not quick:
            wcs = solve_field(path, pixel_scale, None, cpulimit=60)
    finally:
        os.remove(path)
    return wcs


def solve_frame(frame: np.ndarray, when: float, site: EarthLocation, pixel_scale: float,
                hint: tuple[float, float] | None, quick: bool = False) -> Solution | None:
    """quick: give up after a few seconds and do not fall back to a blind
    solve. A frame taken while the mount is being handled is smeared and
    will not solve however long it is given; the next frame is the cure."""
    t0 = time.time()
    wcs = solve_wcs(frame, pixel_scale, hint, quick)
    if wcs is None:
        return None
    sol = orientation(wcs, frame.shape, when, site)
    sol.seconds = time.time() - t0
    return sol


# ------------------------------------------------------------------ the axis

def turn_between(a: np.ndarray, b: np.ndarray) -> tuple[np.ndarray, float]:
    """The axis (unit vector) and angle (degrees) of the turn from a to b."""
    q = b @ a.T
    w = np.array([q[2, 1] - q[1, 2], q[0, 2] - q[2, 0], q[1, 0] - q[0, 1]])
    s = float(np.linalg.norm(w))
    angle = math.degrees(math.atan2(s / 2.0, (np.trace(q) - 1.0) / 2.0))
    return (w / s if s > 0 else np.array([0.0, 0.0, 1.0])), angle


def pole(site: EarthLocation) -> np.ndarray:
    lat = site.lat.rad
    return np.array([math.cos(lat), 0.0, math.sin(lat)])


def axis_from_points(points: list[Solution], site: EarthLocation) -> tuple[np.ndarray, float, float] | None:
    """The RA axis in the horizon frame from every pair of points that are far
    enough apart: (axis, widest turn in degrees, disagreement in arcminutes)."""
    north = pole(site)
    found = []
    for i in range(len(points)):
        for j in range(i + 1, len(points)):
            axis, angle = turn_between(points[i].matrix, points[j].matrix)
            if angle < MIN_TURN:
                continue
            if np.dot(axis, north) < 0:
                axis = -axis
            found.append((axis, angle))
    if not found:
        return None
    weights = np.array([math.sin(math.radians(min(a, 180.0)) / 2.0) for _, a in found])
    mean = (np.array([ax for ax, _ in found]) * weights[:, None]).sum(axis=0)
    mean /= np.linalg.norm(mean)
    spread = max(math.degrees(math.acos(min(1.0, float(np.dot(ax, mean))))) * 60.0 for ax, _ in found)
    return mean, max(a for _, a in found), spread


def error_of(axis: np.ndarray, site: EarthLocation) -> tuple[float, float]:
    """(altitude error, azimuth error) of the axis in arcminutes. Positive
    altitude error: the axis points too high. Positive azimuth error: it
    points east of the pole."""
    lat = site.lat.deg
    alt = math.degrees(math.asin(max(-1.0, min(1.0, float(axis[2])))))
    az = math.degrees(math.atan2(float(axis[1]), float(axis[0])))
    return (alt - lat) * 60.0, az * math.cos(math.radians(lat)) * 60.0


def axis_with_error(alt_err: float, az_err: float, site: EarthLocation) -> np.ndarray:
    """The axis direction that error_of() would report as these arcminutes."""
    lat = site.lat.deg
    alt = math.radians(lat + alt_err / 60.0)
    az = math.radians(az_err / 60.0 / math.cos(math.radians(lat)))
    return np.array([math.cos(alt) * math.cos(az), math.cos(alt) * math.sin(az), math.sin(alt)])


# ------------------------------------------------------------------ the loop

class Polar:
    def __init__(self, camera, site: EarthLocation, exposure: float, state_path: str | None = None) -> None:
        self.state_path = state_path
        self.want_seed: tuple[float, float] | None = None
        self.camera = camera
        self.site = site
        self.exposure = exposure
        self.pixel_scale = SCALE * BINNING
        self.lock = threading.Lock()
        self.running = True
        self.mode = "measure"          # measure | adjust
        self.want_point = False
        self.points: list[Solution] = []
        self.axis_cam: np.ndarray | None = None
        self.hint: tuple[float, float] | None = None
        self.n = 0
        self.image = b""
        self.trail: list[tuple[float, float]] = []
        self.state: dict = {}
        self.publish("Aim anywhere with stars, then tap Take point.")
        self.restore()

    def remember(self) -> None:
        """Keep the axis on disk, so a restart of the page does not cost the points."""
        if self.state_path and self.axis_cam is not None:
            with open(self.state_path, "w") as f:
                json.dump({"saved": time.time(), "axis_cam": [float(v) for v in self.axis_cam],
                           "hint": self.hint}, f)

    def restore(self, max_age: float = 3 * 3600) -> None:
        try:
            with open(self.state_path or "") as f:
                kept = json.load(f)
        except (OSError, ValueError):
            return
        if time.time() - kept.get("saved", 0) > max_age:
            return
        self.axis_cam = np.array(kept["axis_cam"], dtype=float)
        self.hint = tuple(kept["hint"]) if kept.get("hint") else None
        at = time.strftime("%H:%M", time.localtime(kept["saved"]))
        self.publish(f"Axis kept from {at}. If neither clutch has been touched since, tap Start "
                     "adjusting; otherwise Start over.")

    def publish(self, message: str | None = None, **extra) -> None:
        with self.lock:
            keep = {k: self.state.get(k) for k in ("alt_err", "az_err", "turn", "spread", "solved_at",
                                                   "centre", "solve_s")}
            self.state = {**keep, **extra, "n": self.n, "mode": self.mode, "points": len(self.points),
                          "exposure": self.exposure, "trail": list(self.trail),
                          "message": self.state.get("message", "") if message is None else message}

    def shoot(self, quick: bool = False) -> Solution | None:
        self.camera.full_frame(binning=BINNING)
        start = time.time()
        frame = self.camera.expose(self.exposure)
        when = start + self.exposure / 2.0
        with self.lock:
            self.n += 1
            self.image = focus_page.finder(frame)
            self.state = dict(self.state, n=self.n)
        sol = solve_frame(frame, when, self.site, self.pixel_scale, self.hint, quick=quick)
        if sol:
            self.hint = (sol.ra, sol.dec)
        return sol

    def seed(self, alt_err: float, az_err: float) -> None:
        """Take the axis as being at a known error right now (from the last good
        reading before a restart), and carry on adjusting from there."""
        self.publish("Picking up where the last reading left off...")
        sol = self.shoot()
        if sol is None:
            self.publish("No solve, so nothing picked up. Hands off the mount and try again.")
            return
        self.axis_cam = sol.matrix.T @ axis_with_error(alt_err, az_err, self.site)
        self.remember()
        self.trail.clear()
        self.mode = "adjust"
        self.show_error(sol.matrix @ self.axis_cam, sol, "Adjusting: turn the bolts, the numbers follow.")

    def show_error(self, axis: np.ndarray, sol: Solution, message: str, **extra) -> None:
        alt_err, az_err = error_of(axis, self.site)
        if self.mode == "adjust":
            self.trail.append((round(az_err, 2), round(alt_err, 2)))
            del self.trail[:-200]
        self.publish(message, alt_err=round(alt_err, 1), az_err=round(az_err, 1),
                     solved_at=time.time(), solve_s=round(sol.seconds, 1),
                     centre=f"alt {sol.alt:.1f}, az {sol.az:.1f}", **extra)

    def take_point(self) -> None:
        self.publish(f"Point {len(self.points) + 1}: exposing and solving...")
        sol = self.shoot()
        if sol is None:
            self.publish("No solve: no stars matched. Try a longer exposure, check focus "
                         "and that the cap is off, then Take point again.")
            return
        self.points.append(sol)
        got = axis_from_points(self.points, self.site)
        if got is None:
            if len(self.points) == 1:
                self.publish(f"Point 1 solved in {sol.seconds:.0f} s. Now turn the RA axis 30 degrees "
                             "or more (Dec stays locked) and tap Take point.",
                             solved_at=time.time(), centre=f"alt {sol.alt:.1f}, az {sol.az:.1f}")
            else:
                self.points.pop()
                self.publish(f"That was under {MIN_TURN:.0f} degrees from the last point: "
                             "turn RA further and tap Take point.")
            return
        axis, turn, spread = got
        self.axis_cam = sol.matrix.T @ axis
        self.remember()
        more = ("Take a third point after another turn to check this, or tap Start adjusting."
                if len(self.points) == 2 else
                f"The points agree to {spread:.1f} arcmin. Tap Start adjusting.")
        self.show_error(axis, sol, f"Axis found from {len(self.points)} points ({turn:.0f} degrees of turn). " + more,
                        turn=round(turn, 1), spread=round(spread, 1))

    def adjust_once(self) -> None:
        sol = self.shoot(quick=True)
        if sol is None:
            self.publish("That frame was smeared: hands off the mount for a few seconds.")
            return
        assert self.axis_cam is not None
        self.show_error(sol.matrix @ self.axis_cam, sol, "Adjusting: turn the bolts, the numbers follow.")

    def run(self) -> None:
        while self.running:
            try:
                if self.want_seed:
                    alt_err, az_err = self.want_seed
                    self.want_seed = None
                    self.seed(alt_err, az_err)
                elif self.want_point:
                    self.want_point = False
                    self.mode = "measure"
                    self.take_point()
                elif self.mode == "adjust" and self.axis_cam is not None:
                    self.adjust_once()
                else:
                    time.sleep(0.2)
            except Exception as err:  # keep serving; show the reason on the page
                self.publish(f"error: {err}")
                time.sleep(2)

    def act(self, what: str) -> None:
        if what == "point":
            if self.mode == "adjust":
                # A point taken after the bolts have moved would spoil the axis.
                self.publish("Still adjusting. Pause first if you mean to measure again.")
            else:
                self.want_point = True
        elif what == "adjust":
            if self.axis_cam is None:
                self.publish("Take at least two points first.")
            else:
                self.trail.clear()
                self.mode = "adjust"
                self.publish("Adjusting: first frame coming.")
        elif what.startswith("seed="):
            alt_err, az_err = (float(v) for v in what[5:].split(","))
            self.want_seed = (alt_err, az_err)
        elif what == "pause":
            self.mode = "measure"
            self.publish("Paused. Start adjusting to go on, or Start over.")
        elif what == "restart":
            self.mode = "measure"
            self.points.clear()
            self.trail.clear()
            self.axis_cam = None
            if self.state_path and os.path.exists(self.state_path):
                os.remove(self.state_path)
            with self.lock:
                self.state = {}
            self.publish("Started over. Tap Take point.")
        elif what.startswith("exp="):
            value = float(what[4:])
            if value in EXPOSURES:
                self.exposure = value
                self.publish()


PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Polar alignment</title><style>
body{background:#000;color:#c33;font-family:sans-serif;text-align:center;margin:0 auto;padding:8px;max-width:520px}
.row{display:flex;gap:6px}.cell{flex:1;border:1px solid #400;border-radius:8px;padding:6px 2px}
.num{font-size:min(13vw,64px);line-height:1.05;font-weight:bold}
.lab{font-size:min(4vw,16px)}.dir{font-size:min(4.6vw,19px);color:#f88;min-height:1.3em}
#msg{font-size:min(4.5vw,18px);margin:8px 4px;min-height:2.8em;color:#f66}
#sub{font-size:min(3.8vw,15px);margin:4px;color:#933}
canvas{width:100%;max-width:340px}
img{width:100%;border:1px solid #400;display:none;margin-top:6px}
button{background:#200;color:#c33;border:1px solid #600;font-size:min(4.5vw,18px);padding:10px 12px;margin:3px;border-radius:8px}
button.on{background:#600;color:#fbb}button.big{font-size:min(5.5vw,22px);padding:12px 16px}
#note{display:none;background:#300;color:#fbb;border:2px solid #c33;border-radius:8px;padding:8px 10px;margin:4px 2px 8px;font-size:min(5vw,20px);text-align:left;white-space:pre-wrap}
#noteage{display:block;font-size:min(3.6vw,14px);color:#c66;margin-top:4px}
input{background:#200;color:#fbb;border:1px solid #600;border-radius:8px;font-size:min(4.5vw,18px);padding:10px;width:62%}
</style></head><body>
<div id="note"><span id="notetext"></span><span id="noteage"></span></div>
<div class="row">
<div class="cell"><div class="lab">ALTITUDE</div><div class="num" id="alt">--</div><div class="dir" id="altd"></div></div>
<div class="cell"><div class="lab">AZIMUTH</div><div class="num" id="az">--</div><div class="dir" id="azd"></div></div>
</div>
<div id="sub"></div><div id="msg"></div>
<canvas id="plot" width="340" height="340"></canvas>
<div><button class="big" id="pt" onclick="act('point')">Take point</button>
<button class="big" id="adj" onclick="act(adjusting?'pause':'adjust')">Start adjusting</button></div>
<div id="exp"></div>
<div><button onclick="if(confirm('Start over?'))act('restart')">Start over</button>
<button onclick="if(confirm('Stop the page?'))act('stop')">Stop</button></div>
<div><input id="rep" placeholder="Message Claude" enterkeyhint="send" onkeydown="if(event.key==='Enter')say()"><button onclick="say()">Send</button></div>
<div id="sent" class="lab"></div>
<img id="view" alt="">
<script>
const EXP=__EXPOSURES__;let last=-1,adjusting=false;
function act(a){fetch('/do?'+a)}
function say(){const r=document.getElementById('rep'),t=r.value.trim();if(!t)return;fetch('/reply?text='+encodeURIComponent(t)).then(()=>{document.getElementById('sent').textContent='sent: '+t;r.value=''}).catch(()=>{document.getElementById('sent').textContent='NOT sent, try again'})}
function shownote(s){const n=document.getElementById('note');if(!s.note){n.style.display='none';return}
 n.style.display='block';document.getElementById('notetext').textContent=s.note;
 const m=Math.max(0,Math.round((Date.now()/1000-s.note_at)/60));
 document.getElementById('noteage').textContent='Claude, '+(m<1?'just now':m+' min ago')}
function fmt(v){return (v==null)?'--':Math.abs(v).toFixed(Math.abs(v)<10?1:0)+"'"}
function col(v){return v==null?'#c33':(Math.abs(v)<=2?'#3c3':(Math.abs(v)<=10?'#cc3':'#c33'))}
function draw(s){const c=document.getElementById('plot'),g=c.getContext('2d'),W=c.width,m=W/2;
 g.clearRect(0,0,W,W);if(s.alt_err==null)return;
 const r=Math.max(Math.hypot(s.alt_err,s.az_err),...(s.trail||[]).map(p=>Math.hypot(p[0],p[1])));
 let full=5;for(const f of [5,10,20,40,80,160,320,640,1280])if(r>full*0.9)full=f*2;
 const k=(m-18)/full;g.strokeStyle='#500';g.fillStyle='#933';g.font='12px sans-serif';
 for(const f of [0.25,0.5,1]){g.beginPath();g.arc(m,m,full*f*k,0,7);g.stroke();g.fillText((full*f)+"'",m+3,m-full*f*k-3)}
 g.beginPath();g.moveTo(m,4);g.lineTo(m,W-4);g.moveTo(4,m);g.lineTo(W-4,m);g.stroke();
 g.fillText('high',m+4,14);g.fillText('low',m+4,W-6);g.fillText('W',6,m-4);g.fillText('E',W-14,m-4);
 const t=s.trail||[];if(t.length>1){g.strokeStyle='#733';g.beginPath();
  t.forEach((p,i)=>{const x=m+p[0]*k,y=m-p[1]*k;i?g.lineTo(x,y):g.moveTo(x,y)});g.stroke()}
 g.fillStyle=col(Math.hypot(s.alt_err,s.az_err));g.beginPath();g.arc(m+s.az_err*k,m-s.alt_err*k,7,0,7);g.fill()}
async function tick(){try{const s=await (await fetch('/stats')).json();
 shownote(s);adjusting=s.mode==='adjust';
 document.getElementById('adj').textContent=adjusting?'Pause':'Start adjusting';
 document.getElementById('adj').className='big'+(adjusting?' on':'');
 document.getElementById('pt').style.display=adjusting?'none':'';
 document.getElementById('msg').textContent=s.message||'';
 const a=document.getElementById('alt'),z=document.getElementById('az');
 a.textContent=fmt(s.alt_err);z.textContent=fmt(s.az_err);a.style.color=col(s.alt_err);z.style.color=col(s.az_err);
 document.getElementById('altd').textContent=s.alt_err==null?'':(s.alt_err>0?'too high: lower it':'too low: raise it');
 document.getElementById('azd').textContent=s.az_err==null?'':(s.az_err>0?'too far east: go west':'too far west: go east');
 let sub='points '+s.points;
 if(s.solved_at)sub+=' \\u00b7 last solve '+Math.max(0,Math.round(Date.now()/1000-s.solved_at))+' s ago';
 if(s.solve_s)sub+=' ('+s.solve_s+' s)';
 if(s.centre)sub+=' \\u00b7 camera at '+s.centre;
 document.getElementById('sub').textContent=sub;
 document.getElementById('exp').innerHTML=EXP.map(e=>'<button class="'+(e==s.exposure?'on':'')+'" onclick="act(\\'exp='+e+'\\')">'+e+' s</button>').join('');
 draw(s);
 if(s.n&&s.n!==last){last=s.n;const im=document.getElementById('view');im.src='/view.png?'+s.n;im.style.display='block'}
 }catch(e){document.getElementById('msg').textContent='no answer from the box'}
 setTimeout(tick,700)}
tick();
</script></body></html>"""


def handler(polar: Polar, server_box: list):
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
                self.send("text/html; charset=utf-8",
                          PAGE.replace("__EXPOSURES__", json.dumps(EXPOSURES)).encode())
            elif self.path == "/stats":
                with polar.lock:
                    state = dict(polar.state)
                self.send("application/json", json.dumps({**state, **note.note()}).encode())
            elif self.path.startswith("/reply?"):
                text = parse_qs(urlparse(self.path).query).get("text", [""])[0]
                note.reply(text)
                self.send("text/plain", b"ok")
            elif self.path.startswith("/view.png"):
                with polar.lock:
                    self.send("image/png", polar.image)
            elif self.path.startswith("/do?"):
                what = self.path[4:]
                if what == "stop":
                    polar.running = False
                    threading.Thread(target=server_box[0].shutdown, daemon=True).start()
                else:
                    polar.act(what)
                self.send("text/plain", b"ok")
            else:
                self.send_error(404)
    return Handler


def site_from(a: argparse.Namespace) -> EarthLocation:
    lat, lon = a.lat, a.lon
    if lat is None or lon is None:
        import indi
        lat_s = indi.getprop("EQMod Mount.GEOGRAPHIC_COORD.LAT")
        lon_s = indi.getprop("EQMod Mount.GEOGRAPHIC_COORD.LONG")
        if lat_s is None or lon_s is None:
            raise SystemExit("no site: give --lat and --lon (degrees, east positive)")
        lat, lon = float(lat_s), float(lon_s)
    if lon > 180:
        lon -= 360
    return EarthLocation(lat=lat * u.deg, lon=lon * u.deg, height=a.height * u.m)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--camera", default="ZWO CCD ASI1600MM Pro")
    p.add_argument("--port", type=int, default=8081)
    p.add_argument("--exposure", type=float, default=1.0)
    p.add_argument("--lat", type=float, help="site latitude, degrees (default: the mount driver's)")
    p.add_argument("--lon", type=float, help="site longitude, degrees east")
    p.add_argument("--height", type=float, default=150.0)
    p.add_argument("--folder", default=os.path.expanduser("~/frames/polar"))
    p.add_argument("--solve", metavar="FITS", help="solve one full-size frame, print it and exit")
    a = p.parse_args()
    site = site_from(a)

    if a.solve:
        full = np.asarray(fits.getdata(a.solve), dtype=np.float32)
        h, w = full.shape[0] // BINNING * BINNING, full.shape[1] // BINNING * BINNING
        small = full[:h, :w].reshape(h // BINNING, BINNING, w // BINNING, BINNING).mean(axis=(1, 3))
        when = time.time()
        date = fits.getheader(a.solve).get("DATE-OBS")
        if date:
            when = Time(date, scale="utc").unix
        sol = solve_frame(small, when, site, SCALE * BINNING, None)
        if sol is None:
            raise SystemExit("no solution")
        print(f"centre RA {sol.ra:.4f} Dec {sol.dec:.4f} (ICRS), alt {sol.alt:.2f} az {sol.az:.2f}, "
              f"solved in {sol.seconds:.1f} s")
        return

    camera = focus_page.IndiCamera(a.camera, a.folder)
    polar = Polar(camera, site, a.exposure, os.path.join(a.folder, "axis.json"))
    box: list = []
    server = ThreadingHTTPServer(("0.0.0.0", a.port), handler(polar, box))
    box.append(server)
    worker = threading.Thread(target=polar.run, daemon=True)
    worker.start()
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    print(f"polar alignment page on port {a.port}; Ctrl-C to stop", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        polar.running = False
        worker.join(timeout=60)
        camera.close()
        print("stopped; camera back to full frame", flush=True)


if __name__ == "__main__":
    main()
