import asyncio
import json
import re
from contextlib import suppress
from datetime import date, datetime, time, timedelta
from urllib.parse import urlsplit

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, BotCommand, BotCommandScopeChat

from .config import Config
from .db import Database, stamp, utcnow
from .outbox import deliver, render
from .scan import request_scan, scanner_status
from .web import AccessDenied, canonical_url
from .windows import process_lock, wake_scanner

PAGE_SIZE = 8

LAST_EVENT_DAY_SQL = "coalesce(json_extract(c.details, '$.end_date'), c.start_date)"

BOT_COMMANDS = [
    BotCommand(command="events", description="Ближайшие соревнования"),
    BotCommand(command="armwrestling", description="Армрестлинг"),
    BotCommand(command="streetlifting", description="Стритлифтинг"),
    BotCommand(command="calendar", description="Календарь"),
    BotCommand(command="favorites", description="Избранное"),
    BotCommand(command="scan", description="Запустить поиск"),
    BotCommand(command="status", description="Состояние поиска"),
    BotCommand(command="stats", description="Статистика"),
    BotCommand(command="sources", description="Источники"),
    BotCommand(command="settings", description="Настройки"),
    BotCommand(command="help", description="Справка"),
]

HELP = (
    "/events [ГГГГ-ММ] [eligible|possible] — ближайшие соревнования\n"
    "/armwrestling — армрестлинг\n/streetlifting — стритлифтинг\n"
    "/calendar [ГГГГ-ММ] — календарь\n/favorites — избранное\n"
    "/scan — ручной поиск\n/status — состояние\n/stats — статистика\n/retry ID — повтор неопределившейся отправки\n"
    "/sources — источники, /sources add URL, /sources disable ID, /sources enable ID, /sources delete ID\n"
    "/settings — настройки уведомлений, /settings on, /settings off\n/help — справка"
)


