import hashlib
import json
from datetime import date, datetime, time, timedelta
from difflib import SequenceMatcher

from .analysis import Candidate, Post, normalize
from .config import Config
from .db import dump, stamp

KEY_FIELDS = ("title", "start_date", "city", "organizer", "status", "eligibility", "registration_deadline")
DETAIL_FIELDS = ("end_date", "disciplines", "regulations_url", "registration_url", "fees", "admission")


def save_post(connection, source_id: int, post: Post, now: str) -> tuple[int, int, bool]:
    row = connection.execute(
        "SELECT id FROM posts WHERE url=? OR (source_id=? AND external_id=?) ORDER BY url=? DESC LIMIT 1",
        (post.url, source_id, post.platform_id, post.url),
    ).fetchone()
    if row is None:
        post_id = connection.execute(
            "INSERT INTO posts(source_id,external_id,url,published_at,first_seen,updated_at) VALUES(?,?,?,?,?,?)",
            (source_id, post.platform_id, post.url, post.published_at, now, now),
        ).lastrowid
    else:
        post_id = row["id"]
        connection.execute("UPDATE posts SET updated_at=? WHERE id=?", (now, post_id))
    attribution = dump({"title": post.title, "links": post.links,
                        "fragments": [[p.name, p.text, p.url, p.page] for p in post.fragments]})
    digest = hashlib.sha256(("rules-v7\0" + post.text + "\0" + attribution).encode()).hexdigest()
    latest = connection.execute(
        "SELECT id,hash FROM post_versions WHERE post_id=? ORDER BY id DESC LIMIT 1", (post_id,),
    ).fetchone()
    if latest and latest["hash"] == digest:
        return post_id, latest["id"], False
    version = connection.execute(
        "INSERT INTO post_versions(post_id,hash,text,attribution,created_at) VALUES(?,?,?,?,?)",
        (post_id, digest, post.text, attribution, now),
    ).lastrowid
    return post_id, version, True


def upcoming(data, day: date) -> bool:
    return (data["start_date"] is not None and data["start_date"] >= day.isoformat()
            and data["status"] not in ("cancelled", "held") and data["city"] is not None
            and data["eligibility"] != "ineligible")


def enqueue(connection, user: int, event: int, kind: str, key: str, details: dict,
            now: str, expires_at: str | None) -> None:
    connection.execute(
        "INSERT INTO notifications(user_id,competition_id,kind,dedupe_key,payload,available_at,expires_at)"
        " VALUES(?,?,?,?,?,?,?) ON CONFLICT(dedupe_key) DO NOTHING",
        (user, event, kind, key, dump(details), now, expires_at),
    )


def expire_event(data: dict, config: Config) -> str | None:
    start = data["start_date"]
    if start is None:
        return None
    end = datetime.combine(date.fromisoformat(start) + timedelta(days=1), time(), config.zone)
    return stamp(end)


def find_event(connection, post_id: int, event_key: str, candidate: Candidate, single: bool):
    existing = connection.execute(
        "SELECT c.* FROM competition_sources s JOIN competitions c ON c.id=s.competition_id"
        " WHERE s.post_id=? AND s.event_key=?", (post_id, event_key),
    ).fetchone()
    if existing:
        return existing
    if single:
        same_post = connection.execute(
            "SELECT DISTINCT c.* FROM competition_sources s JOIN competitions c ON c.id=s.competition_id"
            " WHERE s.post_id=? AND c.sport=?", (post_id, candidate.sport),
        ).fetchall()
        if len(same_post) == 1:
            return same_post[0]
    if not candidate.start or not candidate.city:
        return None
    matches = connection.execute(
        "SELECT * FROM competitions WHERE sport=? AND title_key=? AND start_date=? AND city=?",
        (candidate.sport, normalize(candidate.title), candidate.start.isoformat(), candidate.city),
    ).fetchall()
    compatible = [
        row for row in matches
        if not row["organizer"] or not candidate.organizer
        or normalize(row["organizer"]) == normalize(candidate.organizer)
    ]
    if len(compatible) == 1:
        return compatible[0]
    if compatible or not candidate.organizer:
        return None
    title = normalize(candidate.title)
    organizer = normalize(candidate.organizer)
    nearby = connection.execute(
        "SELECT * FROM competitions WHERE sport=? AND start_date=? AND city=? AND organizer IS NOT NULL",
        (candidate.sport, candidate.start.isoformat(), candidate.city),
    )
    close = [row for row in nearby if normalize(row["organizer"]) == organizer
             and SequenceMatcher(None, title, row["title_key"], autojunk=False).ratio() >= 0.91]
    return close[0] if len(close) == 1 else None


