import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("DB_PATH", ":memory:")

import bot


class PersistentDatabasePathTests(unittest.TestCase):
    def test_legacy_relative_database_is_migrated_to_data_volume(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data_dir = root / "data"
            legacy = root / "giveaways.db"
            connection = sqlite3.connect(legacy)
            connection.execute("CREATE TABLE sample (value TEXT)")
            connection.execute("INSERT INTO sample(value) VALUES ('preserve-me')")
            connection.commit()
            connection.close()

            old_cwd = Path.cwd()
            try:
                os.chdir(root)
                with patch.dict(os.environ, {"DATA_DIR": str(data_dir)}):
                    target = Path(bot.resolve_persistent_db_path("giveaways.db"))
            finally:
                os.chdir(old_cwd)

            self.assertEqual(target, data_dir / "giveaways.db")
            self.assertTrue(target.is_file())
            migrated = sqlite3.connect(target)
            try:
                value = migrated.execute("SELECT value FROM sample").fetchone()[0]
            finally:
                migrated.close()
            self.assertEqual(value, "preserve-me")


if __name__ == "__main__":
    unittest.main()
