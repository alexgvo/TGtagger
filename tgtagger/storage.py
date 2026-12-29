"""Transactional SQLite storage for a channel owner and a bounded request ledger."""

import sqlite3
import unicodedata
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .config import ROOT, Settings
from .tags import validate_tags

DB_DIRECTORY = ROOT / "db"
DEFAULT_DATABASE = DB_DIRECTORY / "database.sqlite"
APPLICATION_ID = 0x48544147  # Stable persisted SQLite identity; retain it across the project rename.
SCHEMA_VERSION = 2
METRICS = (
    "registered_users",
    "active_users",
    "new_users",
    "registered_channels",
    "active_channels",
    "new_channels",
    "chat_requests",
    "channel_requests",
    "gemini_api_calls",
    "textrazor_api_calls",
    "openrouter_api_calls",
)
LEGACY_IMPORT_HELP = (
    "Legacy database: stop the bot, make a standalone backup, and run "
    "python -m tgtagger --import-legacy BACKUP --database NEW_DATABASE. "
    "Then start with --database NEW_DATABASE; no in-place conversion is performed."
)
USER_VIEW = "chat_id AS user_id, label AS user_name, handle AS user_handle, reachable AS is_active, summaries AS summary_feature, registered_at AS created_at"
CHANNEL_VIEW = "chat_id AS channel_id, label AS channel_name, handle AS channel_handle, reachable AS is_active, summaries AS summary_feature, registered_at AS created_at"


class StorageError(RuntimeError):
    """The file cannot safely be used as a TGtagger database."""


def timestamp(now: datetime) -> str:
    return now.astimezone(UTC).isoformat()


def _tag_key(tag: str) -> str:
    return unicodedata.normalize("NFC", tag.casefold())


