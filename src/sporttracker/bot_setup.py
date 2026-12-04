import asyncio
import sys
from getpass import getpass
from secrets import token_urlsafe

from aiogram import Bot
from aiogram.exceptions import TelegramConflictError, TelegramNetworkError, TelegramUnauthorizedError
from aiogram.utils.token import TokenValidationError
from dotenv import set_key

from .config import Config


async def wait_for_owner(bot: Bot, command: str) -> int:
    offset = None
    while True:
        updates = await bot.get_updates(offset=offset, timeout=15, allowed_updates=["message"])
        for update in updates:
            offset = update.update_id + 1
            message = update.message
            if (message is not None and message.chat.type == "private" and message.from_user is not None
                    and not message.from_user.is_bot and message.text == command):
                return message.from_user.id


async def pair_bot(token: str) -> int:
    async with Bot(token) as bot:
        account = await bot.get_me()
        if not account.username:
            raise ValueError("У бота нет имени пользователя")
        code = token_urlsafe(24)
        print("Откройте ссылку в Telegram и нажмите «Запустить»:", flush=True)
        print(f"https://t.me/{account.username}?start={code}", flush=True)
        async with asyncio.timeout(180):
            return await wait_for_owner(bot, f"/start {code}")


def setup_bot(config: Config) -> int:
    if config.owner_id is not None and config.bot_token is not None:
        print("Токен и ID владельца уже заданы.")
        return 0

    if config.bot_token is not None:
        token = config.bot_token.get_secret_value()
    elif sys.stdin.isatty():
        token = getpass("Вставьте токен от @BotFather и нажмите Enter (ввод скрыт): ").strip()
    else:
        print("Откройте PowerShell или укажите SPORTTRACKER_BOT_TOKEN в локальном .env.")
        return 2
    if not token:
        print("Токен не введён.")
        return 2

    try:
        owner_id = asyncio.run(pair_bot(token))
    except (TokenValidationError, TelegramUnauthorizedError):
        print("Telegram не принял токен. Проверьте токен в @BotFather.")
        return 2
    except TelegramConflictError:
        print("Для этого токена уже работает экземпляр бота или настроен webhook.")
        return 2
    except (TelegramNetworkError, TimeoutError):
        print("Подтверждение не получено. Проверьте подключение и повторите setup-bot.")
        return 2

    env_file = config.root / ".env"
    if config.bot_token is None:
        set_key(env_file, "SPORTTRACKER_BOT_TOKEN", token)
    set_key(env_file, "SPORTTRACKER_OWNER_ID", str(owner_id))
    print("Готово. Доступ владельца настроен в локальном .env.")
    return 0
