from unittest.mock import patch

from src.app.monitoring import init_monitoring, scrub_error, scrub_span


def test_no_dsn_disables_monitoring(monkeypatch):
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    with patch("src.app.monitoring.sentry_sdk.init") as init:
        assert not init_monitoring()
        init.assert_not_called()


def test_production_config(monkeypatch):
    monkeypatch.setenv("SENTRY_DSN", "https://example@example.invalid/1")
    monkeypatch.setenv("SENTRY_ENVIRONMENT", "production")
    with patch("src.app.monitoring.sentry_sdk.init") as init:
        assert init_monitoring()
        opts = init.call_args.kwargs
        assert opts["traces_sample_rate"] == 0.1
        assert opts["data_collection"]["user_info"] is False
        assert opts["data_collection"]["http_bodies"] == []
        assert opts["trace_propagation_targets"] == []
        assert opts["before_send_log"]({}) is None


def test_scrub_error_keeps_stack_not_personal_data():
    event = {
        "request": {"url": "https://church.example/people/123?secret=token"},
        "user": {"email": "member@example.test"},
        "breadcrumbs": {"values": [{"message": "personal"}]},
        "contexts": {"trace": {"trace_id": "123", "data": {"secret": "private"}}, "other": {"name": "private"}},
        "exception": {"values": [{"type": "RuntimeError", "value": "private", "stacktrace": {
            "frames": [{"filename": "main.py", "lineno": 1, "vars": {"name": "private"}}]
        }}]},
    }
    clean = scrub_error(event, {})
    assert "private" not in str(clean)
    assert "request" not in clean and "user" not in clean
    assert clean["exception"]["values"][0]["stacktrace"]["frames"][0]["filename"] == "main.py"
    assert clean["contexts"] == {"trace": {"trace_id": "123"}}


def test_scrub_span_removes_sql_and_path():
    span = {"name": "/people/123", "attributes": {"sentry.op": "http.server", "url.full": "private",
            "db.statement": "private", "http.response.status_code": 200}}
    clean = scrub_span(span, {})
    assert clean["name"] == "http.server"
    assert clean["attributes"] == {"sentry.op": "http.server", "http.response.status_code": 200}
