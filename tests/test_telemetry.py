from types import SimpleNamespace as Obj

import pytest
from conftest import STEPS, FakeSandbox, StubModel, comment_payload, issue_payload
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from repo_caretaker import approvals, investigator, telemetry, worker

SUBJECT = "me/lib#5"


@pytest.fixture
def spans(monkeypatch):
    exporter, provider = InMemorySpanExporter(), TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(telemetry, "tracer", provider.get_tracer("test"))
    return exporter.get_finished_spans


def test_wake_ups_are_separate_traces_linked_in_order(conn, settings, clock, send, spans):
    investigator.setup(conn)
    send(issue_payload(), delivery="inv")
    worker.run_once(conn, settings, StubModel(action="investigate", reply=None))
    scripted = investigator.ScriptedInvestigator({"github:inv": STEPS})
    investigator.run_once(conn, settings, clock, scripted, lambda _: FakeSandbox())
    worker.run_once(conn, settings, StubModel())

    wakes = [s for s in spans() if "wakelog.trigger" in s.attributes]
    assert [(s.attributes["wakelog.trigger"], s.attributes["wakelog.outcome"]) for s in wakes] == [
        ("issue_opened", "queued_investigation"),
        ("investigation", "reproduced"),
        ("investigation_finished", "asked_approval"),
    ]
    assert all(s.parent is None for s in wakes)
    before = [link.context.span_id for s in wakes[1:] for link in s.links]
    assert before == [s.context.span_id for s in wakes[:-1]]

    # LangGraph runs the steps in its own way. They must still belong to the investigation.
    steps = [s for s in spans() if s.context.trace_id == wakes[1].context.trace_id][:-1]
    assert [s.name for s in steps if s.name.startswith("execute_tool")] == [
        "execute_tool read_file",
        "execute_tool run_test",
        "execute_tool finish",
    ]
    assert {s.attributes["gen_ai.conversation.id"] for s in steps} == {SUBJECT}


def test_it_records_who_has_to_act_next_and_what_they_decided(conn, settings, clock, send, spans):
    send(issue_payload())
    worker.run_once(conn, settings, StubModel())
    [draft] = approvals.pending(conn)
    approvals.decide(conn, draft["id"], approve=False, now=clock.now())
    worker.run_once(conn, settings, StubModel())
    wakes = [s.attributes for s in spans() if "wakelog.trigger" in s.attributes]
    assert [w["wakelog.waiting_for"] for w in wakes] == ["approval", "nothing"]
    assert [w.get("wakelog.verdict") for w in wakes] == [None, "rejected"]


def test_tool_problems_and_repeated_calls_are_visible(conn, settings, clock, send, spans):
    investigator.setup(conn)
    send(issue_payload(), delivery="inv")
    worker.run_once(conn, settings, StubModel(action="investigate", reply=None))
    missing, end = {"read_file": {"path": "gone.py"}}, {"outcome": "gave_up", "summary": "?"}
    script = [missing, missing, STEPS[1], {"rm": {}}, {"finish": end}]
    model = investigator.ScriptedInvestigator({"github:inv": script})
    investigator.run_once(conn, settings, clock, model, lambda _: FakeSandbox("error"))
    tools = [s.attributes for s in spans() if "gen_ai.tool.name" in s.attributes]
    assert [t.get("error.type") for t in tools][:4] == [
        "no_such_file",
        "no_such_file",
        "test_error",
        "invalid_call",
    ]
    hashes = [t["wakelog.input_hash"] for t in tools]
    assert hashes[0] == hashes[1] and len(set(hashes)) == len(hashes) - 1


def test_a_failure_shows_its_type_but_not_the_text(conn, settings, send, spans):
    class Broken:
        def triage(self, event_key, prompt):
            raise ValueError(prompt)

    send(issue_payload(body="private words"))
    worker.run_once(conn, settings, Broken())
    assert [s.attributes["error.type"] for s in spans()] == ["ValueError", "ValueError"]
    assert not any("private words" in s.to_json() for s in spans())


def test_an_investigation_that_keeps_failing_does_not_leak_the_text(
    conn, settings, clock, send, spans
):
    class Broken:
        def next_turn(self, event_key, messages):
            raise ValueError(messages[0]["content"])

    investigator.setup(conn)
    send(issue_payload(body="private words"))
    worker.run_once(conn, settings, StubModel(action="investigate", reply=None))
    while investigator.run_once(conn, settings, clock, Broken(), lambda _: FakeSandbox()):
        conn.execute("update investigations set retry_at = now()")
    worker.run_once(conn, settings, StubModel())
    outcomes = [s.attributes.get("wakelog.outcome") for s in spans()]
    assert outcomes[-2:] == ["gave_up", "told_maintainer"]
    assert not any("private words" in s.to_json() for s in spans())


def test_issue_text_is_never_in_a_trace(conn, settings, send, spans):
    send(issue_payload(body="private words"))
    send(comment_payload("more private words"), event="issue_comment")
    while worker.run_once(conn, settings, StubModel()):
        pass
    assert len(spans()) == 4
    assert not any("private words" in s.to_json() for s in spans())


def test_cached_tokens_are_part_of_the_total(spans):
    usage = Obj(
        input_tokens=10,
        output_tokens=5,
        cache_read_input_tokens=100,
        cache_creation_input_tokens=1000,
    )
    message = Obj(usage=usage, model="m", stop_reason="end_turn")
    with telemetry.model_call("m"):
        telemetry.record_response(message, 0)
    assert spans()[0].attributes["gen_ai.usage.input_tokens"] == 1110
