import asyncio
import json

import httpx
import pytest
from cryptography.fernet import Fernet

from src.app.domain_events import slack_transport as slack


CHANNEL = "CWORK"
BOT = "UBOT"
APPROVED = "UTRUSTED"
INFO = {"id": CHANNEL, "is_member": True, "is_private": True}


@pytest.fixture
def app(monkeypatch):
    key = Fernet.generate_key()
    monkeypatch.setenv("FLOCKI_SLACK_KEY", key.decode())
    return {"enabled": True, "bot": BOT, "token": Fernet(key).encrypt(b"test-token").decode()}


def mock_slack(monkeypatch, handler):
    requests = []
    client = httpx.AsyncClient

    def mock(request):
        requests.append(request)
        assert request.url.host == "slack.com"
        assert request.headers["Authorization"] == "Bearer test-token"
        result = handler(request)
        if isinstance(result, httpx.Response):
            return result
        return httpx.Response(200, json={"ok": True, **result})

    def factory(**kwargs):
        assert kwargs["follow_redirects"] is False
        assert kwargs["trust_env"] is False
        return client(transport=httpx.MockTransport(mock), **kwargs)

    monkeypatch.setattr(slack.httpx, "AsyncClient", factory)
    return requests


def test_allowed_subset_posts_only_a_generic_notice(app, monkeypatch):
    def handler(request):
        if request.url.path.endswith("conversations.info"):
            return {"channel": INFO}
        if request.url.path.endswith("conversations.members"):
            if request.url.params.get("cursor") is None:
                return {"members": [BOT], "response_metadata": {"next_cursor": "second"}}
            assert request.url.params["cursor"] == "second"
            return {"members": [APPROVED], "response_metadata": {"next_cursor": ""}}
        assert request.url.path.endswith("chat.postMessage")
        assert json.loads(request.content) == {
            "channel": CHANNEL, "text": "Flocki: Sermon created", "mrkdwn": False,
            "unfurl_links": False, "unfurl_media": False,
        }
        return {}

    requests = mock_slack(monkeypatch, handler)
    asyncio.run(slack.send_notice(app, CHANNEL, label="Sermon created",
                                  trusted_members={APPROVED, "UAWAY"}))
    assert [r.method for r in requests] == ["GET", "GET", "GET", "POST"]


@pytest.mark.parametrize("flag", slack._UNSAFE_FLAGS)
def test_unsafe_channel_is_never_posted_to(app, monkeypatch, flag):
    requests = mock_slack(monkeypatch, lambda _: {"channel": {**INFO, flag: True}})
    with pytest.raises(slack.SlackBlocked):
        asyncio.run(slack.send_notice(app, CHANNEL, label="Sermon created"))
    assert len(requests) == 1


def test_outsider_on_later_page_blocks_post(app, monkeypatch):
    def handler(request):
        if request.url.path.endswith("conversations.info"):
            return {"channel": INFO}
        if request.url.params.get("cursor") is None:
            return {"members": [BOT, APPROVED], "response_metadata": {"next_cursor": "second"}}
        return {"members": ["UOUTSIDER"]}

    requests = mock_slack(monkeypatch, handler)
    with pytest.raises(slack.SlackBlocked):
        asyncio.run(slack.send_notice(app, CHANNEL, label="Sermon created", trusted_members={APPROVED}))
    assert [r.method for r in requests] == ["GET", "GET", "GET"]


def test_repeated_pagination_cursor_fails_closed(app, monkeypatch):
    def handler(request):
        if request.url.path.endswith("conversations.info"):
            return {"channel": INFO}
        return {"members": [BOT], "response_metadata": {"next_cursor": "same"}}

    requests = mock_slack(monkeypatch, handler)
    with pytest.raises(slack.SlackBlocked):
        asyncio.run(slack.send_notice(app, CHANNEL, label="Sermon created", trusted_members={APPROVED}))
    assert [r.method for r in requests] == ["GET", "GET", "GET"]


def test_relaxed_route_skips_member_listing_and_accepts_local_public_channel(app, monkeypatch):
    def handler(request):
        if request.method == "GET":
            assert request.url.path.endswith("conversations.info")
            return {"channel": {**INFO, "is_private": False}}
        return {}

    requests = mock_slack(monkeypatch, handler)
    asyncio.run(slack.send_notice(app, CHANNEL, label="Sermon created"))
    assert [r.method for r in requests] == ["GET", "POST"]


def test_retry_after_and_redirects(app, monkeypatch):
    requests = mock_slack(monkeypatch, lambda _: httpx.Response(429, headers={"Retry-After": "321"}))
    with pytest.raises(slack.SlackRetry) as captured:
        asyncio.run(slack.send_notice(app, CHANNEL, label="Sermon created"))
    assert captured.value.retry_after == 321
    assert len(requests) == 1


def test_redirect_is_not_followed(app, monkeypatch):
    requests = mock_slack(monkeypatch, lambda _: httpx.Response(
        302, headers={"location": "https://example.com"}))
    with pytest.raises(slack.SlackBlocked):
        asyncio.run(slack.send_notice(app, CHANNEL, label="Sermon created"))
    assert len(requests) == 1


def test_only_verified_user_id_shape_is_usable_as_a_dm_destination(app, monkeypatch):
    def handler(request):
        assert request.url.path.endswith("chat.postMessage")
        assert json.loads(request.content) == {
            "channel": "USELECTED", "text": "Flocki: Person added", "mrkdwn": False,
            "unfurl_links": False, "unfurl_media": False,
        }
        return {}

    requests = mock_slack(monkeypatch, handler)
    asyncio.run(slack.send_notice(app, "USELECTED", label="Person added", direct_message=True))
    assert [r.method for r in requests] == ["POST"]
    with pytest.raises(slack.SlackBlocked):
        asyncio.run(slack.send_notice(app, CHANNEL, label="Person added", direct_message=True))
    assert len(requests) == 1


def test_private_dm_receipt_link_does_not_unfurl_or_reveal_the_item(app, monkeypatch):
    def handler(request):
        assert request.url.path.endswith("chat.postMessage")
        data = json.loads(request.content)
        assert data["channel"] == "USELECTED"
        assert data["text"] == "Flocki: You have a new notification"
        assert data["unfurl_links"] is False and data["unfurl_media"] is False
        assert data["blocks"][1]["text"]["text"] == (
            "<https://demo.example/notifications/activity/opaque-receipt|Open in Flocki>"
        )
        return {}

    sent = mock_slack(monkeypatch, handler)
    asyncio.run(slack.send_notice(app, "USELECTED", label="You have a new notification", direct_message=True,
                                  open_link="https://demo.example/notifications/activity/opaque-receipt"))
    assert len(sent) == 1


def test_roster_actions_are_dm_only_and_do_not_unfurl(app, monkeypatch):
    links = [(name, "https://church.example/roster-reply#" + name + ".private")
             for name in ["Accept", "Tentative", "Decline"]]

    def handler(request):
        data = json.loads(request.content)
        assert data["channel"] == "USELECTED"
        assert data["blocks"][0]["text"]["type"] == "plain_text"
        choices = data["blocks"][1]["text"]["text"]
        assert all(f"<{url}|{name}>" in choices for name, url in links)
        assert not data["unfurl_links"] and not data["unfurl_media"]
        return {}

    sent = mock_slack(monkeypatch, handler)
    with pytest.raises(slack.SlackBlocked):
        asyncio.run(slack.send_notice(app, CHANNEL, label="Welcome", roster_links=links))
    asyncio.run(slack.send_notice(app, "USELECTED", label="Welcome", direct_message=True, roster_links=links))
    assert len(sent) == 1
