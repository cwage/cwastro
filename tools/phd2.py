#!/usr/bin/env python3
"""Talk to PHD2's server (port 4400) from the command line.

  phd2.py state                 application state and what is connected
  phd2.py connect | disconnect  connect PHD2 to the guide camera and mount
  phd2.py loop [MS]             start looping exposures, optionally set MS
  phd2.py stop                  stop looping or guiding
  phd2.py guide                 pick a star, calibrate if needed, and guide
  phd2.py stats [SECONDS]       listen to the guide steps (default 60 s) and
                                print the RMS error in arcseconds
  phd2.py dither [PIXELS]       dither by up to PIXELS guide-camera pixels
                                (default 3) and wait until guiding settles
  phd2.py call METHOD [JSON]    any other server method, params as JSON
"""
from __future__ import annotations

import json
import socket
import sys
import time

# Dither settling: the guide error has to stay under PIXELS (guide-camera
# pixels, about 4.8" here) for TIME seconds, or PHD2 gives up after TIMEOUT.
DITHER_SETTLE = {"pixels": 0.8, "time": 6, "timeout": 60}


class Phd2:
    def __init__(self, host: str = "localhost", port: int = 4400) -> None:
        self.sock = socket.create_connection((host, port), timeout=5)
        self.sock.settimeout(60)
        self.buf = b""
        self.n = 0

    def close(self) -> None:
        self.sock.close()

    def _fill(self) -> None:
        """Read until the buffer holds a whole line."""
        while b"\n" not in self.buf:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("PHD2 closed the connection")
            self.buf += chunk

    def call(self, method: str, params=None):
        self.n += 1
        msg = {"method": method, "params": params if params is not None else [], "id": self.n}
        self.sock.sendall((json.dumps(msg) + "\r\n").encode())
        while True:
            self._fill()
            line, self.buf = self.buf.split(b"\n", 1)
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("id") == self.n:   # anything else is an event; skip it
                if "error" in d:
                    raise RuntimeError(f"{method}: {d['error']}")
                return d.get("result")

    def next_event(self, until: float) -> dict | None:
        """The next event PHD2 sends, or None once the clock passes UNTIL."""
        while time.time() < until:
            self.sock.settimeout(max(0.1, min(5.0, until - time.time())))
            try:
                self._fill()
            except TimeoutError:
                continue
            finally:
                self.sock.settimeout(60)
            line, self.buf = self.buf.split(b"\n", 1)
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if "Event" in d:
                return d
        return None

    def dither(self, pixels: float = 3.0, settle: dict | None = None) -> str:
        """Dither by up to PIXELS guide-camera pixels on each axis and wait for
        guiding to settle. Returns "" once settled, else what went wrong. PHD2
        only dithers while guiding; otherwise the call raises RuntimeError."""
        settle = settle or DITHER_SETTLE
        self.call("dither", {"amount": pixels, "raOnly": False, "settle": settle})
        until = time.time() + settle["timeout"] + 30
        while (d := self.next_event(until)) is not None:
            if d["Event"] == "SettleDone":
                if d.get("Status") == 0:
                    return ""
                return f"did not settle: {d.get('Error') or 'no reason given'}"
        return "PHD2 sent no SettleDone"


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    cmd, args = sys.argv[1], sys.argv[2:]
    p = Phd2()
    if cmd == "state":
        print("state:", p.call("get_app_state"))
        print("equipment:", json.dumps(p.call("get_current_equipment")))
        print("pixel scale:", p.call("get_pixel_scale"), "arcsec/px")
    elif cmd == "connect":
        p.call("set_connected", [True]); print("connected:", p.call("get_connected"))
    elif cmd == "disconnect":
        if p.call("get_app_state") != "Stopped":
            p.call("stop_capture")
            for _ in range(60):
                if p.call("get_app_state") == "Stopped":
                    break
                time.sleep(0.5)
        p.call("set_connected", [False]); print("connected:", p.call("get_connected"))
    elif cmd == "loop":
        if args:
            p.call("set_exposure", [int(args[0])])
        p.call("loop"); print("state:", p.call("get_app_state"))
    elif cmd == "stop":
        p.call("stop_capture")
        # stop_capture returns at once; the loop ends with the current frame.
        for _ in range(60):
            if p.call("get_app_state") == "Stopped":
                break
            time.sleep(0.5)
        print("state:", p.call("get_app_state"))
    elif cmd == "guide":
        settle = {"pixels": 1.5, "time": 10, "timeout": 120}
        p.call("guide", {"settle": settle, "recalibrate": False}); print("state:", p.call("get_app_state"))
    elif cmd == "stats":
        seconds = float(args[0]) if args else 60.0
        scale = p.call("get_pixel_scale")
        ra, dec, snr = [], [], []
        end = time.time() + seconds
        while (d := p.next_event(end)) is not None:
            if d["Event"] == "GuideStep":
                ra.append(d["RADistanceRaw"]); dec.append(d["DECDistanceRaw"]); snr.append(d.get("SNR", 0))
            elif d["Event"] in ("StarLost", "GuidingStopped", "Alert"):
                print("event:", json.dumps(d))
        if not ra:
            print("no guide steps in", seconds, "s; state:", p.call("get_app_state"))
        else:
            rms = lambda v: (sum(x * x for x in v) / len(v)) ** 0.5
            r, dd = rms(ra) * scale, rms(dec) * scale
            print(f"{len(ra)} steps: RMS RA {r:.2f} arcsec, Dec {dd:.2f}, total {(r * r + dd * dd) ** 0.5:.2f}; "
                  f"peak RA {max(abs(x) for x in ra) * scale:.1f}, Dec {max(abs(x) for x in dec) * scale:.1f}; "
                  f"star SNR {sum(snr) / len(snr):.0f}")
    elif cmd == "dither":
        start = time.time()
        why = p.dither(float(args[0]) if args else 3.0)
        print(f"{why or 'settled'} after {time.time() - start:.0f} s")
    elif cmd == "call":
        print(json.dumps(p.call(args[0], json.loads(args[1]) if len(args) > 1 else None)))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
