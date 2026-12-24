import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from conftest import STEPS, FakeSandbox, StubModel, comment_payload, issue_payload

from repo_caretaker import approvals, investigator, outbox, reports, worker
from repo_caretaker.github import FakeGitHub
from repo_caretaker.investigator import ScriptedInvestigator, Turn
from repo_caretaker.sandbox import NoSandbox

INVESTIGATE = StubModel(action="investigate", reply=None)
QUIET = StubModel(action="stay_quiet", reply=None)


@pytest.fixture
def start(conn, settings, send):
    investigator.setup(conn)
    send(issue_payload(), delivery="inv")
    worker.run_once(conn, settings, INVESTIGATE)


@pytest.fixture
def investigate(conn, settings, clock):
    def _investigate(steps=STEPS, sandbox=None, model=None, settings=settings):
        sandbox = sandbox or FakeSandbox()
        model = model or ScriptedInvestigator({"github:inv": steps})
        assert investigator.run_once(conn, settings, clock, model, lambda _: sandbox)
        while worker.run_once(conn, settings, QUIET):
            pass
        return sandbox

    return _investigate


def item(conn):
    return conn.execute("select * from work_items").fetchone()


def notes(conn):
    return [r["body"] for r in conn.execute("select body from outbox where purpose = 'note'")]


def test_a_reproduced_bug_is_posted_only_after_approval(conn, settings, clock, start, investigate):
    sandbox = investigate()
    assert sandbox.runs == 2  # the model's run, then our own check
    github = FakeGitHub(conn)
    assert not outbox.send_once(conn, settings, clock, github)
    [draft] = approvals.pending(conn)
    assert draft["purpose"] == "report"
    for part in ("It breaks in lib.py.", "`abc1234567`", "assert False", "1 failed"):
        assert part in draft["draft"]

    approvals.decide(conn, draft["id"], approve=True, now=clock.now())
    worker.run_once(conn, settings, QUIET)
    outbox.send_once(conn, settings, clock, github)
    assert len(github.comments()) == 1
    assert item(conn)["state"] == "reproduced"


@pytest.mark.parametrize("results", [["passed"], ["error"], ["timeout"], ["failed", "passed"]])
def test_the_model_cannot_claim_a_bug_that_the_test_does_not_show(
    conn, start, investigate, results
):
    honest_end = {"finish": {"outcome": "not_reproduced", "summary": "Which version?"}}
    investigate([*STEPS, honest_end], FakeSandbox(*results))
    [draft] = approvals.pending(conn)
    assert (draft["purpose"], draft["draft"]) == ("question", "Which version?")


def test_a_passing_test_replaces_earlier_evidence(conn, start, investigate):
    end = {"finish": {"outcome": "not_reproduced", "summary": "Which version?"}}
    steps = [STEPS[1], STEPS[1], STEPS[2], end]
    investigate(steps, FakeSandbox("failed", "passed"))
    assert approvals.pending(conn)[0]["purpose"] == "question"


def test_bad_tool_calls_are_answered_not_run(conn, start, investigate):
    bad = [{"rm": {}}, {"read_file": {"file": "x"}}, {"run_test": {"code": "x" * 30_000}}]
    sandbox = investigate([*bad, *STEPS])
    assert sandbox.runs == 2
    assert approvals.pending(conn)[0]["purpose"] == "report"


def test_it_gives_up_after_too_many_steps(conn, start, investigate):
    investigate([STEPS[0]] * 50)
    assert approvals.pending(conn) == []
    assert "no answer after 12 steps" in notes(conn)[0]
    assert item(conn)["state"] == "quiet"


def test_it_stops_at_the_spending_cap(conn, settings, start, investigate):
    model = ScriptedInvestigator({"github:inv": STEPS})
    investigate(model=model, settings=replace(settings, max_usd_per_issue=Decimal("0.05")))
    assert model.calls == 0
    assert "$0.05 limit" in notes(conn)[0]


def test_a_repo_without_a_sandbox_is_reported(conn, settings, clock, start):
    def missing(repo):
        raise NoSandbox(repo)

    investigator.run_once(conn, settings, clock, ScriptedInvestigator({}), missing)
    worker.run_once(conn, settings, QUIET)
    assert "no sandbox image" in notes(conn)[0]


