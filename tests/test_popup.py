import unittest

from healthwatch.popup import monitor_command


class PopupTest(unittest.TestCase):
    def test_monitor_choice_prefers_desktop_monitor(self):
        available = {"missioncenter", "btop", "kitty"}
        self.assertEqual(monitor_command(lambda name: name in available, {}), ["missioncenter"])

    def test_monitor_choice_uses_terminal_and_fallback_order(self):
        available = {"foot", "htop", "top"}
        self.assertEqual(monitor_command(lambda name: name in available, {}), ["foot", "-e", "htop"])


if __name__ == "__main__":
    unittest.main()
