"""Model calls and what they cost. After a crash, a saved answer is reused, not bought again."""

from decimal import Decimal

from psycopg.types.json import Jsonb

from .config import Settings
from .db import Conn


def saved(conn: Conn, key: str) -> dict | None:
    row = conn.execute("select answer from model_calls where key = %s", (key,)).fetchone()
    return row and row["answer"]


def record(
    conn: Conn,
    *,
    key: str,
    attempt: int,
    inbox_id: int,
    work_item_id: int,
    answer: dict | None,
    error: str | None,
    cost_usd: Decimal,
) -> None:
    with conn.transaction():
        # A failed answer is stored under its own key: it was paid for, but must not be reused.
        conn.execute(
            """insert into model_calls (key, inbox_id, answer, error, cost_usd)
               values (%s, %s, %s, %s, %s) on conflict (key) do nothing""",
            (
                key if answer is not None else f"{key}:failed:{attempt}",
                inbox_id,
                Jsonb(answer) if answer is not None else None,
                error,
                cost_usd,
            ),
        )
        conn.execute(
            "update work_items set spent_usd = spent_usd + %s where id = %s",
            (cost_usd, work_item_id),
        )


def fits(conn: Conn, settings: Settings, work_item_id: int, worst_case: Decimal) -> bool:
    spent = conn.execute(
        "select spent_usd from work_items where id = %s", (work_item_id,)
    ).fetchone()["spent_usd"]
    return spent + worst_case <= settings.max_usd_per_issue
