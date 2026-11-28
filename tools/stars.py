"""Find stars in a frame and measure how tight they are. numpy only.

Two measures of size, both in pixels:

- HFD, the half-flux diameter: twice the mean distance of a star's light
  from its centre. It keeps falling smoothly all the way into focus, even
  when the star is a doughnut, so it is the number to focus by.
- FWHM, the width at half maximum of the star's radial profile: the usual
  figure for judging subs once the scope is near focus.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

SATURATED = 0.92  # fraction of the frame's maximum possible value


@dataclass
class Star:
    x: float
    y: float
    peak: float      # above background
    flux: float      # above background, inside the aperture
    hfd: float
    fwhm: float
    elongation: float  # long axis over short axis, 1 = round


def sky(frame: np.ndarray) -> tuple[float, float]:
    """Background level and its noise, from a sparse sample of the frame."""
    sample = frame[::7, ::7].astype(np.float64)
    med = float(np.median(sample))
    mad = float(np.median(np.abs(sample - med)))
    return med, max(1.4826 * mad, 1e-6)


def measure(frame: np.ndarray, x: float, y: float, radius: int,
            full_scale: float | None = None) -> Star | None:
    """Measure the star nearest (x, y) inside a box of the given radius.

    Returns None if the box runs off the frame, the star is saturated, or
    nothing in the box stands clear of the background.
    """
    h, w = frame.shape
    cx, cy = int(round(x)), int(round(y))
    r = int(radius)
    if cx - r < 0 or cy - r < 0 or cx + r >= w or cy + r >= h:
        return None
    box = frame[cy - r:cy + r + 1, cx - r:cx + r + 1].astype(np.float64)
    if full_scale and box.max() >= SATURATED * full_scale:
        return None
    # Local background from the box's border, so a nebula under the star
    # does not count as starlight.
    border = np.concatenate([box[0], box[-1], box[1:-1, 0], box[1:-1, -1]])
    bg = float(np.median(border))
    noise = max(1.4826 * float(np.median(np.abs(border - bg))), 1e-6)
    img = box - bg
    img[img < 2.0 * noise] = 0.0   # keep the noise floor out of the sums
    yy, xx = np.mgrid[-r:r + 1, -r:r + 1].astype(np.float64)
    inside = xx * xx + yy * yy <= r * r
    img = np.where(inside, img, 0.0)
    flux = float(img.sum())
    if flux <= 0 or img.max() < 5.0 * noise:
        return None
    # Centroid, then everything about that centre.
    mx = float((img * xx).sum() / flux)
    my = float((img * yy).sum() / flux)
    dx, dy = xx - mx, yy - my
    dist = np.hypot(dx, dy)
    hfd = 2.0 * float((img * dist).sum() / flux)
    peak = float(img.max())
    # Shape from the core only (above a quarter of the peak): second moments
    # over the whole box are ruled by a bright star's faint wings.
    core = np.where(img >= 0.25 * peak, img, 0.0)
    cflux = float(core.sum())
    sxx = float((core * dx * dx).sum() / cflux)
    syy = float((core * dy * dy).sum() / cflux)
    sxy = float((core * dx * dy).sum() / cflux)
    half = (sxx + syy) / 2.0
    diff = np.hypot((sxx - syy) / 2.0, sxy)
    big, small = half + diff, max(half - diff, 1e-9)
    return Star(cx + mx, cy + my, peak, flux, hfd, _half_max_width(img, dist),
                float(np.sqrt(big / small)))


def _half_max_width(img: np.ndarray, dist: np.ndarray) -> float:
    """Full width at half maximum from the star's radial profile.

    The mean brightness in half-pixel rings about the centre, followed
    outward to where it first drops below half its central value. Measured
    this way a bright star's wings do not widen the figure, as they do with
    second moments (5.4 px against 3.0 on a 2019 frame from this scope).
    """
    ring = np.minimum((dist * 2.0).astype(np.int64), dist.shape[0])
    total = np.bincount(ring.ravel(), weights=img.ravel())
    count = np.bincount(ring.ravel())
    profile = total / np.maximum(count, 1)
    centre = float(profile[:2].max())
    if centre <= 0:
        return 0.0
    below = np.nonzero(profile < 0.5 * centre)[0]
    below = below[below > 0]
    if len(below) == 0:
        return float(dist.shape[0])
    i = int(below[0])
    hi, lo = float(profile[i - 1]), float(profile[i])
    frac = (hi - 0.5 * centre) / (hi - lo) if hi > lo else 0.0
    # Ring i spans radii i/2 to (i+1)/2; its middle is at (i + 0.5) / 2.
    radius = ((i - 1) + 0.5 + frac) / 2.0
    return 2.0 * radius


def brightest(frame: np.ndarray, radius: int,
              full_scale: float | None = None, margin: int | None = None) -> Star | None:
    """The brightest unsaturated star in the frame, measured."""
    found = find(frame, radius=radius, full_scale=full_scale, limit=1, margin=margin)
    return found[0] if found else None


def find(frame: np.ndarray, radius: int = 12, threshold: float = 8.0,
         full_scale: float | None = None, limit: int = 60,
         margin: int | None = None) -> list[Star]:
    """Up to `limit` stars, brightest first, each measured in its own box."""
    h, w = frame.shape
    bg, noise = sky(frame)
    margin = radius + 2 if margin is None else margin
    # Look for peaks on a 4x4 block maximum: quick on a 16-megapixel frame.
    hb, wb = h // 4, w // 4
    blocks = frame[:hb * 4, :wb * 4].reshape(hb, 4, wb, 4).max(axis=(1, 3))
    ys, xs = np.nonzero(blocks > bg + threshold * noise)
    if len(ys) == 0:
        return []
    # Enough candidates that a field's saturated stars, which come first and
    # are all rejected, cannot use them up.
    order = np.argsort(blocks[ys, xs])[::-1][:max(limit * 40, 2000)]
    taken: list[tuple[float, float]] = []
    stars: list[Star] = []
    for i in order:
        by, bx = int(ys[i]), int(xs[i])
        cell = frame[by * 4:by * 4 + 4, bx * 4:bx * 4 + 4]
        oy, ox = np.unravel_index(int(np.argmax(cell)), cell.shape)
        px, py = bx * 4 + int(ox), by * 4 + int(oy)
        if px < margin or py < margin or px >= w - margin or py >= h - margin:
            continue
        if any(abs(px - tx) <= radius and abs(py - ty) <= radius for tx, ty in taken):
            continue
        taken.append((px, py))
        star = measure(frame, px, py, radius, full_scale)
        # A single hot pixel has no width; a real star does.
        if star is None or star.fwhm < 1.0:
            continue
        stars.append(star)
        if len(stars) >= limit:
            break
    return stars


def summary(stars: list[Star]) -> dict[str, float] | None:
    """Median size and shape of a set of stars; None for an empty set."""
    if not stars:
        return None
    return {
        "stars": float(len(stars)),
        "hfd": float(np.median([s.hfd for s in stars])),
        "fwhm": float(np.median([s.fwhm for s in stars])),
        "elongation": float(np.median([s.elongation for s in stars])),
    }
