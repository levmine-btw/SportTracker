import asyncio
import json
from pathlib import Path

import httpx
import pytest

from sporttracker.analysis import Post, RuleBasedProvider, load_places
from sporttracker.config import Config
from sporttracker.documents import extract
from sporttracker.ollama import OllamaProvider

ROOT = Path(__file__).resolve().parents[1]


def test_pdf_provenance():
    pymupdf = pytest.importorskip("pymupdf")
    config = Config.load(ROOT)
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((30, 40), "Streetlifting regulations, Moscow, 2026")
        data = pdf.tobytes()
    url = "https://example.org/regulations.pdf"
    with_text = extract(url, data, "application/pdf", config.analysis)
    assert len(with_text) == 1
    assert (with_text[0].url, with_text[0].page, with_text[0].name) == (url, 1, "pdf-1")
    assert "Streetlifting" in with_text[0].text


def test_ollama_accepts_only_facts_supported_by_supplied_fragments():
    config = Config.load(ROOT)
    post = Post("https://example.org/tournament", "Кубок Москвы по стритлифтингу",
                "Дата: 19 декабря 2026\nМесто проведения: Москва")
    schema = json.loads((ROOT / "SportTracker-analysis.schema.json").read_text(encoding="utf-8"))
    fields = dict.fromkeys(schema["$defs"]["event"]["required"])
    fields.update({
        "title": post.title, "sport_id": "streetlifting",
        "starts": {"date": "2026-12-19", "time": None, "timezone": None, "as_published": "19 декабря 2026"},
        "venue": {"region": None, "locality": "Москва", "address": None, "name": None},
        "source_urls": [post.url],
        "evidence": [
            {"field": "/starts/date", "document_id": post.url, "fragment_id": "body", "page": None, "quote": "19 декабря 2026"},
            {"field": "/venue/locality", "document_id": post.url, "fragment_id": "body", "page": None, "quote": "Место проведения: Москва"},
        ],
    })
    result = {"schema_version": "1.0", "result": "events", "events": [fields], "review_reasons": None}

    async def send(request):
        assert request.url.host == "127.0.0.1"
        assert request.url.path == "/api/chat"
        payload = json.loads(request.content)
        assert payload["keep_alive"] == 0
        assert "tools" not in payload
        return httpx.Response(200, json={"message": {"content": json.dumps(result)}})

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
            provider = OllamaProvider(config, client)
            rules = RuleBasedProvider(config, load_places(ROOT / "config" / "geography.csv"))
            response = await provider.analyze(post)
            candidate = provider.candidates(response, post, rules)[0]
            assert candidate.start.isoformat() == "2026-12-19"
            assert candidate.city == "Москва"
            response["events"][0]["starts"]["date"] = "2026-12-20"
            assert provider.candidates(response, post, rules)[0].start is None

    asyncio.run(exercise())
