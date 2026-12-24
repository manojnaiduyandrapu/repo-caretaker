"""Kills real processes with SIGKILL at the worst moments, then restarts them."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import StubModel, issue_payload

from repo_caretaker import approvals, investigator, worker
from repo_caretaker.clock import RealClock
from repo_caretaker.github import FakeGitHub


def run(role, settings, crash_at=""):
    return subprocess.run(
        [sys.executable, Path(__file__).with_name("process.py"), role, settings.database_url],
        env=os.environ | {"CARETAKER_CRASH_AT": crash_at},
        capture_output=True,
        text=True,
        timeout=30,
    )


def crash_then_restart(role, settings, crash_at):
    crashed = run(role, settings, crash_at)
    assert crashed.returncode == -signal.SIGKILL, crashed.stderr
    time.sleep(0.3)  # let the dead process's lease run out
    restarted = run(role, settings)
    assert restarted.returncode == 0, restarted.stderr
    return restarted.stdout.strip()


@pytest.mark.parametrize(
    ("crash_at", "calls_after_restart"),
    [("after_claim", 1), ("after_model", 0), ("before_commit", 0)],
)
def test_killed_worker(conn, settings, send, crash_at, calls_after_restart):
    send(issue_payload())
    out = crash_then_restart("worker", settings, crash_at)
    # An answer that was already paid for is reused, not bought again.
    assert out == f"worked=True model_calls={calls_after_restart}"
    assert len(approvals.pending(conn)) == 1


def test_outbox_killed_after_posting_does_not_post_twice(conn, settings, send):
    send(issue_payload())
    run("worker", settings)
    [draft] = approvals.pending(conn)
    approvals.decide(conn, draft["id"], approve=True, now=RealClock().now())
    run("worker", settings)

    assert crash_then_restart("outbox", settings, "after_post") == "worked=True"
    assert len(FakeGitHub(conn).comments()) == 1
    row = conn.execute("select status, attempts from outbox").fetchone()
    assert row == {"status": "sent", "attempts": 2}


@pytest.mark.parametrize(
    ("crash_at", "calls_after_restart"),
    [
        ("after_investigation_call", 2),
        ("after_tool", 2),
        ("before_investigation_commit", 0),
    ],
)
def test_killed_investigator(conn, settings, send, crash_at, calls_after_restart):
    send(issue_payload(), delivery="inv")
    worker.run_once(conn, settings, StubModel(action="investigate", reply=None))
    investigator.setup(conn)
    # The script has three model calls. It continues where it stopped and pays for none twice.
    out = crash_then_restart("investigator", settings, crash_at)
    assert out.startswith(f"worked=True model_calls={calls_after_restart} ")
    calls = conn.execute("select 1 from model_calls where key like 'investigation:%'").fetchall()
    assert len(calls) == 3
    run("worker", settings)
    assert [a["purpose"] for a in approvals.pending(conn)] == ["report"]
