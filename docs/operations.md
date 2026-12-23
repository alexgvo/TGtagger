# Run and maintain TGtagger

## Service lifecycle

Run in a dedicated directory and keep `config.env` and SQLite data readable only by the service account. Start with `uv run --locked python -m tgtagger`. The process long-polls Telegram and stops on interruption. Repeated polling failures are logged without displaying credential-bearing URLs.

Do not run two processes using the same bot token. Keep backups private and stop the process before copying a live database or switching to a new version. For a test installation, use a separate test token and an isolated database file. The optional `--database PATH` argument selects its location.

The browser is required only for browser-assisted caption retrieval. Install it with `uv run --locked playwright install --with-deps chromium`. Keep the Chromium sandbox enabled; if its environment cannot support that sandbox, the browser fallback may fail while normal tag processing remains available.

## Verify a checkout

```bash
uv sync --locked
uv run --locked python -m tgtagger --check-config
uv run --locked ruff check tgtagger python_tests
uv run --locked ruff format --check tgtagger python_tests
uv run --locked python -m unittest discover -s python_tests -v
uv run --locked python -m pip_audit
uv run --locked python -m tgtagger.browser_smoke
```

CI runs deterministic offline behavior tests with isolated SQLite files and simulated Telegram/AI responses. It additionally runs a real Chromium smoke test using only a local fixture. No live credentials are needed. Before a production launch, use an isolated test bot and channel to confirm real posts, formatting, provider response and archive permissions.

## Upgrading and rollback

Stop the old runtime. Preserve its exact revision, configuration and a separate database copy. Install dependencies from the new lockfile and validate configuration before starting the process. Use the current [database import instructions](../db/README.md) for a legacy installation; old files are not changed automatically. To import a consistent old backup, run `uv run --locked python -m tgtagger --import-legacy /path/to/old.sqlite --database db/imported.sqlite`. Start against the newly created file only after checking it. Keep the source backup untouched until the new version is accepted; rollback by stopping the service and restoring the previous revision and its original files.
