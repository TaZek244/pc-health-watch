"""Hạ xung nhiệt: % thời gian gói CPU bị hạ xung (package_throttle_total_time_ms), không đếm số lần."""

import os
import tempfile
import unittest

from healthwatch.collectors.system import SystemCollector
from healthwatch.config import DEFAULTS
from healthwatch.rules import _describe_thermal_throttle, _thermal_throttle


def _write(root, cpu, package, total_ms, count=0):
    base = os.path.join(root, "sys/devices/system/cpu", "cpu%d" % cpu)
    os.makedirs(os.path.join(base, "thermal_throttle"), exist_ok=True)
    os.makedirs(os.path.join(base, "topology"), exist_ok=True)
    with open(os.path.join(base, "thermal_throttle/package_throttle_total_time_ms"), "w") as f:
        f.write(str(total_ms))
    with open(os.path.join(base, "thermal_throttle/package_throttle_count"), "w") as f:
        f.write(str(count))
    with open(os.path.join(base, "topology/physical_package_id"), "w") as f:
        f.write(str(package))


class ThrottleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.collector = SystemCollector(root=self.root)
        self.now = [1000.0]
        self.collector.clock = lambda: self.now[0]

    def tearDown(self):
        self.tmp.cleanup()

    def sample(self, total_ms, cpus=16, count=0):
        for cpu in range(cpus):
            _write(self.root, cpu, 0, total_ms, count)  # bộ đếm GÓI lặp lại ở mọi lõi
        return self.collector._thermal_throttle()

    def test_many_short_events_is_not_throttling(self):
        # thực tế laptop này: ~100 lần/phút nhưng chỉ vài ms mỗi lần
        self.sample(4000, count=1000)
        for _ in range(10):
            self.now[0] += 60
            result = self.sample(4000 + 50, count=2000)
        self.assertLess(result["throttled_percent"], 1)

    def test_package_counted_once_not_per_cpu(self):
        self.sample(0)
        self.now[0] += 100
        result = self.sample(20000)  # 20 s / 100 s = 20 %, không phải 16 × 20 %
        self.assertEqual(result["throttled_percent"], 20.0)

    def test_needs_one_minute_of_data(self):
        self.sample(0)
        self.now[0] += 30
        self.assertIsNone(self.sample(30000)["throttled_percent"])

    def test_window_drops_old_samples_and_counter_reset(self):
        self.sample(0)
        self.now[0] += 700
        self.sample(300000)
        self.now[0] += 100
        result = self.sample(300000)  # mẫu cũ hơn 600 s đã bỏ, 100 s gần đây không hạ xung
        self.assertEqual(result["throttled_percent"], 0.0)
        self.now[0] += 100
        self.assertIsNone(self.sample(10)["throttled_percent"])  # bộ đếm reset (resume/reboot driver)

    def test_no_sysfs_returns_empty(self):
        self.assertEqual(self.collector._thermal_throttle(), {})

    def test_rule_input_and_text(self):
        self.assertEqual(_thermal_throttle({"thermal_throttle": {"throttled_percent": None}}), [])
        key, value, ctx = _thermal_throttle({"thermal_throttle": {"throttled_percent": 35.0, "window_seconds": 600}})[0]
        self.assertEqual((key, value), ("cpu", 35.0))
        title, body = _describe_thermal_throttle("critical", value, ctx)
        self.assertIn("35%", title)
        self.assertIn("10 phút", body)
        cfg = DEFAULTS["rules"]["thermal_throttle"]
        self.assertLess(cfg["warning"], cfg["critical"])


if __name__ == "__main__":
    unittest.main()
