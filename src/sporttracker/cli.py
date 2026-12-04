import argparse
import asyncio
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

import httpx

from .config import Config
from .db import Database
from .scan import Scanner, error_code, request_scan, scanner_status, seed
from .search import VK


def setup_logging(directory: Path, name: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(directory / f"{name}.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler],
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for module in ("httpx", "httpcore", "aiogram.event", "aiogram.dispatcher", "ddgs", "primp"):
        logging.getLogger(module).setLevel(logging.CRITICAL)


async def probe_vk(config: Config, domain: str) -> None:
    async with httpx.AsyncClient(timeout=config.request_timeout, trust_env=False) as client:
        vk = VK(config, client)
        for method, params in (
            ("wall.get", {"domain": domain, "count": 1}),
            ("wall.search", {"domain": domain, "query": "турнир", "count": 1}),
            ("groups.search", {"q": "армрестлинг Москва", "count": 1}),
            ("newsfeed.search", {"q": "стритлифтинг Москва", "count": 1}),
        ):
            try:
                result = await vk.call(method, params)
                print(f"{method}\tOK\t{len(result.get('items', []))}")
            except (httpx.HTTPError, ValueError, RuntimeError) as error:
                print(f"{method}\t{error_code(error)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sporttracker")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
    actions = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "status", "interval", "bot", "setup-bot"):
        actions.add_parser(name)
    actions.add_parser("scan").add_argument("--manual", action="store_true")
    actions.add_parser("backup").add_argument("path", type=Path)
    actions.add_parser("probe-vk").add_argument("public_group")
    args = parser.parse_args(argv)
    try:
        config = Config.load(args.root)
        if args.command == "interval":
            print(config.check_interval_hours)
            return 0
        if args.command == "setup-bot":
            from .bot_setup import setup_bot

            return setup_bot(config)
        setup_logging(config.data_dir / "logs", "bot" if args.command == "bot" else "scanner")
        database = Database(config.database)
        database.initialize()
        seed(config, database)
        if args.command == "init":
            print(config.database)
        elif args.command == "status":
            print(json.dumps(scanner_status(database), ensure_ascii=False, indent=2))
        elif args.command == "backup":
            database.backup(args.path)
        elif args.command == "probe-vk":
            if config.vk_token is None:
                parser.exit(2, "Укажите SPORTTRACKER_VK_TOKEN в .env.\n")
            asyncio.run(probe_vk(config, args.public_group))
        elif args.command == "scan":
            scanner = Scanner(config, database)
            if args.manual:
                request_scan(database)
            result = asyncio.run(scanner.tick("manual" if args.manual else "auto"))
            if not args.scheduled:
                print(", ".join(result) if result else "no_scan_due")
        elif args.command == "bot":
            if config.owner_id is None or config.bot_token is None:
                logging.getLogger(__name__).error("Отсутствуют настройки владельца или токен бота")
                if not args.scheduled:
                    print("Укажите SPORTTRACKER_OWNER_ID и SPORTTRACKER_BOT_TOKEN в .env.")
                return 2
            from .bot import run_bot

            asyncio.run(run_bot(config, database))
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        message = f"SportTracker: {type(error).__name__}"
        if args.scheduled and not logging.getLogger().handlers:
            setup_logging(args.root / "data" / "logs", "startup")
        if logging.getLogger().handlers:
            logging.getLogger(__name__).error(message)
        if not args.scheduled:
            print(message)
        return 1
