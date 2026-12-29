# TGtagger

<img src="docs/assets/tgtagger-mascot.jpg" alt="TGtagger mascot" width="160">

**Self-hosted AI hashtag generator and automatic Telegram channel tagging bot.** Categorize Telegram messages, channel posts and media captions by topic, using a fixed set of hashtags you choose. Add searchable tags to new and existing posts without reposting them or creating an ever-growing list of categories.

TGtagger is written in Python and uses SQLite. It is designed for channel owners who want to organize their content automatically, keep their original post formatting, and control which AI provider processes their text.

## Features

- **Automatic channel post tagging:** analyze new Telegram channel posts, including text and supported photo/document captions; append only relevant hashtags from an owner-defined list.
- **English and Russian:** the bot starts in the language selected in Telegram, with a persistent language selector in the main menu.
- **Guided Telegram interface:** open the main menu to access channels, usage, summaries, tag management and archive previews without memorizing commands.
- **Existing hashtag management:** configure an approved vocabulary in the bot, reuse existing tags, avoid duplicates, and turn tagging off by clearing the list.
- **Archive tagging:** preview and apply hashtags to older Telegram posts by message ID using the optional MTProto integration. Edit the existing post instead of flooding the channel with copies.
- **Private text analysis:** send text or a supported link to the bot and receive relevant hashtag suggestions.
- **AI link summarization:** optionally extract and summarize article text and available YouTube transcripts; manage summaries separately for private chats and channels.
- **Self-hosting and control:** a local SQLite database, direct Telegram Bot API polling, owner-only archive/management commands, daily request limits, and configurable AI providers.

## Use cases

Organize a personal blog, technical news channel, developer community, knowledge base, or company news feed. Readers can use familiar Telegram hashtags such as `#AI`, `#Python` and `#DevOps` to navigate related posts. TGtagger chooses from your existing categories instead of inventing new ones each time.

### Before and after

Original channel post:

> Python 3.12: a practical guide to asynchronous APIs.

If the owner has approved the matching categories, the bot can append:

> #Python #Backend

The original text stays in place. If there are no relevant approved tags or a safe edit cannot be made, the post is left unchanged.

## Quick start

Requirements: Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/alexgvo/TGtagger.git
cd TGtagger
uv sync --locked
cp config.env.example config.env
```

Set your credentials in the local configuration file:

```dotenv
TELEGRAM_API_KEY=
BOT_ADMIN_USER_ID=
GEMINI_API_KEY=
```

Register a bot via [BotFather](https://t.me/BotFather). The owner ID is your numeric Telegram user ID, not your username. Obtain a Gemini key from [AI Studio](https://aistudio.google.com/apikey); review its billing and quota. Keep `config.env` private.

```bash
uv run --locked python -m tgtagger --check-config
uv run --locked python -m tgtagger
```

For browser-assisted YouTube transcript retrieval, install Chromium once with `uv run --locked playwright install --with-deps chromium`.

## Connect your Telegram channel

1. Open a private chat with your bot and send `/start`.
2. Configure allowed hashtags with `/tags set #AI #Python #DevOps #Backend`.
3. Add the bot to your channel as an administrator with edit rights. Temporarily enable signed messages and author profiles, then send `/connect` in the channel as an administrator.
4. Publish a new post. The bot selects applicable approved tags and edits the original post in place.

Useful commands: `/tags` to view the vocabulary, `/tags clear` to disable tagging, `/channels` to see connections, `/tokens` for current usage, and `/summary` to control link summaries.

To tag old posts, configure the optional Telegram app ID and hash and use `/archive` in your private chat. A preview is required before editing. [Archive setup and limitations](docs/archive.md).

## AI providers

| Method | Provider |
| --- | --- |
| 1 (default) | Google Gemini |
| 2 | OpenRouter free models |
| 3 | Local Ollama |
| 4 | TextRazor topic extraction |

See [settings](docs/settings.md) for keys, models, optional summarization, quotas, and limits. Online providers receive the selected message and supported link text. Local Ollama avoids sending that content to an online AI provider; link retrieval still makes network requests when enabled.

## Documentation

- [Settings and AI methods](docs/settings.md)
- [Channel setup and commands](docs/telegram.md)
- [Archive workflow](docs/archive.md)
- [Editor account for long captions](docs/editor.md)
- [Operations, testing and upgrades](docs/operations.md)
- [SQLite storage and legacy import](db/README.md)

Maintained by **Alexander Gvozdev / IRON.DEV**. [Apache License 2.0](LICENSE) · [NOTICE and upstream attribution](NOTICE) · [Retained MIT license](LICENSES/MIT.txt)
