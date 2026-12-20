#!/usr/bin/env python3
"""End the night on the box itself: stop the capture run and guiding, park the
mount, warm the camera and switch its cooler off.

  endnight.py --at 05:00     wait until then (local time), then do it
  endnight.py                do it now

Run it as a user unit so it outlives the SSH session and does not need the
network (linger must be on for the user):

  systemd-run --user --unit=endnight ~/cwastro/tools/endnight.py --at 05:00

and cancel it with `systemctl --user stop endnight`. On 2026-12-12 the box
lost its Wi-Fi at 04:52; the park, warm-up and cooler-off planned for 05:15
were to be sent from the workstation and never were, and the mount tracked
on past the end of the night.

Steps, each logged, none stopping the ones after it:
1. Freeze any blocks.sh so it starts no further block, touch ~/frames/STOP so
   capture.py ends after the frame in hand, wait for it (kill it after --wait
   seconds), then end blocks.sh.
2. Stop PHD2.
3. Park the mount at its saved park position; if that does not finish, stop
   all motion and tracking.
4. Warm the camera 5 C at a time, a step every 90 s, until the cooler idles,
   then switch the cooler off and 12 V output 1 (its supply). Whether the
   cooler is running is read from the driver's cooler switch, or, when the
   driver does not offer one, from output 1 and the cooler's power.

The box stays on, so the night's last frames can still be copied off. The log
goes to stdout and to ~/frames/<evening>/endnight.log.
"""
from __future__ import annotations

import argparse
import datetime as dt
import math
import os
import signal
import subprocess
import time

import indi
import phd2

MAIN = "ZWO CCD ASI1600MM Pro"
MOUNT = "EQMod Mount"
POWER = "ASI Power"
COOLER_PORT = 0          # ASI Power's index for the 12 V output marked 1
STOP = os.path.expanduser("~/frames/STOP")
EVENING = (dt.datetime.now() - dt.timedelta(hours=12)).strftime("%Y-%m-%d")
LOG = os.path.expanduser(f"~/frames/{EVENING}/endnight.log")


def say(text: str) -> None:
    line = f"{time.strftime('%H:%M:%S')} {text}"
    print(line, flush=True)
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def start_time(text: str) -> float:
    """HH:MM today, or tomorrow if that has passed; up to 5 min past is now."""
    now = dt.datetime.now()
    hour, minute = (int(v) for v in text.split(":"))
    at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if at < now - dt.timedelta(minutes=5):
        at += dt.timedelta(days=1)
    return at.timestamp()


def pids(script: str) -> list[int]:
    """Processes running SCRIPT itself: "bash ./blocks.sh ..." or "python3
    ./capture.py ...". A plain `pgrep -f blocks.sh` also matches any shell whose
    command line merely names the script, such as an SSH session's `bash -c`
    (in testing it froze and killed the session that had started the run)."""
    pattern = "^[^ ]*(bash|python3?) [^ ]*" + script.replace(".", "\\.") + "( |$)"
    r = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True, check=False)
    return [int(p) for p in r.stdout.split()]


def signal_all(found: list[int], sig: int) -> None:
    for pid in found:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass


def stop_capture(wait: float) -> None:
    blocks = pids("blocks.sh")
    signal_all(blocks, signal.SIGSTOP)  # frozen, it cannot start the next block
    if pids("capture.py"):
        open(STOP, "w").close()
        say(f"capture running: STOP file set, waiting up to {wait:.0f} s for the frame in hand")
        end = time.time() + wait
        while pids("capture.py") and time.time() < end:
            time.sleep(2)
        left = pids("capture.py")
        if left:
            say(f"capture still running after {wait:.0f} s: killing it and aborting the exposure")
            signal_all(left, signal.SIGTERM)
            indi.setprop(f"{MAIN}.CCD_ABORT_EXPOSURE.ABORT=On")
        else:
            say("capture ended")
    else:
        say("no capture running")
    if blocks:
        signal_all(blocks, signal.SIGTERM)
        signal_all(blocks, signal.SIGCONT)
        say("blocks.sh ended")
    if os.path.exists(STOP):  # a killed capture leaves it; the next run must not see it
        os.remove(STOP)


def stop_guiding() -> None:
    try:
        p = phd2.Phd2()
        try:
            state = p.call("get_app_state")
            if state != "Stopped":
                p.call("stop_capture")
                for _ in range(60):
                    if p.call("get_app_state") == "Stopped":
                        break
                    time.sleep(0.5)
            say(f"PHD2 was {state}, now {p.call('get_app_state')}")
        finally:
            p.close()
    except (OSError, RuntimeError) as err:
        say(f"PHD2: {err}")


