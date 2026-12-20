#!/usr/bin/env python3
"""Slew to a target and centre it by plate solving.

  goto.py "5h35m17s -5d23m28s"            J2000, sexagesimal or degrees
  goto.py "83.82 -5.39" --tolerance 1

Slews, takes a short frame with the main camera, solves it, and if the field
centre is further than --tolerance arcminutes from the target, syncs the
mount on where it really is and slews again (up to --tries times). The first
slew of a night can land many degrees off (the home position is set by eye);
one sync cures that.

Guiding is stopped first if PHD2 is guiding. Do not run it while a capture
run is using the camera.

The solver's frames are taken through the filter already in place, so a
GoTo or a meridian flip never moves the wheel: on 2026-12-20 the flip at
00:30 went to L for its solve, the frosted wheel would not go back to Hα,
and the SII block that was to follow never ran. Through a narrowband filter
(slots 5-7) the frame is longer; if it does not solve, one more at twice the
length is tried, and the frames are taken at gain 200 (the driver starts at
0; --gain overrides), with the camera's gain put back after. Broadband
frames keep the camera's gain as it is. --solve-slot N solves through slot
N instead and puts the wheel back after, as before.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
import time

import numpy as np
from astropy import units as u
from astropy.coordinates import TETE, EarthLocation, SkyCoord
from astropy.io import fits
from astropy.time import Time

import indi
import polar_page as pp

CAMERA = "ZWO CCD ASI1600MM Pro"
WHEEL = "ZWO EFW"
MOUNT = "EQMod Mount"
NARROWBAND = {5, 6, 7}   # OIII, SII, Hα (the slot table is in the README)
BROAD_EXPOSURE = 2.0     # seconds, L/R/G/B
NARROW_EXPOSURE = 10.0   # seconds, OIII/SII/Hα
NARROW_GAIN = 200


def say(text: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {text}", flush=True)


def site() -> EarthLocation:
    lat = float(indi.getprop(f"{MOUNT}.GEOGRAPHIC_COORD.LAT"))
    lon = float(indi.getprop(f"{MOUNT}.GEOGRAPHIC_COORD.LONG"))
    return EarthLocation(lat=lat * u.deg, lon=(lon - 360 if lon > 180 else lon) * u.deg, height=150 * u.m)


def jnow(coord: SkyCoord, where: EarthLocation) -> tuple[float, float]:
    """The mount works in the equinox of date."""
    now = coord.transform_to(TETE(obstime=Time.now(), location=where))
    return float(now.ra.hour), float(now.dec.deg)


def stop_guiding() -> None:
    try:
        from phd2 import Phd2
        p = Phd2()
        state = p.call("get_app_state")
        if state not in ("Stopped",):
            p.call("stop_capture")
            for _ in range(60):
                if p.call("get_app_state") == "Stopped":
                    break
                time.sleep(0.5)
            say(f"PHD2 was {state}; stopped")
    except OSError:
        pass  # PHD2 not running


def slew(ra_hours: float, dec_deg: float, timeout: float = 180) -> str:
    indi.setprop(f"{MOUNT}.ON_COORD_SET.TRACK=On")
    indi.setprop(f"{MOUNT}.EQUATORIAL_EOD_COORD.RA={ra_hours:.6f};DEC={dec_deg:.5f}")
    start = time.time()
    state = "Busy"
    while time.time() - start < timeout:
        time.sleep(1)
        state = indi.getprop(f"{MOUNT}.EQUATORIAL_EOD_COORD._STATE") or "?"
        if state != "Busy" and time.time() - start > 2:
            break
    return state


def sync(ra_hours: float, dec_deg: float) -> None:
    indi.setprop(f"{MOUNT}.ON_COORD_SET.SYNC=On")
    indi.setprop(f"{MOUNT}.EQUATORIAL_EOD_COORD.RA={ra_hours:.6f};DEC={dec_deg:.5f}")
    time.sleep(2)
    indi.setprop(f"{MOUNT}.ON_COORD_SET.TRACK=On")


def where_now(folder: str, exposure: float, where: EarthLocation, hint: SkyCoord) -> SkyCoord | None:
    """Where the camera points: a frame, solved; if it does not solve, one
    more at twice the exposure (thin cloud, a faint field, a dim filter)."""
    time.sleep(4)  # let the mount settle
    for seconds in (exposure, exposure * 2):
        path = indi.expose(CAMERA, seconds, folder, "goto")
        full = np.asarray(fits.getdata(path), dtype=np.float32)
        b = pp.BINNING
        h, w = full.shape[0] // b * b, full.shape[1] // b * b
        small = full[:h, :w].reshape(h // b, b, w // b, b).mean(axis=(1, 3))
        sol = pp.solve_frame(small, time.time(), where, pp.SCALE * b, (hint.ra.deg, hint.dec.deg))
        if sol is not None:
            return SkyCoord(sol.ra * u.deg, sol.dec * u.deg)
        say(f"no solve from a {seconds:g} s frame")
    return None


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("target", help='J2000 position, e.g. "5h35m17s -5d23m28s"')
    p.add_argument("--tolerance", type=float, default=2.0, help="arcminutes")
    p.add_argument("--tries", type=int, default=3)
    p.add_argument("--exposure", type=float,
                   help=f"seconds per solve frame (default {BROAD_EXPOSURE:g} broadband, "
                        f"{NARROW_EXPOSURE:g} narrowband)")
    p.add_argument("--gain", type=int,
                   help=f"gain for the solve frames (default {NARROW_GAIN} narrowband, "
                        "the camera's own setting broadband)")
    p.add_argument("--solve-slot", type=int,
                   help="solve through this slot and put the wheel back after "
                        "(default: the filter in place; the wheel does not move)")
    a = p.parse_args()

    target = SkyCoord(a.target, unit=(u.hourangle, u.deg) if "h" in a.target or ":" in a.target else u.deg)
    where = site()
    evening = (dt.datetime.now() - dt.timedelta(hours=12)).strftime("%Y-%m-%d")
    folder = os.path.expanduser(f"~/frames/{evening}/goto")
    w = int(float(indi.getprop(f"{CAMERA}.CCD_INFO.CCD_MAX_X")))
    h = int(float(indi.getprop(f"{CAMERA}.CCD_INFO.CCD_MAX_Y")))
    indi.setprop(f"{CAMERA}.CCD_BINNING.HOR_BIN=1;VER_BIN=1")
    indi.setprop(f"{CAMERA}.CCD_FRAME.X=0;Y=0;WIDTH={w};HEIGHT={h}")

    stop_guiding()
    raw = indi.getprop(f"{WHEEL}.FILTER_SLOT.FILTER_SLOT_VALUE")
    slot_before = int(float(raw)) if raw else None
    move = a.solve_slot is not None and slot_before is not None and slot_before != a.solve_slot
    slot = a.solve_slot if a.solve_slot is not None else slot_before
    narrow = slot in NARROWBAND
    exposure = a.exposure or (NARROW_EXPOSURE if narrow else BROAD_EXPOSURE)
    gain = a.gain if a.gain is not None else (NARROW_GAIN if narrow else None)
    gain_before = indi.getprop(f"{CAMERA}.CCD_CONTROLS.Gain")
    moved = f" (the wheel moved from {slot_before})" if move else ""
    shown = gain if gain is not None else f"{float(gain_before or 0):g}"
    say(f"solving through slot {slot}{moved}: {exposure:g} s frames at gain {shown}")
    off = None
    try:
        if move:
            indi.set_filter(WHEEL, a.solve_slot)
        if gain is not None:
            indi.setprop(f"{CAMERA}.CCD_CONTROLS.Gain={gain}")
        for attempt in range(1, a.tries + 1):
            state = slew(*jnow(target, where))
            say(f"slew {attempt}: {state}")
            if state == "Alert":
                sys.exit("the mount refused the slew")
            here = where_now(folder, exposure, where, target)
            if here is None:
                say("no plate solve (cloud, trees, or not tracking?)")
                sys.exit(2)
            off = here.separation(target).arcmin
            say(f"at {here.to_string('hmsdms', precision=0)}, {off:.1f} arcmin from the target")
            if off <= a.tolerance:
                break
            sync(*jnow(here, where))
        else:
            say(f"still {off:.1f} arcmin off after {a.tries} tries")
    finally:
        if gain is not None and gain_before is not None:
            indi.setprop(f"{CAMERA}.CCD_CONTROLS.Gain={float(gain_before):g}")
        if move and slot_before is not None:
            indi.set_filter(WHEEL, slot_before)
    side = "west" if indi.getprop(f"{MOUNT}.TELESCOPE_PIER_SIDE.PIER_WEST") == "On" else "east"
    say(f"done: tracking {indi.getprop(f'{MOUNT}.TELESCOPE_TRACK_STATE.TRACK_ON')}, pier side {side}")


if __name__ == "__main__":
    main()
