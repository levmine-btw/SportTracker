import csv
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from .config import Config

MONTHS = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}
DAY_SPAN = r"(?:(\d{1,2})\s*[-–—]\s*)?(\d{1,2})"
RU_DATE = r"(?<!\d)" + DAY_SPAN + r"\s+(" + "|".join(MONTHS) + r")(?:\s+(\d{4}))?"
DOT_DATE = r"(?<![\d./])" + DAY_SPAN + r"[./](\d{1,2})[./](\d{4})(?!\d)"
EVENT = re.compile(r"турнир|чемпионат|первенств|соревнован|кубок|кубка|competit|cup|армфайт", re.I)
MARKED_VENUE = re.compile(r"(?:место\s+проведения|адрес|площадка)\s*[:–—-]\s*([^\n]{2,140})", re.I)
TITLE_LOCATION = re.compile(r"(?:Россия\s*[/,]|\bг\.\s*|в\s+городе\s+|\sв\s+)([^,;\n]{2,120})", re.I)
TITLE_REGION_LOCALITY = re.compile(
    r"\bРоссия\s*[/,]\s*((?:Московская\s+область|Московская\s+обл\.?)"
    r"\s*,\s*[^,;\n]{2,80})",
    re.I,
)
INDEX_TITLE = re.compile(r"^(?:(?:официальный|общий|спортивный)\s+)?(?:календарь|график|расписание|подать заявку)\b", re.I)
UNRANKED = re.compile(r"(?:без\s+разряд[а-я]*|разряд\s+не\s+требуется|любительск\w+\s+категор)", re.I)
RANK_REQUIRED = re.compile(r"(?:разряд\s+(?:обязателен|не\s+ниже)|не\s+ниже\s+[^\n]{1,80}\s+разряд)", re.I)
RESTRICTION = re.compile(r"(?:только\s+для|допускаются\s+только|обязательн\w+\s+членств)", re.I)
CANON_WORDS = re.compile(r"[^\w]+", re.UNICODE)

LOCALITY_LABEL = re.compile(
    r"(?:^|[,;])\s*(?:г\.|пос\.|р\.\s*п\.|(?:город|пос[её]лок|пгт|рп)\b)\s*([^,;\n]+)",
    re.I,
)

GAR_REGIONS = {"77": "Москва", "50": "Московская область"}
GAR_REGION_CODES = {
    "москва": "77", "г москва": "77", "город москва": "77",
    "московская область": "50", "московская обл": "50", "подмосковье": "50",
}
GAR_TYPES = {
    "поселок городского типа": "пгт.", "рабочий поселок": "рп.",
    "дачный поселок": "дп.", "населенный пункт": "нп.",
    "город": "г.", "г": "г.", "деревня": "д.", "д": "д.",
    "село": "с.", "с": "с.", "поселок": "п.", "пос": "п.", "п": "п.",
    "р п": "рп.", "рп": "рп.", "пгт": "пгт.",
    "д п": "дп.", "дп": "дп.", "нп": "нп.",
    "хутор": "х.", "х": "х.", "станция": "ст.", "ст": "ст.",
    "местечко": "м-ко", "м ко": "м-ко",
}
GAR_LOCALITY = re.compile(rf"^({'|'.join(GAR_TYPES)}) (.+)$")
GarPlaces = dict[tuple[str, str, str], str | None]


def normalize(text: str) -> str:
    return " ".join(CANON_WORDS.sub(" ", text.casefold().replace("ё", "е")).split())


def load_places(path: Path) -> dict[str, tuple[str, ...]]:
    with path.open(encoding="utf-8", newline="") as stream:
        return {
            row["place"]: tuple(normalize(alias) for alias in row["aliases"].split("|") if alias)
            for row in csv.DictReader(stream)
        }


