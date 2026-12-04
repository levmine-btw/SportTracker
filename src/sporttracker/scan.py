import asyncio
import json
import logging
import re
import uuid
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import urlsplit

import httpx

from .analysis import EVENT, Fragment, Post, RuleBasedProvider, load_gar_places, load_places
from .config import Config
from .db import Database, dump, stamp, utcnow
from .documents import enrich, extract
from .events import record_event, save_post
from .ollama import OllamaProvider
from .search import VK, ddgs_query, query_pool
from .web import AccessDenied, WebClient, canonical_url
from .windows import on_battery, process_lock

LOGGER = logging.getLogger(__name__)


def request_scan(database: Database, key: str | None = None) -> int:
    key = key or f"manual:{uuid.uuid4()}"
    with database.connect() as connection:
        connection.execute(
            "INSERT INTO scan_requests(kind,request_key,requested_at) VALUES('manual',?,?)"
            " ON CONFLICT(request_key) DO NOTHING", (key, stamp()),
        )
        return connection.execute("SELECT id FROM scan_requests WHERE request_key=?", (key,)).fetchone()[0]


def seed(config: Config, database: Database) -> None:
    with database.connect() as connection:
        for source in config.sources:
            connection.execute(
                "INSERT INTO sources(url,name,kind,sports,local_ai,first_seen) VALUES(?,?,?,?,?,?)"
                " ON CONFLICT(url) DO UPDATE SET name=excluded.name,kind=excluded.kind,sports=excluded.sports,"
                "local_ai=excluded.local_ai,state=CASE WHEN sources.state='candidate' THEN 'active' ELSE sources.state END",
                (canonical_url(source.url), source.name, source.kind, dump(source.sports),
                 int(source.local_ai), stamp()),
            )


def scanner_status(database: Database) -> dict:
    with database.connect() as connection:
        last = connection.execute("SELECT * FROM scan_history ORDER BY id DESC LIMIT 1").fetchone()
        success = connection.execute(
            "SELECT scan_day FROM scan_history WHERE kind='auto' AND status='success' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        modules = connection.execute(
            "SELECT task_key,state,error FROM scan_task_history WHERE run_id=? ORDER BY task_key",
            (last["id"],),
        ).fetchall() if last else []
        pending = connection.execute(
            "SELECT count(*) FROM scan_requests WHERE kind='manual' AND done=0"
        ).fetchone()[0]
    return {
        "last_successful_auto_scan_date": success[0] if success else None,
        "last_scan": dict(last) if last else None,
        "modules": [dict(row) for row in modules],
        "manual_pending": pending,
    }


def error_code(error: Exception) -> str:
    message = str(error)
    if re.fullmatch(r"(?:vk_api_\d+|[a-z]+_[a-z_]+)", message) and isinstance(error, (AccessDenied, RuntimeError)):
        return message
    if isinstance(error, httpx.HTTPStatusError):
        return f"http_{error.response.status_code}"
    return type(error).__name__


