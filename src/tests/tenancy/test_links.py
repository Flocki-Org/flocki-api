from src.app.domain_events.dispatch import email_origin, web_origin
from src.app.domain_events.email_limits import with_unsubscribe
from src.app.domain_events.email_transport import Message
from src.app.rosters.delivery import links
from src.app.tenancy.links import invite_link, tenant_link_origin


def test_generated_links_use_the_tenant_cloud_origin(monkeypatch):
    monkeypatch.setenv("FLOCKI_EMAIL_WEB_ORIGIN", "https://example.org")
    monkeypatch.setenv("FLOCKI_SLACK_WEB_ORIGIN", "https://flocki.test")
    monkeypatch.setenv("FLOCKI_SECRET_KEY", "test-key")

    assert tenant_link_origin() == "https://citychurch.flocki.cloud"
    assert email_origin() == "https://citychurch.flocki.cloud"
    assert web_origin("FLOCKI_SLACK_WEB_ORIGIN") == "https://citychurch.flocki.cloud"
    assert invite_link("invite-token") == "https://citychurch.flocki.cloud/accept-invite#token=invite-token"
    assert invite_link("reset-token", reset=True) == (
        "https://citychurch.flocki.cloud/accept-invite#token=reset-token&mode=reset"
    )
    assert links(email_origin(), "roster-token")[0][1].startswith(
        "https://citychurch.flocki.cloud/roster-reply#"
    )

    message = with_unsubscribe(Message("alex@example.org", "Hello", "Hello", "<body>Hello</body>"), 1)
    assert "https://citychurch.flocki.cloud/unsubscribe#" in message.html
    assert "/notifications/activity/" in (
        email_origin() + "/notifications/activity/access-key"
    )
