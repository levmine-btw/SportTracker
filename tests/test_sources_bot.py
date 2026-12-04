import asyncio
import json
from pathlib import Path

import httpx
import pytest
from jsonschema import Draft202012Validator

from sporttracker.analysis import Post
from sporttracker.bot import BotData, keyboard
from sporttracker.config import Config
from sporttracker.db import Database
from sporttracker.events import enqueue
from sporttracker.outbox import claim, mark, recover_pending
from sporttracker.web import AccessDenied, WebClient, canonical_url, resolve_destination
from datetime import date, timedelta

ROOT = Path(__file__).resolve().parents[1]


def test_canonical_url_and_telegram_policy():
    assert canonical_url("https://example.org/page?utm_source=www&id=123#news") == "https://example.org/page?id=123"
    for url in ("https://t.me/s/channel", "https://www.telegram.org/news", "file:///c:/tmp", "https://me:pw@example.org/"):
        with pytest.raises(AccessDenied):
            canonical_url(url)


def test_transport_pins_dns_and_honors_robots(monkeypatch):
    paths = []

    async def resolve(url, mapped_hosts):
        return "93.184.216.34"

    async def send(request):
        assert request.url.host == "93.184.216.34"
        assert request.headers["host"] == "example.org"
        assert request.extensions["sni_hostname"] == "example.org"
        paths.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, content=b"User-agent: *\nDisallow: /blocked\n")
        return httpx.Response(200, headers={"Content-Type": "text/html"}, content=b"<h1>Example</h1>")

    async def exercise():
        monkeypatch.setattr("sporttracker.web.resolve_destination", resolve)
        async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
            web = WebClient(client)
            post = await web.post("https://example.org/allowed")
            assert post.url == "https://example.org/allowed"
            with pytest.raises(AccessDenied, match="robots_disallowed"):
                await web.post("https://example.org/blocked")

    asyncio.run(exercise())
    assert paths == ["/robots.txt", "/allowed"]


def test_claim_blocks_duplicates_and_recovers_unconfirmed(tmp_path):
    config = Config.load(ROOT).model_copy(update={"data_dir": tmp_path, "owner_id": 44})
    database = Database(config.database)
    database.initialize()
    BotData(config, database).register(44)
    now = "2020-01-01T00:00:00+00:00"
    with database.connect() as connection:
        event = connection.execute(
            "INSERT INTO competitions(sport,title,title_key,eligibility,details,authority,created_at,updated_at)"
            " VALUES('armwrestling','Кубок','кубок','eligible','{}',1,?,?)", (now, now)
        ).lastrowid
        enqueue(connection, 44, event, "new", "44:1:new", {}, now, None)
        enqueue(connection, 44, event, "new", "44:1:new", {}, now, None)

    unit = claim(database, config)
    assert unit["chat_id"] == 44
    assert claim(database, config) is None
    recover_pending(database)
    assert claim(database, config) is None
    with database.connect() as connection:
        assert connection.execute("SELECT status FROM notifications").fetchone()[0] == "uncertain"


def test_bot_keyboard_restricts_external_registration_link():
    markup = keyboard(43, {
        "source_urls": ["https://example.org/news"],
        "registration_url": "https://other.example.org/join",
        "regulations_url": "https://example.org/rules",
    })
    urls = [button.url for row in markup.inline_keyboard for button in row if button.url]
    assert urls == ["https://example.org/rules"]


def test_analysis_schema():
    schema = json.loads((ROOT / "SportTracker-analysis.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    blank = {"schema_version": "1.0", "result": "no_event", "events": [], "review_reasons": None}
    assert validator.is_valid(blank)
    assert not validator.is_valid({**blank, "result": "events"})

def test_html_excludes_publication_date():
    async def exercise():
        html = (
            '<meta charset="utf-8"><main>'
            '<div class="arm-meta"><time>01.10.2026</time></div>'
            '<p>Дата турнира</p><time>10 октября 2026</time>'
            '</main>'
        )
        async with httpx.AsyncClient() as client:
            web = WebClient(client)
            post = web.parse_html("https://example.org/event", html.encode("utf-8"))

        assert "01.10.2026" not in post.text
        assert "10 октября 2026" in post.text

    asyncio.run(exercise())

def test_hidden_favorite_can_be_restored(tmp_path):
    config = Config.load(ROOT).model_copy(
        update={"data_dir": tmp_path, "owner_id": 44}
    )
    database = Database(config.database)
    database.initialize()
    data = BotData(config, database)
    starts = (date.today() + timedelta(days=7)).isoformat()
    now = "2026-11-29T00:00:00+00:00"

    with database.connect() as connection:
        event_id = connection.execute(
            "INSERT INTO competitions(sport,title,title_key,start_date,city,"
            "eligibility,details,authority,created_at,updated_at) "
            "VALUES('armwrestling','Турнир новичков','турнир новичков',?,"
            "'Реутов','eligible','{}',1,?,?)",
            (starts, now, now),
        ).lastrowid

    data.action("ignore", event_id)
    data.action("favorite", event_id)

    assert data.events("armwrestling", "-", "-", 0) == []
    assert [row["id"] for row in data.events("favorites", "-", "-", 0)] == [event_id]

    hidden_card = data.event(event_id)
    buttons = keyboard(event_id, hidden_card).inline_keyboard
    assert any(button.callback_data == f"restore:{event_id}" for row in buttons for button in row)

    data.action("restore", event_id)

    assert [row["id"] for row in data.events("armwrestling", "-", "-", 0)] == [event_id]


def test_feed_keeps_multiday_event_until_its_last_day(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    config = Config.load(ROOT).model_copy(update={"data_dir": tmp_path, "owner_id": 44})
    database = Database(config.database)
    database.initialize()
    data = BotData(config, database)
    today = datetime(2027, 3, 28, 12, tzinfo=UTC)
    monkeypatch.setattr("sporttracker.bot.utcnow", lambda: today)

    with database.connect() as connection:
        connection.executemany(
            "INSERT INTO competitions(sport,title,title_key,start_date,city,eligibility,"
            "details,authority,created_at,updated_at) "
            "VALUES('streetlifting', ?, ?, '2027-03-27', 'Домодедово', 'eligible', ?, 1, ?, ?)",
            [
                (title, title, json.dumps(details), today.isoformat(), today.isoformat())
                for title, details in (
                    ("Два дня", {"end_date": "2027-03-28"}),
                    ("Один день", {}),
                )
            ],
        )

    assert [row["title"] for row in data.events("streetlifting", "-", "-", 0)] == ["Два дня"]
    assert "предстоящих и текущих 1" in data.stats()

    today += timedelta(days=1)
    assert data.events("streetlifting", "-", "-", 0) == []
    assert "предстоящих и текущих 0" in data.stats()


def test_wsf_keyboard_allows_regulations_and_registration():
    regulations = "https://disk.yandex.ru/d/Z9_nHdFQex5SzQ"
    registration = "https://powertable.ru/api/hs/p/sorev?nom=6367"
    payload = {
        "source_urls": ["https://wsf-federation.ru/tournament/"],
        "regulations_url": regulations,
        "registration_url": registration,
    }
    markup = keyboard(59, payload)
    urls = [button.url for row in markup.inline_keyboard for button in row if button.url]
    assert urls == [regulations, registration]

    markup = keyboard(59, {**payload, "source_urls": ["https://example.org/tournament"]})
    assert not any(button.url for row in markup.inline_keyboard for button in row)
