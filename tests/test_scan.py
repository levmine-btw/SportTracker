import asyncio
import json
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from sporttracker.analysis import Post, RuleBasedProvider, load_places
from sporttracker.config import Config
from sporttracker.db import Database
from sporttracker.scan import Scanner, request_scan, scanner_status, seed
from sporttracker.windows import process_lock

ROOT = Path(__file__).resolve().parents[1]
DAY = date(2026, 11, 28)
TITLE = "Открытый кубок по армрестлингу в Москве"
BODY = "Дата соревнования: 19 декабря 2026\nМесто проведения: Москва, спортзал\nРазряд не требуется\nРегистрация до 17 декабря 2026"


@pytest.fixture
def project(tmp_path):
    original = Config.load(ROOT)
    config = original.model_copy(update={
        "data_dir": tmp_path, "owner_id": 1234, "defer_auto_on_battery": False,
        "sources": original.sources[:2],
        "search": original.search.model_copy(update={"ddgs_enabled": False}),
    })
    database = Database(config.database)
    database.initialize()
    seed(config, database)
    return config, database, Scanner(config, database)


def fake_post(source, url="https://example.org/cup", body=BODY):
    return [(source, Post(url, TITLE, body), 2)]


def test_date_check_and_manual_history(project, monkeypatch):
    config, database, scanner = project
    calls = []

    async def collect(task, web, client, day):
        calls.append((task["key"], day))
        return fake_post(config.sources[0].url)

    monkeypatch.setattr(scanner, "collect", collect)
    assert config.check_interval_hours == 2
    assert asyncio.run(scanner.tick(today=DAY)) == ["success"]
    assert asyncio.run(scanner.tick(today=DAY)) == []
    assert len(calls) == 2
    request_scan(database)
    assert asyncio.run(scanner.tick("manual", today=DAY)) == ["success"]
    next_day = DAY + timedelta(days=4)
    assert asyncio.run(scanner.tick(today=next_day)) == ["success"]
    assert scanner_status(database)["last_successful_auto_scan_date"] == str(next_day)
    with database.connect() as connection:
        scans = [tuple(row) for row in connection.execute("SELECT kind,scan_day FROM scan_history ORDER BY id")]
        assert scans == [("auto", str(DAY)), ("manual", str(DAY)), ("auto", str(next_day))]
        assert connection.execute("SELECT count(*) FROM competitions").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM notifications").fetchone()[0] == 1


def test_retry_only_failed_step(project, monkeypatch):
    config, database, scanner = project
    broken = True
    calls = []

    async def collect(task, web, client, day):
        calls.append(task["key"])
        if task["key"] == "source:2" and broken:
            raise TimeoutError
        return fake_post(config.sources[0].url)

    monkeypatch.setattr(scanner, "collect", collect)
    assert asyncio.run(scanner.tick(today=DAY)) == ["partial_success"]
    assert scanner_status(database)["last_successful_auto_scan_date"] is None
    assert asyncio.run(scanner.tick(today=DAY)) == []
    with database.connect() as connection:
        connection.execute("UPDATE scan_history SET finished_at='2020-01-01T00:00:00+00:00'")
    broken = False
    assert asyncio.run(scanner.tick(today=DAY)) == ["success"]
    assert calls == ["source:1", "source:2", "source:2"]


def test_interruption_and_single_instance(project, monkeypatch):
    config, database, scanner = project

    async def collect(task, web, client, day):
        return fake_post(config.sources[0].url)

    monkeypatch.setattr(scanner, "collect", collect)
    with process_lock(config.data_dir / "scanner.lock") as lock:
        assert lock
        assert asyncio.run(scanner.tick(today=DAY)) == ["busy"]
    opened = scanner.begin("auto", DAY, datetime.now().astimezone())
    assert opened is not None
    assert asyncio.run(scanner.tick(today=DAY)) == []
    assert scanner_status(database)["last_scan"]["status"] == "interrupted"
    assert scanner_status(database)["last_successful_auto_scan_date"] is None


