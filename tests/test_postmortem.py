import json
import os
import tempfile
import unittest
from datetime import datetime

from healthwatch import postmortem


class PostmortemTest(unittest.TestCase):
    def test_list_boots_old_and_new_format(self):
        text = """IDX BOOT ID FIRST ENTRY LAST ENTRY
 -1 2f3c0000-1111-2222-3333-abcdef0000a1 Mon 2026-11-23 08:01:02 +07—Mon 2026-11-23 17:44:10 +07
  0 1234567890abcdef1234567890abcdef  Mon 2026-11-24 08:01:02 +07 - Mon 2026-11-24 17:44:10 +07  42
"""
        result = postmortem.list_boots(lambda command: (0, text))
        self.assertEqual(result[0]["index"], -1)
        self.assertEqual(result[0]["boot_id"], "2f3c0000111122223333abcdef0000a1")
        self.assertEqual(len(result), 2)

    def test_list_boots_uses_c_locale_and_space_separated_systemd_255(self):
        calls = []
        text = "  -1 b7a7ff31a17544aea0d82dffb873d118 Thu 2026-12-03 17:17:13 +07 Thu 2026-12-03 17:31:19 +07\n"

        def runner(command, env=None):
            calls.append(env)
            return 0, text

        result = postmortem.list_boots(runner)
        self.assertEqual(result[0]["first"], "Thu 2026-12-03 17:17:13 +07")
        self.assertEqual(result[0]["last"], "Thu 2026-12-03 17:31:19 +07")
        self.assertEqual(calls[0]["LC_ALL"], "C")

    def test_shutdown_cases(self):
        self.assertIsNone(postmortem.shutdown_was_clean(""))
        self.assertTrue(postmortem.shutdown_was_clean("x\nReached target Reboot"))
        self.assertFalse(postmortem.shutdown_was_clean("kernel panic\nfoo"))
        self.assertFalse(postmortem.shutdown_was_clean("PM: suspend entry"))

    def test_load_blackbox(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "blackbox-2026.jsonl")
            with open(path, "w", encoding="utf-8") as stream:
                stream.write(json.dumps({"type": "sample", "boot_id": "AA-BB", "ts": 2}) + "\n")
                stream.write("{broken\n")
                stream.write(json.dumps({"type": "sample", "boot_id": "ccdd", "ts": 1}) + "\n")
            records = postmortem.load_blackbox(directory, "aabb")
            self.assertEqual([record["ts"] for record in records], [2])

    def test_analyze_ram_disk_and_normal_hang(self):
        sample = {
            "type": "sample",
            "ts": 1000,
            "memory": {"used_percent": 97},
            "top": {"memory": [{"name": "chrome", "rss_mb": 900}]},
        }
        report = postmortem.analyze([sample], [], False)
        self.assertTrue(any("Hết RAM" in finding["text"] for finding in report["findings"]))
        report = postmortem.analyze(
            [{"type": "sample", "ts": 1}], [{"category": "disk", "severity": "critical", "summary": "I/O"}], False
        )
        self.assertTrue(any("Kernel báo lỗi ổ đĩa" in finding["text"] for finding in report["findings"]))
        report = postmortem.analyze([{"type": "sample", "ts": 1}], [], False)
        self.assertTrue(any("đơ đột ngột" in finding["text"] for finding in report["findings"]))

    def test_userspace_gpf_is_not_reported_as_kernel_hang(self):
        report = postmortem.analyze(
            [{"type": "sample", "ts": 1}],
            [
                {
                    "category": "app_crash",
                    "severity": "info",
                    "summary": "Ứng dụng pango-view bị crash (general protection fault)",
                }
            ],
            True,
        )
        self.assertFalse(any("hung task / soft lockup" in finding["text"] for finding in report["findings"]))

    def test_kernel_events_runner_and_build_report(self):
        def classify(line):
            return {"category": "disk", "severity": "critical", "summary": line}

        def runner(command):
            if command[:2] == ["journalctl", "--list-boots"]:
                return 0, " -1 aabbccdd00112233445566778899aabb Mon first  -  last\n"
            if command[1:3] == ["-b", "-1"]:
                return 0, "2026-11-24T10:00:00+07 kernel error"
            return 0, "2026-11-24T10:00:00+07 kernel error"

        events = postmortem.kernel_events_for_boot(-1, runner, classify)
        self.assertEqual(len(events), 1)
        report = postmortem.build_report(-1, tempfile.mkdtemp(), runner, classify)
        self.assertIn("findings", report)


