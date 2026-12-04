import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .windows import process_lock


def utcnow() -> datetime:
    return datetime.now(UTC)


def stamp(value: datetime | None = None) -> str:
    return (value or utcnow()).astimezone(UTC).isoformat(timespec="seconds")


def dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class Database:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=5)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=5000")
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        sqlite_version = sqlite3.sqlite_version_info
        if sqlite_version < (3, 51, 3) and sqlite_version not in {(3, 44, 6), (3, 50, 7)}:
            raise RuntimeError(f"SQLite {sqlite3.sqlite_version} не содержит исправления WAL-reset")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with process_lock(self.path.with_suffix(".migrate.lock"), wait=True) as acquired:
            if not acquired:
                raise RuntimeError("Миграция базы уже выполняется")
            with self.connect() as connection:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
                )
                version = connection.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] or 0
                migrations = sorted(Path(__file__).with_name("migrations").glob("*.sql"))
                if not migrations:
                    raise RuntimeError("Отсутствуют файлы миграций")
                if version > int(migrations[-1].name.partition("_")[0]):
                    raise RuntimeError("База создана более новой версией SportTracker")
                for migration in migrations:
                    number = int(migration.name.partition("_")[0])
                    if number <= version:
                        continue
                    connection.executescript(
                        "BEGIN IMMEDIATE;\n"
                        + migration.read_text(encoding="utf-8")
                        + f"\nINSERT INTO schema_migrations VALUES ({number}, CURRENT_TIMESTAMP);\nCOMMIT;"
                    )

    def backup(self, destination: Path) -> None:
        destination = destination.resolve()
        if destination.exists() or destination == self.path.resolve():
            raise ValueError("Резервная копия требует нового имени файла")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
            temporary = Path(handle.name)
        try:
            target = sqlite3.connect(temporary)
            try:
                with self.connect() as source:
                    source.backup(target)
                if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise RuntimeError("Проверка резервной копии не пройдена")
            finally:
                target.close()
            os.link(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
