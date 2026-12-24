"""Plays a scripted scenario through the real code: signed webhooks, inbox, worker, outbox.

Only the edges are replaced: the clock, the model's answers and GitHub itself.
"""

import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

from . import approvals, ingest, investigator, outbox, timers, worker
from .clock import ReplayClock
from .config import Settings
from .db import Conn
from .github import FakeGitHub
from .sandbox import ScriptedSandbox
from .triage import Decision, ScriptedModel

SECRET = "replay-secret"


@dataclass
class Result:
    rows: list[dict] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def replay_settings(base: Settings, scenario: dict) -> Settings:
    return replace(
        base,
        webhook_secret=SECRET,
        allowed_repos=frozenset({scenario["repo"]}),
        control_issue=scenario["control_issue"],
        model="scripted",  # so no trace claims a real model answered
    )


def scripted_model(scenario: dict) -> ScriptedModel:
    return ScriptedModel(
        {
            f"github:{s['id']}": Decision.model_validate(s["model_says"])
            for s in scenario["steps"]
            if "model_says" in s
        }
    )


def run(conn: Conn, base: Settings, scenario: dict, day_seconds: float = 0, show=None) -> Result:
    settings = replay_settings(base, scenario)
    repo = scenario["repo"]
    start = scenario["start"].astimezone(UTC)
    clock = ReplayClock(start, day_seconds)
    model, github = scripted_model(scenario), FakeGitHub(conn)
    investigating = investigator.ScriptedInvestigator(
        {
            f"github:{s['id']}": s["investigator_does"]
            for s in scenario["steps"]
            if "investigator_does" in s
        }
    )
    sandbox = ScriptedSandbox(scenario["sandbox"])
    investigator.setup(conn)
    timers.schedule_summary(conn, repo, start)
    result = Result()
    seen = 0

    def settle() -> None:
        nonlocal seen
        busy = True
        while busy:
            busy = worker.tick(conn, settings, clock, model)
            busy = (
                investigator.run_once(conn, settings, clock, investigating, lambda _: sandbox)
                or busy
            )
            busy = outbox.send_once(conn, settings, clock, github) or busy
        done = conn.execute(
            """select id, happened_at, subject, kind, outcome, reason, status, last_error
               from inbox where id > %s order by id""",
            (seen,),
        ).fetchall()
        for r in done:
            seen = r["id"]
            result.rows.append(r)
            if r["status"] != "done":
                result.problems.append(f"event {r['id']} is {r['status']}: {r['last_error']}")
            if show:
                show(r)

    def advance(until: datetime) -> None:
        """Stops at every timer on the way, so each one fires at its own time."""
        while True:
            due = conn.execute(
                "select min(due_at) as t from timers where status = 'waiting'"
            ).fetchone()["t"]
            if due is None or due > until:
                break
            clock.advance_to(due)
            settle()
        clock.advance_to(until)

    for step in scenario["steps"]:
        hour, minute = map(int, step["time"].split(":"))
        midnight = start.replace(hour=0, minute=0)
        advance(midnight + timedelta(days=step["day"], hours=hour, minutes=minute))
        if "decide" in step:
            waiting = approvals.pending(conn)
            if len(waiting) != 1:
                result.problems.append(f"day {step['day']}: expected 1 draft, got {len(waiting)}")
                break
            approve = step["decide"] == "approve"
            approvals.decide(conn, waiting[0]["id"], approve=approve, now=clock.now())
        else:
            event, payload = _webhook(repo, step)
            body = json.dumps(payload).encode()
            for _ in range(step.get("deliveries", 1)):
                ingest.receive(
                    conn,
                    settings,
                    clock.now(),
                    delivery=step["id"],
                    event=event,
                    signature=ingest.sign(SECRET, body),
                    body=body,
                )
        settle()
    advance(start.replace(hour=23, minute=59) + timedelta(days=scenario["last_day"]))

    got = [[r["kind"], r["outcome"]] for r in result.rows]
    if got != scenario["expect_events"]:
        result.problems.append(
            f"events differ\n  expected {scenario['expect_events']}\n  got {got}"
        )
    posted = [c["issue"] for c in github.comments()]
    if posted != scenario["expect_comments_on"]:
        result.problems.append(
            f"comments differ: expected {scenario['expect_comments_on']}, got {posted}"
        )
    return result


def _webhook(repo: str, step: dict) -> tuple[str, dict]:
    """Builds the parts of GitHub's payload that ingest reads."""
    repository = {"full_name": repo, "default_branch": "main"}
    if "ci" in step:
        run = {
            "name": step["ci"],
            "conclusion": step["conclusion"],
            "head_branch": "main",
            "html_url": f"https://github.com/{repo}/actions",
        }
        return "workflow_run", {
            "action": "completed",
            "repository": repository,
            "workflow_run": run,
        }
    issue = {
        "number": step["issue"],
        "title": step["title"],
        "body": step.get("body", ""),
        "user": {"login": step["reporter"]},
    }
    if "comment" in step:
        author = step.get("author", step["reporter"])
        return "issue_comment", {
            "action": "created",
            "repository": repository,
            "issue": issue,
            "comment": {
                "body": step["comment"],
                "user": {"login": author, "type": "User"},
                "author_association": "OWNER" if step.get("maintainer") else "NONE",
            },
        }
    return "issues", {
        "action": step.get("action", "opened"),
        "repository": repository,
        "issue": issue,
    }
