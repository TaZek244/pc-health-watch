import json
import os
import tempfile
import unittest

from healthwatch.collectors.smart import (
    SmartTransientError,
    allowed_device_name,
    list_disks,
    parse_smart_json,
    read_smart,
)

NVME = {
    "device": {"name": "/dev/nvme0n1"},
    "model_name": "Fast NVMe",
    "smart_status": {"passed": True},
    "temperature": {"current": 35},
    "nvme_smart_health_information_log": {
        "critical_warning": 0,
        "percentage_used": 3,
        "media_errors": 0,
        "power_on_hours": 12,
        "unsafe_shutdowns": 1,
    },
}
SATA = {
    "device": {"name": "/dev/sda"},
    "model_name": "Old SATA",
    "smart_status": {"passed": True},
    "temperature": {"current": 40},
    "ata_smart_attributes": {
        "table": [
            {"id": 5, "raw": {"value": 2}},
            {"id": 9, "raw": {"value": 100}},
            {"id": 197, "raw": {"value": 0}},
            {"id": 198, "raw": {"value": 0}},
        ]
    },
}


class SmartTest(unittest.TestCase):
    def test_device_names_match_all_sudoers_bracket_patterns(self):
        allowed = ("sda", "sdab", "nvme0n1", "nvme10n1", "nvme0n12")
        rejected = ("sda1", "nvme0n1p1", "sda -t long", "loop0", "zram0", "dm-0")
        self.assertTrue(all(allowed_device_name(name) for name in allowed))
        self.assertTrue(all(not allowed_device_name(name) for name in rejected))

    def test_parse_nvme_and_sata(self):
        nvme = parse_smart_json(NVME)
        self.assertEqual(nvme["percent_used"], 3)
        self.assertEqual(nvme["problems"], [])
        sata = parse_smart_json(SATA)
        self.assertEqual(sata["reallocated"], 2)
        self.assertTrue(sata["problems"])

    def test_sata_packed_temperature(self):
        data = dict(SATA)
        data["temperature"] = {}
        data["ata_smart_attributes"] = {"table": [{"id": 194, "raw": {"value": 0x2D00}}]}
        self.assertEqual(parse_smart_json(data)["temp_c"], 0)

    def test_read_smart_ignores_exit_code_and_lists_disks(self):
        calls = []

        def runner(command):
            calls.append(command)
            return 2, json.dumps(NVME)

        self.assertEqual(read_smart("/dev/nvme0n1", use_sudo=False, runner=runner)["model"], "Fast NVMe")
        self.assertEqual(calls[0], ["smartctl", "-j", "-a", "/dev/nvme0n1"])
        with tempfile.TemporaryDirectory() as root:
            for name in ("sda", "loop0", "nvme0n1", "zram0", "dm-0"):
                os.makedirs(os.path.join(root, "sys/block", name))
            self.assertEqual(list_disks(root), ["/dev/nvme0n1", "/dev/sda"])

    def test_timeout_is_transient(self):
        def runner(command, timeout=0):
            self.assertEqual(timeout, 15)
            return -1, ""

        with self.assertRaises(SmartTransientError):
            read_smart("/dev/sda", use_sudo=False, runner=runner)


if __name__ == "__main__":
    unittest.main()
