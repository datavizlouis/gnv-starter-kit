"""Config loading: config.toml (tunables) + .env (secrets)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(__file__).resolve().parent / "config.toml"
ENV_PATH = PROJECT_ROOT / ".env"
DB_PATH = PROJECT_ROOT / "gnv.db"
DATA_DIR = PROJECT_ROOT / "data"
LEGACY_XLSX_PATH = DATA_DIR / "GNV Masterlist.xlsx"
EXPORT_XLSX_PATH = DATA_DIR / "GNV Masterlist.xlsx"
BACKUPS_DIR = DATA_DIR / "backups"
REPORTS_DIR = DATA_DIR / "reports"
REVIEW_QUEUE_PATH = DATA_DIR / "review_queue.csv"
RESIDUAL_REVIEW_PATH = DATA_DIR / "residual_review.csv"
HLTB_PENDING_REVIEW_PATH = DATA_DIR / "hltb_pending_review.csv"
UNMATCHED_REPORT_PATH = REPORTS_DIR / "unmatched_igdb.csv"


@dataclass
class Secrets:
    igdb_client_id: str | None = None
    igdb_client_secret: str | None = None
    steam_api_key: str | None = None


@dataclass
class Config:
    raw: dict = field(default_factory=dict)
    secrets: Secrets = field(default_factory=Secrets)

    def __getitem__(self, key: str):
        return self.raw[key]

    def get(self, *path, default=None):
        node = self.raw
        for key in path:
            if not isinstance(node, dict) or key not in node:
                return default
            node = node[key]
        return node

    @property
    def edition_suffixes(self) -> list[str]:
        return self.get("editions", "suffixes", default=[])


def load_config(config_path: Path = CONFIG_PATH, env_path: Path = ENV_PATH) -> Config:
    with open(config_path, "rb") as f:
        raw = tomllib.load(f)

    env = dotenv_values(env_path) if env_path.exists() else {}
    secrets = Secrets(
        igdb_client_id=env.get("IGDB_CLIENT_ID") or None,
        igdb_client_secret=env.get("IGDB_CLIENT_SECRET") or None,
        steam_api_key=env.get("STEAM_API_KEY") or None,
    )
    return Config(raw=raw, secrets=secrets)
