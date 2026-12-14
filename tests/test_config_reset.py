import tempfile
import unittest
from pathlib import Path
import sys

# Ensure package root is in path
package_root = Path(__file__).parent.parent
sys.path.insert(0, str(package_root))

from stretch4_tray.scripts_config import ScriptsConfig
from stretch4_tray.stretch_tray import (
    create_user_config_file,
    defaults_changed_since_created,
    get_config_defaults_hash,
    get_config_version,
    get_defaults_hash,
    get_package_version,
)

ITEM = (
    "- key: {key}\n  icon: ''\n  name: {key}\n  command: echo {key}\n  open_terminal: false\n"
    "  description: ''\n  separator_after: false\n  category: robot\n  visible_in_tray: true\n"
)


class TestConfigReset(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.defaults = self.tmp / "stretch_4_scripts.yaml"
        self.defaults.write_text(ITEM.format(key="a") + ITEM.format(key="b"))
        self.user = self.tmp / "fleet" / "stretch_tray.yaml"

    def tearDown(self):
        self._tmp.cleanup()

    def test_created_config_records_version_and_hash(self):
        create_user_config_file(self.defaults, self.user)
        self.assertEqual(get_config_version(self.user), get_package_version())
        self.assertEqual(get_config_defaults_hash(self.user), get_defaults_hash(self.defaults))
        # The header is not loaded as a script
        self.assertEqual(list(ScriptsConfig.load_scripts_config_from_file(self.user)), ["a", "b"])

    def test_unchanged_defaults_keep_user_edits(self):
        create_user_config_file(self.defaults, self.user)
        self.user.write_text(self.user.read_text() + ITEM.format(key="mine"))
        self.assertFalse(defaults_changed_since_created(self.user, self.defaults))

    def test_reordered_defaults_trigger_reset(self):
        create_user_config_file(self.defaults, self.user)
        self.defaults.write_text(ITEM.format(key="b") + ITEM.format(key="a"))
        self.assertTrue(defaults_changed_since_created(self.user, self.defaults))

    def test_edited_config_with_changed_defaults_triggers_reset(self):
        create_user_config_file(self.defaults, self.user)
        self.user.write_text(self.user.read_text() + ITEM.format(key="mine"))
        self.defaults.write_text(self.defaults.read_text() + ITEM.format(key="new"))
        self.assertTrue(defaults_changed_since_created(self.user, self.defaults))

    def test_config_without_hash_triggers_reset(self):
        """Configs created before the hash was recorded are reset once, even if the version matches."""
        self.user.parent.mkdir(parents=True)
        self.user.write_text(f"- version: '{get_package_version()}'\n" + self.defaults.read_text())
        self.assertIsNone(get_config_defaults_hash(self.user))
        self.assertTrue(defaults_changed_since_created(self.user, self.defaults))


if __name__ == "__main__":
    unittest.main()