def park() -> None:
    if not indi.connected(MOUNT):
        say("mount not connected: not parked")
        return
    if indi.getprop(f"{MOUNT}.TELESCOPE_PARK.PARK") == "On":
        say("mount already parked")
        return
    indi.setprop(f"{MOUNT}.TELESCOPE_PARK.PARK=On")
    say("parking")
    end = time.time() + 300
    while time.time() < end:
        time.sleep(3)
        if (indi.getprop(f"{MOUNT}.TELESCOPE_PARK.PARK") == "On"
                and indi.getprop(f"{MOUNT}.TELESCOPE_PARK._STATE") == "Ok"):
            say("mount parked")
            return
    say("park did not finish in 5 min: aborting motion and stopping tracking")
    indi.setprop(f"{MOUNT}.TELESCOPE_ABORT_MOTION.ABORT=On")
    time.sleep(2)
    indi.setprop(f"{MOUNT}.TELESCOPE_TRACK_STATE.TRACK_OFF=On")
    say(f"tracking now {indi.getprop(f'{MOUNT}.TELESCOPE_TRACK_STATE.TRACK_ON')}")


def cooler_running() -> tuple[bool, str]:
    """Whether the camera's cooler is running, and what that was judged by.

    The driver's on/off switch (CCD_COOLER) is the plain answer, but it is not
    always there: on 2026-12-19 it never appeared, not with 12 V output 1 on
    nor after the camera was reconnected, while a CCD_TEMPERATURE set point
    ran the cooler all the same. Without it, go by output 1 (the cooler's
    supply: with it off the cooler cannot run, and its power figure then reads
    a meaningless 56-100%) and by the cooler's power.
    """
    switch = indi.getprop(f"{MAIN}.CCD_COOLER.COOLER_ON")
    if switch is not None:
        return switch == "On", f"cooler switch {switch}"
    if indi.connected(POWER):
        port = indi.getprop(f"{POWER}.ONOFF{COOLER_PORT}.ONOFF{COOLER_PORT}ON")
        if port != "On":
            return False, f"no cooler switch, 12 V output {COOLER_PORT + 1} off"
    power = float(indi.getprop(f"{MAIN}.CCD_COOLER_POWER.CCD_COOLER_VALUE") or 0)
    return power > 2, f"no cooler switch, cooler power {power:.0f}%"


def warm_camera(step: float = 5.0, every: float = 90.0, top: float = 20.0) -> None:
    if not indi.connected(MAIN):
        say("main camera not connected: not warmed")
        return
    running, why = cooler_running()
    if running:
        say(f"warming the camera ({why})")
        sensor = float(indi.getprop(f"{MAIN}.CCD_TEMPERATURE.CCD_TEMPERATURE_VALUE") or 0)
        target = (math.floor(sensor / step) + 1) * step
        while target <= top:
            indi.setprop(f"{MAIN}.CCD_TEMPERATURE.CCD_TEMPERATURE_VALUE={target:g}")
            time.sleep(every)
            power = float(indi.getprop(f"{MAIN}.CCD_COOLER_POWER.CCD_COOLER_VALUE") or 0)
            say(f"set {target:g} C: sensor "
                f"{indi.getprop(f'{MAIN}.CCD_TEMPERATURE.CCD_TEMPERATURE_VALUE')} C, cooler {power:.0f}%")
            if power <= 2:  # the sensor sits at the set point unaided: as warm as the air
                break
            target += step
        if indi.getprop(f"{MAIN}.CCD_COOLER.COOLER_ON") is not None:
            indi.setprop(f"{MAIN}.CCD_COOLER.COOLER_OFF=On")
            say("cooler off")
        else:
            say("no cooler switch: the cooler stops with its supply")
    else:
        say(f"cooler not running ({why})")
    if indi.connected(POWER):
        time.sleep(2)
        indi.setprop(f"{POWER}.ONOFF{COOLER_PORT}.ONOFF{COOLER_PORT}OFF=On")
        say(f"12 V output {COOLER_PORT + 1} off")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--at", metavar="HH:MM", help="local time to start; default now")
    p.add_argument("--wait", type=float, default=240,
                   help="seconds to let the frame in hand finish (default 240: a 60 s frame plus a dither)")
    p.add_argument("--no-park", action="store_true", help="leave the mount as it is")
    p.add_argument("--no-warm", action="store_true", help="leave the camera cooled")
    a = p.parse_args()
    if a.at:
        at = start_time(a.at)
        say(f"waiting until {dt.datetime.fromtimestamp(at):%Y-%m-%d %H:%M}")
        while time.time() < at:
            time.sleep(min(30.0, max(0.0, at - time.time())))
    say("ending the night")
    steps = [("stop capture", lambda: stop_capture(a.wait)), ("stop guiding", stop_guiding)]
    steps.append(("park", (lambda: say("not parking (--no-park)")) if a.no_park else park))
    steps.append(("warm camera", (lambda: say("not warming the camera (--no-warm)")) if a.no_warm else warm_camera))
    failed = []
    for name, step in steps:
        try:
            step()
        except Exception as err:  # noqa: BLE001 - one step must not cost the park or the warm-up
            say(f"{name} FAILED: {err!r}")
            failed.append(name)
    say("night ended; the box stays on" + (f" ({', '.join(failed)} failed)" if failed else ""))


if __name__ == "__main__":
    main()
