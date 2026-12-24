import sqlite3
import tempfile
import unittest
from pathlib import Path

from tgtagger.storage import Store


class LanguageMigrationTests(unittest.TestCase):
    def test_existing_database_migrates_without_losing_preferences_or_tags(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "database.sqlite"
            with Store(path) as old:
                old.register_user(42, "Owner")
                old.replace_allowed_tags(["AI"])
                old.reserve_user(42, 1)
            with sqlite3.connect(path) as db:
                db.execute("DROP TABLE user_languages")
                db.execute("PRAGMA user_version=1")
            with Store(path) as migrated:
                migrated.set_language(42, "ru")
                self.assertEqual(
                    (migrated.user_language(42), migrated.get_allowed_tags(), migrated.usage(42)), ("ru", ["#AI"], 1)
                )
            with Store(path) as reopened:
                self.assertEqual(reopened.user_language(42), "ru")

    def test_inferred_language_does_not_replace_explicit_choice(self):
        with Store(":memory:") as store:
            store.register_user(42)
            store.set_language(42, "ru")
            store.set_language(42, "en", initial=True)
            self.assertEqual(store.user_language(42), "ru")
