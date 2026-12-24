"""Takes one event at a time from the inbox, decides, and saves the result.

An event is handled in three committed stages: claim it, save the model's answer, then apply
every effect and mark it done in a single transaction. A crash between stages loses nothing.
"""

import logging
import uuid
from dataclasses import dataclass

from psycopg.types.json import Jsonb

from . import reports, spending, telemetry, timers
from .clock import Clock
from .config import Settings
from .crash import crash_point
from .db import Conn
from .triage import Decision, Model, build_prompt, worst_case_cost

log = logging.getLogger(__name__)
VERDICTS = {"sending": "approved", "rejected": "rejected"}


class LostLease(Exception):
    """Another worker took this event over, so this one must not save anything."""


class ModelFailed(Exception):
    pass


@dataclass(frozen=True)
class Outcome:
    name: str
    reason: str


def run_once(conn: Conn, settings: Settings, model: Model) -> bool:
    """Handles one event. Returns False if there was nothing to do."""
    event = _claim(conn, settings)
    if event is None:
        return False
    crash_point("after_claim")
    with telemetry.wake_up(
        conn,
        event["subject"],
        event["kind"],
        happened_at=event["happened_at"],
        attempt=event["attempts"],
    ) as span:
        try:
            outcome = _handle(conn, settings, model, event)
            telemetry.outcome(span, outcome.name, outcome.reason)
            span.set_attribute("wakelog.waiting_for", _waiting_for(conn, event["subject"]))
            if outcome.name in VERDICTS:
                span.set_attribute("wakelog.verdict", VERDICTS[outcome.name])
            log.info("%s %s -> %s", event["subject"], event["kind"], outcome.name)
        except LostLease:
            telemetry.outcome(span, "lost_lease", "Another worker took this event over.")
            log.warning("%s: another worker took over event %s", event["subject"], event["id"])
        except Exception as e:
            telemetry.failed(span, e)
            log.exception("%s: event %s failed", event["subject"], event["id"])
            _record_failure(conn, settings, event, e)
    return True


def _waiting_for(conn: Conn, subject: str) -> str:
    draft = conn.execute(
        """select 1 from approvals a join work_items w on w.id = a.work_item_id
           where a.status = 'pending' and w.repo || '#' || w.issue_number = %s""",
        (subject,),
    ).fetchone()
    return "approval" if draft else "nothing"


def _claim(conn: Conn, settings: Settings) -> dict | None:
    # Workers that keep dying on the same event would otherwise retry it forever.
    conn.execute(
        """update inbox set status = 'dead', last_error = coalesce(last_error, 'worker died')
           where status = 'pending' and attempts >= %s
             and (lease_until is null or lease_until < now())""",
        (settings.max_attempts,),
    )
    # Events about the same issue run strictly in order. Different issues run in parallel.
    return conn.execute(
        """update inbox set attempts = attempts + 1, lease_token = %s,
                  lease_until = now() + make_interval(secs => %s)
           where id = (
               select i.id from inbox i
               where i.status = 'pending' and i.retry_at <= now()
                 and (i.lease_until is null or i.lease_until < now())
                 and not exists (select 1 from inbox earlier
                                 where earlier.subject = i.subject
                                   and earlier.status = 'pending' and earlier.id < i.id)
               order by i.id limit 1 for update skip locked)
           returning *""",
        (uuid.uuid4(), settings.lease_seconds),
    ).fetchone()


def _record_failure(conn: Conn, settings: Settings, event: dict, error: Exception) -> None:
    conn.execute(
        """update inbox set lease_token = null, lease_until = null, last_error = %s,
                  retry_at = now() + make_interval(secs => %s),
                  status = case when attempts >= %s then 'dead' else 'pending' end
           where id = %s and lease_token = %s""",
        (
            f"{type(error).__name__}: {error}"[:500],
            min(300, 2 ** event["attempts"]),
            settings.max_attempts,
            event["id"],
            event["lease_token"],
        ),
    )


def _handle(conn: Conn, settings: Settings, model: Model, event: dict) -> Outcome:
    decision = None
    over_budget = False
    if event["kind"] in ("issue_opened", "issue_comment"):
        item = _ensure_work_item(conn, event)
        if not event["payload"].get("from_maintainer"):
            decision = _ask_model(conn, settings, model, event, item)
            over_budget = decision is None
    crash_point("after_model")

    with conn.transaction():
        owned = conn.execute(
            """select 1 from inbox where id = %s and lease_token = %s and status = 'pending'
               for update""",
            (event["id"], event["lease_token"]),
        ).fetchone()
        if not owned:
            raise LostLease
        outcome = _apply(conn, settings, event, decision, over_budget)
        conn.execute(
            """update inbox set status = 'done', outcome = %s, reason = %s,
                      lease_token = null, lease_until = null where id = %s""",
            (outcome.name, outcome.reason, event["id"]),
        )
        crash_point("before_commit")
    return outcome