class Store:
    def __init__(self, path: str | Path = DEFAULT_DATABASE, settings: Settings | None = None, *, clock=None):
        self._preflight_existing(path)
        self.settings = settings or Settings()
        self.clock = clock or (lambda: datetime.now(UTC))
        self.connection = sqlite3.connect(path, isolation_level=None, timeout=5)
        self.connection.row_factory = sqlite3.Row
        try:
            self.connection.execute("PRAGMA foreign_keys=ON")
            self._initialize()
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _preflight_existing(path: str | Path):
        if str(path) == ":memory:":
            return
        existing = Path(path)
        if not existing.exists() or existing.stat().st_size == 0:
            return
        # Do not even open a historical/foreign database in write mode. An immutable
        # connection reads the file without SQLite acquiring locks or creating sidecars.
        try:
            with closing(sqlite3.connect(existing.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
                application_id = reader.execute("PRAGMA application_id").fetchone()[0]
                version = reader.execute("PRAGMA user_version").fetchone()[0]
                if application_id == APPLICATION_ID and version in (1, SCHEMA_VERSION):
                    return
                legacy = reader.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND lower(name)='schemaversion'"
                ).fetchone()
        except sqlite3.Error as exc:
            raise StorageError("File is not a readable TGtagger database; restore a compatible backup.") from exc
        if legacy:
            raise StorageError(LEGACY_IMPORT_HELP)
        raise StorageError("Unsupported database layout/version; restore a compatible backup.")

    def close(self):
        self.connection.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    @contextmanager
    def _transaction(self):
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            raise

    def _initialize(self):
        # Serialize creation and the additive v1 -> v2 preference migration.
        with self._transaction():
            application_id = self.connection.execute("PRAGMA application_id").fetchone()[0]
            version = self.connection.execute("PRAGMA user_version").fetchone()[0]
            tables = {
                row[0].lower()
                for row in self.connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            if application_id == APPLICATION_ID and version in (1, SCHEMA_VERSION):
                expected = {"chats", "tag_vocabulary", "request_ledger", "provider_events", "metric_preferences"}
                if not expected <= tables:
                    raise StorageError("TGtagger database layout is incomplete; restore a backup.")
                if version == 1:
                    self.connection.execute(
                        "CREATE TABLE user_languages (user_id INTEGER PRIMARY KEY REFERENCES chats(chat_id), "
                        "language TEXT NOT NULL CHECK (language IN ('en','ru'))) STRICT"
                    )
                    self.connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                elif "user_languages" not in tables:
                    raise StorageError("TGtagger language preference layout is incomplete; restore a backup.")
                return
            if tables or application_id or version:
                if "schemaversion" in tables:
                    raise StorageError(LEGACY_IMPORT_HELP)
                raise StorageError("Unsupported database layout/version; restore a compatible backup.")
            sql = (DB_DIRECTORY / "layout.sql").read_text()
            # execute individual complete statements to keep schema and identifiers in one transaction.
            statement = ""
            for line in sql.splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    self.connection.execute(statement)
                    statement = ""
            self.connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
            self.connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self._seed_metrics()

    def _seed_metrics(self):
        self.connection.executemany(
            "INSERT OR IGNORE INTO metric_preferences(metric, visible, created_at) VALUES (?,1,?)",
            [(name, timestamp(self.clock())) for name in METRICS],
        )

    def get_allowed_tags(self) -> list[str]:
        rows = self.connection.execute("SELECT hashtag, normalized FROM tag_vocabulary ORDER BY position").fetchall()
        tags = validate_tags([row[0] for row in rows])
        if len(tags) != len(rows) or any(row[1] != _tag_key(tag) or row[0] != tag for row, tag in zip(rows, tags)):
            raise ValueError("Invalid stored tag vocabulary")
        return tags

    def replace_allowed_tags(self, values: list[str]) -> list[str]:
        tags = validate_tags(values)
        with self._transaction():
            self.connection.execute("DELETE FROM tag_vocabulary")
            self.connection.executemany(
                "INSERT INTO tag_vocabulary(position,hashtag,normalized) VALUES (?,?,?)",
                [(position, tag, _tag_key(tag)) for position, tag in enumerate(tags)],
            )
        return tags

    def _register(self, chat_id: int, kind: str, name: str, handle: str):
        self.connection.execute(
            "INSERT INTO chats(chat_id,kind,label,handle,reachable,summaries,registered_at) VALUES (?,?,?,?,1,?,?) "
            "ON CONFLICT(chat_id) DO NOTHING",
            (chat_id, kind, name, handle, kind == "private", timestamp(self.clock())),
        )

    def register_user(self, user_id: int, name: str = "", handle: str = ""):
        self._register(user_id, "private", name, handle)

    def user_language(self, user_id: int) -> str | None:
        row = self.connection.execute("SELECT language FROM user_languages WHERE user_id=?", (user_id,)).fetchone()
        return row[0] if row else None

    def set_language(self, user_id: int, language: str, *, initial=False):
        if language not in ("en", "ru") or self.user(user_id) is None:
            raise ValueError("Invalid user language")
        conflict = "DO NOTHING" if initial else "DO UPDATE SET language=excluded.language"
        self.connection.execute(
            "INSERT INTO user_languages(user_id, language) VALUES (?,?) ON CONFLICT(user_id) " + conflict,
            (user_id, language),
        )

    def register_channel(self, channel_id: int, name: str = "", handle: str = ""):
        self._register(channel_id, "channel", name, handle)

    def user(self, user_id: int):
        return self.connection.execute(
            f"SELECT {USER_VIEW} FROM chats WHERE kind='private' AND chat_id=?", (user_id,)
        ).fetchone()

    def channel(self, channel_id: int):
        return self.connection.execute(
            f"SELECT {CHANNEL_VIEW} FROM chats WHERE kind='channel' AND chat_id=?", (channel_id,)
        ).fetchone()

    def channel_owner(self, channel_id: int) -> int | None:
        row = self.connection.execute(
            "SELECT owner_id FROM chats WHERE kind='channel' AND chat_id=?", (channel_id,)
        ).fetchone()
        return row[0] if row else None

    def user_channels(self, user_id: int, *, limit: int = -1, offset: int = 0, active_only: bool = False):
        active = "AND reachable=1" if active_only else ""
        return self.connection.execute(
            f"SELECT {CHANNEL_VIEW} FROM chats WHERE owner_id=? {active} ORDER BY connected_at,chat_id LIMIT ? OFFSET ?",
            (user_id, limit, offset),
        ).fetchall()

    def _assign_channel(self, user_id: int, channel_id: int, *, replacing: bool) -> bool:
        ownership = "owner_id IS NOT NULL AND owner_id<>?" if replacing else "owner_id IS NULL"
        args = (user_id,) if replacing else ()
        with self._transaction():
            changed = self.connection.execute(
                f"UPDATE chats SET owner_id=?,connected_at=?,reachable=1 WHERE chat_id=? AND kind='channel' AND {ownership} "
                "AND EXISTS(SELECT 1 FROM chats WHERE chat_id=? AND kind='private') "
                "AND (? OR (SELECT COUNT(*) FROM chats WHERE owner_id=?)<?)",
                (
                    user_id,
                    timestamp(self.clock()),
                    channel_id,
                    *args,
                    user_id,
                    self.settings.is_admin(user_id),
                    user_id,
                    self.settings.max_connected_channels,
                ),
            )
            return changed.rowcount == 1

    def connect_channel(self, user_id: int, channel_id: int) -> bool:
        return self._assign_channel(user_id, channel_id, replacing=False)

    def claim_channel(self, user_id: int, channel_id: int) -> bool:
        return self._assign_channel(user_id, channel_id, replacing=True)

    def disconnect_channel(self, user_id: int, channel_id: int) -> bool:
        changed = self.connection.execute(
            "UPDATE chats SET owner_id=NULL,connected_at=NULL,reachable=0 WHERE chat_id=? AND owner_id=?",
            (channel_id, user_id),
        )
        return changed.rowcount == 1

    def _reserve(self, chat_id: int, message_id: int, kind: str, owner: int | None = None) -> int | None:
        if message_id <= 0 or (kind == "archive" and (owner is None or owner <= 0)):
            return None
        now = self.clock().astimezone(UTC)
        with self._transaction():
            chat = self.connection.execute("SELECT kind,owner_id FROM chats WHERE chat_id=?", (chat_id,)).fetchone()
            if chat is None or chat[0] != ("private" if kind == "private" else "channel"):
                return None
            if kind != "private" and (chat[1] is None or (owner is not None and chat[1] != owner)):
                return None
            if kind != "archive" and self.already_processed(chat_id, message_id, channel=kind == "post"):
                return None
            actor = chat_id if kind == "private" else chat[1]
            if (
                not self.settings.is_admin(actor)
                and self._usage_for_day(chat_id, now.date().isoformat()) >= self.settings.daily_rate_limit
            ):
                return None
            cursor = self.connection.execute(
                "INSERT INTO request_ledger(chat_id,message_id,request_kind,occurred_at) VALUES (?,?,?,?)",
                (chat_id, message_id, kind, timestamp(now)),
            )
            return cursor.lastrowid

    def reserve_user(self, user_id: int, message_id: int) -> int | None:
        return self._reserve(user_id, message_id, "private")

    def reserve_channel(self, channel_id: int, message_id: int) -> int | None:
        return self._reserve(channel_id, message_id, "post")

    def reserve_archive(self, channel_id: int, user_id: int, message_id: int) -> bool:
        return self._reserve(channel_id, message_id, "archive", user_id) is not None

    def _refund(self, chat_id: int, reservation_id: int, kind: str):
        self.connection.execute(
            "DELETE FROM request_ledger WHERE reservation_id=? AND chat_id=? AND request_kind=?",
            (reservation_id, chat_id, kind),
        )

    def refund_user(self, user_id: int, reservation_id: int):
        self._refund(user_id, reservation_id, "private")

    def refund_channel(self, channel_id: int, reservation_id: int):
        self._refund(channel_id, reservation_id, "post")

    def already_processed(self, chat_id: int, message_id: int, *, channel=False) -> bool:
        return (
            self.connection.execute(
                "SELECT 1 FROM request_ledger WHERE chat_id=? AND message_id=? AND request_kind=?",
                (chat_id, message_id, "post" if channel else "private"),
            ).fetchone()
            is not None
        )

    def _usage_for_day(self, chat_id: int, day: str) -> int:
        return self.connection.execute(
            "SELECT COUNT(*) FROM request_ledger WHERE chat_id=? AND quota_day=?",
            (chat_id, day),
        ).fetchone()[0]

    def usage(self, chat_id: int, *, channel: bool = False) -> int:
        if (chat_id < 0) != channel:
            return 0
        return self._usage_for_day(chat_id, self.clock().astimezone(UTC).date().isoformat())

    def toggle_summary(self, user_id: int, chat_id: int) -> bool | None:
        row = self.connection.execute(
            "UPDATE chats SET summaries=NOT summaries WHERE chat_id=? AND "
            "((kind='private' AND chat_id=?) OR (kind='channel' AND owner_id=?)) RETURNING summaries",
            (chat_id, user_id, user_id),
        ).fetchone()
        return bool(row[0]) if row else None

    def record_api_usage(self, name: str):
        self.connection.execute(
            "INSERT INTO provider_events(provider,occurred_at) VALUES (?,?)", (name, timestamp(self.clock()))
        )

    def all_users(self):
        return self.connection.execute(f"SELECT {USER_VIEW} FROM chats WHERE kind='private'").fetchall()

    def all_channels(self):
        return self.connection.execute(f"SELECT {CHANNEL_VIEW} FROM chats WHERE kind='channel'").fetchall()

    def set_user_active(self, user_id: int, active: bool):
        with self._transaction():
            self.connection.execute(
                "UPDATE chats SET reachable=? WHERE chat_id=? AND kind='private'", (active, user_id)
            )
            self.connection.execute("UPDATE chats SET reachable=? WHERE owner_id=?", (active, user_id))

    def set_channel_active(self, channel_id: int, active: bool):
        self.connection.execute(
            "UPDATE chats SET reachable=(? AND owner_id IS NOT NULL) WHERE chat_id=? AND kind='channel'",
            (active, channel_id),
        )

    def metric_states(self):
        return self.connection.execute(
            "SELECT preference_id AS metric_id,metric AS metric_name,visible AS metric_display FROM metric_preferences ORDER BY preference_id",
        ).fetchall()

    def toggle_metric(self, metric_id: int):
        row = self.connection.execute(
            "UPDATE metric_preferences SET visible=NOT visible WHERE preference_id=? RETURNING visible",
            (metric_id,),
        ).fetchone()
        return bool(row[0]) if row else None

    def first_registered_user(self) -> datetime | None:
        row = self.connection.execute(
            "SELECT registered_at FROM chats WHERE kind='private' ORDER BY julianday(registered_at) LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        value = datetime.fromisoformat(row[0])
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

    def statistics(self, start: datetime, end: datetime) -> dict[str, int]:
        bounds = (timestamp(start), timestamp(end))
        db = self.connection

        def value(query, args):
            return db.execute(query, args).fetchone()[0]

        metrics = {}
        for kind, plural in (("private", "users"), ("channel", "channels")):
            metrics[f"registered_{plural}"] = value(
                "SELECT COUNT(*) FROM chats WHERE kind=? AND julianday(registered_at)<julianday(?)",
                (kind, bounds[1]),
            )
            metrics[f"new_{plural}"] = value(
                "SELECT COUNT(*) FROM chats WHERE kind=? AND julianday(registered_at)>=julianday(?) AND julianday(registered_at)<julianday(?)",
                (kind, *bounds),
            )
            metrics[f"active_{plural}"] = value(
                "SELECT COUNT(DISTINCT r.chat_id) FROM request_ledger r JOIN chats c USING(chat_id) WHERE c.kind=? "
                "AND julianday(r.occurred_at)>=julianday(?) AND julianday(r.occurred_at)<julianday(?)",
                (kind, *bounds),
            )
        metrics["active_users"] = value(
            "SELECT COUNT(DISTINCT CASE WHEN c.kind='private' THEN c.chat_id ELSE c.owner_id END) "
            "FROM request_ledger r JOIN chats c USING(chat_id) WHERE julianday(r.occurred_at)>=julianday(?) AND julianday(r.occurred_at)<julianday(?)",
            bounds,
        )
        for name, kind in (("chat_requests", "private"), ("channel_requests", "channel")):
            metrics[name] = value(
                "SELECT COUNT(*) FROM request_ledger r JOIN chats c USING(chat_id) WHERE c.kind=? "
                "AND julianday(r.occurred_at)>=julianday(?) AND julianday(r.occurred_at)<julianday(?)",
                (kind, *bounds),
            )
        for provider in ("gemini", "textrazor", "openrouter"):
            metrics[f"{provider}_api_calls"] = value(
                "SELECT COUNT(*) FROM provider_events WHERE provider=? AND julianday(occurred_at)>=julianday(?) AND julianday(occurred_at)<julianday(?)",
                (provider, *bounds),
            )
        return {name: metrics[name] for name in METRICS}
