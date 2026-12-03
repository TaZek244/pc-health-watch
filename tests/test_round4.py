"""Round 4 tests: device filter, notification fallbacks, status file, per-sensor
rules, small partitions, SMART backoff, GUI env cache, heartbeat thread, GUI
corroboration, battery rules and failed systemd units.

Everything uses fakes/temp dirs; no real /sys, /proc, network, notify-send or
subprocess is touched.
"""

import copy
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from healthwatch import cli
from healthwatch import config as config_mod
from healthwatch import daemon as daemon_mod
from healthwatch import heartbeat as heartbeat_mod
from healthwatch import notify as notify_mod
from healthwatch import rules as rules_mod
from healthwatch import util
from healthwatch import watchdog as wd
from healthwatch.collectors import smart as smart_mod
from healthwatch.collectors.system import SystemCollector
from healthwatch.notify import Notifier
from healthwatch.recorder import Recorder


def default_cfg():
    """Fresh copy of the built-in defaults (no real config file read)."""
    return copy.deepcopy(config_mod.DEFAULTS)


def snapshot(**overrides):
    base = {
        "ts": 0,
        "cpu": {"percent": 5.0, "iowait_percent": 0.0, "count": 4, "load1": 0.1},
        "memory": {
            "total_mb": 8000,
            "available_mb": 7600,
            "used_percent": 5.0,
            "swap_total_mb": 0,
            "swap_used_mb": 0,
            "swap_used_percent": 0.0,
        },
        "pressure": {
            "memory": {"some_avg10": 0.0, "full_avg10": 0.0},
            "io": {"some_avg10": 0.0, "full_avg10": 0.0},
            "cpu": {"some_avg10": 0.0},
        },
        "disks": [],
        "io": [],
        "thermal": [],
        "battery": [],
        "failed_units": [],
        "thermal_throttle": {},
        "top": {"memory": [], "cpu": []},
    }
    base.update(overrides)
    return base


class FakeCollector:
    def __init__(self, snap):
        self.snap = snap

    def sample(self):
        return self.snap


class FakeNotifier:
    def __init__(self):
        self.sent = []
        self.config = None

    def send(self, severity, title, body, tag=None):
        self.sent.append((severity, title, body, tag))


# ---------------------------------------------------------------- 1. device filter


class SmartDeviceFilterTest(unittest.TestCase):
    def test_allowed_names(self):
        accepted = ("sda", "sdab", "nvme0n1", "nvme10n1", "nvme0n12")
        rejected = ("sda1", "nvme0n1p1", "sda -t long", "loop0", "zram0", "dm-0", "mmcblk0")
        for name in accepted:
            with self.subTest(name=name):
                self.assertTrue(smart_mod.allowed_device_name(name))
        for name in rejected:
            with self.subTest(name=name):
                self.assertFalse(smart_mod.allowed_device_name(name))


# ---------------------------------------------------------------- 2 + 7. notify


class NotifyFallbackTest(unittest.TestCase):
    def test_missing_hook_still_spawns_notify_send_and_critical_popup(self):
        cfg = {
            "notify": {
                "command": ["~/x.sh", "{severity}", "{title}", "{body}", "{tag}"],
                "desktop": False,
                "popup": True,
                "sound": False,
            }
        }
        notifier = Notifier(cfg)
        hook = os.path.expanduser("~/x.sh")

        def fake_access(path, mode=os.F_OK):
            # Only the missing hook is "not executable"; notify-send/popup are.
            return os.path.abspath(path) != os.path.abspath(hook)

        with mock.patch.object(notify_mod, "gui_env", return_value={}), mock.patch.object(
            notify_mod.shutil,
            "which",
            side_effect=lambda name: sys.executable if name == "notify-send" else None,
        ), mock.patch.object(notify_mod.os, "access", side_effect=fake_access), mock.patch.object(
            notify_mod.subprocess, "Popen"
        ) as popen:
            notifier.send("critical", "Tiêu đề", "Nội dung", tag="t-1")

        commands = [call.args[0] for call in popen.call_args_list]
        self.assertEqual(len(commands), 2)
        # desktop=False nhưng hook hỏng → notify-send dự phòng vẫn phải được chạy.
        self.assertEqual(commands[0][0], "notify-send")
        self.assertIn("-u", commands[0])
        self.assertEqual(commands[0][commands[0].index("-u") + 1], "critical")
        # critical + hook hỏng → popup tích hợp cũng được dùng.
        self.assertEqual(commands[1][0], sys.executable)
        self.assertTrue(any(str(part).endswith("popup.py") for part in commands[1]))

    def test_placeholders_substituted_and_other_braces_preserved(self):
        cfg = {
            "notify": {
                "command": ["~/x.sh", "{severity}", "{title}", "{body}", "{tag}"],
                "desktop": False,
                "popup": True,
                "sound": False,
            }
        }
        notifier = Notifier(cfg)
        with mock.patch.object(notify_mod, "gui_env", return_value={}), mock.patch.object(
            notifier, "_spawn", return_value=True
        ) as spawn, mock.patch.object(notifier, "_beep") as beep:
            notifier.send("warning", "Cảnh báo {literal}", "body {x} stays", tag="tag-{y}")

        spawn.assert_called_once()
        command = spawn.call_args.args[0]
        self.assertEqual(command[0], os.path.expanduser("~/x.sh"))
        self.assertEqual(command[1], "warning")
        self.assertEqual(command[2], "Cảnh báo {literal}")  # {literal} không phải placeholder
        self.assertEqual(command[3], "body {x} stays")  # ngoặc trong body giữ nguyên
        self.assertEqual(command[4], "tag-{y}")
        beep.assert_not_called()  # custom command chạy được → không popup/beep


