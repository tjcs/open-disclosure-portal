"""Database connection and transaction utilities."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row

from odp.config import get_settings


def get_admin_connection(
    database_url: str | None = None,
    *,
    autocommit: bool = False,
    row_factory: Any = dict_row,
) -> psycopg.Connection[Any]:
    """Open an admin Postgres connection (used for ingestion, lineage, suppression, detectors)."""
    url = database_url or get_settings().database_admin_url
    return psycopg.connect(
        url,
        autocommit=autocommit,
        row_factory=row_factory,
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=5,
    )


def get_portal_connection(
    database_url: str | None = None,
    *,
    row_factory: Any = dict_row,
) -> psycopg.Connection[Any]:
    """Open a least-privilege odp_portal_ro connection (serving views and watchlist only)."""
    url = database_url or get_settings().database_portal_url
    return psycopg.connect(
        url,
        autocommit=True,
        row_factory=row_factory,
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=5,
    )


@contextmanager
def admin_transaction(
    database_url: str | None = None,
    *,
    row_factory: Any = dict_row,
) -> Iterator[psycopg.Connection[Any]]:
    """Context manager yielding an admin connection inside an atomic transaction."""
    with get_admin_connection(database_url, autocommit=False, row_factory=row_factory) as conn:
        try:
            yield conn
            conn.commit()
        except Exception:
            if not conn.closed:
                conn.rollback()
            raise