def test_battery_does_not_block_manual_scan(project, monkeypatch):
    config, database, scanner = project
    scanner.config = config.model_copy(update={"defer_auto_on_battery": True})
    monkeypatch.setattr("sporttracker.scan.on_battery", lambda: True)

    async def collect(task, web, client, day):
        return fake_post(config.sources[0].url)

    monkeypatch.setattr(scanner, "collect", collect)
    request_scan(database)
    assert asyncio.run(scanner.tick(today=DAY)) == ["success"]
    assert scanner_status(database)["last_successful_auto_scan_date"] is None


def test_change_and_duplicate_notification(project, monkeypatch):
    config, database, scanner = project
    body = BODY

    async def collect(task, web, client, day):
        if task["key"] == "source:2":
            return fake_post(config.sources[1].url, "https://different.example.org/the-cup", body)
        return fake_post(config.sources[0].url, body=body)

    monkeypatch.setattr(scanner, "collect", collect)
    assert asyncio.run(scanner.tick(today=DAY)) == ["success"]
    with database.connect() as connection:
        assert connection.execute("SELECT count(*) FROM competition_sources").fetchone()[0] == 2
        connection.execute("UPDATE notifications SET status='sent'")
    body = BODY.replace("19 декабря", "20 декабря")
    assert asyncio.run(scanner.tick(today=DAY + timedelta(days=1))) == ["success"]
    with database.connect() as connection:
        assert connection.execute("SELECT start_date FROM competitions").fetchone()[0] == "2026-12-20"
        assert [row[0] for row in connection.execute("SELECT kind FROM notifications ORDER BY id")] == ["new","update"]


def test_rules_keep_registration_separate_from_event(project):
    config, _, _ = project
    provider = RuleBasedProvider(config, load_places(ROOT / "config" / "geography.csv"))
    result = provider.analyze(Post("https://example.org/event", TITLE, BODY))[0]
    assert (result.start, result.registration) == (date(2026, 12, 19), date(2026, 12, 17))
    assert (result.sport, result.city, result.eligibility) == ("armwrestling", "Москва", "eligible")
    post = Post("https://example.org/event", "Кубок по стритлифтингу",
                "19 декабря 2026\nОрганизатор: клуб Москва\nМесто проведения: Самара")
    assert provider.analyze(post)[0].city is None
    result = provider.analyze(Post("https://example.org/event",
                                   "18–19.04.2027 — Чемпионат по стритлифтингу, Россия / Москва",
                                   "Предыдущий турнир состоялся 21 декабря 2026"))[0]
    assert (result.start, result.city) == (date(2027, 4, 18), "Москва")
    calendar = Post("https://example.org/calendar", "Календарь соревнований", BODY)
    assert provider.analyze(calendar) == []


def test_backup_snapshot(project):
    config, database, _ = project
    target = config.data_dir / "snapshot.db"
    database.backup(target)
    with Database(target).connect() as connection:
        assert connection.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert connection.execute("SELECT count(*) FROM sources").fetchone()[0] == len(config.sources)
    with pytest.raises(ValueError):
        database.backup(target)


def test_scan_day_preserved_even_when_wall_clock_changes(project, monkeypatch):
    config, database, scanner = project
    completed_day = DAY + timedelta(days=1)

    async def collect(task, web, client, day):
        assert day == DAY
        return fake_post(config.sources[0].url)

    monkeypatch.setattr(scanner, "collect", collect)
    monkeypatch.setattr("sporttracker.scan.stamp", lambda value=None: (value or datetime(
        completed_day.year, completed_day.month, completed_day.day, 10
    ).astimezone()).isoformat())
    assert asyncio.run(scanner.tick(today=DAY)) == ["success"]
    assert scanner_status(database)["last_successful_auto_scan_date"] == str(DAY)