def keyboard(event_id: int, payload: dict) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="Подробнее", callback_data=f"view:{event_id}")]]
    permitted_hosts = {urlsplit(link).hostname for link in payload.get("source_urls") or []}
    from_wsf = bool(permitted_hosts & {"wsf-federation.ru", "www.wsf-federation.ru"})
    for key, label in (("regulations_url", "Открыть положение"), ("registration_url", "Регистрация")):
        url = payload.get(key)
        if not url:
            continue
        page = urlsplit(url)
        if page.scheme != "https":
            continue

        wsf_regulations = (
            key == "regulations_url"
            and page.netloc == "disk.yandex.ru"
            and not page.query
            and re.fullmatch(r"/d/[A-Za-z0-9_-]+/?", page.path)
        )
        wsf_registration = (
            key == "registration_url"
            and page.netloc == "powertable.ru"
            and page.path == "/api/hs/p/sorev"
            and re.fullmatch(r"nom=[0-9]+", page.query)
        )
        if page.hostname in permitted_hosts or (
            from_wsf and not page.fragment and (wsf_regulations or wsf_registration)
        ):
            rows.append([InlineKeyboardButton(text=label, url=url)])
    hidden = payload.get("is_hidden", False)
    visibility_action = "restore" if hidden else "ignore"
    visibility_button = InlineKeyboardButton(
        text="Вернуть в ленту" if hidden else "Не интересует",
        callback_data=f"{visibility_action}:{event_id}",
    )
    rows.extend([
         [InlineKeyboardButton(text="В избранное", callback_data=f"favorite:{event_id}"),
         visibility_button],
        [InlineKeyboardButton(text="Напомнить о регистрации", callback_data=f"remind:{event_id}")],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


class BotData:
    def __init__(self, config: Config, database: Database):
        self.config = config
        self.database = database

    def register(self, chat_id: int) -> None:
        with self.database.connect() as connection:
            connection.execute("INSERT INTO owners VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET chat_id=excluded.chat_id",
                               (self.config.owner_id, chat_id))

    def event(self, identity: int):
        with self.database.connect() as connection:
             row = connection.execute(
             "SELECT c.*, EXISTS (SELECT 1 FROM ignored i "
             "WHERE i.user_id=? AND i.competition_id=c.id) AS is_hidden "
             "FROM competitions c WHERE c.id=?",
             (self.config.owner_id, identity),
         ).fetchone()
        return {**json.loads(row["details"]), **dict(row)} if row else None

    def events(self, kind: str, month: str, eligibility: str, page: int):
        conditions = ["c.city IS NOT NULL", "c.status IS NOT 'cancelled'", "c.status IS NOT 'held'"]
        params = []
        if kind == "favorites":
            conditions = ["EXISTS(SELECT 1 FROM favorites WHERE user_id=? AND competition_id=c.id)"]
            params.append(self.config.owner_id)
        else:
            conditions.extend([f"{LAST_EVENT_DAY_SQL} >= ?", "c.eligibility<>'ineligible'",
                               "NOT EXISTS(SELECT 1 FROM ignored WHERE user_id=? AND competition_id=c.id)"])
            params.extend([utcnow().astimezone(self.config.zone).date().isoformat(), self.config.owner_id])
            if kind in self.config.sports:
                conditions.append("c.sport=?")
                params.append(kind)
        if month != "-":
            conditions.append("c.start_date LIKE ?")
            params.append(month + "-%")
        if eligibility != "-":
            conditions.append("c.eligibility=?")
            params.append("eligible" if eligibility == "eligible" else "possibly_eligible")
        statement = ("SELECT c.id,c.title,c.start_date,c.city FROM competitions c WHERE "
                     + " AND ".join(conditions) + " ORDER BY c.start_date,c.id LIMIT ? OFFSET ?")
        with self.database.connect() as connection:
            return connection.execute(statement, (*params, PAGE_SIZE + 1, page * PAGE_SIZE)).fetchall()

    def action(self, action: str, identity: int):
        owner = self.config.owner_id
        with self.database.connect() as connection:
            event = connection.execute("SELECT registration_deadline FROM competitions WHERE id=?", (identity,)).fetchone()
            if not event:
                return "Карточка больше недоступна"
            if action == "favorite":
                removed = connection.execute("DELETE FROM favorites WHERE user_id=? AND competition_id=?",
                                             (owner, identity)).rowcount
                if removed:
                    return "Убрано из избранного"
                connection.execute("INSERT INTO favorites VALUES(?,?)", (owner, identity))
                return "Добавлено в избранное"
            if action == "ignore":
                connection.execute("INSERT OR IGNORE INTO ignored VALUES(?,?)", (owner, identity))
                connection.execute("UPDATE notifications SET status='expired' WHERE user_id=? AND competition_id=?"
                                   " AND status='pending'", (owner, identity))
                return "Скрыто из ленты"
            if action == "restore":
                connection.execute(
                    "DELETE FROM ignored WHERE user_id=? AND competition_id=?",
                    (owner, identity),
                )
                return "Возвращено в ленту"
            if action == "remind":
                if not event["registration_deadline"]:
                    return "У организатора не указан срок регистрации"
                day = date.fromisoformat(event["registration_deadline"])
                if day < utcnow().astimezone(self.config.zone).date():
                    return "Срок регистрации уже прошёл"
                due = stamp(datetime.combine(day - timedelta(days=1), time(9), self.config.zone))
                connection.execute("INSERT INTO reminders VALUES(?,?,?,?,0)"
                                   " ON CONFLICT(user_id,competition_id) DO UPDATE SET deadline=excluded.deadline,"
                                   "due_at=excluded.due_at,queued=0", (owner, identity, day.isoformat(), due))
                return "Напоминание сохранено"
        return "Действие недоступно"

    def sources(self, command: str | None):
        tokens = (command or "").split()
        with self.database.connect() as connection:
            if not tokens:
                rows = connection.execute("SELECT id,name,state FROM sources WHERE state<>'removed' ORDER BY id LIMIT 40")
                listing = "\n".join(f"{row['id']}. {row['name']} [{row['state']}]" for row in rows)
                return listing[:3200] + "\n\n/sources add URL · disable ID · enable ID · delete ID"
            if len(tokens) == 2:
                action, value = tokens
                if action == "add":
                    url = canonical_url(value)
                    host = urlsplit(url).hostname
                    config = self.config
                    kind = ("vk_wall" if config.search.vk_enabled and config.vk_token
                            and host in ("vk.com", "www.vk.com") else "web")
                    connection.execute("INSERT INTO sources(url,name,kind,first_seen) VALUES(?,?,?,?)"
                                       " ON CONFLICT(url) DO UPDATE SET state='active'",
                                       (url, host, kind, stamp()))
                    return "Источник добавлен"
                status = {"disable": "disabled", "enable": "active", "delete": "removed"}.get(action)
                if status and value.isascii() and value.isdigit() and len(value) <= 18:
                    changed = connection.execute("UPDATE sources SET state=? WHERE id=?", (status, int(value))).rowcount
                    return "Источник обновлён" if changed else "Источник не найден"
        return "/sources add URL · disable ID · enable ID · delete ID"

    def settings(self, command: str | None):
        with self.database.connect() as connection:
            if command in {"on", "off"}:
                connection.execute("INSERT INTO settings VALUES('notifications',?) ON CONFLICT(key)"
                                   " DO UPDATE SET value=excluded.value", (command,))
            enabled = connection.execute("SELECT value FROM settings WHERE key='notifications'").fetchone()
        state = "включены" if enabled is None or enabled[0] == "on" else "выключены"
        return f"Уведомления {state}. Проверка даты каждые {self.config.check_interval_hours} ч.\n/settings on · /settings off"

    def stats(self):
        today = utcnow().astimezone(self.config.zone).date().isoformat()
        with self.database.connect() as connection:
            sports = connection.execute(
                "SELECT c.sport, count(*) AS total, "
                f"sum({LAST_EVENT_DAY_SQL} >= ? AND c.status IS NOT 'cancelled' "
                "AND c.status IS NOT 'held' AND c.city IS NOT NULL) AS upcoming "
                "FROM competitions c GROUP BY c.sport",
                (today,),
            ).fetchall()
            source_counts = dict(connection.execute("SELECT state,count(*) FROM sources GROUP BY state"))
            posts = connection.execute("SELECT count(*) FROM post_versions").fetchone()[0]
            queries = connection.execute(
                "SELECT count(*) FROM scan_task_history WHERE task_key LIKE 'ddgs:%'"
            ).fetchone()[0]
            counters = [json.loads(row[0]) for row in connection.execute("SELECT counters FROM scan_history")]
            last_date = connection.execute(
                "SELECT started_at,finished_at FROM scan_history WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 1"
            ).fetchone()
        lines = [f"Версий публикаций: {posts}", f"Запросов DDGS: {queries}",
                 f"Отсеяно: {sum(row.get('filtered', 0) for row in counters)} · "
                 f"дубликатов: {sum(row.get('duplicate', 0) for row in counters)}",
                 f"Вызовов Ollama: {sum(row.get('ollama_calls', 0) for row in counters)} · "
                 f"переходов на правила: {sum(row.get('ollama_fallbacks', 0) for row in counters)}",
                 f"Источников: {source_counts.get('active', 0)} · новых кандидатов: {source_counts.get('candidate', 0)}"]
        for row in sports:
            sport = self.config.sports.get(row["sport"])
            lines.append(f"{sport.label if sport else row['sport']}: {row['total']} · предстоящих и текущих {row['upcoming'] or 0}")
        if last_date:
            seconds = (datetime.fromisoformat(last_date[1]) - datetime.fromisoformat(last_date[0])).total_seconds()
            lines.append(f"Длительность последней попытки: {round(seconds)} с")
        return "\n".join(lines)

    def uncertain(self):
        with self.database.connect() as connection:
            return [row[0] for row in connection.execute(
                "SELECT id FROM notifications WHERE status='uncertain' AND user_id=? ORDER BY id LIMIT 12",
                (self.config.owner_id,),
            )]

    def retry_notification(self, identity: int) -> bool:
        with self.database.connect() as connection:
            return bool(connection.execute(
                "UPDATE notifications SET status='pending',available_at=?,claimed_at=NULL,error=NULL"
                " WHERE id=? AND user_id=? AND status='uncertain' AND (expires_at IS NULL OR expires_at>?)",
                (stamp(), identity, self.config.owner_id, stamp()),
            ).rowcount)


def pagination(data: BotData, kind: str, month: str, eligibility: str, page: int) -> InlineKeyboardMarkup:
    events = data.events(kind, month, eligibility, page)
    buttons = []
    for item in events[:PAGE_SIZE]:
        label = " · ".join(filter(None, [item["start_date"], item["city"], item["title"]]))
        buttons.append([InlineKeyboardButton(text=label[:64], callback_data=f"view:{item['id']}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="Назад", callback_data=f"page:{kind}:{month}:{eligibility}:{page - 1}"))
    if len(events) > PAGE_SIZE:
        nav.append(InlineKeyboardButton(text="Далее", callback_data=f"page:{kind}:{month}:{eligibility}:{page + 1}"))
    if nav:
        buttons.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def routes(config: Config, database: Database) -> Router:
    router = Router()
    data = BotData(config, database)
    router.message.filter(F.from_user.id == config.owner_id, F.chat.type == "private")
    router.callback_query.filter(F.from_user.id == config.owner_id, F.message.chat.type == "private")

    @router.message(Command("start", "help"))
    async def start(message: Message, bot: Bot):
        await asyncio.to_thread(data.register, message.chat.id)
        await message.answer(HELP)
        await bot.set_my_commands(
            BOT_COMMANDS,
            scope=BotCommandScopeChat(chat_id=message.chat.id),
        )

    @router.message(Command("events", "calendar", "favorites", "armwrestling", "streetlifting"))
    async def feed(message: Message, command: CommandObject):
        suffix = (command.args or "").split()
        eligibility = next((s for s in suffix if s in {"eligible", "possible"}), "-")
        month = "-"
        for part in suffix:
            if len(part) == 7:
                try:
                    month = date.fromisoformat(part + "-01").isoformat()[:7]
                except ValueError:
                    await message.answer("Месяц указывается в формате ГГГГ-ММ")
                    return
        markup = await asyncio.to_thread(pagination, data, command.command.lower(), month, eligibility, 0)
        await message.answer("Соревнования" if markup.inline_keyboard else "Соревнований по этому запросу нет",
                             reply_markup=markup if markup.inline_keyboard else None)

    @router.message(Command("scan"))
    async def scan(message: Message):
        await asyncio.to_thread(request_scan, database, f"telegram:{message.chat.id}:{message.message_id}")
        started = await asyncio.to_thread(wake_scanner, config.root)
        await message.answer("Запрос сохранён. Планировщик запустил проверку." if started
                             else "Запрос сохранён. Сканер подберёт его при следующей проверке.")

    @router.message(Command("status"))
    async def status(message: Message):
        state = await asyncio.to_thread(scanner_status, database)
        latest = state["last_scan"] or {}
        errors = [row["task_key"] + " " + row["error"] for row in state["modules"] if row["error"]]
        summary = f"Последний поиск: {latest.get('status', 'ещё не было')}\n"
        summary += f"Успешный автопоиск: {state['last_successful_auto_scan_date'] or 'ещё не было'}\n"
        summary += f"Ручных запросов в очереди: {state['manual_pending']}"
        if errors:
            summary += "\nОшибки модулей:\n" + "\n".join(errors[:12])
        uncertain = await asyncio.to_thread(data.uncertain)
        if uncertain:
            summary += "\nОтправка не подтверждена: " + ", ".join(map(str, uncertain)) + "\nПовтор: /retry ID"
        await message.answer(summary)

    @router.message(Command("retry"))
    async def retry(message: Message, command: CommandObject):
        identity = command.args or ""
        if not identity.isascii() or not identity.isdigit() or len(identity) > 18:
            await message.answer("/retry ID")
            return
        accepted = await asyncio.to_thread(data.retry_notification, int(identity))
        await message.answer("Уведомление поставлено в очередь" if accepted else "Нет актуального уведомления с таким ID")

    @router.message(Command("stats"))
    async def stats(message: Message):
        await message.answer(await asyncio.to_thread(data.stats))

    @router.message(Command("sources"))
    async def sources(message: Message, command: CommandObject):
        try:
            reply = await asyncio.to_thread(data.sources, command.args)
        except (AccessDenied, ValueError):
            reply = "Для источника нужен разрешённый публичный HTTP(S)-URL."
        await message.answer(reply)

    @router.message(Command("settings"))
    async def settings(message: Message, command: CommandObject):
        await message.answer(await asyncio.to_thread(data.settings, command.args))

    @router.callback_query(F.data.startswith("page:"))
    async def page(call: CallbackQuery):
        _, kind, month, eligibility, number = call.data.split(":")
        markup = await asyncio.to_thread(pagination, data, kind, month, eligibility, int(number))
        await call.message.edit_reply_markup(reply_markup=markup)
        await call.answer()

    @router.callback_query(F.data.regexp(r"^(view|favorite|ignore|restore|remind):\d{1,18}$"))
    async def action(call: CallbackQuery):
        name, raw_id = call.data.split(":")
        identity = int(raw_id)
        if name == "view":
            record = await asyncio.to_thread(data.event, identity)
            if record:
                await call.message.answer(render(record, config), reply_markup=keyboard(identity, record))
            await call.answer("Карточка больше недоступна" if not record else None)
        else:
            await call.answer(await asyncio.to_thread(data.action, name, identity))
    return router


async def run_bot(config: Config, database: Database) -> None:
    with process_lock(config.data_dir / "bot.lock") as acquired:
        if not acquired:
            return
        dispatcher = Dispatcher()
        dispatcher.include_router(routes(config, database))
        async with Bot(config.bot_token.get_secret_value()) as bot:
            worker = asyncio.create_task(deliver(bot, config, database, keyboard))
            try:
                await dispatcher.start_polling(bot, allowed_updates=["message", "callback_query"],
                                               handle_signals=False, close_bot_session=False)
            finally:
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker
