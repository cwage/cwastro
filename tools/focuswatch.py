#!/usr/bin/env python3
"""Watch a night's subs and say when the scope needs refocusing.

The focuser on this rig is turned by hand, so the useful thing software can
do is tell you when to go out and turn it. For every new FITS file in the
folder this measures the stars, logs one line, and raises an alert when the
recent subs have grown soft against the best this night has shown through
the same filter.

  focuswatch.py DIR                    watch DIR until stopped
  focuswatch.py DIR --once             measure what is there and exit
  focuswatch.py --test-alert           send one test page and exit

Alerts are always printed. They are also posted to an ntfy topic when one
is configured: NTFY_TOPIC (and optionally NTFY_SERVER, default
https://ntfy.sh), or a whole NTFY_URL, from the environment or from
~/.config/cwastro/env (KEY=VALUE lines; --env-file to use another file).
On ntfy.sh the topic name is the only secret, so keep that file out of git.

Stretched stars are a tracking or guiding problem, not focus, so a sub
whose stars are elongated is logged but not counted toward a focus alert.
"""
from __future__ import annotations

import argparse
import csv
import glob
import os
import statistics
import sys
import time
import urllib.request

from astropy.io import fits

import stars


def measure_sub(path: str, scale: float) -> dict | None:
    with fits.open(path, memmap=False) as hdul:
        data, header = hdul[0].data, hdul[0].header
    if data is None or data.ndim != 2:
        return None
    full = 65535 if data.dtype.kind == "u" or data.max() > 4095 else float(data.max())
    found = stars.find(data, radius=12, full_scale=full, limit=80)
    s = stars.summary(found)
    if s is None:
        return None
    return {
        "file": os.path.basename(path),
        "time": str(header.get("DATE-OBS", ""))[:19],
        "filter": str(header.get("FILTER", "none")).strip() or "none",
        "exposure": header.get("EXPTIME", header.get("EXPOSURE", "")),
        "stars": int(s["stars"]),
        "fwhm_px": round(s["fwhm"], 2),
        "fwhm_arcsec": round(s["fwhm"] * scale, 2),
        "hfd_px": round(s["hfd"], 2),
        "elongation": round(s["elongation"], 2),
    }


def load_env(path: str) -> None:
    """KEY=VALUE lines from a file into the environment; real env wins."""
    try:
        lines = open(os.path.expanduser(path)).read().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def ntfy_url() -> str | None:
    if os.environ.get("NTFY_URL"):
        return os.environ["NTFY_URL"]
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return None
    return os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/") + "/" + topic


def notify(url: str | None, text: str) -> None:
    print(f"ALERT {text}", flush=True)
    if not url:
        return
    try:
        req = urllib.request.Request(url, data=text.encode(), method="POST",
                                     headers={"Title": "Focus", "Priority": "high"})
        urllib.request.urlopen(req, timeout=10).close()
    except Exception as err:  # an alert that cannot be sent must not stop the watch
        print(f"could not post the alert: {err}", flush=True)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("folder", nargs="?")
    p.add_argument("--scale", type=float, default=1.82, help="arcseconds per pixel")
    p.add_argument("--window", type=int, default=5, help="subs averaged for the verdict")
    p.add_argument("--growth", type=float, default=1.25,
                   help="alert when the recent median is this many times the night's best")
    p.add_argument("--max-elongation", type=float, default=1.8,
                   help="subs more stretched than this are not judged for focus")
    p.add_argument("--min-stars", type=int, default=8)
    p.add_argument("--log", help="CSV to append to (default: DIR/focuswatch.csv)")
    p.add_argument("--env-file", default="~/.config/cwastro/env",
                   help="file of KEY=VALUE lines holding NTFY_TOPIC")
    p.add_argument("--test-alert", action="store_true", help="send one test page and exit")
    p.add_argument("--once", action="store_true", help="measure existing subs and exit")
    p.add_argument("--recursive", action="store_true", help="include sub-folders")
    a = p.parse_args()

    load_env(a.env_file)
    url = ntfy_url()
    if a.test_alert:
        if not url:
            sys.exit("no ntfy topic configured: set NTFY_TOPIC in " + a.env_file)
        notify(url, "test from focuswatch: alerts from the rig will arrive like this")
        return
    if not a.folder:
        p.error("a folder to watch is required")
    print("alerts: " + ("printed and posted to ntfy" if url else "printed only (no ntfy topic set)"),
          flush=True)
    folder = os.path.expanduser(a.folder)
    log = a.log or os.path.join(folder, "focuswatch.csv")
    pattern = os.path.join(folder, "**" if a.recursive else "", "*.fit*")
    seen: set[str] = set()
    recent: dict[str, list[float]] = {}   # per filter: FWHM of the last judged subs
    best: dict[str, float] = {}           # per filter: best window median so far
    alerted: dict[str, bool] = {}
    fields = ["file", "time", "filter", "exposure", "stars", "fwhm_px",
              "fwhm_arcsec", "hfd_px", "elongation", "verdict"]
    new_log = not os.path.exists(log)

    with open(log, "a", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        if new_log:
            writer.writeheader()
        while True:
            paths = [f for f in glob.glob(pattern, recursive=a.recursive) if f not in seen]
            # Oldest first; skip anything still being written.
            paths.sort(key=os.path.getmtime)
            for path in paths:
                if not a.once and time.time() - os.path.getmtime(path) < 3:
                    continue
                seen.add(path)
                try:
                    row = measure_sub(path, a.scale)
                except Exception as err:
                    print(f"{os.path.basename(path)}: unreadable ({err})", flush=True)
                    continue
                if row is None or row["stars"] < a.min_stars:
                    print(f"{os.path.basename(path)}: too few stars to judge", flush=True)
                    continue
                flt = row["filter"]
                if row["elongation"] > a.max_elongation:
                    verdict = "stretched"
                else:
                    window = recent.setdefault(flt, [])
                    window.append(row["fwhm_px"])
                    del window[:-a.window]
                    verdict = "ok"
                    if len(window) == a.window:
                        now = statistics.median(window)
                        best[flt] = min(best.get(flt, now), now)
                        if now > a.growth * best[flt]:
                            verdict = "soft"
                            if not alerted.get(flt):
                                alerted[flt] = True
                                notify(url, f"refocus: filter {flt} stars at {now:.1f} px, "
                                               f"best tonight {best[flt]:.1f} px")
                        else:
                            alerted[flt] = False
                row["verdict"] = verdict
                writer.writerow(row)
                fh.flush()
                print(f"{row['time'][11:]} {flt:>6} {row['stars']:3d} stars  "
                      f"FWHM {row['fwhm_px']:5.2f} px ({row['fwhm_arcsec']:.1f}\")  "
                      f"elong {row['elongation']:.2f}  {verdict}", flush=True)
            if a.once:
                break
            time.sleep(5)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