def _ensure_work_item(conn: Conn, event: dict) -> dict:
    p = event["payload"]
    conn.execute(
        """insert into work_items (repo, issue_number, title, body, reporter, last_activity_at)
           values (%s, %s, %s, %s, %s, %s) on conflict (repo, issue_number) do nothing""",
        (event["repo"], p["number"], p["title"], p["body"], p["reporter"], event["happened_at"]),
    )
    return _work_item(conn, event)


def _work_item(conn: Conn, event: dict) -> dict | None:
    return conn.execute(
        "select * from work_items where repo = %s and issue_number = %s",
        (event["repo"], event["payload"]["number"]),
    ).fetchone()


def _ask_model(
    conn: Conn, settings: Settings, model: Model, event: dict, item: dict
) -> Decision | None:
    """Returns None if the call could take this issue over its spending cap."""
    key = f"{event['id']}:triage"
    saved = spending.saved(conn, key)
    if saved:
        return Decision.model_validate(saved)

    known = conn.execute(
        """select issue_number as number, title, state from work_items
           where repo = %s and issue_number <> %s order by last_activity_at desc limit 50""",
        (event["repo"], item["issue_number"]),
    ).fetchall()
    prompt = build_prompt(item, event, known)
    if not spending.fits(conn, settings, item["id"], worst_case_cost(settings, prompt)):
        return None

    with telemetry.model_call(settings.model) as span:
        answer = model.triage(event["dedupe_key"], prompt)
        span.set_attribute("wakelog.cost_usd", float(answer.cost_usd))
    spending.record(
        conn,
        key=key,
        attempt=event["attempts"],
        inbox_id=event["id"],
        work_item_id=item["id"],
        answer=answer.decision.model_dump() if answer.decision else None,
        error=answer.error,
        cost_usd=answer.cost_usd,
    )
    if answer.decision is None:
        raise ModelFailed(answer.error)
    return answer.decision


def _apply(
    conn: Conn,
    settings: Settings,
    event: dict,
    decision: Decision | None,
    over_budget: bool,
) -> Outcome:
    match event["kind"]:
        case "issue_opened" | "issue_comment":
            return _on_issue_activity(conn, settings, event, decision, over_budget)
        case "issue_closed":
            return _on_issue_closed(conn, event)
        case "approval_decided":
            return _on_approval(conn, event)
        case "follow_up":
            return _on_follow_up(conn, event)
        case "investigation_finished":
            return _on_investigation_finished(conn, settings, event)
        case "ci_finished":
            return _on_ci_finished(conn, settings, event)
        case "weekly_summary":
            return _on_weekly_summary(conn, settings, event)
    raise ValueError(f"unknown event kind {event['kind']}")


def _drop_plans(conn: Conn, item_id: int, *, keep_findings: bool = False) -> None:
    """New activity makes older drafts and reminders out of date.

    A finding still holds after a "thanks", so keep_findings spares investigations and reports.
    """
    spared = "report" if keep_findings else ""
    conn.execute(
        """update approvals set status = 'superseded'
           where work_item_id = %s and status = 'pending' and purpose <> %s""",
        (item_id, spared),
    )
    conn.execute(
        "update timers set status = 'cancelled' where work_item_id = %s and status = 'waiting'",
        (item_id,),
    )
    # attempts > 0 means it may already be on GitHub, so it is left to finish.
    conn.execute(
        """update outbox set status = 'cancelled'
           where work_item_id = %s and status = 'pending' and attempts = 0 and purpose <> %s""",
        (item_id, spared),
    )
    if not keep_findings:
        conn.execute(
            """update investigations set status = 'cancelled'
               where work_item_id = %s and status in ('pending', 'finished')""",
            (item_id,),
        )


def _set_state(conn: Conn, item_id: int, state: str) -> None:
    conn.execute("update work_items set state = %s where id = %s", (state, item_id))


