"""Explicit, offline migration of a historical TGtagger SQLite backup into a new file."""

import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from .storage import StorageError, Store, _tag_key
from .tags import validate_tags

SUPPORTED_VERSIONS = (3, 4, 5)
REQUIRED_TABLES = {
    "Users",
    "Channels",
    "UserChannels",
    "Activities",
    "UserActivities",
    "ChannelActivities",
    "ApiCalls",
    "Metrics",
    "SchemaVersion",
}
REQUEST_KINDS = {"privateRequest": "private", "channelRequest": "post", "archivePreview": "archive"}


def _legacy_version(source: sqlite3.Connection) -> int:
    tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not REQUIRED_TABLES <= tables:
        raise StorageError("Legacy backup is missing required tables.")
    version = source.execute("SELECT MAX(version) FROM SchemaVersion").fetchone()[0]
    if version not in SUPPORTED_VERSIONS:
        raise StorageError("Only legacy schema versions 3, 4 and 5 are supported.")
    if version >= 4 and "AllowedTags" not in tables:
        raise StorageError("Legacy backup is missing the tag vocabulary table.")
    if source.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise StorageError("Legacy backup failed SQLite integrity checks.")
    if source.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise StorageError("Legacy backup contains broken relationships; repair a backup first.")
    return version


def _copy_chats(source, target):
    for kind, table, columns in (
        ("private", "Users", "user_id,user_name,user_handle"),
        ("channel", "Channels", "channel_id,channel_name,channel_handle"),
    ):
        target.executemany(
            "INSERT INTO chats(chat_id,kind,label,handle,reachable,summaries,registered_at) VALUES (?,?,?,?,?,?,?)",
            (
                (row[0], kind, *row[1:])
                for row in source.execute(f"SELECT {columns},is_active,summary_feature,created_at FROM {table}")
            ),
        )
    for owner, channel, connected_at in source.execute(
        "SELECT user_id,channel_id,created_at FROM UserChannels ORDER BY user_channel_id"
    ):
        changed = target.execute(
            "UPDATE chats SET owner_id=?,connected_at=? WHERE chat_id=? AND kind='channel' AND owner_id IS NULL",
            (owner, connected_at, channel),
        )
        if changed.rowcount != 1:
            raise StorageError("A legacy channel has more than one owner or references an unknown channel.")


def _copy_requests(source, target):
    for table, identifier, primary_id, allowed_kinds in (
        ("UserActivities", "user_id", "user_activity_id", {"private"}),
        ("ChannelActivities", "channel_id", "channel_activity_id", {"post", "archive"}),
    ):
        query = f"SELECT r.{identifier},r.message_id,a.activity_name,r.performed_at FROM {table} r LEFT JOIN Activities a USING(activity_id) ORDER BY r.{primary_id}"
        for chat, message, activity, occurred_at in source.execute(query):
            kind = REQUEST_KINDS.get(activity)
            if kind not in allowed_kinds:
                raise StorageError("Legacy backup contains an unsupported request activity.")
            repeated = (
                kind != "archive"
                and target.execute(
                    "SELECT 1 FROM request_ledger WHERE chat_id=? AND message_id=? AND request_kind=?",
                    (chat, message, kind),
                ).fetchone()
                is not None
            )
            target.execute(
                "INSERT INTO request_ledger(chat_id,message_id,request_kind,occurred_at,historical_repeat) VALUES (?,?,?,?,?)",
                (chat, message, kind, occurred_at, repeated),
            )


def _copy_preferences(source, target):
    if source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='AllowedTags'").fetchone():
        rows = source.execute("SELECT id,tags_json FROM AllowedTags").fetchall()
        if rows:
            if len(rows) != 1 or rows[0][0] != 1:
                raise StorageError("Legacy backup contains an invalid tag vocabulary table.")
            tags = validate_tags(json.loads(rows[0][1]))
            target.executemany(
                "INSERT INTO tag_vocabulary(position,hashtag,normalized) VALUES (?,?,?)",
                [(position, tag, _tag_key(tag)) for position, tag in enumerate(tags)],
            )
    target.execute("DELETE FROM metric_preferences")
    target.executemany(
        "INSERT INTO metric_preferences(preference_id,metric,visible,created_at) VALUES (?,?,?,?)",
        source.execute("SELECT metric_id,metric_name,metric_display,created_at FROM Metrics ORDER BY metric_id"),
    )
    target.executemany(
        "INSERT INTO provider_events(event_id,provider,occurred_at) VALUES (?,?,?)",
        source.execute("SELECT api_call_id,api_name,performed_at FROM ApiCalls ORDER BY api_call_id"),
    )


def _snapshot_stamp(source_path: Path):
    if any(os.path.lexists(str(source_path) + suffix) for suffix in ("-wal", "-shm", "-journal")):
        raise StorageError("Use a standalone checkpointed SQLite backup without journal/WAL sidecars.")
    info = source_path.stat()
    if info.st_nlink != 1:
        raise StorageError("Use a standalone backup file, not a hard link to another database.")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def import_legacy(source_path: Path, destination_path: Path) -> int:
    """Publish a complete new database or leave the destination absent; never write to source."""
    source_path = Path(source_path).resolve(strict=True)
    destination_path = Path(destination_path).absolute()
    if not source_path.is_file():
        raise StorageError("Legacy backup must be a regular SQLite file.")
    if os.path.lexists(destination_path):
        raise StorageError("Destination already exists. Choose a new database path.")
    initial_stamp = _snapshot_stamp(source_path)
    if not destination_path.parent.is_dir():
        raise StorageError("Destination directory does not exist.")
    # The source must be a standalone offline snapshot. immutable guarantees SQLite
    # cannot write locks or SHM files alongside it. The exclusive hard link means even
    # a competing creation of the target cannot be overwritten.
    fd, temporary_name = tempfile.mkstemp(prefix=".tgtagger-import-", suffix=".sqlite", dir=destination_path.parent)
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        with (
            closing(sqlite3.connect(source_path.as_uri() + "?mode=ro&immutable=1", uri=True)) as source,
            Store(temporary) as new,
        ):
            source.execute("PRAGMA query_only=ON")
            source.execute("PRAGMA trusted_schema=OFF")
            version = _legacy_version(source)
            with new._transaction():
                target = new.connection
                _copy_chats(source, target)
                _copy_requests(source, target)
                _copy_preferences(source, target)
                new._seed_metrics()
                if target.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise StorageError("Imported state failed referential integrity checks.")
            if [tuple(row) for row in new.connection.execute("PRAGMA quick_check")] != [("ok",)]:
                raise StorageError("Imported state failed SQLite integrity checks.")
        if _snapshot_stamp(source_path) != initial_stamp:
            raise StorageError("Legacy backup changed during import; stop writers and make a fresh backup.")
        os.link(temporary, destination_path)
        return version
    except (sqlite3.Error, ValueError) as exc:
        raise StorageError(
            "Legacy import failed: invalid or inconsistent data. Destination was not published."
        ) from exc
    finally:
        temporary.unlink(missing_ok=True)
