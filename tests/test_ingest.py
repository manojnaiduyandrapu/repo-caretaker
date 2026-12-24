import json

import pytest
from conftest import StubModel, comment_payload, issue_payload
from fastapi.testclient import TestClient

from repo_caretaker import ingest, worker
from repo_caretaker.api import create_app


def count(conn, table="inbox"):
    return conn.execute(f"select count(*) as n from {table}").fetchone()["n"]


def test_repeated_delivery_is_handled_once(conn, settings, clock, send):
    assert send(issue_payload(), delivery="a") == "queued"
    assert send(issue_payload(), delivery="a") == "duplicate"
    model = StubModel()
    while worker.tick(conn, settings, clock, model):
        pass
    assert (count(conn), model.calls, count(conn, "approvals")) == (1, 1, 1)


@pytest.mark.parametrize("signature", ["sha256=bad", "é"])
def test_bad_signature_stores_nothing(conn, send, signature):
    with pytest.raises(ingest.BadSignature):
        send(issue_payload(), signature=signature)
    assert count(conn) == 0


def test_text_postgres_cannot_store_is_rejected(conn, send):
    with pytest.raises(ingest.BadPayload):
        send(issue_payload(body="a\x00b"))
    assert count(conn) == 0


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        ("issues", issue_payload(repository={"full_name": "else/where"})),
        ("issues", issue_payload(number=1)),  # the control issue
        ("issue_comment", comment_payload("hi", user_type="Bot")),
        ("issue_comment", comment_payload(f"ours {ingest.MARKER}x -->")),
        ("star", issue_payload()),
    ],
)
def test_events_that_must_not_wake_the_agent(conn, send, event, payload):
    assert send(payload, event=event) == "ignored"
    assert count(conn) == 0


def test_http_api(conn, settings):
    body = json.dumps(issue_payload()).encode()
    headers = {
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": "a",
        "X-Hub-Signature-256": ingest.sign(settings.webhook_secret, body),
    }
    client = TestClient(create_app(settings))
    ok = client.post("/webhooks/github", content=body, headers=headers)
    assert (ok.status_code, ok.json()) == (202, {"status": "queued"})
    bad = client.post("/webhooks/github", content=body + b" ", headers=headers)
    assert bad.status_code == 401
    assert client.get("/approvals").status_code == 401
    admin = {"Authorization": f"Bearer {settings.admin_token}"}
    assert client.get("/approvals", headers=admin).json() == []
    missing = client.post("/approvals/99", headers=admin, json={"approve": True})
    assert missing.status_code == 409
