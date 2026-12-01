"""Optional OpenTelemetry tracing (Phase 6).

Off by default. RISKLENS_TRACING selects the exporter: unset (off: the OpenTelemetry API is a no-op),
"otlp" (OTLP over HTTP to OTEL_EXPORTER_OTLP_ENDPOINT, e.g. http://jaeger:4318) or "console".

Spans: API request, job creation, worker execution, tool calls, retrieval, provider calls, ledger
operations and validation. The trace context crosses the asynchronous API -> worker boundary as a
W3C `traceparent` stored with the job (investigation_jobs.trace_context).

What is never recorded: prompts, model responses, analyst questions, retrieval queries, evidence
values (amounts, accounts, categories), credentials, merchant IDs. Attributes of RiskLens spans pass an
allow-list of keys, values must be short scalars, and exceptions are not recorded (their messages can
carry data); a failed span carries only an application reason code. Correlation uses opaque internal
IDs (job.id, case.id attributes) and the trace ID.

Spans from libraries (FastAPI 0.165 emits HTTP server spans by itself) are sanitized before export by
SanitizingSpanProcessor: every span keeps only allow-listed attributes, so `url.path` (which contains
case and job IDs), query strings, client addresses and user agents are dropped and the route template
(`http.route`, also the span name) remains; span events are removed.
"""

import os
import re
from contextlib import contextmanager

from opentelemetry import propagate, trace
from opentelemetry.sdk.trace import SpanProcessor
from opentelemetry.trace import Status, StatusCode

_tracer = trace.get_tracer("risklens")
ALLOWED = re.compile(
    r"^(http\.(method|route|status_code)|job\.(id|kind|strategy|status|reason|attempts|created|requested_agent)"
    r"|case\.id|tool\.(name|fixed|evidence_items|error)|retrieval\.(k|results|index)"
    r"|provider\.(class|model|outcome|attempt|input_tokens|output_tokens|live)"
    r"|ledger\.(operation|reserved_tokens|charged_tokens|basis)"
    r"|validation\.(accepted|reason|references|required_missing))$")
# Attributes library spans may keep (FastAPI/OpenTelemetry HTTP semantic conventions without paths).
LIBRARY_ALLOWED = frozenset({"http.request.method", "http.response.status_code", "http.route", "url.scheme",
                             "network.protocol.version", "server.address", "server.port", "code.function.name",
                             "http.method", "http.status_code", "http.scheme"})
_configured: str | None = None


def configure(service_name: str) -> bool:
    """Install a tracer provider for this process if RISKLENS_TRACING is set. Returns True if enabled."""
    global _configured
    mode = os.getenv("RISKLENS_TRACING", "").strip().lower()
    if not mode:
        return False
    if _configured:
        return True
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter

    if mode == "otlp":
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        exporter = OTLPSpanExporter()
    elif mode == "console":
        exporter = ConsoleSpanExporter()
    else:
        raise ValueError(f"RISKLENS_TRACING must be empty, 'otlp' or 'console', not {mode!r}")
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(SanitizingSpanProcessor(BatchSpanProcessor(exporter)))
    trace.set_tracer_provider(provider)
    _configured = mode
    return True


def sanitize(span):
    """A copy of a finished span with allow-listed attributes only and no events."""
    from opentelemetry.sdk.trace import ReadableSpan

    attributes = {k: v for k, v in (span.attributes or {}).items() if ALLOWED.match(k) or k in LIBRARY_ALLOWED}
    return ReadableSpan(name=span.name, context=span.context, parent=span.parent, resource=span.resource,
                        attributes=attributes, events=(), links=span.links, kind=span.kind, status=span.status,
                        start_time=span.start_time, end_time=span.end_time,
                        instrumentation_scope=span.instrumentation_scope)


class SanitizingSpanProcessor(SpanProcessor):
    """Wraps an export processor and hands it sanitized copies of every finished span."""

    def __init__(self, inner):
        self.inner = inner

    def on_start(self, span, parent_context=None):
        self.inner.on_start(span, parent_context=parent_context)

    def on_end(self, span):
        self.inner.on_end(sanitize(span))

    def shutdown(self):
        self.inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.inner.force_flush(timeout_millis)


def safe(attributes: dict) -> dict:
    """Keep only allow-listed keys with short scalar values."""
    out = {}
    for key, value in (attributes or {}).items():
        if not ALLOWED.match(key) or value is None:
            continue
        if isinstance(value, bool | int | float) or isinstance(value, str) and len(value) <= 100:
            out[key] = value
    return out


@contextmanager
def span(name: str, attributes: dict | None = None, parent=None):
    """A span with safe attributes. `parent` is a context from extract() (cross-process parent)."""
    with _tracer.start_as_current_span(name, context=parent, attributes=safe(attributes or {}),
                                       record_exception=False, set_status_on_exception=False) as current:
        try:
            yield current
        except Exception as error:
            current.set_status(Status(StatusCode.ERROR, type(error).__name__))
            raise


def current():
    return trace.get_current_span()


def set_attributes(current, attributes: dict) -> None:
    current.set_attributes(safe(attributes))


def fail(current, reason: str) -> None:
    """Mark a span failed with an application reason code only (never a message)."""
    current.set_status(Status(StatusCode.ERROR, reason if re.fullmatch(r"[A-Z][A-Z0-9_]{0,59}", reason or "")
                              else "ERROR"))


def inject() -> dict | None:
    """W3C trace context of the current span ({'traceparent': ...}), or None when not tracing."""
    carrier: dict = {}
    propagate.inject(carrier)
    return {k: v for k, v in carrier.items() if k in ("traceparent", "tracestate")} or None


def extract(carrier: dict | None):
    return propagate.extract(carrier) if carrier else None