def load_gar_places(path: Path) -> GarPlaces:
    places: GarPlaces = {}
    if not path.is_file():
        return places
    with path.open(encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            kind = row["type"]
            key = row["region_code"], kind, normalize(row["name"])
            places[key] = None if key in places else f"{kind} {row['name']}"
    return places
    

@dataclass(frozen=True)
class Fragment:
    name: str
    text: str
    url: str
    page: int | None = None


@dataclass
class Post:
    url: str
    title: str
    text: str
    platform_id: str | None = None
    published_at: str | None = None
    fragments: list[Fragment] = field(default_factory=list)
    links: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class Candidate:
    sport: str
    title: str
    start: date | None = None
    city: str | None = None
    organizer: str | None = None
    status: str | None = None
    eligibility: str = "possibly_eligible"
    registration: date | None = None
    details: dict = field(default_factory=dict)


def dated_spans(text: str):
    for pattern in (DOT_DATE, RU_DATE):
        for match in re.finditer(pattern, text, re.I):
            first, last, month, year = match.groups()
            if not year:
                continue
            month_number = int(month) if month.isdigit() else MONTHS[month.casefold()]
            try:
                start = date(int(year), month_number, int(first or last))
                finish = date(int(year), month_number, int(last))
            except ValueError:
                continue
            if finish >= start:
                yield match, start, finish if finish > start else None


def dated_matches(text: str):
    for match, start, _ in dated_spans(text):
        yield match, start


def text_evidence(path: str, fragment: Fragment, quote: str) -> dict:
    return {"field": path, "document_id": fragment.url, "fragment_id": fragment.name,
            "page": fragment.page, "quote": quote[:500]}


def is_armrestle_catalog(url: str) -> bool:
    page = urlsplit(url)
    return page.hostname in {"armrestle.ru", "www.armrestle.ru"} and (
        page.path in {"", "/"}
        or page.path.startswith(("/region/", "/place/"))
    )
    

class RuleBasedProvider:
    def __init__(self, config: Config, places: dict[str, tuple[str, ...]],
                 gar_places: GarPlaces | None = None):
        self.config = config
        self.places = places
        self.gar_places = gar_places or {}

    def _locate_gar(self, parts: list[str], region: str) -> str | None:
        matches = set()
        for part in parts:
            locality = GAR_LOCALITY.fullmatch(part)
            if locality:
                key = region, GAR_TYPES[locality[1]], locality[2]
                if key in self.gar_places:
                    matches.add(key)
        if not matches:
            return None
        if len(matches) == 1:
            place = self.gar_places[next(iter(matches))]
            if place is not None:
                return f"{place}, {GAR_REGIONS[region]}"
        return GAR_REGIONS[region]

    def locate(self, text: str) -> str | None:
        parts = [normalize(part) for part in re.split(r"[,;\n]", text)]
        regions = {GAR_REGION_CODES[part] for part in parts if part in GAR_REGION_CODES}
        if self.gar_places and len(regions) > 1:
            return None

        labels = {normalize(match[1]) for match in LOCALITY_LABEL.finditer(text)}
        explicit_places = [
            place for place, aliases in self.places.items()
            if labels.intersection(aliases)
        ]
        if explicit_places and explicit_places != ["Москва"]:
            return explicit_places[0] if len(explicit_places) == 1 else None
        if self.gar_places and regions:
            location = self._locate_gar(parts, next(iter(regions)))
            if location is not None:
                return location
        if explicit_places:
            return explicit_places[0]

        value = " " + normalize(text) + " "
        matches = [(len(alias), place) for place, aliases in self.places.items()
                   for alias in aliases if f" {alias} " in value]
        specific = [(size, place) for size, place in matches if place not in {"Москва", "Московская область"}]
        return max(specific or matches, default=(0, None))[1]
        
    def analyze(self, post: Post) -> list[Candidate]:
        if is_armrestle_catalog(post.url):
          return []
        title_fragment = Fragment("title", post.title, post.url)
        fragments = [Fragment("body", post.text, post.url), *post.fragments]
        combined = "\n".join([post.title, *(part.text for part in fragments)])
        if INDEX_TITLE.search(post.title) and not any(dated_matches(post.title)):
            return []
        if not EVENT.search(post.title) and not MARKED_VENUE.search(combined):
            return []
        plain = f" {normalize(combined)} "
        title_words = f" {normalize(post.title)} "
        title_sports = [sport for sport in self.config.sports.values()
                        if any(f" {normalize(alias)} " in title_words for alias in sport.aliases)]
        sports = title_sports or [
            sport for sport in self.config.sports.values()
            if any(f" {normalize(alias)} " in plain for alias in sport.aliases)
        ]
        if not sports or not EVENT.search(combined):
            return []
        title_date = next(dated_spans(post.title), None)
        event_date = title_date[1] if title_date else None
        event_end = title_date[2] if title_date else None
        registration = city = None
        marked_venue = False
        evidence = [text_evidence("/starts/date", title_fragment, post.title)] if title_date else []
        if event_end:
            evidence.append(text_evidence("/ends/date", title_fragment, title_date[0].group()))
        for fragment in fragments:
            for line in fragment.text.splitlines():
                venue = MARKED_VENUE.search(line)
                if city is None and venue:
                    marked_venue = True
                    city = self.locate(venue[1])
                    if city:
                        evidence.append(text_evidence("/venue/locality", fragment, venue[0]))
                for match, value, finish in sorted(dated_spans(line), key=lambda entry: entry[0].start()):
                    label = line[max(0, match.start() - 55):match.start()].casefold()
                    if re.search(r"регистр|заявк|заявок|заявлен", label):
                        if registration is None:
                            registration = finish or value
                            evidence.append(text_evidence("/registration_deadline/date", fragment, line))
                        continue
                    if re.search(r"взвешиван|публикац|обновлен|перен[её]с[а-я]* с", label):
                        continue
                    if event_date is None:
                        event_date = value
                        evidence.append(text_evidence("/starts/date", fragment, line))
                    if event_end is None and event_date == value and finish is not None:
                        event_end = finish
                        evidence.append(text_evidence("/ends/date", fragment, match.group()))
        if city is None and not marked_venue and event_date:
            title_place = (
                TITLE_REGION_LOCALITY.search(post.title)
                or TITLE_LOCATION.search(post.title)
            )
            if title_place:
                city = self.locate(title_place[1])
                if city:
                    evidence.append(text_evidence("/venue/locality", title_fragment, title_place[0]))
        status = None
        if re.search(r"(?:соревновани[ея]|турнир|кубок)\s+отмен[её]н", combined, re.I):
            status = "cancelled"
        elif re.search(r"(?:соревновани[ея]|турнир|кубок)\s+перен[её]с", combined, re.I):
            status = "postponed"
        if event_date is None and registration is None and status is None:
            partial_date = re.search(RU_DATE, combined, re.I)
            if not (marked_venue or partial_date):
                return []

        title = " ".join(post.title.split())[:240]
        if not title or not EVENT.search(title):
            title = next((line.strip()[:240] for line in combined.splitlines() if EVENT.search(line)), title)
        normalized_links = [(normalize(label), url) for label, url in post.links]
        links = dict(normalized_links)
        registration_labels = ("регистрация", "зарегистрироваться", "подать заявку")
        registration_links = [
            url for label, url in normalized_links
            if any(term in label for term in registration_labels)
        ]
        source_host = urlsplit(post.url).hostname
        registration_url = next(
            (url for url in registration_links
             if url.startswith("https://") and urlsplit(url).hostname == source_host),
            registration_links[0] if registration_links else None,
        )
        match = re.search(r"(?:^|\n)организатор(?:ы)?\s*[:–—-]\s*([^\n]{2,150})", combined, re.I)
        organizer = match[1].strip() if match else None
        results = []
        for sport in sports:
            eligibility = "possibly_eligible"
            if sport.profile.get("has_rank") is False and RANK_REQUIRED.search(combined) and not UNRANKED.search(combined):
                eligibility = "ineligible"
            elif UNRANKED.search(combined) and not RESTRICTION.search(combined):
                eligibility = "eligible"
            results.append(Candidate(
                sport=sport.id, title=title, start=event_date, city=city, organizer=organizer, status=status,
                eligibility=eligibility, registration=registration,
                details={
                    "disciplines": [name for name in sport.disciplines.values() if normalize(name) in plain] or None,
                    "regulations_url": next((url for label, url in links.items() if "положение" in label), None),
                    "registration_url": registration_url,
                    "end_date": event_end.isoformat() if event_end else None,
                    "source_urls": [post.url],
                    "evidence": evidence,
                },
            ))
        return results
