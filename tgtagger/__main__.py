"""TGtagger command-line entry point."""

import argparse
import asyncio
import logging
from pathlib import Path

from .config import Settings, load_settings
from .storage import DEFAULT_DATABASE, StorageError


async def poll(telegram, bot):
    from .telegram import TelegramError

    offset = None
    while True:
        try:
            updates = await telegram.updates(offset)
            for update in updates or []:
                await bot.dispatch(update)
                offset = update["update_id"] + 1
        except TelegramError as exc:
            logging.getLogger(__name__).warning("Polling failed (HTTP %s)", exc.status or "network")
            await asyncio.sleep(3)


async def run(settings: Settings, database_path: Path):
    import aiohttp
    import httpx

    from .archive import ArchiveController, MTProtoArchive
    from .bot import Bot
    from .content import ContentFetcher, PublicResolver, browser_caption
    from .editor import Editor
    from .providers import Provider
    from .statistics import Statistics
    from .storage import Store
    from .telegram import Telegram

    settings.validate_startup()
    # Do not let HTTP client debug logs expose bot-token paths or request data.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("telethon").setLevel(logging.WARNING)
    with Store(database_path, settings) as store:
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as http:
            connector = aiohttp.TCPConnector(resolver=PublicResolver(), limit=8)
            async with aiohttp.ClientSession(
                connector=connector, timeout=aiohttp.ClientTimeout(total=20), trust_env=False
            ) as web:
                telegram = Telegram(settings, http)
                provider = Provider(settings, http, store.record_api_usage)
                content = ContentFetcher(settings, web, browser_caption)
                reader = MTProtoArchive(settings, store)
                editor = Editor.configured(settings, store)
                archive = ArchiveController(settings, store, telegram, provider, reader, editor=editor)
                bot = Bot(settings, store, telegram, provider, content, archive, Statistics(store, telegram), editor)
                try:
                    await poll(telegram, bot)
                finally:
                    await reader.close()
                    if editor:
                        await editor.close()


def main():
    parser = argparse.ArgumentParser(description="TGtagger Python bot")
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Validate config without reading or writing the DB or contacting Telegram",
    )
    parser.add_argument("--database", type=Path, default=None)
    parser.add_argument(
        "--import-legacy",
        type=Path,
        metavar="BACKUP",
        help="Import an offline legacy database backup into a new --database file",
    )
    parser.add_argument(
        "--login-editor",
        action="store_true",
        help="Log in a dedicated Premium account that tags captions too long for bots",
    )
    args = parser.parse_args()
    try:
        if args.import_legacy is not None:
            if args.check_config or args.database is None:
                parser.error(
                    "--import-legacy requires an explicit new --database path and cannot be combined with --check-config"
                )
            from .legacy_import import import_legacy

            version = import_legacy(args.import_legacy, args.database)
            print(f"Imported legacy schema {version} into {args.database}. Original backup unchanged.")
            return
        settings = load_settings()
        settings.validate_startup()
        if args.login_editor:
            from .editor import login

            identity = asyncio.run(login(settings))
            print(f"Editor account {identity.id} is ready. Restart the bot.")
            return
        if args.check_config:
            print("Configuration is valid.")
            return
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
        asyncio.run(run(settings, args.database or DEFAULT_DATABASE))
    except (ValueError, StorageError, FileNotFoundError, FileExistsError, PermissionError) as exc:
        parser.exit(2, f"{exc}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
