import asyncio
import ipaddress
import re
import socket
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser
import json
from datetime import datetime

import httpx
from bs4 import BeautifulSoup

from .analysis import EVENT, Post, is_armrestle_catalog

USER_AGENT = "SportTracker"
MAX_BODY = 10 * 1024 * 1024
ATTACHMENT = re.compile(r"положение|регламент|афиша|\.pdf(?:\?|$)|\.png(?:\?|$)|\.jpe?g(?:\?|$)", re.I)
TRACKERS = {"fbclid", "gclid", "yclid", "ysclid", "fromsearch"}
RESTRICTED_HOSTS = {"t.me", "telegram.me", "telegram.dog", "telegram.org", "telemost.ru"}


class AccessDenied(Exception):
    pass


def canonical_url(raw: str, base: str = "") -> str:
    try:
        url = urlsplit(urljoin(base, raw.strip()))
        host = (url.hostname or "").encode("idna").decode()
        standard_port = 443 if url.scheme == "https" else 80
        if url.scheme not in {"http", "https"} or not host or url.username or url.password:
            raise ValueError
        if url.port not in (None, standard_port) or "." not in host.rstrip("."):
            raise ValueError
    except (ValueError, UnicodeError) as exc:
        raise AccessDenied("invalid_url") from exc
    if any(host.rstrip(".") == item or host.rstrip(".").endswith("." + item) for item in RESTRICTED_HOSTS):
        raise AccessDenied("platform_restricted")
    fields = [(key, value) for key, value in parse_qsl(url.query, keep_blank_values=True, max_num_fields=1000)
              if key.lower() not in TRACKERS and not key.lower().startswith("utm_")]
    return urlunsplit((url.scheme, host.rstrip("."), url.path or "/", urlencode(fields), ""))


async def resolve_destination(url: str, proxy_mapped_hosts: set[str]) -> str:
    parts = urlsplit(url)
    records = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
        parts.hostname, 443 if parts.scheme == "https" else 80, type=socket.SOCK_STREAM,
    ), timeout=8)
    addresses = [ipaddress.ip_address(info[4][0]) for info in records]
    mapped_range = ipaddress.ip_network("198.18.0.0/15")
    explicitly_mapped = parts.scheme == "https" and parts.hostname in proxy_mapped_hosts
    if not addresses or any(
        not address.is_global and not (explicitly_mapped and address in mapped_range)
        for address in addresses
    ):
        raise AccessDenied("nonpublic_address")
    return str(addresses[0])

def sports_event_text(soup: BeautifulSoup, url: str) -> str:
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            event = json.loads(script.get_text())
        except json.JSONDecodeError:
            continue

        if (
            not isinstance(event, dict)
            or event.get("@type") != "SportsEvent"
            or event.get("url") != url
        ):
            continue

        name = event.get("name")
        sport = event.get("sport")
        start = event.get("startDate")
        location = event.get("location")
        venue = location.get("name") if isinstance(location, dict) else None
        if not all(isinstance(value, str) and value.strip() for value in (name, sport, start, venue)):
            continue

        try:
            start_date = datetime.fromisoformat(start.strip()).strftime("%d.%m.%Y")
        except ValueError:
            continue

        return (
            f"Соревнования: {name}\n"
            f"Вид спорта: {sport}\n"
            f"Дата соревнования: {start_date}\n"
            f"Место проведения: {venue}\n"
        )
    return ""


