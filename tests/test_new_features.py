import json
import os
import tempfile
import unittest
from unittest import mock

from healthwatch import config
from healthwatch import daemon
from healthwatch import export as export_mod
from healthwatch.rules import RuleEngine, _describe_io_pressure


class NewConfigTest(unittest.TestCase):
    def test_new_defaults_and_legacy_repeat_options(self):
        cfg, _ = config.load_config(os.devnull + "-missing")
        self.assertEqual(cfg["rules"]["failed_units"]["critical"], 3)
        self.assertEqual(cfg["rules"]["smart"]["every_minutes"], 360)
        self.assertEqual(cfg["notify"]["recovered"], "critical")
        self.assertIsNone(
            config.load_config(self._write({"notify": {"repeat_rules": None, "recovered": False}}))[0]["notify"][
                "repeat_rules"
            ]
        )

    @staticmethod
    def _write(value):
        handle = tempfile.NamedTemporaryFile("w", delete=False)
        json.dump(value, handle)
        handle.close()
        return handle.name


class NewRulesTest(unittest.TestCase):
    def test_failed_units_ignore_fnmatch_and_critical_count(self):
        cfg, _ = config.load_config(os.devnull + "-missing")
        engine = RuleEngine(cfg)
        snapshot = {
            "failed_units": ["NetworkManager-wait-online.service", "one.service", "two.service", "three.service"]
        }
        alerts = [a for a in engine.evaluate(snapshot, 0) if a.rule == "failed_units"]
        self.assertEqual(alerts[0].severity, "critical")
        self.assertNotIn("NetworkManager", alerts[0].body)
        self.assertIn("systemctl status <unit>", alerts[0].body)

    def test_non_dangerous_rule_does_not_repeat_by_default(self):
        cfg, _ = config.load_config(os.devnull + "-missing")
        cfg["notify"]["repeat_minutes"] = 1
        engine = RuleEngine(cfg)
        snapshot = {"failed_units": ["one.service", "two.service", "three.service"]}
        self.assertEqual(len([a for a in engine.evaluate(snapshot, 0) if a.rule == "failed_units"]), 1)
        self.assertEqual([a for a in engine.evaluate(snapshot, 61) if a.rule == "failed_units"], [])

    def test_recovery_keeps_previous_level_even_when_report_flag_false(self):
        cfg, _ = config.load_config(os.devnull + "-missing")
        cfg["rules"]["memory_used"]["for_seconds"] = 0
        engine = RuleEngine(cfg)
        engine.evaluate({"memory": {"used_percent": 99}}, 0)
        recovered = engine.rules["memory_used"].evaluate(
            {"memory": {"used_percent": 20}}, cfg["rules"]["memory_used"], 1, 0, False
        )
        self.assertEqual(recovered[0].previous, "critical")

    def test_io_pressure_body_uses_psi_and_conditional_disk_detail(self):
        snapshot = {"io": [{"device": "sda", "util_percent": 0.1}], "top": {"io": [{"name": "dd"}]}}
        body = _describe_io_pressure("warning", 31, snapshot)[1]
        self.assertIn("31% thời gian trong 10 giây qua", body)
        self.assertNotIn("sda bận", body)
        snapshot["io"][0]["util_percent"] = 20
        self.assertIn("sda bận 20%", _describe_io_pressure("warning", 31, snapshot)[1])

    def test_min_severity_records_but_does_not_notify(self):
        cfg, _ = config.load_config(os.devnull + "-missing")
        cfg["notify"]["min_severity"] = "warning"

        class Notifier:
            def __init__(self):
                self.sent = []

            def send(self, *args, **kwargs):
                self.sent.append(args)

        with tempfile.TemporaryDirectory() as directory:
            recorder = __import__("healthwatch.recorder", fromlist=["Recorder"]).Recorder(directory, boot="b")
            notifier = Notifier()
            watcher = daemon.Daemon(cfg, collector=object(), recorder=recorder, notifier=notifier)
            watcher.emit("info", "test", "body", "test-alert")
            recorder.close()
            self.assertEqual(notifier.sent, [])
            self.assertTrue(any(record.get("type") == "alert" for record in export_mod.iter_records(directory)))


class ExportTest(unittest.TestCase):
    def test_group_alerts_and_export_bundle(self):
        with tempfile.TemporaryDirectory() as state, tempfile.TemporaryDirectory() as output:
            records = [
                {"type": "start", "ts": 100, "boot_id": "b"},
                {
                    "type": "sample",
                    "ts": 101,
                    "boot_id": "b",
                    "cpu": {"percent": 10},
                    "memory": {"used_percent": 20},
                    "pressure": {"io": {"full_avg10": 2}, "memory": {"full_avg10": 1}},
                    "thermal": [{"temp_c": 40}],
                },
                {
                    "type": "alert",
                    "ts": 102,
                    "boot_id": "b",
                    "rule": "x",
                    "severity": "warning",
                    "title": "ồn",
                    "body": "x",
                },
                {"type": "stop", "ts": 103, "boot_id": "b"},
            ]
            path = os.path.join(state, "blackbox-2026-12-08.jsonl")
            with open(path, "w", encoding="utf-8") as stream:
                for record in records:
                    stream.write(json.dumps(record) + "\n")
            self.assertEqual(export_mod.group_alerts(records)[0]["count"], 1)
            out = os.path.join(output, "report.tar.gz")
            with mock.patch.object(export_mod.util, "state_dir", return_value=state), mock.patch.object(
                export_mod, "_run", return_value=("ok", 0)
            ), mock.patch.object(
                export_mod,
                "_machine_info",
                return_value={"distro": "x", "kernel": "k", "uptime_seconds": 1, "cpu": 1, "ram_mb": 2},
            ):
                result = export_mod.export_report(hours=24, out=out, now=200)
            self.assertTrue(os.path.getsize(out) > 0)
            import tarfile

            with tarfile.open(out, "r:gz") as archive:
                self.assertTrue(
                    {
                        "summary.md",
                        "alerts.jsonl",
                        "samples.jsonl",
                        "status.json",
                        "report.txt",
                        "journal.txt",
                    }.issubset(archive.getnames())
                )
            self.assertEqual(result[3:], (0, 0))


if __name__ == "__main__":
    unittest.main()
