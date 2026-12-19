#!/usr/bin/env python3
"""Slew to a target and centre it by plate solving.

  goto.py "5h35m17s -5d23m28s"            J2000, sexagesimal or degrees
  goto.py "83.82 -5.39" --tolerance 1

Slews, takes a short frame with the main camera, solves it, and if the field
centre is further than --tolerance arcminutes from the target, syncs the
mount on where it really is and slews again (up to --tries times). The first
slew of a night can land many degrees off (the home position is set by eye);
one sync cures that.

Guiding is stopped first if PHD2 is guiding. Frames for the solver are taken
through --solve-slot (the luminance filter) and the wheel is put back after.
Do not run it while a capture run is using the camera.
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
    time.sleep(4)  # let the mount settle
    path = indi.expose(CAMERA, exposure, folder, "goto")
    full = np.asarray(fits.getdata(path), dtype=np.float32)
    b = pp.BINNING
    h, w = full.shape[0] // b * b, full.shape[1] // b * b
    small = full[:h, :w].reshape(h // b, b, w // b, b).mean(axis=(1, 3))
    sol = pp.solve_frame(small, time.time(), where, pp.SCALE * b, (hint.ra.deg, hint.dec.deg))
    if sol is None:
        return None
    return SkyCoord(sol.ra * u.deg, sol.dec * u.deg)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("target", help='J2000 position, e.g. "5h35m17s -5d23m28s"')
    p.add_argument("--tolerance", type=float, default=2.0, help="arcminutes")
    p.add_argument("--tries", type=int, default=3)
    p.add_argument("--exposure", type=float, default=2.0)
    p.add_argument("--solve-slot", type=int, default=1)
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
    slot_before = indi.getprop(f"{WHEEL}.FILTER_SLOT.FILTER_SLOT_VALUE")
    if slot_before and int(float(slot_before)) != a.solve_slot:
        indi.set_filter(WHEEL, a.solve_slot)
    off = None
    try:
        for attempt in range(1, a.tries + 1):
            state = slew(*jnow(target, where))
            say(f"slew {attempt}: {state}")
            if state == "Alert":
                sys.exit("the mount refused the slew")
            here = where_now(folder, a.exposure, where, target)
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
        if slot_before and int(float(slot_before)) != a.solve_slot:
            indi.set_filter(WHEEL, int(float(slot_before)))
    side = "west" if indi.getprop(f"{MOUNT}.TELESCOPE_PIER_SIDE.PIER_WEST") == "On" else "east"
    say(f"done: tracking {indi.getprop(f'{MOUNT}.TELESCOPE_TRACK_STATE.TRACK_ON')}, pier side {side}")


if __name__ == "__main__":
    main()