class GuiEnvCacheTest(unittest.TestCase):
    def test_runner_called_once_for_repeated_calls_within_30_seconds(self):
        calls = []
        clock = {"now": 1000.0}

        def runner(command, timeout=3):
            calls.append((command, timeout))
            return 1, ""

        with mock.patch.dict(notify_mod._GUI_ENV_CACHE, clear=True), mock.patch.object(
            notify_mod.time, "monotonic", side_effect=lambda: clock["now"]
        ), mock.patch.object(notify_mod.os.path, "exists", return_value=False):
            base = {"XDG_RUNTIME_DIR": "/run/user/1000"}
            notify_mod.gui_env(base, runner)
            notify_mod.gui_env(base, runner)
            self.assertEqual(len(calls), 1)

            clock["now"] += 29.0
            notify_mod.gui_env(base, runner)
            self.assertEqual(len(calls), 1)

            clock["now"] += 2.0  # 31 s kể từ lần cache đầu
            notify_mod.gui_env(base, runner)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0][0], ["systemctl", "--user", "show-environment"])


# ---------------------------------------------------------------- 3. cli status reader


class DaemonStatusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = time.time()

    def write_status(self, **overrides):
        data = {
            "pid": os.getpid(),
            "uid": os.getuid(),
            "boot_id": "boot-current",
            "ts": self.now,
            "version": "test",
            "snapshot": {"marker": 1},
            "active": [],
        }
        data.update(overrides)
        path = os.path.join(self.tmp.name, "pc-health-watch-status.json")
        with open(path, "w", encoding="utf-8") as stream:
            json.dump(data, stream)
        return path

    def read(self, path, kill=None, cmdline="python\x00healthwatch\x00"):
        def read_text(p, default=""):
            if str(p).endswith("cmdline"):
                return cmdline
            return default

        with mock.patch.object(daemon_mod, "status_path", return_value=path), mock.patch.object(
            util, "boot_id", return_value="boot-current"
        ), mock.patch.object(util, "read_text", side_effect=read_text), mock.patch.object(
            cli.os, "kill", side_effect=kill
        ):
            return cli._daemon_status()

    def test_accepts_fresh_valid_status(self):
        result = self.read(self.write_status())
        self.assertIsNotNone(result)
        self.assertEqual(result["snapshot"], {"marker": 1})

    def test_rejects_different_boot_id(self):
        self.assertIsNone(self.read(self.write_status(boot_id="boot-old")))

    def test_rejects_dead_or_foreign_pid(self):
        self.assertIsNone(self.read(self.write_status(), kill=ProcessLookupError()))
        # PID còn sống nhưng cmdline không phải healthwatch.
        self.assertIsNone(self.read(self.write_status(), cmdline="python\x00something-else\x00"))

    def test_rejects_timestamp_far_in_the_future(self):
        self.assertIsNone(self.read(self.write_status(ts=self.now + 10000)))


# ---------------------------------------------------------------- 4 + 5. rules


TEMPERATURE_SETTINGS = {"enabled": True, "warning": 88, "critical": 97, "for_seconds": 0}


