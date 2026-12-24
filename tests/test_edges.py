"""The pieces that replay swaps out: Claude and GitHub, checked against canned HTTP."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from conftest import BASE, decision

from repo_caretaker import cli, replay, triage
from repo_caretaker.github import PermanentError, RealGitHub

SINCE = datetime(2026, 1, 5, tzinfo=UTC)
ROOT = Path(__file__).parent.parent


def test_first_week_scenario(conn, settings):
    result = replay.run(conn, settings, replay.load(ROOT / "scenarios/first_week.yaml"))
    assert result.problems == []
    assert len(result.rows) == 17


@pytest.mark.parametrize("args", [["status"], ["approvals"], ["approve", "3"]])
def test_commands_work_on_an_empty_database(monkeypatch, settings, args):
    monkeypatch.setenv("DATABASE_URL", settings.database_url)
    monkeypatch.setattr("sys.argv", ["caretaker", *args])
    if args[0] == "approve":
        with pytest.raises(SystemExit, match="already decided"):
            cli.main()
    else:
        cli.main()


def test_find_comment_reads_every_page():
    def respond(request):
        page = int(request.url.params["page"])
        full = [{"id": i, "body": "x"} for i in range(100)]
        return httpx.Response(200, json=full if page == 1 else [{"id": 777, "body": "a MARK b"}])

    github = RealGitHub("t", httpx.MockTransport(respond))
    assert github.find_comment("me/lib", 5, "MARK", SINCE) == "777"


def test_deleted_issue_is_not_retried():
    github = RealGitHub("t", httpx.MockTransport(lambda r: httpx.Response(410)))
    with pytest.raises(PermanentError):
        github.post_comment("me/lib", 5, "hi")


@pytest.mark.parametrize(
    ("stop_reason", "text", "usable"),
    [
        ("end_turn", decision().model_dump_json(), True),
        ("refusal", "", False),
        ("end_turn", '{"type": "bug"}', False),
    ],
)
def test_claude_answers(monkeypatch, stop_reason, text, usable):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    seen = {}

    def create(**request):
        seen.update(request)
        usage = {"input_tokens": 1000, "output_tokens": 100}
        return triage.anthropic.types.Message.model_validate(
            {
                "id": "m",
                "type": "message",
                "role": "assistant",
                "model": "m",
                "content": [{"type": "text", "text": text}],
                "stop_reason": stop_reason,
                "stop_sequence": None,
                "usage": usage,
            }
        )

    model = triage.ClaudeModel(BASE)
    monkeypatch.setattr(model._client.messages, "create", create)
    answer = model.triage("k", "{}")
    assert (answer.decision is not None) == usable
    assert answer.cost_usd == Decimal("0.003")  # paid for either way
    json.dumps(seen["output_config"])
