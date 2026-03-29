import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from uuid import uuid4

from flask import Response, g, request
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.flask import FlaskInstrumentor
from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

SERVICE_NAME = os.environ.get("SERVICE_NAME", "helpdesk-backend")

HTTP_REQUESTS_TOTAL = Counter(
    "helpdesk_http_requests_total",
    "Total HTTP requests handled by the Flask application.",
    ["method", "route", "status_code"],
)

HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "helpdesk_http_request_duration_seconds",
    "HTTP request duration in seconds.",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)

HTTP_REQUESTS_IN_PROGRESS = Gauge(
    "helpdesk_http_requests_in_progress",
    "Number of requests currently being processed.",
    ["method", "route"],
)

DB_QUERY_TOTAL = Counter(
    "helpdesk_db_queries_total",
    "Total raw SQL queries executed by the application.",
    ["operation", "status"],
)

DB_QUERY_DURATION_SECONDS = Histogram(
    "helpdesk_db_query_duration_seconds",
    "Duration of raw SQL operations in seconds.",
    ["operation"],
    buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5),
)

TICKETS_CREATED_TOTAL = Counter(
    "helpdesk_tickets_created_total",
    "Total tickets created.",
    ["department", "priority"],
)

TICKET_STATUS_UPDATES_TOTAL = Counter(
    "helpdesk_ticket_status_updates_total",
    "Total ticket status updates.",
    ["department", "from_status", "to_status"],
)

TICKETS_BY_STATUS = Gauge(
    "helpdesk_tickets_by_status",
    "Current number of tickets by status.",
    ["status"],
)

WEBSERVICE_INFO = Gauge(
    "helpdesk_service_info",
    "Static info metric for the demo service.",
    ["service_name"],
)

LOGGER = logging.getLogger(SERVICE_NAME)
TRACER = trace.get_tracer(SERVICE_NAME)

_TRACING_CONFIGURED = False
_LOGGING_CONFIGURED = False
_PSYCOPG_INSTRUMENTED = False


def _iso_timestamp():
    return datetime.now(timezone.utc).isoformat()


def _trace_context():
    span = trace.get_current_span()
    context = span.get_span_context()
    if not context or not context.is_valid:
        return None, None
    return f"{context.trace_id:032x}", f"{context.span_id:016x}"


class JsonFormatter(logging.Formatter):
    def format(self, record):
        trace_id, span_id = _trace_context()
        payload = {
            "timestamp": _iso_timestamp(),
            "service": SERVICE_NAME,
            "level": record.levelname.lower(),
            "message": record.getMessage(),
        }

        if trace_id:
            payload["trace_id"] = trace_id
        if span_id:
            payload["span_id"] = span_id

        fields = getattr(record, "fields", None) or {}
        payload.update(fields)

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, ensure_ascii=True)


def configure_logging():
    global _LOGGING_CONFIGURED

    if _LOGGING_CONFIGURED:
        return

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.setLevel(logging.INFO)
    root_logger.addHandler(handler)

    werkzeug_logger = logging.getLogger("werkzeug")
    werkzeug_logger.handlers.clear()
    werkzeug_logger.propagate = False
    werkzeug_logger.disabled = True

    _LOGGING_CONFIGURED = True


def log_event(level, message, **fields):
    LOGGER.log(level, message, extra={"fields": fields})


def log_exception(message, error, **fields):
    LOGGER.error(message, exc_info=error, extra={"fields": fields})


def _build_otlp_traces_endpoint():
    base_endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    if not base_endpoint:
        return None

    if base_endpoint.endswith("/v1/traces"):
        return base_endpoint

    return f"{base_endpoint.rstrip('/')}/v1/traces"


def configure_tracing(app):
    global _TRACING_CONFIGURED, _PSYCOPG_INSTRUMENTED

    if _TRACING_CONFIGURED:
        return

    traces_endpoint = _build_otlp_traces_endpoint()
    if not traces_endpoint:
        log_event(logging.INFO, "tracing.disabled")
        return

    resource = Resource.create({"service.name": SERVICE_NAME})
    provider = TracerProvider(resource=resource)
    exporter = OTLPSpanExporter(endpoint=traces_endpoint)
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)

    FlaskInstrumentor().instrument_app(app, excluded_urls="metrics,/static")

    if not _PSYCOPG_INSTRUMENTED:
        PsycopgInstrumentor().instrument()
        _PSYCOPG_INSTRUMENTED = True

    _TRACING_CONFIGURED = True
    log_event(logging.INFO, "tracing.enabled", endpoint=traces_endpoint)


def get_route_label():
    if request.url_rule is not None:
        return request.url_rule.rule
    if request.path.startswith("/static/"):
        return "/static/<asset>"
    return request.path


def configure_http_observability(app):
    @app.before_request
    def _before_request():
        route = get_route_label()
        g.request_started_at = time.perf_counter()
        g.request_id = request.headers.get("X-Request-ID") or str(uuid4())
        g.route_label = route
        g.metrics_decrement_needed = True
        HTTP_REQUESTS_IN_PROGRESS.labels(request.method, route).inc()

    @app.after_request
    def _after_request(response):
        route = getattr(g, "route_label", get_route_label())
        started_at = getattr(g, "request_started_at", None)

        if started_at is not None:
            duration_seconds = time.perf_counter() - started_at
            HTTP_REQUEST_DURATION_SECONDS.labels(request.method, route).observe(
                duration_seconds
            )
            HTTP_REQUESTS_TOTAL.labels(
                request.method, route, str(response.status_code)
            ).inc()

            if getattr(g, "metrics_decrement_needed", False):
                HTTP_REQUESTS_IN_PROGRESS.labels(request.method, route).dec()
                g.metrics_decrement_needed = False

            if route != "/metrics" and not route.startswith("/static/"):
                log_event(
                    logging.INFO,
                    "http.request.completed",
                    request_id=g.request_id,
                    method=request.method,
                    route=route,
                    path=request.path,
                    status_code=response.status_code,
                    duration_ms=round(duration_seconds * 1000, 2),
                    remote_addr=request.headers.get(
                        "X-Forwarded-For", request.remote_addr
                    ),
                )

        response.headers["X-Request-ID"] = getattr(g, "request_id", str(uuid4()))
        return response

    @app.teardown_request
    def _teardown_request(_error):
        route = getattr(g, "route_label", None)
        if route and getattr(g, "metrics_decrement_needed", False):
            HTTP_REQUESTS_IN_PROGRESS.labels(request.method, route).dec()
            g.metrics_decrement_needed = False


def configure_observability(app):
    configure_logging()
    configure_tracing(app)
    configure_http_observability(app)
    WEBSERVICE_INFO.labels(service_name=SERVICE_NAME).set(1)


def observe_db_query(operation, duration_seconds, status):
    DB_QUERY_TOTAL.labels(operation, status).inc()
    DB_QUERY_DURATION_SECONDS.labels(operation).observe(duration_seconds)


def record_ticket_created(department, priority):
    TICKETS_CREATED_TOTAL.labels(department, priority).inc()


def record_ticket_status_update(department, from_status, to_status):
    TICKET_STATUS_UPDATES_TOTAL.labels(department, from_status, to_status).inc()


def set_ticket_status_snapshot(summary):
    for status in ("open", "in_progress", "resolved"):
        TICKETS_BY_STATUS.labels(status=status).set(summary.get(status, 0))


def metrics_response():
    return Response(generate_latest(), mimetype=CONTENT_TYPE_LATEST)