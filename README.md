# HyperTAG

A small Python service for keeping Telegram channels searchable. It selects hashtags from a vocabulary you control, adds them to new posts, and can update older posts without reposting them. Link summaries are optional.

## Quick start

Requirements: Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/alexgvo/HyperTAG.git
cd HyperTAG
uv sync --locked
cp config.env.example config.env
```

Set your credentials in the local configuration file:

```dotenv
TELEGRAM_API_KEY=
BOT_ADMIN_USER_ID=
GEMINI_API_KEY=
```

Use [BotFather](https://t.me/BotFather) to register a bot. The owner ID is your numeric Telegram user ID, not your username. Get a Gemini key from [AI Studio](https://aistudio.google.com/apikey); choose a project whose billing and quota suit you.

```bash
uv run --locked python -m hypertag --check-config
uv run --locked python -m hypertag
```

For browser-assisted YouTube transcript retrieval, install Chromium once with `uv run --locked playwright install --with-deps chromium`.

## Use the bot

- In the owner's private chat, send `/tags set #AI #Python #DevOps`. A post may receive only these tags.
- Add the bot to your Telegram channel with edit rights. Temporarily enable signed messages and author profiles, and send `/connect` in the channel as an administrator.
- Publish a post; the bot edits the original message in place. `/tags clear` disables automatic tagging.
- Use `/archive` to preview changes to old posts. Archive access requires additional Telegram app credentials.

## Reference

- [Settings and AI methods](docs/settings.md)
- [Channel setup and commands](docs/telegram.md)
- [Archive workflow](docs/archive.md)
- [Operations, testing and upgrades](docs/operations.md)

Maintained by **Alexander Gvozdev / IRON.DEV**. [License](LICENSE.md) · [Project acknowledgments](NOTICE.md)
