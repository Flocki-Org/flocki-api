"""Opt-in Sentry instrumentation with deliberately minimal tenant data."""

from __future__ import annotations

import logging
import os

import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration

# These attributes describe instrumentation, not request contents or identity.
_SAFE_SPAN_ATTRIBUTES = {
    "sentry.op", "sentry.origin", "sentry.kind", "sentry.sample_rate",
    "sentry.segment.name.source", "sentry.sdk.name", "sentry.sdk.version",
    "sentry.environment", "sentry.release", "http.request.method",
    "http.response.status_code", "http.status_code", "http.route",
    "db.system", "db.system.name",
}


def scrub_error(event, hint):
    # Capture exception classes and stack frames, never arbitrary messages,
    # request bodies, credentials, person records or tenant identifiers.
    for key in ("user", "request", "extra", "breadcrumbs", "tags", "message",
                "logentry", "server_name", "transaction"):
        event.pop(key, None)
    trace = event.get("contexts", {}).get("trace")
    event["contexts"] = {"trace": {
        key: value for key, value in trace.items()
        if key in {"trace_id", "span_id", "parent_span_id", "op", "status", "origin"}
    }} if trace else {}
    for exception in event.get("exception", {}).get("values", []):
        exception["value"] = "Exception details redacted"
        for frame in exception.get("stacktrace", {}).get("frames", []):
            frame.pop("vars", None)
    # Non-exception logging events are not useful after message removal.
    return event if event.get("exception", {}).get("values") else None


def scrub_span(span, hint):
    attributes = span.get("attributes", {})
    op = attributes.get("sentry.op", "operation")
    # Framework-generated route templates are safe, unlike raw URL paths.
    if attributes.get("sentry.segment.name.source") != "route":
        span["name"] = op
    span["attributes"] = {
        key: value for key, value in attributes.items()
        if key in _SAFE_SPAN_ATTRIBUTES
    }
    span.pop("links", None)
    return span


def init_monitoring() -> bool:
    dsn = os.getenv("SENTRY_DSN", "").strip()
    if not dsn:
        return False
    environment = os.getenv("SENTRY_ENVIRONMENT") or (
        "production" if os.getenv("RENDER") else "development"
    )
    # Start with 10% of production traces and all local verification traces.
    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        release=os.getenv("SENTRY_RELEASE") or os.getenv("RENDER_GIT_COMMIT"),
        traces_sample_rate=1.0 if environment == "development" else 0.1,
        data_collection={
            "user_info": False,
            "cookies": {"mode": "off"},
            "http_headers": {"request": {"mode": "off"}},
            "http_bodies": [],
            "url_query_params": {"mode": "off"},
            "graphql": {"document": False, "variables": False},
            "gen_ai": {"inputs": False, "outputs": False},
            "mcp": {"inputs": False, "outputs": False},
            "database_query_data": False,
            "queues": False,
            "stack_frame_variables": False,
            "frame_context_lines": 0,
        },
        integrations=[LoggingIntegration(event_level=logging.ERROR, breadcrumb_level=None)],
        before_send=scrub_error,
        before_send_span=scrub_span,
        before_breadcrumb=lambda *_: None,
        before_send_log=lambda *_: None,
        before_send_metric=lambda *_: None,
        trace_propagation_targets=[],
        strict_trace_continuation=True,
    )
    return True
