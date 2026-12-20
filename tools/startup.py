#!/usr/bin/env python3
"""Connect every device after a boot and print what the rig looks like.

INDI starts its drivers at boot but leaves each device disconnected. This
connects the power ports, both cameras, the filter wheel and the mount, and
reports their state. Devices that are not plugged in are reported, not fatal.

The 12 V output that feeds the main camera's cooler (output 1) is switched
on before the camera connects: connected the other way round on 2026-12-19,
a -10 C set point ran on past -19 C until the camera was reconnected. If
the camera is already connected with the output off, it is reconnected.
The cooler may start as soon as the camera connects with the output on:
the driver's saved config holds `CCD_COOLER` On and applies it on connecting
(2026-12-20, in daylight: 21 C down to 6 C at 33% within minutes, and again
after a reconnect with a 20 C set point sent). Harmless at night, where a
-10 C set point follows; by day, switch output 1 off after testing.

After `endnight.py` has parked it, the mount connects parked (EQMod keeps
the state across power cycles) and refuses GoTos, so it is unparked here,
which moves nothing. Only once its clock checks out: a mount on the wrong
sidereal time is left parked.

It also sends the mount the box's time and checks the mount's sidereal time
against the true one. On 2026-12-11 EQMod's sidereal time ran 3.4 h fast all
night although its UTC read right: the first GoTo landed 30 degrees off, the
meridian side of every target was misjudged, and at 03:47 the horizon limit
stopped tracking on a target well above the horizon. Re-sending the time
cured it. The Pi has no clock battery: it boots on the time it shut down,
and NTP corrects it some seconds after INDI has started.

  startup.py            connect, set the mount's clock, and report
  startup.py --status   report only
  startup.py --clock    only set and check the mount's clock (any time)

Exits 1 if a device that is present did not connect or the mount's clock is
wrong.
"""
from __future__ import annotations

import datetime as dt
import subprocess
import sys
import time

import indi

POWER = "ASI Power"
MAIN = "ZWO CCD ASI1600MM Pro"
GUIDE = "ZWO CCD ASI120MC-S"
WHEEL = "ZWO EFW"
MOUNT = "EQMod Mount"
LST_TOLERANCE = 0.01  # hours of sidereal time (36 s)
COOLER_PORT = 0       # ASI Power port index 0 = the 12 V output marked 1


def box_clock_synced() -> bool:
    r = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                       capture_output=True, text=True, check=False)
    return r.stdout.strip() == "yes"


def true_lst(lon_east: float) -> float:
    """Local mean sidereal time in hours by the box's clock (the USNO formula:
    good to a second, far finer than the hours-scale error it is here for)."""
    days = time.time() / 86400.0 + 2440587.5 - 2451545.0
    return (18.697374558 + 24.06570982441908 * days + lon_east / 15.0) % 24.0


def lst_error() -> float | None:
    """The mount's sidereal time minus the true one, in hours (-12 to 12)."""
    lst = indi.getprop(f"{MOUNT}.TIME_LST.LST")
    lon = indi.getprop(f"{MOUNT}.GEOGRAPHIC_COORD.LONG")  # degrees east, 0-360
    if lst is None or lon is None:
        return None
    return (float(lst) - true_lst(float(lon)) + 12.0) % 24.0 - 12.0


def describe(err: float | None) -> str:
    if err is None:
        return "unreadable"
    if abs(err) < 0.1:
        return f"{err * 3600:+.0f} s"
    return f"{err:+.2f} h"


def set_mount_clock() -> bool:
    """Send the mount the box's time, then check its sidereal time; one retry."""
    if not box_clock_synced():
        print("  BOX CLOCK NOT SYNCED: NTP has not set it yet, so the mount was not sent it.\n"
              "  Wait for `timedatectl` to say synchronized, then run startup.py again.")
        return False
    before = lst_error()
    err = None
    for _ in range(2):
        now = dt.datetime.now(dt.timezone.utc)
        offset = time.localtime().tm_gmtoff / 3600
        indi.setprop(f"{MOUNT}.TIME_UTC.UTC={now:%Y-%m-%dT%H:%M:%S};OFFSET={offset:g}")
        time.sleep(3)  # EQMod updates TIME_LST on its next poll
        err = lst_error()
        if err is not None and abs(err) <= LST_TOLERANCE:
            break
    ok = err is not None and abs(err) <= LST_TOLERANCE
    print(f"  mount clock: sidereal time was {describe(before)} off, now {describe(err)}"
          + ("" if ok else "  ** WRONG: do not slew; check the site and time **"))
    return ok


def cooler_supply_on() -> str:
    """Switch on the cooler's 12 V output, before the main camera connects."""
    p = COOLER_PORT
    if not indi.connected(POWER):
        return f"  12 V output {p + 1}: ASI Power not connected, left as it was"
    if indi.getprop(f"{POWER}.ONOFF{p}.ONOFF{p}ON") == "On":
        return f"  12 V output {p + 1} (cooler supply) already on"
    camera_was_up = indi.connected(MAIN)
    indi.setprop(f"{POWER}.DEV{p}.DEV{p}1=On")   # its device type: camera
    indi.setprop(f"{POWER}.ONOFF{p}.ONOFF{p}ON=On")
    time.sleep(2)
    note = f"  12 V output {p + 1} (cooler supply) switched on"
    if camera_was_up:
        indi.setprop(f"{MAIN}.CONNECTION.DISCONNECT=On")
        time.sleep(3)
        note += "; the main camera was already connected, so it is reconnected"
    return note


