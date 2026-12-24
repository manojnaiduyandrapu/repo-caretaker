"""Posts approved comments. This is the only code that holds the GitHub write token.

GitHub has no idempotency key for comments. Each one carries a hidden marker instead, and any
retry looks for that marker before posting again.
"""

import logging
import uuid

from . import telemetry, timers
from .clock import Clock
from .config import Settings
from .crash import crash_point
from .db import Conn
from .github import GitHub, PermanentError
from .ingest import MARKER

log = logging.getLogger(__name__)


def send_once(conn: Conn, settings: Settings, clock: Clock, github: GitHub) -> bool:
    """Sends one comment. Returns False if there was nothing to send."""
    row = conn.execute(
        """update outbox set attempts = attempts + 1, lease_token = %s,
                  lease_until = now() + make_interval(secs => %s)
           where id = (select id from outbox
                       where status = 'pending' and retry_at <= now()
                         and (lease_until is null or lease_until < now())
                       order by id limit 1 for update skip locked)
           returning *""",
        (uuid.uuid4(), settings.lease_seconds),
    ).fetchone()
    if row is None:
        return False

    marker = f"{MARKER}{row['marker']} -->"
    subject = f"{row['repo']}#{row['issue_number']}"
    with telemetry.wake_up(
        conn,
        subject,
        "send_comment",
        happened_at=row["created_at"],
        attempt=row["attempts"],
    ) as span:
        try:
            if row["repo"] not in settings.allowed_repos:
                raise PermanentError("repo is not on the allow list")
            comment_id = None
            if row["attempts"] > 1:  # an earlier attempt may have got through
                comment_id = github.find_comment(
                    row["repo"], row["issue_number"], marker, row["created_at"]
                )
            if comment_id is None:
                body = f"{row['body']}\n\n{marker}"
                comment_id = github.post_comment(row["repo"], row["issue_number"], body)
            crash_point("after_post")
            _mark_sent(conn, settings, clock, row, comment_id)
            telemetry.outcome(span, "sent", f"The {row['purpose']} is on GitHub.")
        except Exception as e:
            telemetry.failed(span, e)
            log.exception("comment %s failed", row["id"])
            dead = isinstance(e, PermanentError) or row["attempts"] >= settings.max_attempts
            conn.execute(
                """update outbox set lease_token = null, lease_until = null, last_error = %s,
                          retry_at = now() + make_interval(secs => %s), status = %s
                   where id = %s and lease_token = %s""",
                (
                    f"{type(e).__name__}: {e}"[:500],
                    min(300, 2 ** row["attempts"]),
                    "dead" if dead else "pending",
                    row["id"],
                    row["lease_token"],
                ),
            )
    return True


def _mark_sent(conn: Conn, settings: Settings, clock: Clock, row: dict, comment_id: str) -> None:
    with conn.transaction():
        updated = conn.execute(
            """update outbox set status = 'sent', comment_id = %s, lease_token = null,
                      lease_until = null where id = %s and lease_token = %s returning id""",
            (comment_id, row["id"], row["lease_token"]),
        ).fetchone()
        if not updated or row["purpose"] not in ("question", "nudge"):
            return
        # Wait for the reporter, unless they (or the maintainer) wrote something meanwhile.
        waiting = conn.execute(
            """update work_items set state = 'awaiting_reporter', nudges = nudges + %s
               where id = %s and last_activity_at <= %s and state <> 'closed' returning id""",
            (int(row["purpose"] == "nudge"), row["work_item_id"], row["created_at"]),
        ).fetchone()
        if waiting:
            timers.add(
                conn,
                key=f"follow_up:{row['id']}",
                repo=row["repo"],
                kind="follow_up",
                due_at=clock.now() + settings.follow_up_after,
                work_item_id=row["work_item_id"],
            )
