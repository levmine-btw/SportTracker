import asyncio
import json
import logging
from datetime import date, datetime, time, timedelta

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from .config import Config
from .db import Database, stamp, utcnow
from .events import enqueue

LOGGER = logging.getLogger(__name__)
STATUS = {"eligible": "Подходит", "possibly_eligible": "Возможно подходит", "ineligible": "Не подходит",
          "cancelled": "Отменено", "postponed": "Перенесено", "confirmed": "Подтверждено"}


def render(event: dict, config: Config, prefix: str = "") -> str:
    sport = config.sports.get(event["sport"])
    name = sport.label if sport else event["sport"]
    place = event.get("city") or "Не указано"
    when = event.get("start_date") or "Не указано"
    finish = event.get("end_date")
    if event.get("start_date") and finish and finish > when:
      when = f"{when} – {finish}"
    deadline = event.get("registration_deadline") or "Не указано"
    disciplines = ", ".join(event.get("disciplines") or []) or "Не указано"
    fees = event.get("fees") or []
    cost = ", ".join(item["as_published"] for item in fees if item.get("as_published")) or "Не указано"
    lines = [
        f"{prefix}{event['title']}", name, f"Дата: {when}", f"Место: {place}",
        f"Дисциплины: {disciplines}", f"Взнос: {cost}", f"Регистрация до: {deadline}",
        f"Допуск: {STATUS.get(event['eligibility'], 'Не указано')}",
    ]
    if event.get("status"):
        lines.append(f"Статус: {STATUS.get(event['status'], event['status'])}")
    if event.get("source_urls"):
        lines.append("Источник: " + event["source_urls"][0])
    return "\n".join(lines)[:3900]


def recover_pending(database: Database) -> None:
    with database.connect() as connection:
        connection.execute("UPDATE notifications SET status='uncertain',error='unconfirmed_send' WHERE status='sending'")


def claim(database: Database, config: Config):
    now = stamp()
    with database.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "UPDATE notifications SET status='expired' WHERE status='pending' AND expires_at IS NOT NULL"
            " AND expires_at<=?", (now,),
        )
        due = connection.execute(
            "SELECT r.*,c.title,c.sport,c.start_date,c.city,c.status,c.eligibility,c.registration_deadline,c.details"
            " FROM reminders r JOIN competitions c ON c.id=r.competition_id WHERE r.queued=0 AND r.due_at<=?",
            (now,),
        ).fetchall()
        today = utcnow().astimezone(config.zone).date()
        for row in due:
            event = row["competition_id"]
            day = date.fromisoformat(row["deadline"])
            if day >= today and row["status"] not in ("cancelled", "held"):
                payload = {**json.loads(row["details"]), **dict(row)}
                expires = stamp(datetime.combine(day + timedelta(days=1), time(), config.zone))
                enqueue(connection, row["user_id"], event, "reminder",
                        f"{row['user_id']}:{event}:reminder:{day}", payload, now, expires)
            connection.execute("UPDATE reminders SET queued=1 WHERE user_id=? AND competition_id=?",
                               (row["user_id"], event))
        disabled = connection.execute("SELECT value FROM settings WHERE key='notifications'").fetchone()
        if disabled and disabled[0] == "off":
            return None
        row = connection.execute(
            "SELECT n.*,o.chat_id FROM notifications n JOIN owners o ON o.user_id=n.user_id"
            " WHERE n.status='pending' AND n.available_at<=? AND n.user_id=?"
            " AND NOT EXISTS (SELECT 1 FROM ignored WHERE user_id=n.user_id AND competition_id=n.competition_id)"
            " ORDER BY n.id LIMIT 1", (now, config.owner_id),
        ).fetchone()
        if row:
            connection.execute("UPDATE notifications SET status='sending',claimed_at=?,attempts=attempts+1 WHERE id=?",
                               (now, row["id"]))
        return dict(row) if row else None


def mark(database: Database, identity: int, status: str, message_id=None, error=None, delay=0) -> None:
    with database.connect() as connection:
        connection.execute(
            "UPDATE notifications SET status=?,telegram_message_id=?,error=?,available_at=?,sent_at=? WHERE id=?",
            (status, message_id, error, stamp(utcnow() + timedelta(seconds=delay)),
             stamp() if status == "sent" else None, identity),
        )


async def deliver(bot, config, database, keyboard):
    await asyncio.to_thread(recover_pending, database)
    while True:
        try:
            awaited = await asyncio.to_thread(claim, database, config)
            if awaited is None:
                await asyncio.sleep(12)
                continue
            identity = awaited["id"]
            payload = json.loads(awaited["payload"])
            prefix = {"new": "Новое соревнование\n", "update": "Сведения изменились\n",
                      "reminder": "Напоминание о регистрации\n"}[awaited["kind"]]
            try:
                sent = await bot.send_message(
                    awaited["chat_id"], render(payload, config, prefix),
                    reply_markup=keyboard(awaited["competition_id"], payload),
                )
                await asyncio.to_thread(mark, database, identity, "sent", sent.message_id)
            except TelegramRetryAfter as exc:
                status = "pending" if awaited["attempts"] < 3 else "failed"
                await asyncio.to_thread(mark, database, identity, status, None, "rate_limit", exc.retry_after)
            except (TelegramBadRequest, TelegramForbiddenError):
                await asyncio.to_thread(mark, database, identity, "failed", None, "permanent_failure")
            except (TelegramAPIError, TimeoutError):
                await asyncio.to_thread(mark, database, identity, "uncertain", None, "unconfirmed_send")
            await asyncio.sleep(1)
        except Exception as exc:
            LOGGER.warning("Очередь уведомлений: %s", type(exc).__name__)
            await asyncio.sleep(15)
