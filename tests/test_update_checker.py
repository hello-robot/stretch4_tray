import json
import logging
import sys
import unittest
from pathlib import Path

# Ensure package root is in path
package_root = Path(__file__).parent.parent
sys.path.insert(0, str(package_root))

from PIL import Image

from stretch4_tray.update_checker import UpdateChecker, add_update_badge, parse_check_output


def _updater(items, complete=True):
    return {"updater": "x", "complete": complete, "items": items}


def _item(name, pending):
    return {"key": name, "name": name, "pending": pending}


class TestParseCheckOutput(unittest.TestCase):

    def test_up_to_date(self):
        out = json.dumps([_updater([_item("a", False)]), _updater([])])
        self.assertEqual(parse_check_output(0, out), [])

    def test_updates_available(self):
        out = json.dumps([_updater([_item("a", True), _item("b", False)]), _updater([_item("c", True)])])
        self.assertEqual(parse_check_output(10, out), ["a", "c"])

    def test_failed_check_still_reports_pending(self):
        """One updater failing must not hide updates the others found."""
        out = json.dumps([_updater([_item("a", True)]), _updater([], complete=False)])
        self.assertEqual(parse_check_output(1, out), ["a"])

    def test_incomplete_check_is_unknown(self):
        """e.g. no network: nothing pending, but the check could not finish."""
        out = json.dumps([_updater([]), _updater([], complete=False)])
        self.assertIsNone(parse_check_output(1, out))

    def test_failure_with_nothing_pending_is_unknown(self):
        self.assertIsNone(parse_check_output(1, json.dumps([_updater([])])))

    def test_not_json(self):
        self.assertIsNone(parse_check_output(1, "Traceback ..."))
        self.assertIsNone(parse_check_output(10, ""))
        self.assertEqual(parse_check_output(0, ""), [])


class TestUpdateChecker(unittest.TestCase):

    def setUp(self):
        self.notifications = []
        self.checker = UpdateChecker(lambda: None, logging.getLogger("test"), self.notifications.append)

    def test_labels(self):
        self.assertEqual(self.checker.menu_label("Update Stretch"), "Update Stretch")
        self.assertEqual(self.checker.tooltip("Tray"), "Tray")
        self.checker.pending = ["a"]
        self.assertEqual(self.checker.menu_label("Update Stretch"), "Update Stretch (1 available)")
        self.assertEqual(self.checker.tooltip("Tray"), "Tray: 1 update available")
        self.checker.pending = ["a", "b"]
        self.assertEqual(self.checker.tooltip("Tray"), "Tray: 2 updates available")

    def test_notifies_only_about_new_updates(self):
        self.checker._notify_new_updates(["a", "b"])
        self.checker._notify_new_updates(["a", "b"])
        self.assertEqual(len(self.notifications), 1)
        self.checker._notify_new_updates(["a", "b", "c"])
        self.assertEqual(len(self.notifications), 2)
        self.checker._notify_new_updates([])
        self.checker._notify_new_updates(["a"])
        self.assertEqual(len(self.notifications), 3)


class TestUpdateBadge(unittest.TestCase):

    def test_badge_top_right_only(self):
        icon = Image.new("RGBA", (200, 200), (20, 40, 60, 255))
        badged = add_update_badge(icon)
        self.assertEqual(badged.size, icon.size)
        self.assertEqual(badged.getpixel((10, 190)), icon.getpixel((10, 190)))
        self.assertNotEqual(badged.getpixel((180, 20)), icon.getpixel((180, 20)))


if __name__ == "__main__":
    unittest.main()