class Scanner:
    def __init__(self, config: Config, database: Database):
        self.config = config
        self.database = database

    def begin(self, kind: str, day: date, now: datetime) -> tuple[int, int] | None:
        with self.database.connect() as connection:
            if kind == "manual":
                request = connection.execute(
                    "SELECT id FROM scan_requests WHERE kind='manual' AND done=0 ORDER BY id LIMIT 1"
                ).fetchone()
            else:
                if self.config.defer_auto_on_battery and on_battery():
                    return None
                if connection.execute(
                    "SELECT 1 FROM scan_history WHERE kind='auto' AND scan_day=? AND status='success'",
                    (day.isoformat(),),
                ).fetchone():
                    return None
                connection.execute(
                    "INSERT INTO scan_requests(kind,request_key,requested_at) VALUES('auto',?,?)"
                    " ON CONFLICT(request_key) DO NOTHING", (f"auto:{day}", stamp(now)),
                )
                request = connection.execute(
                    "SELECT id FROM scan_requests WHERE request_key=? AND done=0", (f"auto:{day}",)
                ).fetchone()
            if request is None:
                return None
            request_id = request[0]
            attempts = connection.execute(
                "SELECT count(*),max(finished_at) FROM scan_history WHERE request_id=?", (request_id,)
            ).fetchone()
            if attempts[0] >= self.config.max_attempts:
                connection.execute("UPDATE scan_requests SET done=1 WHERE id=?", (request_id,))
                return None
            if kind == "auto" and attempts[1] and now < (
                datetime.fromisoformat(attempts[1]) + timedelta(minutes=self.config.retry_minutes)
            ):
                return None
            run_id = connection.execute(
                "INSERT INTO scan_history(request_id,kind,scan_day,started_at,status) VALUES(?,?,?,?,'running')",
                (request_id, kind, day.isoformat(), stamp(now)),
            ).lastrowid
            return request_id, run_id

    def plan(self, request_id: int, day: date, manual: bool):
        key = f"plan:{request_id}"
        with self.database.connect() as connection:
            saved = connection.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            sources = connection.execute(
                "SELECT * FROM sources WHERE state='active' AND (revisit_after IS NULL OR revisit_after<=?)"
                " ORDER BY score DESC,last_checked,id LIMIT 35", (stamp(),),
            ).fetchall()
        if saved:
            return json.loads(saved[0])
        tasks = [{"key": f"source:{row['id']}", "kind": row["kind"], "source_id": row["id"]}
                 for row in sources]
        if self.config.search.ddgs_enabled:
            tasks.extend(query_pool(self.config, self.database, day, manual))
        if self.config.search.vk_enabled and self.config.vk_token:
            for sport in self.config.sports.values():
                tasks.append({"key": f"vk:{sport.id}", "kind": "vk_search",
                              "query": f"{sport.aliases[0]} турнир Москва"})
        with self.database.connect() as connection:
            connection.execute("INSERT INTO settings(key,value) VALUES(?,?)", (key, dump(tasks)))
        return tasks

    async def tick(self, kind: str = "auto", today=None) -> list[str]:
        with process_lock(self.config.data_dir / "scanner.lock") as acquired:
            if not acquired:
                return ["busy"]
            with self.database.connect() as connection:
                connection.execute("UPDATE scan_history SET status='interrupted',finished_at=? WHERE status='running'",
                                   (stamp(),))
            statuses = []
            for mode in ("manual", "auto") if kind == "auto" else ("manual",):
                day = today or datetime.now().astimezone().date()
                start = self.begin(mode, day, utcnow())
                if start is not None:
                    request_id, run_id = start
                    statuses.append(await self.run(request_id, run_id, day, mode))
            return statuses

    async def run(self, request_id: int, run_id: int, day: date, mode: str) -> str:
        try:
            return await self.execute(request_id, run_id, day, mode)
        except Exception as exc:
            LOGGER.error("Сканирование %s прервано: %s", run_id, error_code(exc))
            self.finish(request_id, run_id, mode, "failed", {"error": error_code(exc)})
            return "failed"

    async def execute(self, request_id: int, run_id: int, day: date, mode: str) -> str:
        tasks = self.plan(request_id, day, mode == "manual")
        with self.database.connect() as connection:
            states = {r["task_key"]: r["state"] for r in connection.execute(
                "SELECT task_key,state FROM scan_tasks WHERE request_id=?", (request_id,),
            )}
        counters = {"processed": 0, "new": 0, "updated": 0, "duplicate": 0, "filtered": 0, "queries": 0,
                    "sources_added": 0, "errors": 0, "ollama_calls": 0, "ollama_fallbacks": 0}
        config_dir = self.config.root / "config"
        rules = RuleBasedProvider(
            self.config,
            load_places(config_dir / "geography.csv"),
            load_gar_places(config_dir / "geography-gar.csv"),
        )
        async with httpx.AsyncClient(timeout=self.config.request_timeout, trust_env=False) as client:
            web = WebClient(client, self.config.search.proxy_mapped_hosts)
            ollama = OllamaProvider(self.config, client) if self.config.analysis.ollama_enabled else None
            remaining = self.config.analysis.budget_per_scan
            with self.database.connect() as connection:
                ai_sources = {r[0] for r in connection.execute(
                    "SELECT url FROM sources WHERE state='active' AND local_ai=1"
                )}
            if ollama and ai_sources:
                remaining -= await self.retry_analysis(ollama, rules, day, counters, remaining)
            for task in tasks:
                if states.get(task["key"]) == "success":
                    continue
                stats = {key: 0 for key in counters}
                try:
                    records = await self.collect(task, web, client, day)
                    entries = []
                    for source_url, post, authority in records:
                        if EVENT.search(post.title + "\n" + post.text[:5000]):
                            await enrich(post, web, self.config.analysis)
                        extracted = rules.analyze(post)
                        retry_ai = False
                        incomplete = not extracted or not all(e.start and e.city for e in extracted)
                        if ollama and source_url in ai_sources and incomplete and EVENT.search(post.title + post.text):
                            if remaining:
                                remaining -= 1
                                try:
                                    alternate = await self.ai_candidates(ollama, post, rules, stats)
                                    extracted = alternate or extracted
                                except Exception as error:
                                    stats["ollama_fallbacks"] += 1
                                    retry_ai = True
                                    LOGGER.warning("Локальный анализ: %s", error_code(error))
                            else:
                                retry_ai = True
                        entries.append((source_url, post, authority, extracted, retry_ai))
                    self.save_batch(task, entries, request_id, run_id, day, stats)
                    states[task["key"]] = "success"
                except Exception as exc:
                    self.fail_task(task, request_id, run_id, error_code(exc))
                    stats["errors"] += 1
                    states[task["key"]] = "failed"
                    LOGGER.warning("Задача %s: %s", task["key"], error_code(exc))
                for key, value in stats.items():
                    counters[key] += value
        succeeded = sum(state == "success" for state in states.values())
        status = "success" if tasks and succeeded == len(tasks) else "partial_success" if succeeded else "failed"
        self.finish(request_id, run_id, mode, status, counters)
        return status

    async def ai_candidates(self, provider, post, rules, stats):
        key = provider.cache_key(post)
        with self.database.connect() as connection:
            cached = connection.execute("SELECT result FROM analysis_cache WHERE key=?", (key,)).fetchone()
        if cached:
            return provider.candidates(json.loads(cached[0]), post, rules)
        stats["ollama_calls"] += 1
        result = await provider.analyze(post)
        candidates = provider.candidates(result, post, rules)
        with self.database.connect() as connection:
            connection.execute("INSERT OR IGNORE INTO analysis_cache VALUES(?,?,?)", (key, dump(result), stamp()))
        return candidates

    async def retry_analysis(self, provider, rules, day, stats, maximum: int) -> int:
        limit = stamp(utcnow() - timedelta(hours=1))
        with self.database.connect() as connection:
            pending = connection.execute(
                "SELECT q.version_id,v.attribution,v.text,p.id post_id,p.url,p.published_at "
                "FROM analysis_queue q JOIN post_versions v ON v.id=q.version_id "
                "JOIN posts p ON p.id=v.post_id JOIN sources s ON s.id=p.source_id "
                "WHERE q.state='pending' AND q.attempted_at<=? AND s.state='active' AND s.local_ai=1 "
                "AND v.id=(SELECT max(version.id) FROM post_versions version WHERE version.post_id=p.id) "
                "ORDER BY q.attempted_at LIMIT ?", (limit, maximum),
            ).fetchall()
        for item in pending:
            original = json.loads(item["attribution"])
            post = Post(item["url"], original["title"], item["text"], published_at=item["published_at"],
                        fragments=[Fragment(*entry) for entry in original["fragments"]], links=original["links"])
            try:
                candidates = await self.ai_candidates(provider, post, rules, stats)
                with self.database.connect() as connection:
                    for candidate in candidates:
                        same_sport = sum(event.sport == candidate.sport for event in candidates)
                        outcome = record_event(connection, self.config, candidate, item["post_id"],
                                               item["version_id"], 2, stamp(), day, single=same_sport == 1)
                        stats[outcome] += 1
                    connection.execute("UPDATE analysis_queue SET state='done' WHERE version_id=?", (item["version_id"],))
            except Exception as error:
                stats["ollama_fallbacks"] += 1
                LOGGER.warning("Повтор локального анализа: %s", error_code(error))
                with self.database.connect() as connection:
                    connection.execute(
                        "UPDATE analysis_queue SET attempted_at=?,attempts=attempts+1,"
                        " state=CASE WHEN attempts>=2 THEN 'exhausted' ELSE 'pending' END WHERE version_id=?",
                        (stamp(), item["version_id"]),
                    )
        return len(pending)

    async def download_result(self, url: str, web: WebClient) -> Post:
        final, body, content_type = await web.fetch(url)
        if content_type in {"text/html", "application/xhtml+xml", ""} and b"<" in body[:2048]:
            return web.parse_html(final, body)
        fragments = await asyncio.to_thread(extract, final, body, content_type, self.config.analysis)
        if not fragments:
            raise AccessDenied("unsupported_page")
        title = next((line.strip()[:240] for part in fragments for line in part.text.splitlines()
                      if EVENT.search(line)), "")
        return Post(final, title, "", fragments=fragments)

    async def collect(self, task: dict, web: WebClient, client: httpx.AsyncClient, day: date):
        if task["kind"] == "ddgs":
            urls = await ddgs_query(task, self.config)
            posts = []
            for url in urls:
                try:
                    post = await self.download_result(url, web)
                except (httpx.HTTPError, AccessDenied, ImportError, OSError, TimeoutError, ValueError, RuntimeError):
                    continue
                # Only a relevant publication can promote its site in save_batch.
                posts.append((None, post, 1))
            return posts
        if task["kind"] == "vk_search":
            with self.database.connect() as connection:
                successful = connection.execute(
                    "SELECT max(h.scan_day) FROM scan_task_history t JOIN scan_history h ON h.id=t.run_id "
                    "WHERE t.task_key=? AND t.state='success'", (task["key"],),
                ).fetchone()[0]
            lookback = (date.fromisoformat(successful) - timedelta(days=self.config.overlap_days)
                        if successful else day - timedelta(days=self.config.lookback_days))
            start = datetime.combine(lookback, time(), UTC)
            posts = await VK(self.config, client).find(task["query"], int(start.timestamp()))
            return [(None, post, 1) for post in posts]
        with self.database.connect() as connection:
            source = connection.execute("SELECT * FROM sources WHERE id=?", (task["source_id"],)).fetchone()
        if source is None or source["state"] != "active":
            return []
        if task["kind"] == "web":
            posts = await web.source(source["url"], self.config.search.source_pages)
            return [(source["url"], post, 2) for post in posts]
        if task["kind"] == "vk_wall":
            vk = VK(self.config, client)
            domain = urlsplit(source["url"]).path.strip("/")
            cutoff = (date.fromisoformat(source["last_ok"][:10]) - timedelta(days=self.config.overlap_days)
                      if source["last_ok"] else day - timedelta(days=self.config.lookback_days))
            posts = []
            for page in range(self.config.search.source_pages):
                batch, complete = await vk.wall(domain, page * 50, 50)
                posts.extend(post for post in batch if post.published_at and post.published_at[:10] >= str(cutoff))
                if complete or any(post.published_at and post.published_at[:10] < str(cutoff) for post in batch):
                    break
            else:
                raise RuntimeError("vk_pagination_budget")
            return [(source["url"], post, 2) for post in posts]
        raise RuntimeError("unsupported_source")

    def source_for(self, connection, configured: str | None, post: Post, relevant: bool, stats: dict, now: str):
        origin = urlsplit(post.url)
        source_url = configured or f"{origin.scheme}://{origin.netloc}/"
        row = connection.execute("SELECT * FROM sources WHERE url=?", (source_url,)).fetchone()
        if row is None:
            if not relevant:
                return None
            source_id = connection.execute(
                "INSERT INTO sources(url,name,state,first_seen) VALUES(?,?,'candidate',?)",
                (source_url, origin.hostname, now),
            ).lastrowid
            stats["sources_added"] += 1
            return source_id
        if row["state"] in {"disabled", "removed"}:
            return None
        return row["id"]

    def save_batch(self, task, entries, request_id, run_id, day, stats) -> None:
        now = stamp()
        with self.database.connect() as connection:
            for configured, post, authority, results, retry_ai in entries:
                stats["processed"] += 1
                relevant = any(candidate.city for candidate in results)
                source_id = self.source_for(connection, configured, post, bool(results), stats, now)
                if source_id is None:
                    stats["filtered"] += 1
                    continue
                post_id, version, changed = save_post(connection, source_id, post, now)
                queued = connection.execute("SELECT state FROM analysis_queue WHERE version_id=?", (version,)).fetchone()
                if retry_ai and (not queued or queued[0] == "pending"):
                    connection.execute(
                        "INSERT INTO analysis_queue(version_id,attempted_at,attempts,state) VALUES(?,?,1,'pending')"
                        " ON CONFLICT(version_id) DO UPDATE SET attempted_at=excluded.attempted_at,attempts=attempts+1,"
                        " state=CASE WHEN attempts>=2 THEN 'exhausted' ELSE 'pending' END", (version, now),
                    )
                elif queued and queued[0] == "pending":
                    connection.execute("UPDATE analysis_queue SET state='done' WHERE version_id=?", (version,))
                if not changed and not (queued and queued[0] == "pending" and not retry_ai):
                    stats["duplicate"] += 1
                    continue
                if not results:
                    stats["filtered"] += 1
                for candidate in results:
                    same_sport = sum(event.sport == candidate.sport for event in results)
                    outcome = record_event(connection, self.config, candidate, post_id, version, authority, now, day,
                                           single=same_sport == 1)
                    stats[outcome] += 1
                if relevant and authority == 1:
                    outstanding = connection.execute(
                        "SELECT count(*) FROM sources WHERE state='active' AND score>0"
                    ).fetchone()[0]
                    if outstanding < 30:
                        connection.execute(
                            "UPDATE sources SET score=score+1,state=CASE WHEN score>=1 AND kind='web' AND "
                            " url NOT LIKE 'https://vk.com%' AND url NOT LIKE 'https://www.vk.com%'"
                            " THEN 'active' ELSE state END WHERE id=? AND state='candidate'", (source_id,),
                        )
            if task["kind"] == "ddgs":
                stats["queries"] += 1
                connection.execute(
                    "INSERT INTO search_queries(query,backend,last_run,hits) VALUES(?,?,?,?)"
                    " ON CONFLICT(query,backend) DO UPDATE SET last_run=excluded.last_run,hits=excluded.hits",
                    (task["query"], task["backend"], now, len(entries)),
                )
            if "source_id" in task:
                connection.execute(
                    "UPDATE sources SET last_checked=?,last_ok=?,failures=0,revisit_after=NULL,"
                    "score=score+? WHERE id=?", (now, now, stats["new"], task["source_id"]),
                )
            self.save_task(connection, request_id, run_id, task["key"], "success", None, stats)

    def fail_task(self, task, request_id, run_id, error: str) -> None:
        now = utcnow()
        with self.database.connect() as connection:
            if "source_id" in task:
                connection.execute(
                    "UPDATE sources SET last_checked=?,failures=failures+1,"
                    "revisit_after=CASE WHEN failures>=2 THEN ? ELSE revisit_after END WHERE id=?",
                    (stamp(now), stamp(now + timedelta(days=1)), task["source_id"]),
                )
            self.save_task(connection, request_id, run_id, task["key"], "failed", error, {"errors": 1})

    @staticmethod
    def save_task(connection, request_id, run_id, key, state, error, stats) -> None:
        counters = dump(stats)
        connection.execute(
            "INSERT INTO scan_tasks(request_id,task_key,state,error,counters) VALUES(?,?,?,?,?)"
            " ON CONFLICT(request_id,task_key) DO UPDATE SET state=excluded.state,error=excluded.error,"
            " counters=excluded.counters", (request_id, key, state, error, counters),
        )
        connection.execute("INSERT INTO scan_task_history VALUES(?,?,?,?,?)", (run_id, key, state, error, counters))

    def finish(self, request_id, run_id, mode, status, counters) -> None:
        with self.database.connect() as connection:
            connection.execute("UPDATE scan_history SET finished_at=?,status=?,counters=? WHERE id=?",
                               (stamp(), status, dump(counters), run_id))
            if mode == "manual" or status == "success":
                connection.execute("UPDATE scan_requests SET done=1 WHERE id=?", (request_id,))