class TemperatureSensorRuleTest(unittest.TestCase):
    def test_nvme_sensor_critical_overrides_global_97(self):
        rule = rules_mod.build_rules()["temperature"]
        snap = {"thermal": [{"chip": "nvme", "label": "Composite", "temp_c": 85.0, "high_c": 80.0, "crit_c": 84.8}]}
        alerts = rule.evaluate(snap, TEMPERATURE_SETTINGS, now=0, repeat_seconds=0)
        self.assertEqual([(alert.severity, alert.value) for alert in alerts], [("critical", 85.0)])
        self.assertIn("Nhiệt độ cao", alerts[0].title)

    def test_sensor_without_limits_uses_global_thresholds(self):
        rule = rules_mod.build_rules()["temperature"]
        cold = {"thermal": [{"chip": "acer", "label": "temp3", "temp_c": 80.0, "high_c": None, "crit_c": None}]}
        self.assertEqual(rule.evaluate(cold, TEMPERATURE_SETTINGS, now=0, repeat_seconds=0), [])

        hot = {"thermal": [{"chip": "acer", "label": "temp3", "temp_c": 98.0, "high_c": None, "crit_c": None}]}
        alerts = rule.evaluate(hot, TEMPERATURE_SETTINGS, now=1, repeat_seconds=0)
        self.assertEqual([alert.severity for alert in alerts], ["critical"])


class SmallPartitionRuleTest(unittest.TestCase):
    SETTINGS = {"enabled": True, "warning": 5, "critical": 1, "for_seconds": 0}

    def disk(self, used):
        return {"mount": "/boot", "total_gb": 0.3, "free_gb": 0.3, "free_mb": 300.0, "used_percent": used}

    def test_99_percent_is_critical_and_text_is_in_mb(self):
        alerts = rules_mod.build_rules()["disk_free_gb"].evaluate(
            {"disks": [self.disk(99.0)]}, self.SETTINGS, now=0, repeat_seconds=0
        )
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].severity, "critical")
        self.assertIn("MB", alerts[0].title)
        self.assertNotIn("GB", alerts[0].title)
        self.assertNotIn("0.0 GB", alerts[0].title)

    def test_50_percent_is_fine(self):
        alerts = rules_mod.build_rules()["disk_free_gb"].evaluate(
            {"disks": [self.disk(50.0)]}, self.SETTINGS, now=0, repeat_seconds=0
        )
        self.assertEqual(alerts, [])


# ---------------------------------------------------------------- 6. SMART daemon backoff


class SmartDaemonBackoffTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = default_cfg()
        self.cfg["gui_probe"]["enabled"] = False
        self.recorder = Recorder(self.tmp.name, boot="b")
        self.addCleanup(self.recorder.close)
        self.daemon = daemon_mod.Daemon(
            self.cfg,
            collector=FakeCollector(snapshot()),
            recorder=self.recorder,
            notifier=FakeNotifier(),
            follower_factory=lambda callback: None,
        )

    def test_permission_error_disables_then_reload_clears(self):
        with mock.patch.object(smart_mod, "available", return_value=True), mock.patch.object(
            smart_mod, "read_all", side_effect=smart_mod.SmartPermissionError("cần sudo")
        ), mock.patch("healthwatch.daemon.time.time", return_value=1000.0):
            self.daemon.check_smart()

        self.assertTrue(self.daemon.smart_disabled)
        self.assertEqual(self.daemon.smart_disabled_at, 1000.0)

        with mock.patch.object(config_mod, "load_config", return_value=(default_cfg(), None)):
            self.daemon.reload()

        self.assertFalse(self.daemon.smart_disabled)
        self.assertIsNone(self.daemon.smart_disabled_at)

    def test_retries_after_six_hour_backoff(self):
        self.daemon.smart_disabled = True
        self.daemon.smart_disabled_at = 1000.0

        with mock.patch.object(smart_mod, "available", return_value=True), mock.patch.object(
            smart_mod, "read_all", return_value=[]
        ) as read_all:
            with mock.patch("healthwatch.daemon.time.time", return_value=1000.0 + 3600):
                self.daemon.check_smart()
            read_all.assert_not_called()  # còn trong thời gian chờ

            with mock.patch("healthwatch.daemon.time.time", return_value=1000.0 + 6 * 3600 + 1), mock.patch(
                "healthwatch.daemon.os.geteuid", return_value=0
            ):
                self.daemon.check_smart()

            read_all.assert_called_once()
        self.assertFalse(self.daemon.smart_disabled)


# ---------------------------------------------------------------- 8. heartbeat thread


