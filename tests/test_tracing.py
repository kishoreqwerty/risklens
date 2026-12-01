"""Tracing (Phase 6): one end-to-end fake investigation and a failure path, context propagation across
the API -> database -> worker boundary, and no sensitive content in span attributes."""

import os
import re
from uuid import uuid4

import pytest

from investigation.providers import FakeProvider, ProviderError, ScriptedProvider

pytestmark = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="Set TEST_DATABASE_URL")

CASE = {"id": "trace", "history": [{"minutes_before": 600, "amount_minor": 2500, "category": "grocery"}],
        "case": {"amount_minor": 100000, "currency": "USD", "category": "electronics"}}


def test_tracing_off_stores_no_trace_context():
    # Runs before the tracer provider is installed below: the OpenTelemetry API is a no-op.
    from opentelemetry import trace

    from evaluation.run import Stack

    if not isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
        pytest.skip("a tracer provider was already installed in this process")
    stack = Stack(os.environ["TEST_DATABASE_URL"])
    try:
        case_id, _ = stack.build(CASE)
        job = stack.start(case_id, {"kind": "investigation"})
        row = stack.db.execute("SELECT trace_context FROM investigation_jobs WHERE id=%s", (job["job_id"],)).fetchone()
        assert row["trace_context"] is None
    finally:
        stack.close()


@pytest.fixture(scope="module")
def spans():
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from observability.tracing import SanitizingSpanProcessor

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SanitizingSpanProcessor(SimpleSpanProcessor(exporter)))  # as configure() does
    trace.set_tracer_provider(provider)
    if trace.get_tracer_provider() is not provider:
        pytest.skip("another tracer provider is installed in this process")
    return exporter


def run_one(stack, provider):
    case_id, _ = stack.build(CASE)
    job = stack.start(case_id, {"kind": "investigation"})
    view = stack.drive(stack.worker(provider), case_id, job)
    return case_id, job, view


def ancestors(span, spans):
    parents, by_id = [], {s.context.span_id: s for s in spans}
    while span.parent is not None:
        parents.append(span.parent.span_id)
        span = by_id.get(span.parent.span_id)
        if span is None:
            break
    return parents


def by_trace(exporter, trace_id):
    return [s for s in exporter.get_finished_spans() if s.context.trace_id == trace_id]


def test_fake_investigation_is_one_trace_across_api_and_worker(spans):
    from evaluation.run import Stack

    stack = Stack(os.environ["TEST_DATABASE_URL"])
    try:
        spans.clear()
        _, job, view = run_one(stack, FakeProvider())
        assert view["status"] == "completed"
        stored = stack.db.execute("SELECT trace_context FROM investigation_jobs WHERE id=%s",
                                  (job["job_id"],)).fetchone()["trace_context"]
        assert set(stored) == {"traceparent"}
        create = next(s for s in spans.get_finished_spans() if s.name == "job.create"
                      and s.attributes.get("job.id") == job["job_id"])
        trace_spans = by_trace(spans, create.context.trace_id)
        names = [s.name for s in trace_spans]
        request = next(s for s in trace_spans if s.name == "http.request"
                       and s.attributes.get("http.route") == "/v1/cases/{case_id}/investigations")
        assert request.context.span_id in ancestors(create, trace_spans)  # via FastAPI's own endpoint span
        execute = next(s for s in trace_spans if s.name == "job.execute")
        assert execute.parent.span_id == create.context.span_id  # the async boundary via the job row
        assert execute.attributes["job.status"] == "completed" and execute.attributes["job.strategy"] == "react"
        for name in ("tool.call", "retrieval.search", "provider.call", "validation"):
            assert name in names, name
        assert {s.attributes["tool.name"] for s in trace_spans if s.name == "tool.call"} >= {
            "get_transaction_evidence", "get_account_history", "inspect_fraud_patterns", "retrieve_guidance"}
        validation = next(s for s in trace_spans if s.name == "validation")
        assert validation.attributes["validation.accepted"] is True

        # Library HTTP spans keep the route template, never the concrete path with IDs.
        server = next(s for s in trace_spans if s.name == "POST /v1/cases/{case_id}/investigations")
        assert server.attributes.get("http.route") == "/v1/cases/{case_id}/investigations"
        uuid = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
        for s in spans.get_finished_spans():
            assert "url.path" not in s.attributes and not s.events, s.name
            # UUIDs only as the explicit correlation attributes.
            assert {k for k, v in s.attributes.items() if uuid.search(str(v))} <= {"job.id", "case.id"}, s.name
        # Nothing sensitive in any attribute of any span in this test.
        forbidden = [*stack.merchants, *stack.keys.values(), "1000.00", "100000", "2500", "acct-", "electronics",
                     "grocery", "fraud-case investigation assistant"]
        for s in spans.get_finished_spans():
            for key, value in s.attributes.items():
                assert not any(f in str(value) for f in forbidden), (s.name, key, value)
    finally:
        stack.close()


def test_failure_path_is_marked_with_reason_codes_only(spans):
    from opentelemetry.trace import StatusCode

    from evaluation.run import Stack

    stack = Stack(os.environ["TEST_DATABASE_URL"])
    try:
        spans.clear()
        provider = ScriptedProvider([ProviderError("timeout", f"secret detail {uuid4()}", True)] * 5)
        _, job, view = run_one(stack, provider)
        assert (view["status"], view["status_reason"]) == ("failed", "PROVIDER_TIMEOUT_RETRIES_EXHAUSTED")
        execute = next(s for s in spans.get_finished_spans() if s.name == "job.execute"
                       and s.attributes.get("job.id") == job["job_id"])
        assert execute.status.status_code == StatusCode.ERROR
        assert execute.status.description == "PROVIDER_TIMEOUT_RETRIES_EXHAUSTED"
        calls = [s for s in by_trace(spans, execute.context.trace_id) if s.name == "provider.call"]
        assert len(calls) == 3  # first attempt plus the default two retries
        assert all(c.status.description == "PROVIDER_TIMEOUT" and c.attributes["provider.outcome"] == "timeout"
                   for c in calls)
        assert not [e for s in spans.get_finished_spans() for e in s.events]  # no exception events recorded
        assert "secret detail" not in str([s.attributes for s in spans.get_finished_spans()])
    finally:
        stack.close()
