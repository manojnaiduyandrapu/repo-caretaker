"""Postgres connection and migrations."""

from importlib.resources import files

import psycopg
from psycopg.rows import dict_row

type Conn = psycopg.Connection[dict]


def connect(url: str) -> Conn:
    # autocommit: every multi-statement change opens an explicit conn.transaction().
    return psycopg.connect(url, autocommit=True, row_factory=dict_row)


def migrate(conn: Conn) -> None:
    with conn.transaction():
        # Several processes start together, so only one may migrate at a time.
        conn.execute("select pg_advisory_xact_lock(72071)")
        conn.execute("create table if not exists migrations (name text primary key)")
        done = {r["name"] for r in conn.execute("select name from migrations")}
        folder = files("repo_caretaker") / "migrations"
        for f in sorted(folder.iterdir(), key=lambda p: p.name):
            if f.name.endswith(".sql") and f.name not in done:
                conn.execute(f.read_text())
                conn.execute("insert into migrations values (%s)", (f.name,))
