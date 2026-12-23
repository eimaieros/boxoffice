"""Traces, when there is somewhere to send them.

Set OTEL_EXPORTER_OTLP_ENDPOINT and every request, query and task becomes a
span. The trace travels with the work: Celery carries it in the message's
headers and urllib in the webhook's, so a payment, the webhook a worker
delivers, the request that applies it and the email after it are one trace
across four processes. Without the variable nothing here is even imported.

The spans hold the text of each query, never its values, so no customer's
email address ends up in a trace.
"""

import os


def start():
    """Call once per process, after any fork: the exporter runs in a thread."""
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return

    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.celery import CeleryInstrumentor
    from opentelemetry.instrumentation.django import DjangoInstrumentor
    from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
    from opentelemetry.instrumentation.urllib import URLLibInstrumentor
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider()
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)

    # A probe every few seconds from every replica would bury the real traffic.
    DjangoInstrumentor().instrument(excluded_urls="api/health")
    PsycopgInstrumentor().instrument()
    CeleryInstrumentor().instrument()
    URLLibInstrumentor().instrument()
