"""Test hook thông báo và JSON status."""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from healthwatch import cli, config
from healthwatch.notify import Notifier, gui_env
from healthwatch.rules import build_rules


class NotifyTest(unittest.TestCase):
    def test_gui_environment_replaces_dead_wayland_and_hypr_values(self):
        base = {
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "WAYLAND_DISPLAY": "wayland-9",
            "HYPRLAND_INSTANCE_SIGNATURE": "dead",
            "DISPLAY": ":9",
        }

        def runner(command, timeout=3):
            return 0, "WAYLAND_DISPLAY=wayland-1\nHYPRLAND_INSTANCE_SIGNATURE=live\nDISPLAY=:1\n"

        with mock.patch("healthwatch.notify.os.path.exists", side_effect=lambda path: path.endswith("X0")):
            result = gui_env(base, runner)
        self.assertEqual(result["WAYLAND_DISPLAY"], "wayland-1")
        self.assertEqual(result["HYPRLAND_INSTANCE_SIGNATURE"], "live")
        self.assertEqual(result["DISPLAY"], ":1")

    def test_gui_environment_does_not_guess_x11_without_socket(self):
        with mock.patch("healthwatch.notify.os.path.exists", return_value=False), mock.patch(
            "healthwatch.notify.os.getuid", return_value=1000
        ):
            result = gui_env({"XDG_RUNTIME_DIR": "/run/user/1000"}, lambda *args, **kwargs: (1, ""))
        self.assertNotIn("DISPLAY", result)

    def test_custom_command_handles_braces_and_skips_popup_sound(self):
        cfg = {"notify": {"command": ["hook", "{severity}", "{title}", "{body}", "{tag}"], "desktop": False}}
        notifier = Notifier(cfg)
        with mock.patch("healthwatch.notify.gui_env", return_value={}), mock.patch.object(
            notifier, "_spawn"
        ) as spawn, mock.patch.object(notifier, "_beep") as beep:
            notifier.send("info", "Tiêu đề", "body {x}", tag="tag-a")
        spawn.assert_called_once_with(["hook", "info", "Tiêu đề", "body {x}", "tag-a"], {})
        beep.assert_not_called()

    def test_invalid_command_falls_back_to_none(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8") as stream:
            json.dump({"notify": {"command": []}}, stream)
            stream.flush()
            loaded, warning = config.load_config(stream.name)
        self.assertIsNone(loaded["notify"]["command"])
        self.assertIsNotNone(warning)

    def test_missing_custom_command_falls_back_to_desktop(self):
        cfg = {"notify": {"command": ["~/does-not-exist"], "desktop": False, "popup": False, "sound": False}}
        notifier = Notifier(cfg, log=lambda message: None)
        with mock.patch("healthwatch.notify.gui_env", return_value={}), mock.patch(
            "healthwatch.notify.shutil.which",
            side_effect=lambda name: "/usr/bin/notify-send" if name == "notify-send" else None,
        ), mock.patch.object(notifier, "_spawn", side_effect=[False, True]) as spawn:
            notifier.send("warning", "Tiêu đề", "body")
        self.assertEqual(spawn.call_args_list[0].args[0][0], os.path.expanduser("~/does-not-exist"))
        self.assertEqual(spawn.call_args_list[1].args[0][0], "notify-send")


class StatusTest(unittest.TestCase):
    def test_check_reports_missing_notify_hook(self):
        with mock.patch.object(
            config, "load_config", return_value=({"notify": {"command": ["~/khong-ton-tai"]}}, None)
        ), mock.patch.object(config, "default_path", return_value="/tmp/config.json"), mock.patch(
            "healthwatch.cli.shutil.which", return_value=None
        ):
            rows = cli._check_rows()
        row = next(row for row in rows if row[1] == "notify.command")
        self.assertFalse(row[0])
        self.assertIn("hook trỏ tới file không tồn tại", row[3])
        self.assertIn("/tmp/config.json", row[3])

    def test_status_formats_battery_wear_and_small_partition_in_mb(self):
        output = cli.format_snapshot(
            {
                "disks": [{"mount": "/boot", "total_gb": 1.0, "free_mb": 300, "used_percent": 70}],
                "battery": [{"name": "BAT0", "capacity_percent": 74, "wear_percent": 74, "status": "Discharging"}],
            }
        )
        self.assertIn("trống 300 MB", output)
        self.assertIn("sức chứa 74% so với thiết kế (chai 26%)", output)

    def test_battery_rule_reports_wear_as_inverse_of_full_capacity(self):
        alerts = build_rules()["battery_wear"].evaluate(
            {"battery": [{"name": "BAT0", "wear_percent": 40}]},
            {"enabled": True, "warning": 60, "critical": 60, "for_seconds": 0},
            now=1,
            repeat_seconds=0,
        )
        self.assertEqual(alerts[0].title, "Pin BAT0 đã chai 60%")
        self.assertIn("Sức chứa đầy tối đa", alerts[0].body)

    def test_json_status_has_level_and_version(self):
        data = {
            "snapshot": {"ts": 9999999999},
            "active": [{"severity": "warning"}, {"severity": "critical"}],
        }
        output = []
        with mock.patch.object(cli, "_daemon_status", return_value=data), mock.patch(
            "builtins.print", side_effect=lambda value: output.append(value)
        ):
            self.assertEqual(cli.cmd_status(SimpleNamespace(json=True)), 0)
        result = json.loads(output[0])
        self.assertEqual(result["level"], "critical")
        self.assertEqual(result["version"], cli.__version__)


if __name__ == "__main__":
    unittest.main()
