# Editor account for long captions

Telegram lets a bot edit media captions only up to 1,024 characters. Premium accounts can write longer ones, so the bot cannot tag those posts. An optional second Telegram account can do it instead.

**The session file gives full access to that account.** Use a dedicated account, never your own. Login refuses the account set in `BOT_ADMIN_USER_ID`.

## Set up

1. The dedicated account needs Telegram Premium and two-step verification.
2. In your channel, make it an administrator with one right: edit messages of others.
3. Set `TELEGRAM_MT_API_ID` and `TELEGRAM_MT_API_HASH`, as for the [archive](archive.md).
4. On the server run `uv run --locked python -m tgtagger --login-editor` and enter the phone, code and password there. Do not send them to anyone.
5. Restart the bot.

This creates `editor.session`, readable only by the service user. The bot refuses to start if other users can read it. Do not commit it or copy it to backups.

## What it does

The editor is tried only after Telegram rejects the bot's own edit for length, and only in channels owned by the bot administrator. It reads the post again, checks that the text is the same and appends the selected tags. It skips posts with inline buttons, because a regular account cannot keep them, and albums. If it cannot act, you get the tags to add manually, as before. Telegram may restrict accounts used by software, so keep the volume low.

## Turn off

Stop the bot, delete `editor.session`, end the session in that account under Settings → Devices, and start the bot.
