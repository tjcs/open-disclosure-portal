"""Deterministic SQL migration runner and role bootstrap for Open Disclosure Portal."""

from __future__ import annotations

import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from psycopg import sql

DEFAULT_ADMIN_URL = "postgresql://odp_admin:odp_admin_dev@127.0.0.1:55432/open_disclosure_portal"
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def get_admin_url(database_url: str | None = None) -> str:
    if database_url:
        return database_url
    load_dotenv()
    return os.environ.get("DATABASE_ADMIN_URL", DEFAULT_ADMIN_URL)


def ensure_portal_role(conn: psycopg.Connection) -> None:
    portal_password = os.environ.get("ODP_PORTAL_RO_PASSWORD", "odp_portal_ro_dev")
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = 'odp_portal_ro';")
        if cur.fetchone() is None:
            cur.execute(
                sql.SQL("CREATE ROLE odp_portal_ro LOGIN PASSWORD {}").format(
                    sql.Literal(portal_password)
                )
            )
        elif os.environ.get("ODP_PORTAL_RO_PASSWORD"):
            cur.execute(
                sql.SQL("ALTER ROLE odp_portal_ro WITH LOGIN PASSWORD {}").format(
                    sql.Literal(portal_password)
                )
            )
        cur.execute("ALTER ROLE odp_portal_ro SET search_path = public;")


def run_migrations(database_url: str | None = None) -> list[str]:
    """Apply all pending SQL migrations in deterministic filename order."""
    url = get_admin_url(database_url)
    migration_files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    if not migration_files:
        raise RuntimeError(f"No SQL migration files found in {MIGRATIONS_DIR}")

    applied_now: list[str] = []
    with psycopg.connect(url, autocommit=False) as conn:
        ensure_portal_role(conn)
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                  filename   TEXT PRIMARY KEY,
                  applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                """
            )
            cur.execute("SELECT filename FROM schema_migrations;")
            already_applied = {row[0] for row in cur.fetchall()}

            for sql_path in migration_files:
                if sql_path.name in already_applied:
                    continue
                sql_text = sql_path.read_text(encoding="utf-8")
                cur.execute(sql_text)
                cur.execute(
                    "INSERT INTO schema_migrations (filename) VALUES (%s);",
                    (sql_path.name,),
                )
                applied_now.append(sql_path.name)

        conn.commit()

    return applied_now


def main() -> None:
    applied = run_migrations()
    if applied:
        print(f"Applied migrations: {', '.join(applied)}")
    else:
        print("Database schema already up to date.")


if __name__ == "__main__":
    main()