class BlockingRecorder:
    """write('sample') blocks until the test releases it, like a stuck disk."""

    def __init__(self):
        self.write_started = threading.Event()
        self.release = threading.Event()
        self.retention_days = 14
        self.max_total_mb = 200
        self.compress_after_days = 1
        self.maintenance_in_write = True
        self.failed = False

    def write(self, kind, payload=None):
        if kind == "sample":
            self.write_started.set()
            self.release.wait(10)

    def compress_old(self, now=None):
        pass

    def enforce_limits(self, now=None):
        pass

    def close(self):
        pass


class FakeHeartbeat:
    def __init__(self):
        self.times = []
        self.new_beat = threading.Event()
        self.lock = threading.Lock()

    def beat(self, gui_state, gui_fail_since, desktop=""):
        with self.lock:
            self.times.append(time.monotonic())
        self.new_beat.set()

    def stop(self):
        pass


class HeartbeatWhileRecorderBlockedTest(unittest.TestCase):
    def test_heartbeat_thread_keeps_writing_while_recorder_write_blocks(self):
        cfg = default_cfg()
        cfg["gui_probe"]["interval_seconds"] = 1
        recorder = BlockingRecorder()
        daemon = daemon_mod.Daemon(
            cfg,
            collector=FakeCollector(snapshot()),
            recorder=recorder,
            notifier=FakeNotifier(),
            follower_factory=lambda callback: None,
        )
        heartbeat = FakeHeartbeat()
        daemon.heartbeat = heartbeat

        self.addCleanup(recorder.release.set)
        self.addCleanup(daemon.stop_event.set)
        with mock.patch.object(notify_mod, "gui_env", return_value={}), mock.patch.object(
            heartbeat_mod, "detect_probe", return_value=None
        ), mock.patch.object(daemon_mod, "write_status"):
            daemon.start_background_threads()
            tick_thread = threading.Thread(target=daemon.tick, args=(0.0,), daemon=True)
            tick_thread.start()

            try:
                self.assertTrue(recorder.write_started.wait(2.0))
                deadline = time.time() + 3.0
                while len(heartbeat.times) < 2 and time.time() < deadline:
                    heartbeat.new_beat.wait(0.1)
                    heartbeat.new_beat.clear()

                # Recorder vẫn đang bị chặn nhưng nhịp tim vẫn tiếp tục được ghi.
                self.assertFalse(recorder.release.is_set())
                self.assertGreaterEqual(len(heartbeat.times), 2)
            finally:
                recorder.release.set()
                daemon.stop_event.set()
                tick_thread.join(2.0)
                daemon.heartbeat_thread.join(2.0)
                daemon.maintenance_thread.join(2.0)


# ---------------------------------------------------------------- 9. watchdog GUI corroboration


class FakePsi:
    def __init__(self, memory, io):
        self.memory = memory
        self.io = io

    def percent(self, kind, level="full"):
        return self.memory if kind == "memory" else self.io


class WatchdogGuiCorroborationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def watchdog(self, memory, io):
        w = wd.Watchdog(
            dict(wd.DEFAULTS),
            root=self.tmp.name,
            sysrq_fn=lambda key: True,
            kmsg=None,
            heartbeats=lambda: [{"dummy": True}],
            sleep=lambda seconds: None,
        )
        w.gui_hung = lambda heartbeat, now, seconds: True
        w.psi = FakePsi(memory, io)
        return w

    def timeline(self, w, until=400):
        kinds = []
        for t in range(until):
            signals, _ = w.signals(float(t))
            kinds.extend(kind for kind, _ in w.detector.update(signals, float(t)))
        return kinds

    def test_gui_alone_does_not_trigger_action(self):
        w = self.watchdog(memory=0.0, io=0.0)
        signals, _ = w.signals(0.0)
        self.assertFalse(signals["gui"])
        self.assertNotIn("action", self.timeline(w))

    def test_gui_with_memory_psi_above_half_threshold_triggers_action(self):
        # memory_full_stall_percent = 50 → chỉ cần >= 25 là đủ xác nhận.
        w = self.watchdog(memory=30.0, io=0.0)
        signals, _ = w.signals(0.0)
        self.assertTrue(signals["gui"])
        self.assertIn("action", self.timeline(w))

    def test_gui_with_recent_gpu_event_triggers_action(self):
        w = self.watchdog(memory=0.0, io=0.0)
        w.last_gpu = 0.0
        signals, _ = w.signals(10.0)
        self.assertTrue(signals["gui"])

        # Sự kiện GPU đã cũ hơn cửa sổ 180 s thì không còn xác nhận.
        w.last_gpu = -1000.0
        signals, _ = w.signals(10.0)
        self.assertFalse(signals["gui"])