def test_a_failure_that_never_goes_away_is_reported(conn, settings, clock, start):
    class Broken:
        def next_turn(self, event_key, messages):
            return Turn(None, Decimal("0.01"), "model stopped early: refusal")

    while investigator.run_once(conn, settings, clock, Broken(), lambda _: FakeSandbox()):
        conn.execute("update investigations set retry_at = now()")
    worker.run_once(conn, settings, QUIET)
    assert "refusal" in notes(conn)[0]
    # Every failed call was paid for, so every one is counted.
    assert item(conn)["spent_usd"] == INVESTIGATE.answer.cost_usd + Decimal("0.05")


@pytest.mark.parametrize("when", ["before", "during", "unread", "after"])
def test_the_maintainer_stepping_in_stops_it(conn, settings, clock, send, start, when):
    def comment():
        text = "I've got this one."
        send(comment_payload(text, author="owner", association="OWNER"), event="issue_comment")

    class Interrupted(FakeSandbox):
        def run_test(self, code):
            comment()
            worker.run_once(conn, settings, QUIET)
            return super().run_test(code)

    if when in ("before", "unread"):
        comment()
    if when == "before":
        worker.run_once(conn, settings, QUIET)
    model = ScriptedInvestigator({"github:inv": STEPS})
    sandbox = Interrupted() if when == "during" else FakeSandbox()
    ran = investigator.run_once(conn, settings, clock, model, lambda _: sandbox)
    assert ran == (when != "before")
    if when == "during":
        assert model.calls == 2  # the third step never starts
    if when == "after":
        comment()
    while worker.run_once(conn, settings, QUIET):
        pass
    assert approvals.pending(conn) == []
    assert item(conn)["state"] == "quiet"


@pytest.mark.parametrize("finished", [False, True])
def test_thanks_from_the_reporter_does_not_lose_the_finding(
    conn, settings, send, start, investigate, finished
):
    if finished:
        investigate()
    send(comment_payload("thanks for looking"), event="issue_comment")
    worker.run_once(conn, settings, QUIET)
    if not finished:
        investigate()
    assert [a["purpose"] for a in approvals.pending(conn)] == ["report"]
    assert item(conn)["state"] == "awaiting_approval"


def test_new_details_start_a_new_investigation(conn, settings, send, start):
    send(comment_payload("It also needs ttl=0"), event="issue_comment")
    worker.run_once(conn, settings, INVESTIGATE)
    rows = conn.execute("select status from investigations order by id").fetchall()
    assert [r["status"] for r in rows] == ["cancelled", "pending"]


def test_not_reproduced_waits_for_the_reporter(conn, settings, clock, start, investigate):
    investigate([{"finish": {"outcome": "not_reproduced", "summary": "Which version?"}}])
    [draft] = approvals.pending(conn)
    approvals.decide(conn, draft["id"], approve=True, now=clock.now())
    worker.run_once(conn, settings, QUIET)
    outbox.send_once(conn, settings, clock, FakeGitHub(conn))
    assert item(conn)["state"] == "awaiting_reporter"
    clock.advance_to(clock.now() + timedelta(days=7))
    worker.tick(conn, settings, clock, QUIET)
    assert approvals.pending(conn)[0]["purpose"] == "nudge"


def test_code_in_a_report_cannot_break_out_of_its_block():
    result = {"summary": "s", "commit": "abc", "test": 'x = """\n```\n@everyone\n"""', "output": ""}
    text = reports.comment(result)
    assert "````python\n" in text and text.count("````") == 2


def test_each_request_only_adds_to_the_one_before(conn, start, investigate):
    """Claude rejects thinking blocks if anything before them was edited."""
    seen = []

    class Recorder(ScriptedInvestigator):
        def next_turn(self, event_key, messages):
            seen.append(json.dumps(messages))
            return super().next_turn(event_key, messages)

    investigate(model=Recorder({"github:inv": STEPS}))
    assert len(seen) == 3
    assert all(
        later.startswith(earlier[:-1]) for earlier, later in zip(seen, seen[1:], strict=False)
    )