def unpark(clock_ok: bool) -> str:
    if indi.getprop(f"{MOUNT}.TELESCOPE_PARK.PARK") != "On":
        return "  mount not parked"
    if not clock_ok:
        return "  mount left parked: its clock is wrong"
    indi.setprop(f"{MOUNT}.TELESCOPE_PARK.UNPARK=On")
    end = time.time() + 15
    while time.time() < end:
        if indi.getprop(f"{MOUNT}.TELESCOPE_PARK.UNPARK") == "On":
            return "  mount unparked (it does not move)"
        time.sleep(0.5)
    return "  ** MOUNT STILL PARKED: GoTos will be refused **"


def main() -> None:
    if "--clock" in sys.argv[1:]:
        if not indi.connected(MOUNT):
            sys.exit("the mount is not connected")
        sys.exit(0 if set_mount_clock() else 1)
    report_only = "--status" in sys.argv[1:]
    rows = []
    notes = []
    for dev in (POWER, MAIN, GUIDE, WHEEL, MOUNT):
        if indi.getprop(f"{dev}.CONNECTION.CONNECT") is None:
            rows.append((dev, "not present"))
            continue
        if dev == MAIN and not report_only:
            notes.append(cooler_supply_on())
        up = indi.connected(dev) if report_only else indi.connect(dev)
        rows.append((dev, "connected" if up else "NOT connected"))
    for dev, state in rows:
        print(f"{dev:24s} {state}")
    for note in notes:
        print(note)
    clock_ok = True
    if indi.connected(MOUNT) and not report_only:
        clock_ok = set_mount_clock()
        print(unpark(clock_ok))

    if indi.connected(MAIN) and not report_only:
        # Full frame, unbinned: a focus or flats run that was cut short can
        # leave the camera reading a box or binned.
        w = int(float(indi.getprop(f"{MAIN}.CCD_INFO.CCD_MAX_X")))
        h = int(float(indi.getprop(f"{MAIN}.CCD_INFO.CCD_MAX_Y")))
        indi.setprop(f"{MAIN}.CCD_BINNING.HOR_BIN=1;VER_BIN=1")
        indi.setprop(f"{MAIN}.CCD_FRAME.X=0;Y=0;WIDTH={w};HEIGHT={h}")
    if indi.connected(MAIN):
        fw = indi.getprop(f"{MAIN}.CCD_FRAME.WIDTH")
        fh = indi.getprop(f"{MAIN}.CCD_FRAME.HEIGHT")
        fb = indi.getprop(f"{MAIN}.CCD_BINNING.HOR_BIN")
        print(f"  main camera frame: {float(fw):.0f} x {float(fh):.0f}, bin {float(fb):.0f}")
        t = indi.getprop(f"{MAIN}.CCD_TEMPERATURE.CCD_TEMPERATURE_VALUE")
        c = indi.getprop(f"{MAIN}.CCD_COOLER_POWER.CCD_COOLER_VALUE")
        print(f"  main camera: sensor {float(t):.1f} C, cooler {float(c):.0f}%")
    if indi.connected(WHEEL):
        slot = indi.getprop(f"{WHEEL}.FILTER_SLOT.FILTER_SLOT_VALUE")
        name = indi.getprop(f"{WHEEL}.FILTER_NAME.FILTER_SLOT_NAME_{slot}")
        print(f"  filter wheel: slot {slot} ({name})")
    if indi.connected(POWER):
        on = [str(i + 1) for i in range(4)
              if indi.getprop(f"{POWER}.ONOFF{i}.ONOFF{i}ON") == "On"]
        print(f"  12 V outputs on: {', '.join(on) if on else 'none'}")
    if indi.connected(MOUNT):
        ra = float(indi.getprop(f"{MOUNT}.EQUATORIAL_EOD_COORD.RA"))
        dec = float(indi.getprop(f"{MOUNT}.EQUATORIAL_EOD_COORD.DEC"))
        track = indi.getprop(f"{MOUNT}.TELESCOPE_TRACK_STATE.TRACK_ON")
        park = indi.getprop(f"{MOUNT}.TELESCOPE_PARK.PARK")
        print(f"  mount: RA {ra:.4f} h, Dec {dec:+.3f} deg, tracking {track}, parked {park}")
        if report_only:
            err = lst_error()
            clock_ok = err is not None and abs(err) <= LST_TOLERANCE
            print(f"  mount sidereal time off by {describe(err)}" + ("" if clock_ok else "  ** WRONG **"))
    if not clock_ok or any(state == "NOT connected" for _, state in rows):
        sys.exit(1)


if __name__ == "__main__":
    main()