def _on_issue_activity(
    conn: Conn, settings: Settings, event: dict, d: Decision | None, over_budget: bool
) -> Outcome:
    item = _work_item(conn, event)
    p = event["payload"]
    conn.execute(
        "update work_items set last_activity_at = %s where id = %s",
        (event["happened_at"], item["id"]),
    )
    if event["kind"] == "issue_comment":
        conn.execute(
            "update work_items set thread = thread || %s where id = %s",
            (Jsonb([{"author": p["author"], "text": p["comment"]}]), item["id"]),
        )
        if p["from_maintainer"]:
            _drop_plans(conn, item["id"])
            _set_state(conn, item["id"], "quiet")
            return Outcome("stayed_quiet", "The maintainer is handling this thread.")

    if over_budget:
        first_time = item["state"] != "over_budget"
        _drop_plans(conn, item["id"])
        _set_state(conn, item["id"], "over_budget")
        if first_time:
            _note(
                conn,
                settings,
                event,
                f"I stopped working on #{item['issue_number']}: another model call could pass its "
                f"${settings.max_usd_per_issue} limit.",
            )
        return Outcome("over_budget", "The next model call could pass the spending cap.")

    # The model's word is checked against what is actually in the database.
    duplicate = d.duplicate_of
    if duplicate is not None:
        exists = conn.execute(
            """select 1 from work_items
               where repo = %s and issue_number = %s and issue_number <> %s""",
            (event["repo"], duplicate, item["issue_number"]),
        ).fetchone()
        duplicate = duplicate if exists else None
    conn.execute(
        "update work_items set type = %s, priority = %s, duplicate_of = %s where id = %s",
        (d.type, d.priority, duplicate, item["id"]),
    )

    if d.action == "stay_quiet" and p.get("author") not in (None, item["reporter"]):
        # A bystander's "+1" must not cancel a question, a reminder or an investigation.
        return Outcome("stayed_quiet", d.reason)

    finding = conn.execute(
        """select 1 from approvals
           where work_item_id = %s and status = 'pending' and purpose = 'report'""",
        (item["id"],),
    ).fetchone()
    _drop_plans(conn, item["id"], keep_findings=d.action == "stay_quiet")
    conn.execute("update work_items set nudges = 0 where id = %s", (item["id"],))
    if d.action in ("ask_reporter", "reply") and d.reply and d.reply.strip():
        purpose = "question" if d.action == "ask_reporter" else "reply"
        _ask_approval(conn, event, item["id"], purpose, d.reply.strip(), d.reason)
        return Outcome("asked_approval", d.reason)
    if d.action == "investigate":
        conn.execute(
            "insert into investigations (inbox_id, work_item_id) values (%s, %s)",
            (event["id"], item["id"]),
        )
        _set_state(conn, item["id"], "needs_investigation")
        return Outcome("queued_investigation", d.reason)
    if not finding and item["state"] not in ("needs_investigation", "reproduced", "closed"):
        _set_state(conn, item["id"], "quiet")
    return Outcome("stayed_quiet", d.reason)


def _ask_approval(
    conn: Conn, event: dict, item_id: int, purpose: str, draft: str, reason: str
) -> None:
    conn.execute(
        """insert into approvals (inbox_id, work_item_id, purpose, draft, reason, created_at)
           values (%s, %s, %s, %s, %s, %s)""",
        (event["id"], item_id, purpose, draft, reason, event["happened_at"]),
    )
    _set_state(conn, item_id, "awaiting_approval")


def _on_issue_closed(conn: Conn, event: dict) -> Outcome:
    item = _work_item(conn, event)
    if item:
        _drop_plans(conn, item["id"])
        _set_state(conn, item["id"], "closed")
    return Outcome("closed", "The issue was closed.")


def _on_approval(conn: Conn, event: dict) -> Outcome:
    p = event["payload"]
    approval = conn.execute(
        """select a.*, w.repo, w.issue_number from approvals a
           join work_items w on w.id = a.work_item_id where a.id = %s for update of a""",
        (p["approval_id"],),
    ).fetchone()
    if approval["status"] != "pending":
        return Outcome("out_of_date", "The thread moved on before the draft was approved.")
    status = "approved" if p["approve"] else "rejected"
    conn.execute("update approvals set status = %s where id = %s", (status, approval["id"]))
    found = p["approve"] and approval["purpose"] == "report"
    _set_state(conn, approval["work_item_id"], "reproduced" if found else "quiet")
    if not p["approve"]:
        return Outcome("rejected", "The maintainer rejected the draft.")
    conn.execute(
        """insert into outbox (key, repo, issue_number, work_item_id, purpose, body, created_at)
           values (%s, %s, %s, %s, %s, %s, %s)""",
        (
            f"approval:{approval['id']}",
            approval["repo"],
            approval["issue_number"],
            approval["work_item_id"],
            approval["purpose"],
            p.get("edited") or approval["draft"],
            event["happened_at"],
        ),
    )
    return Outcome("sending", "The maintainer approved the draft.")


def _on_follow_up(conn: Conn, event: dict) -> Outcome:
    item = conn.execute(
        "select * from work_items where id = %s", (event["payload"]["work_item_id"],)
    ).fetchone()
    if item["state"] != "awaiting_reporter":
        return Outcome("stayed_quiet", "Nobody is waiting for the reporter any more.")
    if item["nudges"] >= 1:
        _set_state(conn, item["id"], "stale")
        return Outcome("marked_stale", "One reminder is enough.")
    draft = (
        f"Hi @{item['reporter']}, just checking in: could you share the details asked for above? "
        "Without them it's hard to look into this further."
    )
    _ask_approval(conn, event, item["id"], "nudge", draft, "The reporter hasn't replied.")
    return Outcome("asked_approval", "The reporter hasn't replied.")