class WebClient:
    def __init__(self, client: httpx.AsyncClient, proxy_mapped_hosts: list[str] | None = None):
        self.client = client
        self.proxy_mapped_hosts = set(proxy_mapped_hosts or [])
        self.robots: dict[str, RobotFileParser] = {}

    async def policy(self, url: str) -> RobotFileParser:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self.robots:
            try:
                _, robots_body, _ = await self.fetch(origin + "/robots.txt", check_rules=False, limit=256 * 1024)
                parser = RobotFileParser()
                parser.parse(robots_body.decode("utf-8", errors="replace").splitlines())
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in {404, 410}:
                    raise
                parser = RobotFileParser()
                parser.parse([])
            self.robots[origin] = parser
        return self.robots[origin]

    async def fetch(self, url: str, *, check_rules: bool = True, limit: int = MAX_BODY) -> tuple[str, bytes, str]:
        url = canonical_url(url)
        for _ in range(4):
            if check_rules:
                policy = await self.policy(url)
                if not policy.can_fetch(USER_AGENT, url):
                    raise AccessDenied("robots_disallowed")
                delay = policy.crawl_delay(USER_AGENT)
                if delay is not None:
                    if delay > 12:
                        raise AccessDenied("crawl_delay_exceeds_budget")
                    await asyncio.sleep(delay)
            address = await resolve_destination(url, self.proxy_mapped_hosts)
            original = httpx.URL(url)
            target = original.copy_with(host=address)
            headers = {"User-Agent": USER_AGENT, "Host": original.host, "Connection": "close"}
            for attempt in range(2):
                async with self.client.stream(
                    "GET", target, headers=headers, extensions={"sni_hostname": original.host},
                ) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise AccessDenied("bad_redirect")
                        url = canonical_url(location, url)
                        if not check_rules and not url.endswith("/robots.txt"):
                            raise AccessDenied("robots_redirect")
                        break
                    if response.status_code == 429 and attempt == 0:
                        wait = response.headers.get("Retry-After", "")
                        if wait.isdigit() and int(wait) <= 10:
                            await asyncio.sleep(max(1, int(wait)))
                            continue
                    if 500 <= response.status_code <= 599 and attempt == 0:
                        await asyncio.sleep(1)
                        continue
                    response.raise_for_status()
                    buffer = bytearray()
                    async for block in response.aiter_bytes(chunk_size=64 * 1024):
                        buffer.extend(block)
                        if len(buffer) > limit:
                            raise AccessDenied("content_limit")
                    return url, bytes(buffer), response.headers.get("content-type", "").partition(";")[0].lower()
        raise AccessDenied("redirect_limit")

    def parse_html(self, url: str, payload: bytes) -> Post:
        soup = BeautifulSoup(payload, "html.parser")
        event_text = sports_event_text(soup, url)
        
        for item in soup.select("script, style, nav, form, footer, noscript"):
            item.decompose()
        title = soup.find("h1") or soup.title
        primary = soup.find("main") or soup.find("article") or soup.body or soup
        for item in primary.select(".arm-meta > time"):
          item.decompose()
        links = []
        for tag in primary.select("a[href]", limit=300):
            try:
                target = canonical_url(tag["href"], url)
            except (AccessDenied, ValueError):
                continue
            links.append((tag.get_text(" ", strip=True)[:240], target))
        return Post(url=url, title=title.get_text(" ", strip=True) if title else "",
        text=(event_text + primary.get_text("\n", strip=True))[:30000], links=links)

    async def post(self, url: str) -> Post:
        final, body, content_type = await self.fetch(url)
        if content_type not in {"text/html", "application/xhtml+xml", ""}:
            raise AccessDenied("unsupported_page")
        if b"<" not in body[:2048]:
            raise AccessDenied("not_html")
        return self.parse_html(final, body)

    async def source(self, url: str, maximum: int) -> list[Post]:
        home = await self.post(url)
        host = urlsplit(home.url).hostname
        catalog = is_armrestle_catalog(home.url)
        results = [] if catalog else [home]
        targets = []

        for label, target in home.links:
            page = urlsplit(target)
            if page.hostname != host or target == home.url or ATTACHMENT.search(target):
                continue
            if catalog:
                if re.fullmatch(r"/event/[0-9]+/?", page.path):
                    targets.append(target)
            elif EVENT.search(label) or "календар" in label.casefold():
                targets.append(target)

        for target in list(dict.fromkeys(targets))[:maximum - len(results)]:
            try:
                results.append(await self.post(target))
            except (httpx.HTTPError, AccessDenied, OSError, TimeoutError):
                continue
        return results
