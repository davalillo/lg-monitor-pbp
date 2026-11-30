# SPDX-License-Identifier: MIT
"""Pure-logic tests: no monitor, no compositor, no serial port.

The rules covered here are the ones that broke the "full" profile in real use:
an unused output is part of the target state as "off", that decision has to be
written where the desktop reads it, and a state check must say which output
deviated instead of silently reporting success.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import lg_mode

LINKS = {"HDMI-A-5": "hdmi-4", "DP-3": "hdmi-3"}
CONFIG = {
    "links": LINKS,
    "profiles": {
        "full": {"layout": "single", "input": "hdmi-4"},
        "pbp": {"layout": "pbp", "arrange": "vertical", "top": "hdmi-3", "bottom": "hdmi-4"},
    },
    "layout": {"origin": [0, 0]},
}
STATE = {
    "HDMI-A-5": {
        "modes": [{"width": 3840, "height": 2160, "refresh_rate": 59_940, "is_preferred": True}],
        "logical": None,
    },
    "DP-3": {
        "modes": [{"width": 3840, "height": 1080, "refresh_rate": 59_968, "is_preferred": True}],
        "logical": None,
    },
}


def desired_for(profile: str) -> lg_mode.Desired:
    plan = lg_mode.resolve_plan(profile, CONFIG)
    return lg_mode.build_desired(plan, CONFIG, STATE)


class BuildDesiredTest(unittest.TestCase):
    def test_single_layout_turns_every_other_linked_output_off(self) -> None:
        desired = desired_for("full")
        self.assertIsNone(desired["DP-3"])
        self.assertEqual(desired["HDMI-A-5"][0], "3840x2160@59.940")

    def test_split_layout_keeps_both_windows_on(self) -> None:
        desired = desired_for("pbp")
        self.assertEqual(set(desired), set(LINKS))
        self.assertTrue(all(target is not None for target in desired.values()))

    def test_position_is_derived_when_the_desktop_marks_a_window_off(self) -> None:
        # After `full`, DMS writes `off` for the unused half: it has no position
        # there, and leaving it unknown lets niri auto-place it off-screen.
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "outputs.kdl"
            profile.write_text(
                'output "DP-3" {\n    off\n}\n\n'
                'output "HDMI-A-5" {\n    mode "3840x1080@59.968"\n    position x=2048 y=1080\n}\n'
            )
            config = dict(CONFIG, layout={"positions_from": str(profile)})
            plan = lg_mode.resolve_plan("pbp", config)
            desired = lg_mode.build_desired(plan, config, STATE)

        self.assertEqual(desired["DP-3"][1], (2048, 0))
        self.assertEqual(desired["HDMI-A-5"][1], (2048, 1080))

    def test_position_falls_back_to_where_the_output_was(self) -> None:
        previous = {
            "HDMI-A-5": {"logical": {"x": 2048, "y": 1080, "width": 3840, "height": 1080, "scale": 1}},
        }
        with tempfile.TemporaryDirectory() as tmp:
            config = dict(CONFIG, layout={"positions_from": str(Path(tmp) / "absent.kdl")})
            plan = lg_mode.resolve_plan("full", config)
            desired = lg_mode.build_desired(plan, config, STATE, previous)

        self.assertEqual(desired["HDMI-A-5"][1], (2048, 1080))


class SyncDmsStateTest(unittest.TestCase):
    def setUp(self) -> None:
        self._backoff = lg_mode.DMS_STATE_BACKOFF
        lg_mode.DMS_STATE_BACKOFF = (0, 0, 0)
        self.addCleanup(setattr, lg_mode, "DMS_STATE_BACKOFF", self._backoff)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "session.json"

    def write_state(self, payload: dict) -> None:
        self.path.write_text(json.dumps(payload))

    def read_state(self) -> dict:
        return json.loads(self.path.read_text())

    def test_records_the_on_off_decision_and_preserves_the_rest(self) -> None:
        self.write_state(
            {
                "niriOutputSettings": {
                    "DP-3": {"disabled": False, "vrrOnDemand": True},
                    "eDP-1": {"disabled": False},
                },
                "theme": "dark",
            }
        )
        self.assertTrue(lg_mode.sync_dms_state(desired_for("full"), self.path))

        settings = self.read_state()["niriOutputSettings"]
        self.assertIs(settings["DP-3"]["disabled"], True)
        self.assertIs(settings["HDMI-A-5"]["disabled"], False)
        self.assertIs(settings["DP-3"]["vrrOnDemand"], True)
        self.assertIs(settings["eDP-1"]["disabled"], False)
        self.assertEqual(self.read_state()["theme"], "dark")

    def test_a_second_run_with_the_same_target_writes_nothing(self) -> None:
        self.write_state({"niriOutputSettings": {}})
        desired = desired_for("full")
        lg_mode.sync_dms_state(desired, self.path)
        first = self.path.read_text()
        before = self.path.stat().st_mtime_ns

        lg_mode.sync_dms_state(desired, self.path)

        self.assertEqual(self.path.read_text(), first)
        self.assertEqual(self.path.stat().st_mtime_ns, before)

    def test_reports_failure_when_the_desktop_state_is_absent(self) -> None:
        missing = Path(self._tmp.name) / "absent.json"
        self.assertFalse(lg_mode.sync_dms_state(desired_for("full"), missing))
        self.assertFalse(missing.exists())

    def test_reports_failure_when_the_desktop_state_is_not_json(self) -> None:
        self.path.write_text("not json")
        self.assertFalse(lg_mode.sync_dms_state(desired_for("full"), self.path))
        self.assertEqual(self.path.read_text(), "not json")

    def test_retries_a_write_the_desktop_overwrote_from_memory(self) -> None:
        self.write_state({"niriOutputSettings": {"DP-3": {"disabled": False}}})
        real_write = lg_mode.write_json_atomic
        writes = []

        def clobbering_write(target: Path, data: dict) -> None:
            writes.append(target)
            if len(writes) == 1:
                return  # the desktop saved its stale copy right after us
            real_write(target, data)

        with mock.patch.object(lg_mode, "write_json_atomic", clobbering_write):
            self.assertTrue(lg_mode.sync_dms_state(desired_for("full"), self.path))

        self.assertEqual(len(writes), 2)
        self.assertIs(self.read_state()["niriOutputSettings"]["DP-3"]["disabled"], True)


class DeviationsTest(unittest.TestCase):
    def test_names_an_output_that_came_back_on(self) -> None:
        state = {"DP-3": {"logical": {"x": 0, "y": 0, "width": 3840, "height": 1080, "scale": 1}}}
        with mock.patch.object(lg_mode, "outputs", return_value=state):
            self.assertEqual(lg_mode.deviations({"DP-3": None}), ["DP-3 volvió a encenderse"])

    def test_names_a_mode_mismatch(self) -> None:
        state = {"HDMI-A-5": {"logical": {"x": 0, "y": 0, "width": 3840, "height": 1080, "scale": 1}}}
        with mock.patch.object(lg_mode, "outputs", return_value=state):
            problems = lg_mode.deviations({"HDMI-A-5": ("3840x2160@59.940", None)})
        self.assertEqual(problems, ["HDMI-A-5 está en 3840x1080, no en 3840x2160"])

    def test_an_output_at_target_has_no_deviation(self) -> None:
        state = {"HDMI-A-5": {"logical": {"x": 0, "y": 0, "width": 3840, "height": 2160, "scale": 1}}}
        with mock.patch.object(lg_mode, "outputs", return_value=state):
            self.assertEqual(lg_mode.deviations({"HDMI-A-5": ("3840x2160@59.940", None)}), [])


if __name__ == "__main__":
    unittest.main()
