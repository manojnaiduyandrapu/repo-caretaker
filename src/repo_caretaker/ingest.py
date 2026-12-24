"""Turns a GitHub webhook into an inbox row. Nothing is acted on here."""

import hashlib
import hmac
import json
from datetime import datetime

import psycopg
from psycopg.types.json import Jsonb

from .config import Settings
from .db import Conn

MARKER = "<!-- repo-caretaker:"


class BadSignature(Exception):
    pass


class BadPayload(Exception):
    pass


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def add_event(
    conn: Conn, *, key: str, repo: str, subject: str, kind: str, payload: dict, now: datetime
) -> bool:
    """Returns False if this event was already in the inbox."""
    row = conn.execute(
        """insert into inbox (dedupe_key, repo, subject, kind, payload, happened_at)
           values (%s, %s, %s, %s, %s, %s) on conflict (dedupe_key) do nothing returning id""",
        (key, repo, subject, kind, Jsonb(payload), now),
    ).fetchone()
    return row is not None


def receive(
    conn: Conn,
    settings: Settings,
    now: datetime,
    *,
    delivery: str,
    event: str,
    signature: str,
    body: bytes,
) -> str:
    """Returns 'queued', 'duplicate' or 'ignored'."""
    # compare bytes: compare_digest refuses non-ASCII strings, and the header is untrusted
    expected = sign(settings.webhook_secret, body).encode()
    if not settings.webhook_secret or not hmac.compare_digest(expected, signature.encode()):
        raise BadSignature
    try:
        data = json.loads(body)
        parsed = _parse(event, data, settings)
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise BadPayload(f"unexpected {event} payload") from e
    if parsed is None:
        return "ignored"
    if not delivery:
        raise BadPayload("missing delivery id")
    repo, subject, kind, payload = parsed
    try:
        added = add_event(
            conn,
            key=f"github:{delivery}",
            repo=repo,
            subject=subject,
            kind=kind,
            payload=payload,
            now=now,
        )
    except psycopg.DataError as e:  # for example a null character, which Postgres can't store
        raise BadPayload("payload can't be stored") from e
    return "queued" if added else "duplicate"


def _parse(event: str, data: dict, settings: Settings) -> tuple[str, str, str, dict] | None:
    """Keeps only the events and fields the agent uses. None means there is nothing to do."""
    if event not in ("issues", "issue_comment", "workflow_run"):
        return None
    repo = data["repository"]["full_name"].lower()
    if repo not in settings.allowed_repos:
        return None

    if event == "workflow_run":
        run = data["workflow_run"]
        if data["action"] != "completed" or run["conclusion"] not in ("success", "failure"):
            return None
        if run["head_branch"] != data["repository"]["default_branch"]:
            return None
        return (
            repo,
            repo,
            "ci_finished",
            {"workflow": run["name"], "conclusion": run["conclusion"], "url": run["html_url"]},
        )

    issue = data["issue"]
    # Pull request comments also arrive as issue_comment. The control issue is our own channel.
    if "pull_request" in issue or issue["number"] == settings.control_issue:
        return None
    payload = {
        "number": issue["number"],
        "title": issue["title"],
        "body": issue["body"] or "",
        "reporter": issue["user"]["login"],
    }
    if event == "issues" and data["action"] in ("opened", "closed"):
        kind = f"issue_{data['action']}"
    elif event == "issue_comment" and data["action"] == "created":
        comment = data["comment"]
        # Our own comments come back as webhooks. Answering them would loop forever.
        if comment["user"]["type"] == "Bot" or MARKER in comment["body"]:
            return None
        kind = "issue_comment"
        payload |= {
            "comment": comment["body"],
            "author": comment["user"]["login"],
            "from_maintainer": comment["author_association"] in ("OWNER", "MEMBER", "COLLABORATOR"),
        }
    else:
        return None
    return repo, f"{repo}#{issue['number']}", kind, payload
