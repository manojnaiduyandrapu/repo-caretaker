import json
import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from repo_caretaker import ingest
from repo_caretaker.clock import ReplayClock
from repo_caretaker.config import Settings
from repo_caretaker.db import connect, migrate
from repo_caretaker.triage import Answer, Decision

REPO = "me/lib"
BASE = Settings()


class StubModel:
    """Gives the same answer every time and counts the calls."""

    def __init__(self, **changes):
        self.calls = 0
        self.prompts = []
        self.answer = Answer(decision(**changes), BASE.input_usd_per_mtok / 1000)

    def triage(self, event_key, prompt):
        self.calls += 1
        self.prompts.append(prompt)
        return self.answer


def decision(**changes) -> Decision:
    fields = {
        "type": "bug",
        "priority": "normal",
        "duplicate_of": None,
        "action": "ask_reporter",
        "reply": "Which version?",
        "reason": "No version given.",
    }
    return Decision(**fields | changes)


@pytest.fixture
def settings():
    admin_url = os.environ.get("TEST_DATABASE_URL", BASE.database_url)
    name = f"test_{uuid.uuid4().hex[:12]}"
    with connect(admin_url) as admin:
        admin.execute(sql.SQL("create database {}").format(sql.Identifier(name)))
        yield replace(
            BASE,
            database_url=make_conninfo(admin_url, dbname=name),
            webhook_secret="s3cret",
            admin_token="admin",
            allowed_repos=frozenset({REPO}),
            control_issue=1,
        )
        admin.execute(sql.SQL("drop database {} with (force)").format(sql.Identifier(name)))


@pytest.fixture
def conn(settings):
    with connect(settings.database_url) as c:
        migrate(c)
        yield c


@pytest.fixture
def clock():
    return ReplayClock(datetime(2026, 1, 5, 9, tzinfo=UTC))


def issue_payload(number=5, body="It fails", **extra) -> dict:
    return {
        "action": "opened",
        "repository": {"full_name": REPO, "default_branch": "main"},
        "issue": {"number": number, "title": "Broken", "body": body, "user": {"login": "ana"}},
    } | extra


def comment_payload(text, author="ana", association="NONE", user_type="User", number=5) -> dict:
    return issue_payload(number) | {
        "action": "created",
        "comment": {
            "body": text,
            "user": {"login": author, "type": user_type},
            "author_association": association,
        },
    }


@pytest.fixture
def send(conn, settings, clock):
    """Delivers a signed webhook."""

    def _send(payload, event="issues", delivery=None, signature=None):
        body = json.dumps(payload).encode()
        return ingest.receive(
            conn,
            settings,
            clock.now(),
            delivery=delivery or str(uuid.uuid4()),
            event=event,
            signature=signature or ingest.sign(settings.webhook_secret, body),
            body=body,
        )

    return _send
