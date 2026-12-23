"""Synthetic FITS and WCS checks. No astrometry indexes or devices are needed."""

from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import numpy as np
from astropy.coordinates import EarthLocation
from astropy.io import fits
from astropy.wcs import WCS

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
try:
    import nbsolve
    import polar_page as pp
finally:
    sys.path.pop(0)


def solution() -> WCS:
    wcs = WCS(naxis=2)
    wcs.wcs.crpix = [6.5, 4.5]
    wcs.wcs.crval = [45.0, 20.0]
    wcs.wcs.cdelt = [-0.002, 0.002]
    wcs.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    return wcs


class SimulationTests(unittest.TestCase):
    def test_variance_budget_and_reproducibility(self) -> None:
        frame = np.full((500, 500), 1200, dtype=np.float32)
        args = (frame, 800, 60, 15, 2, 3)
        image = nbsolve.shorten(*args, np.random.default_rng(5))
        self.assertAlmostEqual(float(image.mean()), 900, delta=0.15)
        variance = 2 * 400 * 0.25 * 0.75 + 6**2 * (1 - 0.25**2)
        self.assertAlmostEqual(float(image.var()), variance, delta=2)
        np.testing.assert_array_equal(image, nbsolve.shorten(*args, np.random.default_rng(5)))
        self.assertTrue(np.all(frame == 1200))

    def test_invalid_exposure_or_noise_model(self) -> None:
        image = np.zeros((4, 4), dtype=np.float32)
        for t, gain, noise in [(0, 2, 3), (60, 2, 3), (70, 2, 3), (5, 0, 1), (5, 2, -1)]:
            with self.subTest(target=t, gain=gain, noise=noise), self.assertRaises(ValueError):
                nbsolve.shorten(image, 0, 60, t, gain, noise, np.random.default_rng(1))


class SolveTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dark = Path(directory.name) / "dark.fits"
        self.light = self.dark.with_name("light.fits")
        self.image = np.arange(34 * 50, dtype=np.float32).reshape(34, 50)
        header = fits.Header(
            {"GAIN": 200, "EXPTIME": 60, "OBJCTRA": "03:00:00", "OBJCTDEC": "+20:00:00"}
        )
        fits.writeto(self.dark, np.zeros_like(self.image), header)
        fits.writeto(self.light, self.image, header)

    def test_binning_hint_retry_and_offsets(self) -> None:
        seen = []

        def fake(
            path: str, scale: float, hint: tuple[float, float] | None, cpulimit: int
        ) -> WCS | None:
            seen.append((path, cpulimit))
            self.assertAlmostEqual(scale, 8)
            if hint is not None:
                np.testing.assert_allclose(hint, (45.0, 20.0))
                expected = self.image[:32, :48].reshape(8, 4, 12, 4).mean(axis=(1, 3))
                np.testing.assert_array_equal(fits.getdata(path), expected)
                return None
            return solution()

        output = io.StringIO()
        with patch.object(pp, "solve_field", side_effect=fake), redirect_stdout(output):
            status = nbsolve.main(["--scale", "2", str(self.dark), str(self.light)])
        self.assertEqual(status, 0)
        self.assertEqual([seconds for _, seconds in seen], [15, 60])
        self.assertIn("60s real", output.getvalue())
        self.assertIn("0.0 arcmin", output.getvalue())
        self.assertFalse(Path(seen[0][0]).exists())
        np.testing.assert_array_equal(fits.getdata(self.light), self.image)

    def test_no_solution_continues_the_batch(self) -> None:
        output = io.StringIO()
        with (
            patch.object(pp, "solve_field", side_effect=[None, None, solution()]),
            redirect_stdout(output),
        ):
            status = nbsolve.main([str(self.dark), f"{self.light}@10", str(self.light)])
        self.assertEqual(status, 1)
        self.assertIn("10s simulated from 60s", output.getvalue())
        self.assertIn("NO SOLVE", output.getvalue())
        self.assertIn("60s real", output.getvalue())
        self.assertIn("0.0 arcmin", output.getvalue())

    def test_invalid_gain_fails_before_solver(self) -> None:
        fits.setval(self.dark, "GAIN", value=10)
        with patch.object(pp, "solve_field") as solver, redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                nbsolve.main([str(self.dark), str(self.light)])
        self.assertEqual(error.exception.code, 2)
        solver.assert_not_called()

    def test_quick_solve_does_not_fall_back(self) -> None:
        with patch.object(pp, "solve_field", return_value=None) as solver:
            self.assertIsNone(pp.solve_wcs(self.image, 2, (45, 20), quick=True))
        solver.assert_called_once()
        self.assertEqual(solver.call_args.kwargs["cpulimit"], 8)

    def test_polar_page_still_returns_orientation(self) -> None:
        site = EarthLocation.from_geodetic(0, 45)
        with patch.object(pp, "solve_field", return_value=solution()):
            result = pp.solve_frame(self.image[:8, :12], 1700000000, site, 8, None)
        assert result is not None
        self.assertAlmostEqual(result.ra, 45.0)
        self.assertAlmostEqual(result.dec, 20.0)
        self.assertGreaterEqual(result.seconds, 0.0)
