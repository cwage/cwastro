#!/usr/bin/env python3
"""Test GoTo plate solves on saved monochrome frames and shorter exposure estimates.

Use DARK LIGHT [LIGHT@SECONDS ...]. Only the median of the dark is used, as
a pedestal. The defaults model 16-bit ASI1600 frames at gain 200. Use the
same camera settings and binning throughout. No device connection is made.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import numpy as np
from astropy import units as u
from astropy.coordinates import SkyCoord
from astropy.io import fits
from numpy.typing import NDArray

import polar_page as pp

Frame = NDArray[np.float32]


def shorten(
    image: Frame,
    pedestal: float,
    seconds: float,
    target: float,
    adu_per_electron: float,
    read_noise: float,
    rng: np.random.Generator,
) -> Frame:
    """Scale a linear exposure and restore the missing shot and read noise in ADU."""
    if not 0 < target < seconds or not np.isfinite(seconds):
        raise ValueError("simulated exposure must be positive and shorter than EXPTIME")
    if not (0 < adu_per_electron < np.inf and 0 <= read_noise < np.inf):
        raise ValueError("check the ADU per electron and the read noise")
    k = target / seconds
    signal = image - pedestal
    # Variance in ADU². Scaling the input already retains k² of the original
    # variance. We want k times the original shot variance and all the read variance.
    missing = adu_per_electron * np.maximum(signal, 0) * k * (1 - k)
    missing += (read_noise * adu_per_electron) ** 2 * (1 - k**2)
    noise = rng.standard_normal(image.shape, dtype=np.float32) * np.sqrt(missing)
    return np.asarray(pedestal + k * signal + noise, dtype=np.float32)


def solve(image: Frame, hint: SkyCoord, scale: float) -> float | None:
    """Use the GoTo binning and hint, returning the solved offset in arcminutes."""
    b = pp.BINNING
    h, w = image.shape
    if min(h, w) < b:
        raise ValueError("frame too small for solver binning")
    data = image[: h // b * b, : w // b * b]
    small = data.reshape(h // b, b, w // b, b).mean(axis=(1, 3))
    wcs = pp.solve_wcs(small, scale * b, (hint.ra.deg, hint.dec.deg))
    if wcs is None:
        return None
    height, width = small.shape
    centre = wcs.pixel_to_world((width - 1) / 2, (height - 1) / 2).icrs
    return float(centre.separation(hint).arcmin)


def load(path: Path) -> tuple[Frame, fits.Header]:
    image, header = fits.getdata(path, header=True)
    frame = np.asarray(image, dtype=np.float32)
    if frame.ndim != 2 or not frame.size or not np.isfinite(frame).all():
        raise ValueError(f"expected a finite monochrome frame in {path}")
    return frame, header


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dark", type=Path)
    parser.add_argument("lights", nargs="+", metavar="LIGHT[@SECONDS]")
    parser.add_argument("--adu-per-electron", type=float, default=32.3, help="in the FITS scale")
    parser.add_argument("--read-noise", type=float, default=1.3, help="RMS electrons")
    parser.add_argument("--scale", type=float, default=pp.SCALE, help="arcsec per input pixel")
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args(argv)
    if not 0 < args.scale < np.inf:
        parser.error("scale must be positive and finite")
    failed = False
    try:
        rng = np.random.default_rng(args.seed)
        dark, calibration = load(args.dark)
        pedestal = float(np.median(dark))
        shape = dark.shape
        del dark
        for spec in args.lights:
            name, simulate, requested = spec.partition("@")
            path = Path(name)
            image, header = load(path)
            if image.shape != shape:
                raise ValueError(f"{path} and dark have different dimensions")
            for key in ("GAIN", "OFFSET", "XBINNING", "YBINNING"):
                if key in header and key in calibration and header[key] != calibration[key]:
                    raise ValueError(f"{key} differs between {path} and dark")
            hint = SkyCoord(header["OBJCTRA"], header["OBJCTDEC"], unit=(u.hourangle, u.deg))
            seconds = float(header["EXPTIME"])
            if not 0 < seconds < np.inf:
                raise ValueError(f"invalid EXPTIME in {path}")
            label = f"{path.name} {seconds:g}s real"
            if simulate:
                target = float(requested)
                image = shorten(
                    image, pedestal, seconds, target, args.adu_per_electron, args.read_noise, rng
                )
                label = f"{path.name} {target:g}s simulated from {seconds:g}s"
            sky = float(np.median(image)) - pedestal
            start = time.monotonic()
            offset = solve(image, hint, args.scale)
            elapsed = time.monotonic() - start
            failed |= offset is None
            verdict = "NO SOLVE" if offset is None else f"solved, {offset:.1f} arcmin from header"
            print(f"{label}  sky {sky:.1f} ADU  {verdict} ({elapsed:.1f}s)", flush=True)
    except (KeyError, ValueError, OSError) as error:
        parser.error(str(error))
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
