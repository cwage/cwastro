#!/usr/bin/env python3
"""Take a run of light frames with the main camera, one after another.

  capture.py NAME --slot 7 --label Ha --exposure 60 --until 20:15 --dither 2
  capture.py NAME --exposure 120 --count 30

Frames go to ~/frames/<evening date>/NAME/ as NAME_LABEL_EXPs_NNN.fits. The
filter slot, gain and offset are set first if given, and left alone if not.
The run ends at --until (local time; a time earlier than now means tomorrow),
after --count frames, or when the file ~/frames/STOP appears (it finishes the
frame in hand first). One line per frame goes to capture.log in the folder.

--dither N asks PHD2 to dither before every Nth frame and waits until guiding
has settled. Guiding otherwise holds the stars on the same pixels all night,
so the sensor's fixed pattern adds up in the stack instead of averaging out.
A dither that PHD2 refuses (not guiding) or that does not settle is logged
and the run goes on.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import time

import indi
import phd2

CAMERA = "ZWO CCD ASI1600MM Pro"
WHEEL = "ZWO EFW"
MOUNT = "EQMod Mount"
STOP = os.path.expanduser("~/frames/STOP")


def evening() -> str:
    """The date the night started on: before noon still counts as yesterday."""
    return (dt.datetime.now() - dt.timedelta(hours=12)).strftime("%Y-%m-%d")


def end_time(text: str | None) -> float | None:
    if not text:
        return None
    now = dt.datetime.now()
    hour, minute = (int(v) for v in text.split(":"))
    end = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if end <= now:
        end += dt.timedelta(days=1)
    return end.timestamp()


def dither(pixels: float) -> str:
    """Dither through PHD2 and wait for it to settle; returns a line for the
    log. Never raises: a missed dither costs one frame's offset, not the run.
    A fresh connection each time, as one held open between dithers would pile
    up the guide events nobody reads."""
    start = time.time()
    try:
        p = phd2.Phd2()
        try:
            state = p.call("get_app_state")
            if state != "Guiding":
                return f"dither skipped: PHD2 is {state}"
            why = p.dither(pixels)
        finally:
            p.close()
    except (OSError, RuntimeError) as err:  # OSError covers ConnectionError and timeouts
        return f"dither FAILED: {err}"
    return f"dither {pixels:g} px: {why or 'settled'} after {time.time() - start:.0f} s"


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("name")
    p.add_argument("--exposure", type=float, default=60.0)
    p.add_argument("--slot", type=int, help="filter wheel slot")
    p.add_argument("--label", default="", help="filter label for the file names, e.g. Ha")
    p.add_argument("--gain", type=int)
    p.add_argument("--offset", type=int)
    p.add_argument("--count", type=int)
    p.add_argument("--until", metavar="HH:MM")
    p.add_argument("--dark", action="store_true", help="tag the frames as darks (cap the scope first)")
    p.add_argument("--dither", type=int, default=0, metavar="N",
                   help="dither through PHD2 before every Nth frame (0: never)")
    p.add_argument("--dither-pixels", type=float, default=3.0,
                   help="largest dither step, in guide-camera pixels (3 is about 8 main-camera pixels)")
    a = p.parse_args()
    if a.dark and a.dither:
        p.error("--dither makes no sense with --dark")
    frame_type = "FRAME_DARK" if a.dark else "FRAME_LIGHT"

    folder = os.path.expanduser(f"~/frames/{evening()}/{a.name}")
    os.makedirs(folder, exist_ok=True)
    log = open(os.path.join(folder, "capture.log"), "a", buffering=1)

    def say(text: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {text}"
        print(line, flush=True)
        log.write(line + "\n")

    if a.slot:
        indi.set_filter(WHEEL, a.slot)
    if a.gain is not None:
        indi.setprop(f"{CAMERA}.CCD_CONTROLS.Gain={a.gain}")
    if a.offset is not None:
        indi.setprop(f"{CAMERA}.CCD_CONTROLS.Offset={a.offset}")
    # So the headers carry the mount's position and the wheel's slot.
    indi.setprop(f"{CAMERA}.ACTIVE_DEVICES.ACTIVE_TELESCOPE={MOUNT};ACTIVE_FILTER={WHEEL}")

    label = f"_{a.label}" if a.label else ""
    prefix = f"{a.name}{label}_{a.exposure:g}s"
    stop_at = end_time(a.until)
    say(f"start: {prefix}, {frame_type}, slot {indi.getprop(f'{WHEEL}.FILTER_SLOT.FILTER_SLOT_VALUE')}, "
        f"gain {indi.getprop(f'{CAMERA}.CCD_CONTROLS.Gain')}, offset {indi.getprop(f'{CAMERA}.CCD_CONTROLS.Offset')}, "
        f"until {a.until or '-'}, count {a.count or '-'}, "
        f"dither {f'every {a.dither}, {a.dither_pixels:g} px' if a.dither else 'off'}, into {folder}")
    taken = 0
    try:
        while True:
            if os.path.exists(STOP):
                say("stop file found")
                os.remove(STOP)
                break
            if a.count and taken >= a.count:
                break
            if stop_at and time.time() + a.exposure > stop_at:
                break
            if a.dither and taken and taken % a.dither == 0:
                say(dither(a.dither_pixels))
                if stop_at and time.time() + a.exposure > stop_at:
                    break
            path = indi.expose(CAMERA, a.exposure, folder, prefix, frame_type)
            taken += 1
            say(f"frame {taken}: {os.path.basename(path)}  sensor "
                f"{indi.getprop(f'{CAMERA}.CCD_TEMPERATURE.CCD_TEMPERATURE_VALUE')} C  "
                f"tracking {indi.getprop(f'{MOUNT}.TELESCOPE_TRACK_STATE.TRACK_ON')}")
    except Exception as err:
        say(f"FAILED after {taken} frames: {err}")
        raise
    say(f"done: {taken} frames")


if __name__ == "__main__":
    main()
