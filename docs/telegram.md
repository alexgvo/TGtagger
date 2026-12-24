# Telegram setup

## Register the service

Send `/newbot` to [BotFather](https://t.me/BotFather), choose a name and a username, and save the token in your private configuration. Disable joining groups if you do not intend to use them; TGtagger handles private chats and channels rather than group conversations.

In the channel's administrator settings, grant the bot permission to post and edit messages. The human administrator must be able to edit posts too. Enable signed messages and author profiles while sending a channel management command, so the bot can identify and verify the actual sender. These settings are unnecessary for ordinary automatic tagging.

## Commands

| Private chat | Effect |
| --- | --- |
| `/start`, `/help` | Show available features. |
| `/tags` | Owner: inspect the vocabulary. |
| `/tags set #AI #Python` | Owner: replace the complete vocabulary. |
| `/tags clear` | Owner: stop automatic tagging. |
| `/channels` | List your connected channels. |
| `/tokens` | Inspect today's processing allowance. |
| `/summary` | Configure per-chat or per-channel summaries. |
| `/archive` | Owner: manage a preview of older posts. |

In the channel, send `/connect` to associate it with your account, `/disconnect` to remove that association, or `/claim` to transfer it to another verified administrator. These commands require identifiable channel authorship.

The owner also has `/stats`, `/reachability` and `/broadcast`. Broadcasting sends messages to other registered users; use it only when those recipients are expecting the communication.

## How edits work

New text posts and supported media captions receive new, permitted tags, without copying the post or changing its existing tags. The bot retains valid existing formatting and inline keyboards. Posts that cannot be safely edited remain unchanged. You can also send text to the bot privately to get a suggested list of tags. A connection is not a request to modify channel history: old posts are handled only by [archive preview and apply](archive.md).

## Interface language

The bot supports English and Russian. On the first interaction, the Telegram user's language code determines the default; unrecognized languages use English. Choose **Language** in the main menu (or use `/language`) to change it. The choice is saved per user in SQLite and is used for automatic channel notices to that owner. The language selector is also available on the subscription screen and does not bypass membership requirements. Command names, callback tokens, hashtags and original post content remain unchanged.
