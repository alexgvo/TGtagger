"""Independent, minimal legacy protocol fixtures and real-file migration checks."""

import hashlib
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hypertag.config import ROOT, Settings
from hypertag.legacy_import import import_legacy
from hypertag.storage import StorageError, Store

OWNER = 42
CHANNEL = -1001234567890
STAMP = "2026-12-23T12:15:00+00:00"
NOW = datetime.fromisoformat(STAMP)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def legacy_fixture(path, version=5):
    # Model only the historical reader's public table/column contract, not the old DDL.
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE SchemaVersion(version INTEGER PRIMARY KEY, applied_at TEXT);
            CREATE TABLE Users(user_id INTEGER PRIMARY KEY, user_name TEXT, user_handle TEXT,
                               is_active INTEGER, summary_feature INTEGER, created_at TEXT);
            CREATE TABLE Channels(channel_id INTEGER PRIMARY KEY, channel_name TEXT, channel_handle TEXT,
                                  is_active INTEGER, summary_feature INTEGER, created_at TEXT);
            CREATE TABLE UserChannels(user_channel_id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES Users(user_id),
                                      channel_id INTEGER REFERENCES Channels(channel_id), created_at TEXT);
            CREATE TABLE Activities(activity_id INTEGER PRIMARY KEY, activity_name TEXT);
            CREATE TABLE UserActivities(user_activity_id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES Users(user_id),
                                        activity_id INTEGER REFERENCES Activities(activity_id), message_id INTEGER, performed_at TEXT);
            CREATE TABLE ChannelActivities(channel_activity_id INTEGER PRIMARY KEY, channel_id INTEGER REFERENCES Channels(channel_id),
                                           activity_id INTEGER REFERENCES Activities(activity_id), message_id INTEGER, performed_at TEXT);
            CREATE TABLE ApiCalls(api_call_id INTEGER PRIMARY KEY, api_name TEXT, performed_at TEXT);
            CREATE TABLE Metrics(metric_id INTEGER PRIMARY KEY, metric_name TEXT, metric_display INTEGER, created_at TEXT);
        """)
        if version >= 4:
            db.execute("CREATE TABLE AllowedTags(id INTEGER PRIMARY KEY, tags_json TEXT)")
            db.execute('INSERT INTO AllowedTags VALUES(1, \'["#Python","#AI"]\')')
        db.execute("INSERT INTO SchemaVersion VALUES (?,?)", (version, STAMP))
        db.executemany(
            "INSERT INTO Users VALUES (?, ?, ?, ?, ?, ?)",
            [
                (OWNER, "Saved", "saved_handle", 1, 0, STAMP),
                (99, "Another", "", 1, 1, STAMP),
            ],
        )
        db.execute("INSERT INTO Channels VALUES (?,?,?,?,?,?)", (CHANNEL, "Saved channel", "news", 1, 1, STAMP))
        db.execute("INSERT INTO UserChannels VALUES (?,?,?,?)", (1, OWNER, CHANNEL, STAMP))
        db.executemany(
            "INSERT INTO Activities VALUES (?,?)", [(1, "privateRequest"), (2, "channelRequest"), (3, "archivePreview")]
        )
        db.execute("INSERT INTO UserActivities VALUES (?,?,?,?,?)", (1, OWNER, 1, 7, STAMP))
        db.executemany(
            "INSERT INTO ChannelActivities VALUES (?,?,?,?,?)",
            [
                (1, CHANNEL, 2, 10, STAMP),
                (2, CHANNEL, 2, 10, STAMP),
                (3, CHANNEL, 3, 10, STAMP),
            ],
        )
        db.execute("INSERT INTO ApiCalls VALUES (?,?,?)", (1, "gemini", STAMP))
        db.execute("INSERT INTO Metrics VALUES (?,?,?,?)", (8, "chat_requests", 0, STAMP))


class LegacyImportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name) / "old.sqlite"
        self.target = Path(tmp.name) / "new.sqlite"

    def test_real_v5_backup_import_does_not_change_source(self):
        legacy_fixture(self.source)
        before = digest(self.source)
        import_legacy(self.source, self.target)
        self.assertEqual(digest(self.source), before)

    def test_v5_import_retains_channel_owner_metadata_and_ordered_tags(self):
        legacy_fixture(self.source)
        import_legacy(self.source, self.target)
        with Store(self.target, clock=lambda: NOW) as store:
            self.assertEqual(
                (store.channel_owner(CHANNEL), store.user(OWNER)["user_name"], store.get_allowed_tags()),
                (OWNER, "Saved", ["#Python", "#AI"]),
            )

    def test_v4_import_retains_tags_and_owner(self):
        legacy_fixture(self.source, version=4)
        import_legacy(self.source, self.target)
        with Store(self.target) as store:
            self.assertEqual((store.get_allowed_tags(), store.channel_owner(CHANNEL)), (["#Python", "#AI"], OWNER))

    def test_v3_import_initializes_missing_vocabulary(self):
        legacy_fixture(self.source, version=3)
        import_legacy(self.source, self.target)
        with Store(self.target) as store:
            self.assertEqual((store.get_allowed_tags(), store.channel_owner(CHANNEL)), ([], OWNER))

    def test_history_duplicates_and_archive_preserve_daily_usage(self):
        legacy_fixture(self.source)
        import_legacy(self.source, self.target)
        with Store(self.target, Settings(daily_rate_limit=4), clock=lambda: NOW) as store:
            self.assertEqual(
                (
                    store.usage(CHANNEL, channel=True),
                    store.usage(OWNER),
                    store.already_processed(CHANNEL, 10, channel=True),
                ),
                (3, 1, True),
            )

    def test_import_retains_original_timestamps(self):
        legacy_fixture(self.source)
        import_legacy(self.source, self.target)
        with Store(self.target) as store:
            self.assertEqual(
                store.connection.execute(
                    "SELECT registered_at, connected_at FROM chats WHERE chat_id=?", (CHANNEL,)
                ).fetchone()[:],
                (STAMP, STAMP),
            )

    def test_stats_preserved_from_legacy_rows(self):
        legacy_fixture(self.source)
        import_legacy(self.source, self.target)
        with Store(self.target) as store:
            counts = store.statistics(NOW - timedelta(hours=1), NOW + timedelta(hours=1))
            self.assertEqual(
                (
                    counts["active_users"],
                    counts["chat_requests"],
                    counts["channel_requests"],
                    counts["gemini_api_calls"],
                ),
                (1, 1, 3, 1),
            )

    def test_metric_visibility_and_callback_identifier_preserved(self):
        legacy_fixture(self.source)
        import_legacy(self.source, self.target)
        with Store(self.target) as store:
            preference = next(row for row in store.metric_states() if row["metric_name"] == "chat_requests")
            self.assertEqual((preference["metric_id"], preference["metric_display"]), (8, 0))

    def test_legacy_startup_refused_without_writing(self):
        legacy_fixture(self.source)
        before = digest(self.source)
        with self.assertRaisesRegex(StorageError, "--import-legacy"):
            Store(self.source)
        self.assertEqual(digest(self.source), before)

    def test_refuses_existing_destination_including_source_alias(self):
        legacy_fixture(self.source)
        os.link(self.source, self.target)
        before = digest(self.source)
        with self.assertRaisesRegex(StorageError, "Destination already exists"):
            import_legacy(self.source, self.target)
        self.assertEqual((digest(self.source), digest(self.target)), (before, before))

    def test_refuses_hardlinked_source_snapshot(self):
        legacy_fixture(self.source)
        alias = self.source.with_suffix(".alias.sqlite")
        os.link(self.source, alias)
        with self.assertRaisesRegex(StorageError, "not a hard link"):
            import_legacy(alias, self.target)
        self.assertFalse(self.target.exists())

    def test_refuses_source_symlink_as_destination(self):
        legacy_fixture(self.source)
        self.target.symlink_to(self.source)
        with self.assertRaisesRegex(StorageError, "Destination already exists"):
            import_legacy(self.source, self.target)

    def test_refuses_source_with_wal_sidecar(self):
        legacy_fixture(self.source)
        Path(str(self.source) + "-wal").touch()
        with self.assertRaisesRegex(StorageError, "checkpointed"):
            import_legacy(self.source, self.target)
        self.assertFalse(self.target.exists())

    def test_rejects_multiple_owners_without_publishing(self):
        legacy_fixture(self.source)
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("INSERT INTO UserChannels VALUES (?,?,?,?)", (2, 99, CHANNEL, STAMP))
        before = digest(self.source)
        with self.assertRaisesRegex(StorageError, "more than one owner"):
            import_legacy(self.source, self.target)
        self.assertEqual((self.target.exists(), digest(self.source)), (False, before))

    def test_malformed_vocabulary_does_not_publish_destination(self):
        legacy_fixture(self.source)
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("UPDATE AllowedTags SET tags_json='bad' WHERE id=1")
        with self.assertRaisesRegex(StorageError, "invalid or inconsistent"):
            import_legacy(self.source, self.target)
        self.assertFalse(self.target.exists())

    def test_import_rejects_broken_foreign_keys(self):
        legacy_fixture(self.source)
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("INSERT INTO UserActivities VALUES (?,?,?,?,?)", (2, 1000, 1, 9, STAMP))
        with self.assertRaisesRegex(StorageError, "broken relationships"):
            import_legacy(self.source, self.target)
        self.assertFalse(self.target.exists())

    def test_cli_import_does_not_require_bot_credentials(self):
        legacy_fixture(self.source)
        env = {**os.environ, "TELEGRAM_API_KEY": "", "GEMINI_API_KEY": "", "BOT_ADMIN_USER_ID": ""}
        result = subprocess.run(
            [sys.executable, "-m", "hypertag", "--import-legacy", str(self.source), "--database", str(self.target)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual((result.returncode, self.target.exists()), (0, True), result.stderr)

    def test_cli_refuses_implicit_destination(self):
        legacy_fixture(self.source)
        result = subprocess.run(
            [sys.executable, "-m", "hypertag", "--import-legacy", str(self.source)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(result.returncode, 2)


class IntegrityTests(unittest.TestCase):
    def test_new_layout_enforces_foreign_keys(self):
        with Store(":memory:") as store, self.assertRaises(sqlite3.IntegrityError):
            store.connection.execute(
                "INSERT INTO request_ledger(chat_id,message_id,request_kind,occurred_at) VALUES (?,?,?,?)",
                (OWNER, 1, "private", STAMP),
            )

    def test_new_layout_rejects_duplicate_live_events(self):
        with Store(":memory:") as store:
            store.register_user(OWNER)
            store.reserve_user(OWNER, 1)
            with self.assertRaises(sqlite3.IntegrityError):
                store.connection.execute(
                    "INSERT INTO request_ledger(chat_id,message_id,request_kind,occurred_at) VALUES (?,?,?,?)",
                    (OWNER, 1, "private", STAMP),
                )

    def test_utc_quota_day_handles_offset_timestamps(self):
        with Store(":memory:", clock=lambda: datetime(2026, 12, 23, 23, 30, tzinfo=UTC)) as store:
            store.register_user(OWNER)
            store.connection.execute(
                "INSERT INTO request_ledger(chat_id,message_id,request_kind,occurred_at) VALUES (?,?,?,?)",
                (OWNER, 1, "private", "2026-12-24T00:15:00+01:00"),
            )
            self.assertEqual(store.usage(OWNER), 1)

    def test_refund_does_not_reuse_reservation_id(self):
        with Store(":memory:") as store:
            store.register_user(OWNER)
            before = store.reserve_user(OWNER, 1)
            store.refund_user(OWNER, before)
            after = store.reserve_user(OWNER, 2)
            store.refund_user(OWNER, before)
            self.assertEqual((after > before, store.usage(OWNER)), (True, 1))

    def test_invalid_archive_owner_cannot_reserve(self):
        with Store(":memory:") as store:
            store.register_user(OWNER)
            store.register_channel(CHANNEL)
            store.connect_channel(OWNER, CHANNEL)
            self.assertFalse(store.reserve_archive(CHANNEL, 0, 1))

    def test_competing_channel_connections_award_one_owner(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "database.sqlite"
            with Store(path) as store:
                store.register_user(OWNER)
                store.register_user(99)
                store.register_channel(CHANNEL)
            barrier = Barrier(2)

            def connect(user_id):
                with Store(path) as store:
                    barrier.wait(timeout=3)
                    return store.connect_channel(user_id, CHANNEL)

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(connect, (OWNER, 99)))
            with Store(path) as store:
                self.assertEqual((sum(results), store.channel_owner(CHANNEL)), (1, OWNER if results[0] else 99))

    def test_read_only_preflight_refuses_legacy_alias(self):
        with tempfile.TemporaryDirectory() as folder:
            old = Path(folder) / "legacy.sqlite"
            alias = Path(folder) / "alias.sqlite"
            legacy_fixture(old)
            alias.symlink_to(old)
            before = digest(old)
            with self.assertRaisesRegex(StorageError, "--import-legacy"):
                Store(alias)
            self.assertEqual(digest(old), before)

    def test_unknown_database_is_not_reinitialized(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "other.sqlite"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE OtherData(value TEXT)")
                db.execute("INSERT INTO OtherData VALUES ('keep')")
            before = digest(path)
            with self.assertRaisesRegex(StorageError, "Unsupported database"):
                Store(path)
            self.assertEqual(digest(path), before)
