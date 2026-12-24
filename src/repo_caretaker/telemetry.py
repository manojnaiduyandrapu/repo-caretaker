"""OpenTelemetry spans. Sent only when an OTLP endpoint is configured.

Each wake-up is one trace, linked to the one before it about the same issue. The names are the
ones agent-wakelog reads, and follow the OpenTelemetry GenAI conventions where those have one.
"""

import hashlib
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from decimal import Decimal

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Link, Span, SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from .db import Conn

AGENT = "repo-caretaker"
tracer = trace.get_tracer("repo_caretaker")
_subject: ContextVar[str | None] = ContextVar("subject", default=None)


def setup(process: str) -> None:
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return
    provider = TracerProvider(resource=Resource.create({"service.name": f"caretaker-{process}"}))
    # A killed process loses what it has not sent yet, so don't wait the usual 5 seconds.
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(), schedule_delay_millis=500))
    trace.set_tracer_provider(provider)


@contextmanager
def wake_up(
    conn: Conn, subject: str, trigger: str, *, happened_at: datetime, attempt: int
) -> Iterator[Span]:
    propagator = TraceContextTextMapPropagator()
    row = conn.execute("select traceparent from traces where subject = %s", (subject,)).fetchone()
    links = []
    if row:
        before = trace.get_current_span(propagator.extract(row, Context())).get_span_context()
        links = [Link(before, {"wakelog.link": "previous"})]
    attributes = {
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.agent.name": AGENT,
        "gen_ai.conversation.id": subject,
        "wakelog.subject": subject,
        "wakelog.trigger": trigger,
        "wakelog.happened_at": happened_at.isoformat(),
        "wakelog.attempt": attempt,
    }
    options = {"record_exception": False, "set_status_on_exception": False}
    token = _subject.set(subject)
    try:
        # An empty context makes this the start of a new trace.
        with tracer.start_as_current_span(
            f"invoke_agent {AGENT}",
            attributes=attributes,
            context=Context(),
            links=links,
            **options,
        ) as span:
            here: dict[str, str] = {}
            propagator.inject(here)
            if here:
                conn.execute(
                    """insert into traces values (%s, %s)
                       on conflict (subject) do update set traceparent = excluded.traceparent""",
                    (subject, here["traceparent"]),
                )
            yield span
    finally:
        _subject.reset(token)


def outcome(span: Span, name: str, reason: str = "") -> None:
    span.set_attribute("wakelog.outcome", name)
    if reason:
        span.set_attribute("wakelog.reason", reason)


def failed(span: Span, error: Exception) -> None:
    """Only the type: error messages often quote the text that caused them."""
    span.set_attribute("error.type", type(error).__qualname__)
    span.set_status(Status(StatusCode.ERROR))


@contextmanager
def model_call(model: str) -> Iterator[Span]:
    attributes = {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": "anthropic",
        "gen_ai.request.model": model,
    }
    with _step(f"chat {model}", attributes, SpanKind.CLIENT) as span:
        yield span


@contextmanager
def tool(name: str, args: dict) -> Iterator[Span]:
    text = json.dumps(args, sort_keys=True, default=str)
    attributes = {
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": name,
        # Shows when the same call is repeated, without showing the call.
        "wakelog.input_hash": hashlib.sha256(text.encode()).hexdigest()[:16],
    }
    with _step(f"execute_tool {name}", attributes, SpanKind.INTERNAL) as span:
        yield span


def tool_failed(kind: str) -> None:
    """For a tool that is running and tells the model about a problem instead of raising it."""
    span = trace.get_current_span()
    span.set_attribute("error.type", kind)
    span.set_status(Status(StatusCode.ERROR))


def record_response(message, cost_usd: Decimal) -> None:
    """Adds what the API reported to the model call that is running."""
    span, u = trace.get_current_span(), message.usage
    read, written = u.cache_read_input_tokens or 0, u.cache_creation_input_tokens or 0
    # Anthropic counts cached tokens separately. The conventions want them in the total.
    span.set_attribute("gen_ai.usage.input_tokens", u.input_tokens + read + written)
    span.set_attribute("gen_ai.usage.output_tokens", u.output_tokens)
    if read:
        span.set_attribute("gen_ai.usage.cache_read.input_tokens", read)
    if written:
        span.set_attribute("gen_ai.usage.cache_write.input_tokens", written)
    span.set_attribute("gen_ai.response.model", message.model)
    span.set_attribute("gen_ai.response.finish_reasons", [message.stop_reason])
    span.set_attribute("wakelog.cost_usd", float(cost_usd))


@contextmanager
def _step(name: str, attributes: dict, kind: SpanKind) -> Iterator[Span]:
    # If the process dies, the wake-up's own span is never sent. The subject on each step is
    # what still ties the finished ones to the right issue.
    subject = _subject.get()
    if subject:
        attributes["gen_ai.conversation.id"] = subject
    options = {"record_exception": False, "set_status_on_exception": False}
    with tracer.start_as_current_span(name, attributes=attributes, kind=kind, **options) as span:
        try:
            yield span
        except Exception as e:
            failed(span, e)
            raise
