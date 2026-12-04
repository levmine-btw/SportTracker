import asyncio
import hashlib
from datetime import UTC, date, datetime

import httpx

from .config import Config
from .db import Database
from .web import AccessDenied, canonical_url
from .analysis import Post


def query_pool(config: Config, database: Database, day: date, manual: bool) -> list[dict]:
    with database.connect() as connection:
        history = {(row["query"], row["backend"]): (row["last_run"], row["hits"])
                   for row in connection.execute("SELECT * FROM search_queries")}
    grouped = []
    for sport in config.sports.values():
        choices = []
        for word in sport.aliases:
            for region in ("Москва", "Московская область", "Подольск", "Балашиха", "Мытищи", "Серпухов", "Moscow"):
                for event in ("турнир", "соревнования", "первенство", "кубок", "чемпионат", "регистрация", "calendar"):
                    choices.append(f"{word} {event} {region} {day.year}")
        choices.extend(f"{sport.aliases[0]} {event} Москва {year}"
                       for year in (day.year, day.year + 1)
                       for event in ("календарь соревнований", "filetype:pdf положение", "site:vk.com турнир"))
        choices.extend(f"{federation} календарь Москва {day.year}" for federation in sport.federations)
        prioritized = [f"{sport.aliases[0]} соревнования Москва {day.year}",
                       f"{sport.aliases[0]} турнир Московская область {day.year}"]
        choices = list(dict.fromkeys([*prioritized, *choices]))
        entries = [(q, b) for q in choices for b in config.search.backends]

        def priority(entry):
            last, hits = history.get(entry, ("", 0))
            digest = hashlib.sha256(f"{day}:{manual}:{entry}".encode()).hexdigest()
            return (entry[0] not in prioritized or bool(last), last, -min(hits, 5), digest)

        grouped.append(sorted(entries, key=priority))
    total = min(config.search.queries_per_scan, sum(len(group) for group in grouped))
    selected = []
    for index in range(max(map(len, grouped))):
        for group in grouped:
            if index < len(group):
                query, backend = group[index]
                key = hashlib.sha256(f"{backend}:{query}".encode()).hexdigest()[:20]
                selected.append({"key": "ddgs:" + key, "kind": "ddgs", "query": query, "backend": backend})
            if len(selected) == total:
                return selected
    return selected


async def ddgs_query(task: dict, config: Config) -> list[str]:
    from ddgs import DDGS
    from ddgs.exceptions import DDGSException

    def search():
        return DDGS(timeout=config.request_timeout).text(
            task["query"], region="ru-ru", max_results=config.search.results_per_query,
            backend=task["backend"],
        )

    try:
        result = await asyncio.to_thread(search)
    except DDGSException as exc:
        # DDGS uses a generic exception for an empty result from a selected engine.
        if str(exc) == "No results found.":
            return []
        raise RuntimeError("ddgs_error") from exc
    urls = []
    for hit in result:
        try:
            urls.append(canonical_url(hit["href"]))
        except (AccessDenied, KeyError, ValueError):
            continue
    return list(dict.fromkeys(urls))


class VK:
    def __init__(self, config: Config, client: httpx.AsyncClient):
        self.config = config
        self.client = client
        if config.vk_token is None:
            raise ValueError("VK token is missing")

    async def call(self, method: str, args: dict):
        params = {**args, "v": self.config.search.vk_api_version,
                  "access_token": self.config.vk_token.get_secret_value()}
        response = await self.client.post("https://api.vk.com/method/" + method, data=params)
        response.raise_for_status()
        result = response.json()
        if "error" in result:
            raise RuntimeError(f"vk_api_{int(result['error']['error_code'])}")
        return result["response"]

    async def find(self, query: str, since: int) -> list[Post]:
        response = await self.call("newsfeed.search", {"q": query, "count": 30, "start_time": since})
        return self.posts(response)

    async def wall(self, domain: str, offset: int, limit: int) -> tuple[list[Post], bool]:
        response = await self.call("wall.get", {"domain": domain, "count": limit, "offset": offset, "filter": "owner"})
        posts = self.posts(response)
        return posts, offset + limit >= response.get("count", len(posts))

    def posts(self, response: dict) -> list[Post]:
        collected = []
        for item in response["items"]:
            if not item.get("text") and not item.get("copy_history"):
                continue
            identity = f"{item['owner_id']}_{item['id']}"
            body = item.get("text", "")
            links = []
            for part in [item, *item.get("copy_history", [])][:5]:
                if part is not item:
                    body += "\n" + part.get("text", "")
                    if part.get("owner_id") and part.get("id"):
                        links.append(("Оригинал", f"https://vk.com/wall{part['owner_id']}_{part['id']}"))
                for attachment in part.get("attachments", []):
                    data = attachment.get(attachment.get("type"), {})
                    if data.get("url"):
                        try:
                            links.append((data.get("title") or "Вложение", canonical_url(data["url"])))
                        except AccessDenied:
                            pass
            published = datetime.fromtimestamp(item["date"], UTC).isoformat()
            collected.append(Post(f"https://vk.com/wall{identity}", body.splitlines()[0][:240] if body else "",
                                  body[:30000], identity, published, links=links))
        return collected