class ReviewFixesTest(unittest.TestCase):
    def test_short_thermal_spike_is_info_only(self):
        report = postmortem.analyze(
            [{"type": "sample", "ts": 5, "thermal": [{"label": "core", "temp_c": 90}], "cpu": {"percent": 4}}],
            [],
            True,
        )
        finding = next(item for item in report["findings"] if "Nhiệt độ" in item["text"])
        self.assertEqual(finding["severity"], "info")
        self.assertNotIn("Quá nhiệt", finding["text"])

    def test_sustained_thermal_and_kernel_thermal(self):
        samples = [{"type": "sample", "ts": ts, "thermal": [{"label": "core", "temp_c": 91}]} for ts in (0, 5, 10)]
        report = postmortem.analyze(samples, [], False)
        self.assertTrue(
            any(item["severity"] == "critical" and "Quá nhiệt" in item["text"] for item in report["findings"])
        )
        report = postmortem.analyze(
            [{"type": "sample", "ts": 0, "thermal": [{"label": "core", "temp_c": 91}]}],
            [{"category": "thermal", "severity": "critical", "summary": "CPU quá nóng"}],
            True,
        )
        self.assertTrue(
            any(
                item["severity"] == "critical" and "Kernel ghi nhận quá nhiệt" in item["text"]
                for item in report["findings"]
            )
        )

    def test_clean_report_heading_and_metric_downgrade(self):
        report = postmortem.analyze([{"type": "sample", "ts": 0, "memory": {"used_percent": 97}}], [], True)
        self.assertEqual(report["findings"][0]["severity"], "warning")
        self.assertIn("Ghi nhận:", postmortem.format_report(report))
        self.assertNotIn("Nguyên nhân khả dĩ:", postmortem.format_report(report))

    def test_gpu_brand_and_process_are_reported(self):
        cases = (
            ("Intel", "i915 0000:00:02.0: [drm] GPU HANG", "Intel (i915)"),
            ("AMD", "amdgpu: GPU fault detected", "AMD (amdgpu)"),
            ("NVIDIA", "NVRM: Xid (PCI:0000:01:00): 79", "NVIDIA"),
        )
        for _, line, label in cases:
            with self.subTest(label=label):
                report = postmortem.analyze(
                    [], [{"category": "gpu", "severity": "critical", "summary": "GPU lỗi", "line": line}], True
                )
                texts = [finding["text"] for finding in report["findings"]]
                self.assertTrue(any(label in text for text in texts))

        report = postmortem.analyze(
            [],
            [
                {
                    "category": "gpu",
                    "severity": "critical",
                    "summary": "GPU Intel bị treo (GPU HANG)",
                    "line": "2026-12-03T16:54:26+0700 host kernel: i915: GPU HANG in CanvasRenderer [19820]",
                }
            ],
            True,
        )
        self.assertIn("CanvasRenderer", report["findings"][-1]["text"])

    def test_gpu_hang_is_primary_cause_and_suppresses_low_io(self):
        event_time = datetime.fromisoformat("2026-12-03T16:54:26+07:00").timestamp()
        report = postmortem.analyze(
            [
                {
                    "type": "sample",
                    "ts": event_time - 3,
                    "io": [{"util_percent": 10}],
                    "cpu": {"iowait_percent": 2},
                    "pressure": {"io": {"full_avg10": 80}},
                }
            ],
            [
                {
                    "category": "gpu",
                    "severity": "critical",
                    "summary": "GPU Intel bị treo (GPU HANG)",
                    "line": "2026-12-03T16:54:26+0700 host kernel: i915: GPU HANG in CanvasRenderer [19820]",
                }
            ],
            False,
        )
        self.assertEqual(report["likely_cause"], "gpu_hang")
        self.assertTrue(report["findings"][0]["text"].startswith("Máy đơ do GPU treo"))
        self.assertFalse(any("Nghi SSD/ổ đĩa chậm" in finding["text"] for finding in report["findings"]))

    def test_gpu_hang_requires_unclean_and_recent_event(self):
        event_time = datetime.fromisoformat("2026-12-03T16:54:26+07:00").timestamp()
        event = {
            "category": "gpu",
            "severity": "critical",
            "summary": "GPU Intel bị treo (GPU HANG)",
            "line": "2026-12-03T16:54:26+0700 host kernel: i915: GPU HANG",
        }
        clean_report = postmortem.analyze([{"type": "sample", "ts": event_time}], [event], True)
        self.assertIsNone(clean_report["likely_cause"])
        old_report = postmortem.analyze([{"type": "sample", "ts": event_time + 121}], [event], False)
        self.assertIsNone(old_report["likely_cause"])
        self.assertFalse(any("Máy đơ do GPU treo" in finding["text"] for finding in old_report["findings"]))

    def test_stopped_target_is_not_clean(self):
        text = "x\nsystemd[1]: Stopped target Sound Card.\npulseaudio: Shutting down.\nkernel: usb 1-1: disconnect"
        self.assertFalse(postmortem.shutdown_was_clean(text))

    def test_readonly_reported_once_with_mounts(self):
        samples = [
            {"type": "sample", "ts": t, "disks": [{"mount": "/", "readonly": True, "free_gb": 9}]} for t in (1, 2, 3)
        ]
        texts = [f["text"] for f in postmortem.analyze(samples, [], False)["findings"]]
        self.assertEqual(sum("read-only" in t for t in texts), 1)

    def test_small_partition_uses_percentage_for_postmortem(self):
        samples = [
            {
                "type": "sample",
                "ts": 1000,
                "disks": [{"mount": "/boot", "used_percent": 97, "free_gb": 0.03}],
            }
        ]
        report = postmortem.analyze(samples, [], False)
        self.assertNotIn("disks.min_free_gb", report["peaks"])
        self.assertFalse(any("Đĩa gần đầy" in item["text"] for item in report["findings"]))
        samples[0]["disks"][0]["used_percent"] = 98
        report = postmortem.analyze(samples, [], False)
        self.assertTrue(any("Đĩa gần đầy" in item["text"] for item in report["findings"]))

    def test_kernel_finding_has_example(self):
        events = [{"category": "disk", "severity": "critical", "summary": "Lỗi I/O trên sda"}]
        texts = [f["text"] for f in postmortem.analyze([], events, False)["findings"]]
        self.assertTrue(any("Lỗi I/O trên sda" in t for t in texts))

    def test_build_report_uses_blackbox_events_and_stop(self):
        boot = "0123456789abcdef0123456789abcdef"

        def runner(command, timeout=5):
            if "--list-boots" in command:
                return 0, " -1 %s Mon 2026-11-23 08:01:02 +07—Mon 2026-11-23 17:44:10 +07\n" % boot
            return 1, ""

        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "blackbox-2026-11-23.jsonl"), "w") as f:
                f.write(
                    json.dumps({"type": "start", "boot_id": "01234567-89ab-cdef-0123-456789abcdef", "ts": 1}) + "\n"
                )
                f.write(
                    json.dumps(
                        {
                            "type": "event",
                            "boot_id": boot,
                            "ts": 2,
                            "category": "gpu",
                            "severity": "critical",
                            "summary": "GPU rớt khỏi bus",
                        }
                    )
                    + "\n"
                )
            report = postmortem.build_report(-1, d, runner=runner, classify=lambda line: None)
        self.assertEqual(report["blackbox_records"], 2)
        self.assertIsNone(report["clean"])  # có start, không có stop và journal không đọc được
        self.assertTrue(any("GPU" in f["text"] for f in report["findings"]))
        self.assertIn("BÁO CÁO", postmortem.format_report(report))

    def test_build_report_only_last_record_can_prove_clean_shutdown(self):
        boot = "0123456789abcdef0123456789abcdef"

        def runner(command, timeout=5):
            if "--list-boots" in command:
                return 0, " -1 %s Mon 2026-11-23 08:01:02 +07—Mon 2026-11-23 17:44:10 +07\n" % boot
            return 1, ""

        def make_report(records):
            with tempfile.TemporaryDirectory() as directory:
                path = os.path.join(directory, "blackbox-2026-11-23.jsonl")
                with open(path, "w", encoding="utf-8") as stream:
                    for record in records:
                        stream.write(json.dumps(dict(record, boot_id=boot)) + "\n")
                return postmortem.build_report(-1, directory, runner=runner, classify=lambda line: None)

        self.assertTrue(
            make_report([{"type": "start", "ts": 1_700_000_001}, {"type": "stop", "ts": 1_700_000_002}])["clean"]
        )
        self.assertIsNone(
            make_report([{"type": "stop", "ts": 1_700_000_001}, {"type": "start", "ts": 1_700_000_002}])["clean"]
        )


if __name__ == "__main__":
    unittest.main()