def test_rules_read_application_deadline_and_registration_link(project):
    config, _, _ = project
    provider = RuleBasedProvider(config, load_places(ROOT / "config" / "geography.csv"))
    link = "https://example.org/register"
    post = Post(
        "https://example.org/event",
        "Турнир по армрестлингу в Реутове",
        "Дата соревнования: 5 декабря 2026\n"
        "Место проведения: Реутов\n"
        "Приём заявок до 4 декабря 2026 включительно",
        links=[("Зарегистрироваться", link)],
    )

    result = provider.analyze(post)[0]
    assert result.start == date(2026, 12, 5)
    assert result.registration == date(2026, 12, 4)
    assert result.details["registration_url"] == link


def test_known_event_is_not_announced_as_new(project, monkeypatch):
    config, database, scanner = project
    body = BODY

    async def collect(task, web, client, day):
        return fake_post(config.sources[0].url, body=body)

    monkeypatch.setattr(scanner, "collect", collect)

    scanner.config = config.model_copy(update={"owner_id": None})
    assert asyncio.run(scanner.tick(today=DAY)) == ["success"]

    scanner.config = config
    body = BODY.replace("17 декабря", "18 декабря")
    assert asyncio.run(scanner.tick(today=DAY + timedelta(days=1))) == ["success"]

    with database.connect() as connection:
        deadline = connection.execute(
            "SELECT registration_deadline FROM competitions"
        ).fetchone()[0]
        assert deadline == "2026-12-18"
        assert connection.execute("SELECT count(*) FROM notifications").fetchone()[0] == 0


def test_locate_prefers_explicit_settlement(project):
    config, _, _ = project
    provider = RuleBasedProvider(config, load_places(ROOT / "config" / "geography.csv"))

    assert provider.locate("городской округ Красногорск, р. п. Нахабино") == "Нахабино"
    assert provider.locate("Ленинский городской округ, г. Видное") == "Видное"
    assert provider.locate("Одинцовский городской округ, г. Кубинка") == "Кубинка"
    assert provider.locate("Московская область, ЗАТО Восход") == "Восход"
    assert provider.locate("Спортивный зал «Восход»") is None


def test_scan_uses_gar_for_qualified_localities(project, monkeypatch):
    config, database, scanner = project
    directory = config.data_dir / "config"
    directory.mkdir()
    (directory / "geography.csv").write_bytes(
        (ROOT / "config" / "geography.csv").read_bytes()
    )
    (directory / "geography-gar.csv").write_text(
        "region_code,object_id,level,type,name\n"
        "77,1,6,д.,Акиньшино\n"
        "50,2,6,д.,Акиньшино\n"
        "50,3,6,д.,Акулово\n"
        "50,4,6,д.,Акулово\n",
        encoding="utf-8",
    )
    scanner.config = config.model_copy(update={"root": config.data_dir})
    venues = {
        "Москва": "г. Москва, д. Акиньшино",
        "Область": "д. Акиньшино, Московская обл.",
        "Другой регион": "Тверская область, д. Акиньшино",
        "Без региона": "д. Акиньшино",
        "Две деревни": "Московская область, д. Акулово",
        "Известный город": "Московская область, г. Реутов",
    }

    async def collect(task, web, client, day):
        return [
            (config.sources[0].url, Post(
                f"https://example.org/cup/{index}",
                f"Турнир по армрестлингу. {label}",
                f"Дата соревнования: 19 декабря 2026\nМесто проведения: {venue}",
            ), 2)
            for index, (label, venue) in enumerate(venues.items())
        ]

    monkeypatch.setattr(scanner, "collect", collect)
    assert asyncio.run(scanner.tick(today=DAY)) == ["success"]
    with database.connect() as connection:
        found = {
            row["title"].split(". ", 1)[1]: row["city"]
            for row in connection.execute("SELECT title,city FROM competitions")
        }
    assert found == {
        "Москва": "д. Акиньшино, Москва",
        "Область": "д. Акиньшино, Московская область",
        "Другой регион": None,
        "Без региона": None,
        "Две деревни": "Московская область",
        "Известный город": "Реутов",
    }
    
