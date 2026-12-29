# Retag channel history

Archive mode uses native Telegram MTProto message access with the bot's token, not a personal Telegram session. Configure an application ID and hash from [my.telegram.org/apps](https://my.telegram.org/apps) in `TELEGRAM_MT_API_ID` and `TELEGRAM_MT_API_HASH`. Both values are required. The bot keeps MTProto authentication in memory.

You must own the bot and be able to edit the connected channel; the bot needs the same channel edit authority.

Open the bot's main menu with `/start`, choose **Archive**, choose your channel, and enter the first and last message IDs. The preview has **Apply tags** and **Cancel** buttons. Alternatively, use the following commands:

1. In a private chat with the bot, send `/archive` to find the connected channel identifier.
2. Take post IDs from the final component of their Telegram links.
3. Preview a range, for example `/archive preview -1001234567890 100 109`.
4. Read the proposed changes. Nothing in the channel has changed yet.
5. Apply the exact token with `/archive apply TOKEN`, or discard with `/archive cancel TOKEN`.

The administrator can select any valid consecutive Telegram message IDs and preview without a cooldown. The reader fetches bounded chunks, and large or slow ranges pause at a technical preview boundary, showing the exact remaining range and a continuation action after applying the current page (or immediately when no tags were proposed). Each confirmation applies only that page; its token lasts ten minutes (or until the process restarts) and is single-use. Reports are split into messages as needed and explain each skipped ID. Provider calls are recorded but are not limited by the administrator's daily product quota. Applying or cancelling does not count again. Posts that already contain every allowed tag do not call the AI. Relevant tags are appended in the proposed order. The original text is never truncated, and Telegram decides whether the edit exceeds its length limits. If Telegram rejects the edit for length, the original is unchanged, the report includes POST_TOO_LONG and the tags for manual use, and the next approved post is attempted without retrying the rejected one. Uncertain edit failures and lost edit rights still stop the batch.

Before an edit the service checks permissions, the current vocabulary and whether the post still matches the preview. It skips changed, deleted or unsupported posts. Native formatting and inline buttons are retained for supported ordinary text and media captions. Full ordinary web previews with a valid HTTP(S) URL are also supported using Telegram's explicit preview request with the existing URL, size and placement; Telegram must return an error if it cannot generate the preview. The service re-reads edited web posts to confirm their text, formatting, buttons and preview settings, and stops if verification fails. Telegram controls regenerated preview metadata. Incomplete or special web previews, albums, polls, protected posts and unsupported media/entity types are intentionally not modified. Private channel access can fail if Telegram has not made it accessible to the bot via MTProto; no personal-account workaround is used.

Archive selection sends post text, not attachments or linked page contents, to the tag provider.
