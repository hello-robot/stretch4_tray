import logging
import sys
import unittest
from pathlib import Path

# Ensure package root is in path
package_root = Path(__file__).parent.parent
sys.path.insert(0, str(package_root))

from stretch4_tray.contact_sensitivity import (
    LEVEL_MIXED,
    LEVEL_ON,
    ContactSensitivityMonitor,
    MockRobotClient,
    level_label,
    order_levels,
    read_joint_level,
    summarize_levels,
)


class TestLevels(unittest.TestCase):

    def test_order_drops_deprecated_names_and_puts_off_last(self):
        names = ['off', 'low_strength', 'medium_strength', 'high_strength', 'default',
                 'high_sensitivity_manipulation', 'strong_manipulation', 'sensitivity_default']
        self.assertEqual(order_levels(names), ['low_strength', 'medium_strength', 'high_strength', 'off'])

    def test_order_keeps_unknown_strengths_before_off(self):
        self.assertEqual(order_levels(['off', 'medium_strength', 'extreme_strength']),
                         ['medium_strength', 'extreme_strength', 'off'])

    def test_order_empty_for_joint_without_guarded_contact(self):
        self.assertEqual(order_levels([]), [])

    def test_labels(self):
        self.assertEqual(level_label('medium_strength'), 'Medium')
        self.assertEqual(level_label('very_low_strength'), 'Very Low')
        self.assertEqual(level_label('off'), 'Off')
        self.assertEqual(level_label(LEVEL_ON), 'On')
        self.assertEqual(level_label(LEVEL_MIXED), 'Mixed')
        self.assertEqual(level_label(None), 'Unknown')

    def test_summary(self):
        self.assertEqual(summarize_levels(['low_strength', 'low_strength', None]), 'low_strength')
        self.assertEqual(summarize_levels(['low_strength', 'medium_strength']), LEVEL_MIXED)
        self.assertIsNone(summarize_levels([None, None]))

    def test_summary_unreported_level_agrees_with_reported_one(self):
        self.assertEqual(summarize_levels([LEVEL_ON, 'medium_strength', 'medium_strength']), 'medium_strength')
        self.assertEqual(summarize_levels([LEVEL_ON, LEVEL_ON]), LEVEL_ON)
        self.assertEqual(summarize_levels([LEVEL_ON, 'off']), LEVEL_MIXED)
        self.assertEqual(summarize_levels([LEVEL_ON, 'low_strength', 'medium_strength']), LEVEL_MIXED)


class TestReadJointLevel(unittest.TestCase):
    """The status shapes of stretch4_body main."""

    STATUS = {
        'lift': {'motor': {'enable_guarded_mode': 1}},
        'arm': {'motor': {'enable_guarded_mode': 0}},
        'omnibase': {'wheel_0': {'enable_guarded_mode': 1}, 'wheel_1': {'enable_guarded_mode': 1},
                     'wheel_2': {'enable_guarded_mode': 1}, 'server': {}},
        'end_of_arm': {
            'wrist_yaw': {'guarded_contact': {'enabled': True, 'sensitivity': 'low_strength'}},
            'wrist_pitch': {'guarded_contact': {'enabled': False, 'sensitivity': 'medium_strength'}},
            'stretch_gripper': {'pos': 0.0},
        },
    }

    def test_steppers_report_only_on_off(self):
        self.assertEqual(read_joint_level(self.STATUS, 'lift'), LEVEL_ON)
        self.assertEqual(read_joint_level(self.STATUS, 'arm'), 'off')
        self.assertEqual(read_joint_level(self.STATUS, 'omnibase'), LEVEL_ON)

    def test_wrist_reports_its_level(self):
        self.assertEqual(read_joint_level(self.STATUS, 'wrist_yaw'), 'low_strength')

    def test_wrist_turned_off(self):
        self.assertEqual(read_joint_level(self.STATUS, 'wrist_pitch'), 'off')

    def test_missing(self):
        self.assertIsNone(read_joint_level(self.STATUS, 'stretch_gripper'))
        self.assertIsNone(read_joint_level(self.STATUS, 'wrist_roll'))
        self.assertIsNone(read_joint_level({}, 'lift'))


class TestMonitor(unittest.TestCase):

    def setUp(self):
        self.changes = 0
        self.notifications = []
        self.robot = MockRobotClient()

        def on_change():
            self.changes += 1

        self.monitor = ContactSensitivityMonitor(
            logger=logging.getLogger("test"), on_change=on_change, notify=self.notifications.append,
            robot_factory=lambda: self.robot,
        )

    def levels(self):
        return {j.joint: j.level for j in self.monitor.snapshot.joints}

    def test_reads_joints_and_skips_gripper(self):
        self.monitor._refresh()
        snapshot = self.monitor.snapshot
        self.assertTrue(snapshot.connected)
        self.assertEqual(self.levels(), {
            'lift': LEVEL_ON, 'arm': LEVEL_ON, 'omnibase': LEVEL_ON,
            'wrist_pitch': 'medium_strength', 'wrist_roll': 'medium_strength', 'wrist_yaw': 'medium_strength',
        })
        self.assertEqual(snapshot.robot_levels, ['low_strength', 'medium_strength', 'high_strength', 'off'])
        self.assertEqual(snapshot.overall, 'medium_strength')  # The steppers only say "on"
        self.assertEqual(self.changes, 1)

    def test_no_change_no_menu_rebuild(self):
        self.monitor._refresh()
        self.monitor._refresh()
        self.assertEqual(self.changes, 1)

    def test_set_all_joints(self):
        self.monitor._set_level('low_strength', None)
        self.assertEqual(set(self.levels().values()), {'low_strength'})
        self.assertEqual(self.monitor.snapshot.overall, 'low_strength')
        self.assertEqual(self.notifications, ["Contact sensitivity: all joints set to Low"])

    def test_set_one_joint(self):
        self.monitor._set_level('high_strength', 'lift')
        levels = self.levels()
        self.assertEqual(levels['lift'], 'high_strength')
        self.assertEqual(levels['arm'], LEVEL_ON)
        self.assertEqual(self.robot._levels['lift'], 'high_strength')
        self.assertEqual(self.robot._levels['arm'], 'medium_strength')
        self.assertEqual(self.monitor.snapshot.overall, LEVEL_MIXED)

    def test_off_forgets_the_level_set_from_the_tray(self):
        self.monitor._set_level('high_strength', 'arm')
        self.monitor._set_level('off', 'arm')
        self.assertEqual(self.levels()['arm'], 'off')
        self.robot._levels['arm'] = 'medium_strength'  # Turned back on by another client
        self.monitor._refresh()
        self.assertEqual(self.levels()['arm'], LEVEL_ON)

    def test_server_not_running(self):
        self.robot.startup = lambda **kwargs: False
        self.monitor._refresh()
        self.assertFalse(self.monitor.snapshot.connected)
        self.monitor._set_level('low_strength', None)
        self.assertIn("not running", self.notifications[-1])

    def test_stop_disarms_robot_client(self):
        self.monitor._refresh()
        self.monitor.stop()
        self.assertFalse(self.robot.is_valid)


if __name__ == "__main__":
    unittest.main()
