# Persistence

TGtagger stores its state in a local SQLite database. The default file is `db/database.sqlite`; select a different path using `--database`.

The current database model separates:

- a chat registry with channel ownership and connection state;
- an ordered vocabulary of approved tags;
- a processing ledger for deduplication and daily limits;
- provider usage and preferences for displayed statistics;
- per-user interface language preferences.

The runtime enforces relationships and uses atomic transactions for operations that affect ownership or quotas. SQLite's application identifier and version distinguish the current database from legacy files. An unknown database is refused instead of being reinitialized. Existing TGtagger schema v1 databases are upgraded transactionally to v2 by adding only the language preference table; existing chat data, tags and counters stay unchanged. Keep a standalone backup before updating. Roll back to the original runtime with its matching database backup if needed.

### Import old data

Stop the old application and create a consistent, offline SQLite backup. Keep the source backup and configuration private and unchanged.

```bash
uv run --locked python -m tgtagger --import-legacy /path/to/old.sqlite --database db/imported.sqlite
```

The destination must not already exist. Import accepts recognized consistent legacy schemas v3–v5; it does not modify the source. Use a real standalone copy, not a hard link. The importer refuses journal/WAL sidecar files and multiply-linked source files rather than attempting an unsafe snapshot. After checking the result, start the bot against the new file:

```bash
uv run --locked python -m tgtagger --database db/imported.sqlite
```

Never use a production database for automated tests. Keep the old copy until the new runtime and data are accepted. For rollback, stop the service and restore the old runtime with the original database.
