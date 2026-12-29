# Settings

Use `config.env` in the checkout root. Values provided through the process environment take precedence. Restart the service after configuration changes. Do not commit credentials; the example file contains none.

## Required values

| Variable | Purpose |
| --- | --- |
| `TELEGRAM_API_KEY` | Token issued by BotFather. |
| `BOT_ADMIN_USER_ID` | Numeric ID allowed to manage the tag vocabulary, archive and admin tools. |
| `GEMINI_API_KEY` | API key for the default AI method. Other methods may use different credentials. |

Run `uv run --locked python -m tgtagger --check-config` to catch incomplete settings without sending requests.

## Tag selection

Select a number with `TAG_GENERATION_METHOD` (default: 1).

| Method | Description | API key | Free daily allowance |
| --- | --- | --- | --- |
| 1 | Gemini; default model `gemini-3.5-flash-lite` | `GEMINI_API_KEY` or `GEMINI_API_KEYS` (JSON array) | [Depends on project/model quota](https://aistudio.google.com/rate-limit) |
| 2 | OpenRouter; free routes only | `OPENROUTER_API_KEYS` (JSON array) | [50 requests; up to 1,000 after qualifying credit purchase](https://openrouter.ai/docs/api_reference/limits) |
| 3 | Local Ollama, model `llama3.2:1b-instruct-q4_K_M` | None | Limited by local resources |
| 4 | TextRazor topic extraction | `TEXTRAZOR_API_KEYS` (JSON array) | [500 requests](https://www.textrazor.com/plans) |

An API key array is a JSON list, for example `["key-one","key-two"]`. A single Gemini key takes precedence. Optional model overrides: `GEMINI_MODEL`, `OPENROUTER_MODEL` (must be `openrouter/free` or end in `:free`). Providers may change their terms and quotas; confirm in your own account before connecting it.

Optional summaries: `ENABLE_SUMMARIZATION=true` by default; `SUMMARIZATION_METHOD` is 1, 2 or 3 (default 1). The selected method must also have credentials if it requires them. Turn summarization off if you do not need it. Private and channel summary toggles are managed with `/summary`.

## Limits

| Variable | Default | Scope |
| --- | --- | --- |
| `DAILY_RATE_LIMIT` | 10 | Processing attempts per non-admin private chat or per channel owned by a non-admin each UTC day. |
| `MAX_TAGS_PER_POST` | 5 | Maximum new tags for non-admin users; accepted range 0–10. |
| `MAX_CONNECTED_CHANNELS` | 1 | Connections per non-admin user. |
| `MAX_LINKS_PER_POST` | 2 | Links inspected from a message. |
| `MAX_LINK_TEXT_CHARS` | 15000 | Extracted characters per link. |
| `MAX_LINK_BYTES` | 10485760 | Maximum source response bytes. |

The bot does not enforce a local post or caption length limit. Telegram decides whether the proposed edit is accepted; a length rejection leaves the original unchanged and returns the selected tags for manual use. Legacy `MAX_POST_TEXT_CHARS` and `MAX_CAPTION_CHARS` values are ignored.

For non-admin users, zero disables the corresponding limit-controlled operation for request allowance, tag selection or new connections. Zero for link fetching applies to everyone. The daily counter is for bot operations, not provider billing: retries or optional summaries can add API calls. Failed provider attempts still count. A rate-limited Gemini request is retried once after the delay Gemini asks for, up to 60 seconds; an exhausted daily quota is not retried. The configured administrator has no product quota for requests, selected tags or connected channels, and administrator-owned channels receive the same exemptions. Usage is still recorded, and existing tag vocabulary validation, Telegram/provider/network limits, authorizations and deduplication apply.

## Optional integration settings

- Archive: set both `TELEGRAM_MT_API_ID` and `TELEGRAM_MT_API_HASH` or leave both blank. See [archive mode](archive.md).
- Sponsor: `ENABLE_SPONSOR_CHANNEL=false` by default. When enabled, set `SPONSOR_CHANNEL_ID` and `SPONSOR_CHANNEL_LINK` and add the bot as an administrator in that channel so Telegram can reliably verify membership. Non-members see Subscribe and Check subscription buttons instead of accessing the bot. Disconnecting an existing channel remains available.
- Trusted API endpoints: `TELEGRAM_BASE_URL` (defaults to `https://api.telegram.org`), `GEMINI_BASE_URL` (default `https://generativelanguage.googleapis.com/v1beta/models`), `OPENROUTER_BASE_URL` (default `https://openrouter.ai/api/v1`), `TEXTRAZOR_BASE_URL` (default `https://api.textrazor.com`). Only set an alternative endpoint when you trust it with credentials and content.

When using an online provider, message text and supported link text are sent to it. Disable link fetching for sensitive channels. Text is processed without prior translation; the owner vocabulary is authoritative, regardless of provider output.
