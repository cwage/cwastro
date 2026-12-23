"""Exercise wheel recovery, startup and GoTo without an INDI server or devices."""

from __future__ import annotations

import io
import sys
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
try:
    import goto
    import indi
    import startup
finally:
    sys.path.pop(0)

WHEEL = startup.WHEEL
MOUNT = startup.MOUNT
CAMERA = startup.MAIN
POWER = startup.POWER
SLOT = f"{WHEEL}.FILTER_SLOT.FILTER_SLOT_VALUE"
STATE = f"{WHEEL}.FILTER_SLOT._STATE"
GAIN = f"{CAMERA}.CCD_CONTROLS.Gain"


class Rig:
    """Track property writes in order and advance a simulated clock on sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.moves = 0
        self.succeeds_on: int | None = 1
        self.writes: list[str] = []
        self.properties = {
            f"{WHEEL}.CONNECTION.CONNECT": "On",
            SLOT: "7",
            STATE: "Alert",
            f"{CAMERA}.CONNECTION.CONNECT": "On",
            f"{CAMERA}.CCD_INFO.CCD_MAX_X": "4656",
            f"{CAMERA}.CCD_INFO.CCD_MAX_Y": "3520",
            f"{CAMERA}.CCD_TEMPERATURE.CCD_TEMPERATURE_VALUE": "10",
            f"{CAMERA}.CCD_COOLER_POWER.CCD_COOLER_VALUE": "0",
            GAIN: "0",
            f"{POWER}.CONNECTION.CONNECT": "Off",
            f"{POWER}.ONOFF0.ONOFF0ON": "Off",
            f"{MOUNT}.CONNECTION.CONNECT": "Off",
            f"{MOUNT}.TELESCOPE_PARK.PARK": "On",
            f"{MOUNT}.TELESCOPE_PARK.UNPARK": "Off",
            f"{MOUNT}.EQUATORIAL_EOD_COORD.RA": "2.5",
            f"{MOUNT}.EQUATORIAL_EOD_COORD.DEC": "89.9",
        }

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def setprop(self, assignment: str) -> None:
        self.writes.append(assignment)
        key, value = assignment.split("=", 1)
        if key == SLOT:
            self.moves += 1
            if self.succeeds_on is None or self.moves < self.succeeds_on:
                self.properties[STATE] = "Alert"
                return
            self.properties[STATE] = "Ok"
        vector, element = key.rsplit(".", 1)
        if element == "DISCONNECT":
            self.properties[f"{vector}.CONNECT"] = "Off"
        elif element == "UNPARK":
            self.properties[f"{vector}.PARK"] = "Off"
        for part in f"{element}={value}".split(";"):
            name, val = part.split("=", 1)
            self.properties[f"{vector}.{name}"] = val

    def restart(self, command: list[str], *, check: bool) -> None:
        if command != ["pkill", "-x", "indi_asi_wheel"] or check:
            raise AssertionError(f"Unexpected subprocess {command}")
        self.writes.append("restart")
        self.properties[f"{WHEEL}.CONNECTION.CONNECT"] = "Off"


class RecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rig = Rig()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        enter = self.stack.enter_context
        enter(redirect_stdout(io.StringIO()))
        enter(patch("subprocess.Popen", side_effect=AssertionError("unexpected process")))
        enter(patch.object(indi, "subprocess", Mock(run=self.rig.restart)))
        enter(patch.object(indi, "getprop", self.rig.properties.get))
        enter(patch.object(indi, "setprop", self.rig.setprop))
        enter(patch.object(indi, "time", self.rig))
        enter(patch.object(indi, "_note"))
        enter(patch.object(startup, "time", self.rig))

    def test_already_at_slot_in_alert_state(self) -> None:
        indi.set_filter(WHEEL, 7)
        self.assertEqual(self.rig.writes, [])

    def test_retry_before_reconnecting(self) -> None:
        self.rig.succeeds_on = 2
        indi.set_filter(WHEEL, 6)
        self.assertEqual(self.rig.writes, [f"{SLOT}=6"] * 2)
        self.assertEqual(self.rig.properties[SLOT], "6")

    def test_recovers_after_reconnect(self) -> None:
        self.rig.succeeds_on = 3
        indi.set_filter(WHEEL, 6)
        self.assertEqual(self.rig.moves, 3)
        self.assertIn(f"{WHEEL}.CONNECTION.DISCONNECT=On", self.rig.writes)
        self.assertNotIn("restart", self.rig.writes)

    def test_recovers_after_restart(self) -> None:
        self.rig.succeeds_on = 5
        indi.set_filter(WHEEL, 6)
        self.assertEqual(self.rig.moves, 5)
        self.assertIn("restart", self.rig.writes)
        self.assertEqual(self.rig.properties[SLOT], "6")

    def test_stuck_wheel_exhausts_retries(self) -> None:
        self.rig.succeeds_on = None
        with self.assertRaises(TimeoutError):
            indi.set_filter(WHEEL, 6)
        move = f"{SLOT}=6"
        connect = f"{WHEEL}.CONNECTION.CONNECT=On"
        disconnect = f"{WHEEL}.CONNECTION.DISCONNECT=On"
        self.assertEqual(
            self.rig.writes,
            [
                move,
                move,
                disconnect,
                connect,
                move,
                move,
                "restart",
                connect,
                move,
                move,
            ],
        )
        self.assertEqual(self.rig.properties[SLOT], "7")

    def startup_with_clock(self, ok: bool) -> None:
        with (
            patch.object(sys, "argv", ["startup.py"]),
            patch.object(startup, "set_mount_clock", return_value=ok) as clock,
        ):
            if ok:
                startup.main()
            else:
                with self.assertRaises(SystemExit) as stopped:
                    startup.main()
                self.assertEqual(stopped.exception.code, 1)
            clock.assert_called_once_with()

    def test_power_before_reconnecting_camera(self) -> None:
        self.startup_with_clock(True)
        order = [
            self.rig.writes.index(command)
            for command in [
                f"{POWER}.DEV0.DEV01=On",
                f"{POWER}.ONOFF0.ONOFF0ON=On",
                f"{CAMERA}.CONNECTION.DISCONNECT=On",
                f"{CAMERA}.CONNECTION.CONNECT=On",
                f"{MOUNT}.TELESCOPE_PARK.UNPARK=On",
            ]
        ]
        self.assertEqual(order, sorted(order))

    def test_wrong_clock_leaves_mount_parked(self) -> None:
        self.startup_with_clock(False)
        self.assertNotIn(f"{MOUNT}.TELESCOPE_PARK.UNPARK=On", self.rig.writes)
        self.assertEqual(self.rig.properties[f"{MOUNT}.TELESCOPE_PARK.PARK"], "On")

    def solve(self, slot: str, args: list[str], fail: bool = False) -> tuple[str, float, str]:
        self.rig.properties.update({SLOT: slot, STATE: "Ok"})
        readings: list[tuple[str, float, str]] = []

        def where_now(folder: str, exposure: float, site: object, target: object) -> object:
            readings.append((self.rig.properties[SLOT], exposure, self.rig.properties[GAIN]))
            return None if fail else target

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(sys, "argv", ["goto.py", "3h00m00s +20d00m00s", *args])
            )
            stack.enter_context(
                patch.multiple(
                    goto,
                    site=Mock(),
                    jnow=Mock(return_value=(3.0, 20.0)),
                    stop_guiding=Mock(),
                    slew=Mock(return_value="Ok"),
                    sync=Mock(side_effect=AssertionError("unexpected sync")),
                    where_now=where_now,
                )
            )
            if fail:
                with self.assertRaises(SystemExit) as stopped:
                    goto.main()
                self.assertEqual(stopped.exception.code, 2)
            else:
                goto.main()
        self.assertEqual(self.rig.properties[SLOT], slot)
        self.assertEqual(self.rig.properties[GAIN], "0")
        self.assertEqual(len(readings), 1)
        return readings[0]

    def test_default_solve_uses_current_filter(self) -> None:
        self.assertEqual(self.solve("7", []), ("7", 10.0, "200"))
        self.assertEqual(self.solve("1", []), ("1", 2.0, "0"))
        self.assertEqual(self.rig.moves, 0)

    def test_solve_slot_restored(self) -> None:
        self.assertEqual(self.solve("7", ["--solve-slot", "1"]), ("1", 2.0, "0"))
        self.assertEqual(self.rig.moves, 2)

    def test_user_exposure_and_gain(self) -> None:
        args = ["--exposure", "20", "--gain", "300"]
        self.assertEqual(self.solve("6", args), ("6", 20.0, "300"))
        self.assertEqual(self.rig.moves, 0)

    def test_failed_solve_still_restores_slot_and_gain(self) -> None:
        self.assertEqual(self.solve("1", ["--solve-slot", "7"], fail=True), ("7", 10.0, "200"))
        self.assertEqual(self.rig.moves, 2)
