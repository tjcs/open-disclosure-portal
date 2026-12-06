"""Runtime configuration for Open Disclosure Portal."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_ADMIN_URL = (
    "postgresql://odp_admin:odp_admin_dev@127.0.0.1:55432/open_disclosure_portal"
)
DEFAULT_PORTAL_URL = (
    "postgresql://odp_portal_ro:odp_portal_ro_dev@127.0.0.1:55432/open_disclosure_portal"
)
DEFAULT_USER_AGENT = (
    "OpenDisclosurePortal/3.0 (+https://github.com/open-disclosure-portal; contact=ops@example.org)"
)


@dataclass(frozen=True)
class Settings:
    database_admin_url: str
    database_portal_url: str
    data_dir: Path
    user_agent: str
    pgport: int
    portal_base_url: str

    @classmethod
    def from_env(cls, env_file: str | Path | None = None) -> "Settings":
        load_dotenv(dotenv_path=env_file, override=False)
        return cls(
            database_admin_url=os.environ.get("DATABASE_ADMIN_URL", DEFAULT_ADMIN_URL),
            database_portal_url=os.environ.get("DATABASE_PORTAL_URL", DEFAULT_PORTAL_URL),
            data_dir=Path(os.environ.get("ODP_DATA_DIR", "./data")),
            user_agent=os.environ.get("ODP_USER_AGENT", DEFAULT_USER_AGENT),
            pgport=int(os.environ.get("PGPORT", "55432")),
            portal_base_url=os.environ.get("ODP_PORTAL_BASE_URL", "http://localhost:3000").rstrip("/"),
        )


def get_settings() -> Settings:
    return Settings.from_env()
