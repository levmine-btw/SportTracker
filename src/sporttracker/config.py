from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from dotenv import dotenv_values
from os import environ
from pydantic import BaseModel, ConfigDict, Field, SecretStr


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Sport(StrictModel):
    id: str = Field(pattern=r"^[a-z][a-z_]+$")
    label: str
    aliases: list[str] = Field(min_length=1)
    disciplines: dict[str, str]
    federations: list[str]
    profile: dict[str, bool | str | int]


class SourceConfig(StrictModel):
    url: str
    name: str
    kind: str = "web"
    sports: list[str] = Field(default_factory=list)
    local_ai: bool = False


class SearchConfig(StrictModel):
    queries_per_scan: int = Field(default=12, ge=2, le=100)
    results_per_query: int = Field(default=6, ge=1, le=20)
    backends: list[str] = Field(min_length=1)
    ddgs_enabled: bool = True
    vk_enabled: bool = False
    vk_api_version: str = "5.199"
    source_pages: int = Field(default=20, ge=1, le=200)
    proxy_mapped_hosts: list[str] = Field(default_factory=list)


class AnalysisConfig(StrictModel):
    ollama_enabled: bool = False
    ollama_url: str = Field(pattern=r"^http://(127\.0\.0\.1|localhost)(:[1-9][0-9]{0,4})?$")
    model: str
    model_context: int = Field(ge=1024, le=32768)
    model_timeout: int = Field(ge=10, le=600)
    budget_per_scan: int = Field(ge=1, le=100)
    ocr_enabled: bool = False
    tesseract: str = "tesseract"


class Config(StrictModel):
    root: Path
    data_dir: Path
    time_zone: str
    lookback_days: int = Field(ge=90, le=365)
    overlap_days: int = Field(ge=1, le=30)
    check_interval_hours: int = Field(ge=1, le=24)
    max_attempts: int = Field(ge=1, le=10)
    retry_minutes: int = Field(ge=1)
    defer_auto_on_battery: bool
    request_timeout: int = Field(ge=2, le=120)
    sports: dict[str, Sport]
    sources: list[SourceConfig]
    search: SearchConfig
    analysis: AnalysisConfig
    bot_token: SecretStr | None = None
    owner_id: int | None = Field(default=None, gt=0)
    vk_token: SecretStr | None = None

    @property
    def database(self) -> Path:
        return self.data_dir / "sporttracker.sqlite3"

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.time_zone)

    @classmethod
    def load(cls, root: Path) -> "Config":
        root = root.resolve()
        folder = root / "config"

        def read_yaml(path: Path):
            return yaml.safe_load(path.read_text(encoding="utf-8"))

        values = read_yaml(folder / "settings.yaml")
        sports = {}
        for path in sorted((folder / "sports").glob("*.yaml")):
            sport = Sport.model_validate(read_yaml(path))
            if sport.id in sports:
                raise ValueError(f"Повтор вида спорта: {sport.id}")
            sports[sport.id] = sport
        if not sports:
            raise ValueError("В конфигурации нет видов спорта")

        secrets = dotenv_values(root / ".env")
        values.update(
            root=root,
            data_dir=root / values["data_dir"],
            sports=sports,
            sources=read_yaml(folder / "sources.yaml"),
            bot_token=environ.get("SPORTTRACKER_BOT_TOKEN", secrets.get("SPORTTRACKER_BOT_TOKEN")) or None,
            owner_id=environ.get("SPORTTRACKER_OWNER_ID", secrets.get("SPORTTRACKER_OWNER_ID")) or None,
            vk_token=environ.get("SPORTTRACKER_VK_TOKEN", secrets.get("SPORTTRACKER_VK_TOKEN")) or None,
        )
        config = cls.model_validate(values)
        config.zone
        for source in config.sources:
            if set(source.sports) - sports.keys():
                raise ValueError("В исходном списке источников указан неизвестный вид спорта")
        return config
