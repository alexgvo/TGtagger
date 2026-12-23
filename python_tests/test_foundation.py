import os
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hypertag.config import ROOT, Settings
from hypertag.storage import APPLICATION_ID, SCHEMA_VERSION, Store
from hypertag.tags import (
    TagValidationError,
    filter_new_tags,
    filter_tags,
    is_owner_private_message,
    parse_tags,
    strip_generated_markers,
    utf16_length,
    validate_tags,
)

OWNER = 42
CHANNEL = -1001234567890
NOW = datetime(2026, 12, 23, 12, tzinfo=UTC)


class ConfigurationTests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(Settings.from_env({}), Settings())

    def test_single_key_precedence(self):
        self.assertEqual(
            Settings.from_env({"GEMINI_API_KEY": "single", "GEMINI_API_KEYS": '["other"]'}).gemini_keys, ("single",)
        )

    def test_malformed_secret_not_disclosed(self):
        with self.assertRaisesRegex(ValueError, "must be a JSON array") as caught:
            Settings.from_env({"GEMINI_API_KEYS": "secret"})
        self.assertNotIn("secret", str(caught.exception))

    def test_paid_openrouter_rejected(self):
        with self.assertRaises(ValueError):
            Settings.from_env({"OPENROUTER_MODEL": "paid-model"})

    def test_tag_limit_bounded(self):
        self.assertEqual(Settings.from_env({"MAX_TAGS_PER_POST": "99"}).max_tags_per_post, 10)

    def test_zero_disables_daily_budget(self):
        self.assertEqual(Settings.from_env({"DAILY_RATE_LIMIT": "0"}).daily_rate_limit, 0)

    def test_negative_budget_rejected(self):
        with self.assertRaises(ValueError):
            Settings.from_env({"DAILY_RATE_LIMIT": "-1"})

    def test_invalid_provider_rejected(self):
        with self.assertRaises(ValueError):
            Settings.from_env({"TAG_GENERATION_METHOD": "5"})

    def test_secrets_not_repr(self):
        settings = Settings(telegram_token="opaque-token", gemini_keys=("opaque-key",))
        self.assertFalse(any(secret in repr(settings) for secret in ("opaque-token", "opaque-key")))

    def test_actual_cli_config_check(self):
        env = {**os.environ, "TELEGRAM_API_KEY": "123:dummy", "BOT_ADMIN_USER_ID": "42", "GEMINI_API_KEY": "dummy"}
        completed = subprocess.run(
            [sys.executable, "-m", "hypertag", "--check-config"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual((completed.returncode, completed.stdout.strip()), (0, "Configuration is valid."))


class TagTests(unittest.TestCase):
    def test_parse_ordered_unicode(self):
        self.assertEqual(parse_tags("AI, #Python\n#Разработка #ai"), ["#AI", "#Python", "#Разработка"])

    def test_normalize_combining_characters(self):
        self.assertEqual(validate_tags(["cafe\u0301", "#Café"]), ["#café"])

    def test_disallow_number_only(self):
        with self.assertRaises(TagValidationError):
            validate_tags(["#123"])

    def test_disallow_html(self):
        with self.assertRaises(TagValidationError):
            validate_tags(["<b>AI</b>"])

    def test_disallow_long(self):
        with self.assertRaises(TagValidationError):
            validate_tags(["x" * 31])

    def test_deduplicate_model_output(self):
        self.assertEqual(filter_tags(["ai", "#AI", "unsupported"], ["#AI"]), ["#AI"])

    def test_reject_malformed_model_output(self):
        self.assertEqual(filter_tags({"hashtags": ["AI"]}, ["#AI"]), [])

    def test_preserve_manual_tags_utf16(self):
        self.assertEqual(
            filter_new_tags(
                ["AI", "Python"], ["AI", "Python"], "🏷 #ai", [{"type": "hashtag", "offset": 3, "length": 3}]
            ),
            ["#Python"],
        )

    def test_strip_summary_hashtags(self):
        self.assertEqual(strip_generated_markers("#AI and #42, # text"), "AI and 42, # text")

    def test_utf16(self):
        self.assertEqual(utf16_length("a😀"), 3)

    def test_owner_auth(self):
        self.assertTrue(
            is_owner_private_message(
                {"from": {"id": OWNER}, "chat": {"type": "private", "id": OWNER}, "text": "/tags"}, OWNER
            )
        )

    def test_spoof_sender(self):
        self.assertFalse(
            is_owner_private_message(
                {"from": {"id": 99}, "chat": {"type": "private", "id": OWNER}, "text": "/tags"}, OWNER
            )
        )

    def test_forwarded_command(self):
        self.assertFalse(
            is_owner_private_message(
                {
                    "from": {"id": OWNER},
                    "chat": {"type": "private", "id": OWNER},
                    "text": "/tags",
                    "forward_origin": {"type": "user"},
                },
                OWNER,
            )
        )


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:", Settings(daily_rate_limit=2), clock=lambda: NOW)
        self.addCleanup(self.store.close)
        self.store.register_user(OWNER, "Owner")
        self.store.register_user(99, "Other")
        self.store.register_channel(CHANNEL, "Channel")

    def test_fresh_schema_has_a_distinct_application_and_version(self):
        self.assertEqual(
            (
                self.store.connection.execute("PRAGMA application_id").fetchone()[0],
                self.store.connection.execute("PRAGMA user_version").fetchone()[0],
            ),
            (APPLICATION_ID, SCHEMA_VERSION),
        )

    def test_tags_roundtrip(self):
        self.store.replace_allowed_tags(["AI", "#Python"])
        self.assertEqual(self.store.get_allowed_tags(), ["#AI", "#Python"])

    def test_tag_replacement_atomic_validation(self):
        self.store.replace_allowed_tags(["AI"])
        with self.assertRaises(TagValidationError):
            self.store.replace_allowed_tags(["?"])
        self.assertEqual(self.store.get_allowed_tags(), ["#AI"])

    def test_exclusive_channel(self):
        self.store.connect_channel(OWNER, CHANNEL)
        self.assertFalse(self.store.connect_channel(99, CHANNEL))

    def test_claim_preserves_old_owner_on_cap(self):
        second = CHANNEL - 1
        self.store.register_channel(second)
        self.store.connect_channel(OWNER, CHANNEL)
        self.store.connect_channel(99, second)
        self.store.claim_channel(99, CHANNEL)
        self.assertEqual(self.store.channel_owner(CHANNEL), OWNER)

    def test_claim_transfer(self):
        self.store.connect_channel(OWNER, CHANNEL)
        self.store.claim_channel(99, CHANNEL)
        self.assertEqual(self.store.channel_owner(CHANNEL), 99)

    def test_unauthorized_disconnect(self):
        self.store.connect_channel(OWNER, CHANNEL)
        self.store.disconnect_channel(99, CHANNEL)
        self.assertEqual(self.store.channel_owner(CHANNEL), OWNER)

    def test_daily_bound(self):
        reservations = [self.store.reserve_user(OWNER, value) for value in (1, 2, 3)]
        self.assertEqual(sum(value is not None for value in reservations), 2)

    def test_shared_channel_archive_budget(self):
        self.store.connect_channel(OWNER, CHANNEL)
        self.store.reserve_archive(CHANNEL, OWNER, 1)
        self.store.reserve_channel(CHANNEL, 2)
        self.assertIsNone(self.store.reserve_channel(CHANNEL, 3))

    def test_archive_unauthorized(self):
        self.store.connect_channel(OWNER, CHANNEL)
        self.assertFalse(self.store.reserve_archive(CHANNEL, 99, 1))

    def test_archive_not_refunded_by_normal_cleanup(self):
        self.store.connect_channel(OWNER, CHANNEL)
        self.store.reserve_archive(CHANNEL, OWNER, 1)
        self.store.refund_channel(CHANNEL, 1)
        self.assertEqual(self.store.usage(CHANNEL, channel=True), 1)

    def test_refund_exact_reservation(self):
        first = self.store.reserve_user(OWNER, 1)
        self.store.reserve_user(OWNER, 2)
        self.store.refund_user(OWNER, first)
        self.assertEqual(self.store.usage(OWNER), 1)

    def test_midnight_cutoff(self):
        self.store.reserve_user(OWNER, 1)
        self.store.clock = lambda: NOW + timedelta(days=1)
        self.assertEqual(self.store.usage(OWNER), 0)

    def test_summary_channel_ownership(self):
        self.store.connect_channel(OWNER, CHANNEL)
        self.assertIsNone(self.store.toggle_summary(99, CHANNEL))

    def test_summary_toggle(self):
        self.store.connect_channel(OWNER, CHANNEL)
        self.assertTrue(self.store.toggle_summary(OWNER, CHANNEL))


class MigrationParityTests(unittest.TestCase):
    def test_corrupt_allowlist_fails_closed(self):
        with Store(":memory:") as store:
            store.connection.execute("INSERT INTO tag_vocabulary(position,hashtag,normalized) VALUES(0,'#?','#?')")
            with self.assertRaises(ValueError):
                store.get_allowed_tags()

    def test_ordered_allowlist_persists_after_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "database.sqlite"
            with Store(path) as store:
                store.replace_allowed_tags(["Python", "AI"])
            with Store(path) as reopened:
                self.assertEqual(reopened.get_allowed_tags(), ["#Python", "#AI"])

    def test_two_connections_competing_for_one_quota(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "database.sqlite"
            settings = Settings(daily_rate_limit=1)
            with Store(path, settings) as store:
                store.register_user(OWNER)
            barrier = Barrier(2)

            def reserve(message_id):
                with Store(path, settings) as worker:
                    barrier.wait(timeout=3)
                    return worker.reserve_user(OWNER, message_id)

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(reserve, (1, 2)))
            self.assertEqual(sum(value is not None for value in results), 1)