def record_event(connection, config: Config, candidate: Candidate, post_id: int, version: int,
                 authority: int, now: str, day: date, *, single: bool = False) -> str:
    title_key = normalize(candidate.title)
    discriminator = "primary" if single else f"{title_key}:{candidate.start or ''}"
    key = f"{candidate.sport}:{discriminator}"
    old = find_event(connection, post_id, key, candidate, single)
    values = {
        "title": candidate.title, "start_date": candidate.start.isoformat() if candidate.start else None,
        "city": candidate.city, "organizer": candidate.organizer, "status": candidate.status,
        "eligibility": candidate.eligibility,
        "registration_deadline": candidate.registration.isoformat() if candidate.registration else None,
    }
    details = dict(candidate.details)
    important = False
    if old is None:
        revision = 1
        event = connection.execute(
            "INSERT INTO competitions(sport,title_key,title,start_date,city,organizer,status,eligibility,"
            "registration_deadline,details,authority,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (candidate.sport, title_key, *values.values(), dump(details), authority, now, now),
        ).lastrowid
    else:
        event = old["id"]
        old_details = json.loads(old["details"])
        old_values = {field: old[field] for field in KEY_FIELDS}
        conflicts = {field: value for field, value in values.items()
                     if value is not None and old_values[field] is not None and value != old_values[field]}
        if conflicts and authority < old["authority"]:
            connection.execute(
                "INSERT OR REPLACE INTO competition_conflicts VALUES(?,?,?,?)", (event, version, dump(conflicts), now),
            )
        for field in KEY_FIELDS:
            proposed = values[field]
            existing = old_values[field]
            if proposed is None or (existing is not None and authority < old["authority"]) or (
                field == "eligibility" and proposed == "possibly_eligible" and existing != "possibly_eligible"
            ):
                values[field] = existing
        proposed_end = details.pop("end_date", None)
        details = {**old_details, **{
            field: value for field, value in details.items()
            if value is not None and (authority >= old["authority"] or not old_details.get(field))
        }}
        if values["start_date"] != old_values["start_date"]:
            details.pop("end_date", None)
        if (proposed_end and candidate.start and values["start_date"] == candidate.start.isoformat()
                and (authority >= old["authority"] or not details.get("end_date"))):
            details["end_date"] = proposed_end
        details["source_urls"] = list(dict.fromkeys(
            [*old_details.get("source_urls", []), *candidate.details.get("source_urls", [])]
        ))
        important = old_values != values or any(old_details.get(t) != details.get(t) for t in DETAIL_FIELDS)
        revision = old["revision"] + int(important)
        if important:
            connection.execute(
                "INSERT INTO competition_updates VALUES(?,?,?,?,?,?)",
                (event, revision, dump({**old_values, **old_details}), dump({**values, **details}), version, now),
            )
        connection.execute(
            "UPDATE competitions SET title_key=?,title=?,start_date=?,city=?,organizer=?,status=?,eligibility=?,"
            "registration_deadline=?,details=?,authority=?,revision=?,updated_at=? WHERE id=?",
            (normalize(values["title"]), *values.values(), dump(details), max(authority, old["authority"]), revision, now, event),
        )
    connection.execute(
        "INSERT INTO competition_sources VALUES(?,?,?,?) ON CONFLICT(post_id,event_key)"
        " DO UPDATE SET version_id=excluded.version_id", (event, post_id, key, version),
    )
    if config.owner_id is not None:
      newly_upcoming = upcoming(values, day) and (
          old is None or not upcoming(old, day)
        )
      notify(
          connection, config, event, revision, values, candidate.sport,
          details, important, day, now, newly_upcoming=newly_upcoming,
        )
    return "new" if old is None else "updated" if important else "duplicate"


def notify(connection, config, event, revision, values, sport, details, changed, day, now, *, newly_upcoming):
    owner = config.owner_id
    if connection.execute("SELECT 1 FROM ignored WHERE user_id=? AND competition_id=?", (owner, event)).fetchone():
        return
    new_key = f"{owner}:{event}:new"
    prior = connection.execute("SELECT id,status FROM notifications WHERE dedupe_key=?", (new_key,)).fetchone()
    payload = {**details, **values, "sport": sport}
    if prior is None and newly_upcoming:
        enqueue(connection, owner, event, "new", new_key, payload, now, expire_event(values, config))
    elif changed and prior and prior["status"] == "pending":
        connection.execute(
            "UPDATE notifications SET payload=?,expires_at=?,status=? WHERE id=? AND status='pending'",
            (dump(payload), expire_event(values, config), "pending" if upcoming(values, day) else "expired", prior["id"]),
        )
    elif changed and prior and prior["status"] in {"sent", "uncertain", "sending"}:
        if values["registration_deadline"]:
            deadline = values["registration_deadline"]
            due = datetime.combine(date.fromisoformat(deadline) - timedelta(days=1), time(9), config.zone)
            connection.execute(
                "UPDATE reminders SET deadline=?,due_at=?,queued=0 WHERE user_id=? AND competition_id=? AND deadline<>?",
                (deadline, stamp(due), owner, event, deadline),
            )
        enqueue(connection, owner, event, "update", f"{owner}:{event}:update:{revision}", payload, now, None)
