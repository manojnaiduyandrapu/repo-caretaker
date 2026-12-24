"""Durable timers. A due timer becomes an inbox event, so it is handled like any other."""

from datetime import datetime, timedelta

from . import ingest
from .db import Conn

SUMMARY_WEEKDAY = 4  # Friday
SUMMARY_HOUR = 15  # UTC


def add(
    conn: Conn, *, key: str, repo: str, kind: str, due_at: datetime, work_item_id: int | None = None
) -> None:
    conn.execute(
        """insert into timers (key, repo, kind, due_at, work_item_id) values (%s, %s, %s, %s, %s)
           on conflict (key) do nothing""",
        (key, repo, kind, due_at, work_item_id),
    )


def next_summary(after: datetime) -> datetime:
    day = after.replace(hour=SUMMARY_HOUR, minute=0, second=0, microsecond=0)
    day += timedelta(days=(SUMMARY_WEEKDAY - day.weekday()) % 7)
    return day if day > after else day + timedelta(days=7)


def schedule_summary(conn: Conn, repo: str, after: datetime) -> None:
    """Makes sure exactly one summary is waiting for this repo."""
    waiting = conn.execute(
        """select 1 from timers
           where repo = %s and kind = 'weekly_summary' and status = 'waiting'""",
        (repo,),
    ).fetchone()
    if not waiting:
        due = next_summary(after)
        add(conn, key=f"summary:{repo}:{due:%F}", repo=repo, kind="weekly_summary", due_at=due)


def fire_due(conn: Conn, now: datetime) -> int:
    # Marking the timer and adding the event commit together, so it fires once or not yet.
    with conn.transaction():
        due = conn.execute(
            """select t.*, w.issue_number from timers t left join work_items w
                 on w.id = t.work_item_id
               where t.status = 'waiting' and t.due_at <= %s
               order by t.due_at, t.id for update of t skip locked""",
            (now,),
        ).fetchall()
        for t in due:
            conn.execute("update timers set status = 'fired' where id = %s", (t["id"],))
            subject = f"{t['repo']}#{t['issue_number']}" if t["work_item_id"] else t["repo"]
            ingest.add_event(
                conn,
                key=f"timer:{t['id']}",
                repo=t["repo"],
                subject=subject,
                kind=t["kind"],
                payload={"work_item_id": t["work_item_id"]},
                now=now,
            )
            if t["kind"] == "weekly_summary":
                schedule_summary(conn, t["repo"], now)
    return len(due)
