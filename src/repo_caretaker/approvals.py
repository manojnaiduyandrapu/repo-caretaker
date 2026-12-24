"""Lists drafts and records the maintainer's decision as an event."""

from datetime import datetime

from . import ingest
from .db import Conn


class NotPending(Exception):
    pass


def pending(conn: Conn) -> list[dict]:
    return conn.execute(
        """select a.id, w.repo, w.issue_number, w.title, a.purpose, a.draft, a.reason
           from approvals a join work_items w on w.id = a.work_item_id
           where a.status = 'pending'
             and not exists (select 1 from inbox where dedupe_key = 'approval:' || a.id)
           order by a.id"""
    ).fetchall()


def decide(
    conn: Conn, approval_id: int, *, approve: bool, now: datetime, edited: str | None = None
) -> None:
    row = conn.execute(
        """select a.status, w.repo, w.issue_number from approvals a
           join work_items w on w.id = a.work_item_id where a.id = %s""",
        (approval_id,),
    ).fetchone()
    if not row or row["status"] != "pending":
        raise NotPending
    added = ingest.add_event(
        conn,
        key=f"approval:{approval_id}",
        repo=row["repo"],
        subject=f"{row['repo']}#{row['issue_number']}",
        kind="approval_decided",
        payload={"approval_id": approval_id, "approve": approve, "edited": edited},
        now=now,
    )
    if not added:  # someone already decided
        raise NotPending