# ---------------------------------------------------------------- 10. battery rules


class BatteryRulesTest(unittest.TestCase):
    def make_battery(self, full="40000000", design="100000000", capacity="80", status="Not charging", ac=True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = os.path.join(tmp.name, "sys/class/power_supply")

        def write(relative, value):
            path = os.path.join(base, relative)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as stream:
                stream.write(value)

        write("AC/online", "1" if ac else "0")
        write("BAT0/energy_full", full)
        write("BAT0/energy_full_design", design)
        write("BAT0/capacity", capacity)
        write("BAT0/status", status)
        return SystemCollector(tmp.name)._battery()

    def test_wear_below_60_percent_alerts_only_once(self):
        battery = self.make_battery()
        self.assertEqual(battery[0]["wear_percent"], 40.0)

        rule = rules_mod.build_rules()["battery_wear"]
        settings = {"enabled": True, "warning": 60, "critical": 60, "for_seconds": 0}
        alerts = []
        for t in range(5):
            alerts.extend(
                alert
                for alert in rule.evaluate({"battery": battery}, settings, now=float(t), repeat_seconds=0)
                if alert.rule == "battery_wear"
            )

        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].title, "Pin BAT0 đã chai 60%")
        self.assertIn("Sức chứa đầy tối đa", alerts[0].body)

    def test_not_charging_on_ac_alerts_after_five_minutes(self):
        battery = self.make_battery()
        self.assertTrue(battery[0]["ac_online"])
        self.assertEqual(battery[0]["status"], "Not charging")
        self.assertEqual(battery[0]["capacity_percent"], 80.0)

        rule = rules_mod.build_rules()["battery_not_charging"]
        settings = {"enabled": True, "warning": 1, "critical": 1, "for_seconds": 300}
        self.assertEqual(rule.evaluate({"battery": battery}, settings, now=0.0, repeat_seconds=0), [])
        self.assertEqual(rule.evaluate({"battery": battery}, settings, now=299.0, repeat_seconds=0), [])
        alerts = rule.evaluate({"battery": battery}, settings, now=300.0, repeat_seconds=0)
        self.assertEqual(len(alerts), 1)
        self.assertIn("không sạc", alerts[0].title)

    def test_no_battery_produces_nothing(self):
        with tempfile.TemporaryDirectory() as root:
            battery = SystemCollector(root)._battery()
        self.assertEqual(battery, [])

        cfg = default_cfg()
        for name in ("battery_wear", "battery_not_charging"):
            alerts = rules_mod.build_rules()[name].evaluate(
                {"battery": battery}, cfg["rules"][name], now=0, repeat_seconds=0
            )
            self.assertEqual(alerts, [])


# ---------------------------------------------------------------- 11. failed units


class FailedUnitsRuleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    @staticmethod
    def runner_with(units):
        def runner(command, timeout=5):
            if "--user" in command:
                return 0, ""
            return 0, "".join(name + " loaded failed failed\n" for name in units)

        return runner

    def test_units_are_reported_by_name(self):
        with mock.patch.object(util, "run", side_effect=self.runner_with(["foo.service", "bar.service"])):
            units = SystemCollector(self.tmp.name)._failed_units()
        self.assertEqual(units, ["bar.service", "foo.service"])

        rule = rules_mod.build_rules()["failed_units"]
        settings = default_cfg()["rules"]["failed_units"]
        alerts = rule.evaluate({"failed_units": units}, settings, now=0, repeat_seconds=0)
        self.assertEqual(len(alerts), 1)
        self.assertIn("bar.service", alerts[0].body)
        self.assertIn("foo.service", alerts[0].body)

    def test_empty_list_reports_recovery(self):
        rule = rules_mod.build_rules()["failed_units"]
        settings = default_cfg()["rules"]["failed_units"]

        with mock.patch.object(util, "run", side_effect=self.runner_with(["foo.service"])):
            units = SystemCollector(self.tmp.name)._failed_units()
        self.assertEqual(len(rule.evaluate({"failed_units": units}, settings, now=0, repeat_seconds=0)), 1)

        with mock.patch.object(util, "run", side_effect=self.runner_with([])):
            empty = SystemCollector(self.tmp.name)._failed_units()
        self.assertEqual(empty, [])
        recovered = rule.evaluate({"failed_units": empty}, settings, now=1, repeat_seconds=0)
        self.assertEqual(len(recovered), 1)
        self.assertTrue(recovered[0].recovered)
        self.assertEqual(recovered[0].severity, "info")


if __name__ == "__main__":
    unittest.main()