def _on_investigation_finished(conn: Conn, settings: Settings, event: dict) -> Outcome:
    found = conn.execute(
        """update investigations set status = 'reported'
           where id = %s and status = 'finished' returning result, work_item_id""",
        (event["payload"]["investigation_id"],),
    ).fetchone()
    if not found:
        return Outcome("out_of_date", "The thread moved on before the investigation ended.")
    result, item_id = found["result"], found["work_item_id"]
    if result["outcome"] == "reproduced":
        reason = "A test fails because of this. Check that it fails for the right reason."
        _ask_approval(conn, event, item_id, "report", reports.comment(result), reason)
        return Outcome("asked_approval", reason)
    if result["outcome"] == "not_reproduced" and result["summary"]:
        reason = "The bug could not be reproduced from the report."
        _ask_approval(conn, event, item_id, "question", result["summary"], reason)
        return Outcome("asked_approval", reason)
    _set_state(conn, item_id, "quiet")
    reason = f"The investigation gave up: {result['summary']}."
    noted = _note(conn, settings, event, f"{event['subject'].split('/')[-1]}: {reason}")
    # The reason can hold an error message that quotes the issue. This one ends up in a trace.
    return Outcome("told_maintainer" if noted else "stayed_quiet", "The investigation gave up.")


def _on_ci_finished(conn: Conn, settings: Settings, event: dict) -> Outcome:
    p = event["payload"]
    key = f"ci_failures:{p['workflow']}"
    row = conn.execute(
        "select value from memory where repo = %s and key = %s", (event["repo"], key)
    ).fetchone()
    failures = 0 if p["conclusion"] == "success" else (row["value"] if row else 0) + 1
    _remember(conn, event["repo"], key, failures)
    if failures == 0:
        return Outcome("stayed_quiet", "CI passed.")
    if failures == 1:
        return Outcome("stayed_quiet", "One failure may be a flake.")
    if failures > 2:
        return Outcome("stayed_quiet", "The maintainer already knows CI is failing.")
    sent = _note(conn, settings, event, f"`{p['workflow']}` failed twice in a row: {p['url']}")
    if not sent:
        return Outcome("stayed_quiet", "No control issue is set, so there is nowhere to say it.")
    return Outcome("told_maintainer", "Two failures in a row is not a flake.")


def _on_weekly_summary(conn: Conn, settings: Settings, event: dict) -> Outcome:
    since = conn.execute(
        """select max(happened_at) as t from inbox
           where repo = %s and kind = 'weekly_summary' and status = 'done'""",
        (event["repo"],),
    ).fetchone()["t"]
    items = conn.execute(
        """select issue_number, title, state from work_items
           where repo = %s and (%s::timestamptz is null or last_activity_at > %s)
           order by issue_number""",
        (event["repo"], since, since),
    ).fetchall()
    if not items:
        return Outcome("stayed_quiet", "Nothing changed since the last summary.")
    # Nobody approves this note, so titles go in code spans: a stranger's "@someone" pings no one.
    lines = [
        f"- #{i['issue_number']} `{' '.join(i['title'].replace('`', "'").split())}` "
        f"({i['state'].replace('_', ' ')})"
        for i in items
    ]
    if not _note(conn, settings, event, "**This week**\n\n" + "\n".join(lines)):
        return Outcome("stayed_quiet", "No control issue is set, so there is nowhere to say it.")
    return Outcome("told_maintainer", f"{len(items)} issues had activity.")


def _note(conn: Conn, settings: Settings, event: dict, body: str) -> bool:
    """Notes go to the owner's own control issue, so they need no approval."""
    if not settings.control_issue:
        return False
    conn.execute(
        """insert into outbox (key, repo, issue_number, purpose, body, created_at)
           values (%s, %s, %s, 'note', %s, %s)""",
        (f"note:{event['id']}", event["repo"], settings.control_issue, body, event["happened_at"]),
    )
    return True


def _remember(conn: Conn, repo: str, key: str, value: object) -> None:
    conn.execute(
        """insert into memory values (%s, %s, %s)
           on conflict (repo, key) do update set value = excluded.value""",
        (repo, key, Jsonb(value)),
    )


def tick(conn: Conn, settings: Settings, clock: Clock, model: Model) -> bool:
    """One pass of the worker loop: due timers first, then one event."""
    fired = timers.fire_due(conn, clock.now())
    return run_once(conn, settings, model) or fired > 0
