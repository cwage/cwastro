#!/usr/bin/env python3
"""Compare the frames of a filter survey (see filter_survey.sh).

  filter_compare.py ~/frames/2026-12-11/filters

For each filter: sky level, number of stars, their width and roundness. Then
the same stars are matched between filters, and slots 5 and 6 are told apart
by colour: a star that is brighter in red than in blue is also brighter
through SII (672 nm) than through OIII (501 nm).
"""
from __future__ import annotations

import glob
import os
import re
import sys

import numpy as np
from astropy.io import fits

import stars


def load(path: str):
    with fits.open(path) as hdul:
        return np.asarray(hdul[0].data, dtype=np.float64), hdul[0].header


def real_stars(frame: np.ndarray, limit: int = 400) -> list:
    """Hot pixels measure under 1.8 px wide; leave them out."""
    return [s for s in stars.find(frame, full_scale=65535, limit=limit) if s.fwhm > 1.8]


def main() -> None:
    folder = os.path.expanduser(sys.argv[1])
    groups: dict[str, list[str]] = {}
    for path in sorted(glob.glob(os.path.join(folder, "*.fits"))):
        m = re.match(r".+?_(.+)_([\d.]+)s_\d+\.fits$", os.path.basename(path))
        if m:
            groups.setdefault(m.group(1), []).append(path)
    first: dict[str, tuple[list, float]] = {}
    print(f"{'filter':8s} {'exp':>5s} {'gain':>5s} {'frames':>6s} {'sky':>7s} {'stars':>6s} {'width px':>9s} {'long/short':>10s}")
    for label, paths in groups.items():
        rows = []
        for i, path in enumerate(paths):
            frame, header = load(path)
            found = real_stars(frame)
            if i == 0:
                first[label] = (found, float(header.get("EXPTIME", 1)))
            if found:
                rows.append((np.median(frame[::7, ::7]), len(found), np.median([s.fwhm for s in found]),
                             np.median([s.elongation for s in found])))
        if rows:
            sky, n, width, elong = np.median(np.array(rows), axis=0)
            print(f"{label:8s} {header.get('EXPTIME', 0):5.0f} {header.get('GAIN', 0):5.0f} {len(paths):6d} "
                  f"{sky:7.0f} {n:6.0f} {width:9.2f} {elong:10.2f}")

    def matched(a: str, b: str) -> tuple[np.ndarray, np.ndarray]:
        """Flux per second of the stars found in both filters' first frames."""
        sa, ea = first[a]
        sb, eb = first[b]
        if not sa or not sb:
            return np.array([]), np.array([])
        xy = np.array([(s.x, s.y) for s in sb])
        fa, fb = [], []
        for s in sa:
            d = np.hypot(xy[:, 0] - s.x, xy[:, 1] - s.y)
            j = int(np.argmin(d))
            if d[j] < 6:
                fa.append(s.flux / ea)
                fb.append(sb[j].flux / eb)
        return np.array(fa), np.array(fb)

    if all(k in first for k in ("R", "B", "slot5", "slot6")):
        # Stars seen in all four: build the list from R, then match the rest to it.
        base, _ = first["R"]
        table = []
        for s in base:
            row = [s.flux / first["R"][1]]
            for other in ("B", "slot5", "slot6"):
                found, exp = first[other]
                if not found:
                    break
                xy = np.array([(t.x, t.y) for t in found])
                d = np.hypot(xy[:, 0] - s.x, xy[:, 1] - s.y)
                j = int(np.argmin(d))
                if d[j] >= 6:
                    break
                row.append(found[j].flux / exp)
            else:
                table.append(row)
        t = np.array(table)
        if len(t) >= 8:
            colour = np.log10(t[:, 0] / t[:, 1])          # red over blue
            ratio = np.log10(t[:, 2] / t[:, 3])           # slot 5 over slot 6
            r = float(np.corrcoef(colour, ratio)[0, 1])
            slope = float(np.polyfit(colour, ratio, 1)[0])
            print(f"\n{len(t)} stars seen through R, B, slot 5 and slot 6.")
            print(f"slot5/slot6 against red/blue: correlation {r:+.2f}, slope {slope:+.2f}")
            if abs(r) < 0.3:
                print("no clear trend: cannot tell the two apart from these stars")
            elif r > 0:
                print("redder stars are brighter through slot 5: slot 5 is SII, slot 6 is OIII")
            else:
                print("redder stars are brighter through slot 6: slot 6 is SII, slot 5 is OIII")
        else:
            print(f"\nonly {len(t)} stars in common through R, B, slot 5 and slot 6: too few to tell")
    for a, b in (("L", "R"), ("L", "G"), ("L", "B"), ("Ha", "slot5"), ("Ha", "slot6")):
        if a in first and b in first:
            fa, fb = matched(a, b)
            if len(fa):
                print(f"{b}/{a} star flux per second: median {np.median(fb / fa):.3f} ({len(fa)} stars)")


if __name__ == "__main__":
    main()
