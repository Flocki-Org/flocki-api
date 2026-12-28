"""Native async Slack delivery for generic, catalogue-defined notices."""
import asyncio
import os
import re

import httpx
from cryptography.fernet import Fernet, InvalidToken


class SlackBlocked(Exception):
    """Permanent configuration, audience, or Slack request failure."""


class SlackRetry(Exception):
    def __init__(self, retry_after: int | None = None, *, uncertain: bool = False):
        super().__init__("Slack delivery temporarily unavailable")
        self.retry_after = retry_after
        self.uncertain = uncertain


_BASE = "https://slack.com/api/"
_CHANNEL = re.compile(r"[CG][A-Z0-9]{1,32}")
_MEMBER = re.compile(r"[UW][A-Z0-9]{1,32}")
_UNSAFE_FLAGS = (
    "is_archived", "is_shared", "is_ext_shared", "is_org_shared",
    "is_pending_ext_shared", "is_im", "is_mpim",
)
_TRANSIENT = {
    "ratelimited", "rate_limited", "internal_error", "fatal_error",
    "request_timeout", "service_unavailable", "temporarily_unavailable",
}
_MAX_PAGES = 10


def _retry_after(value: str | None) -> int | None:
    if value and re.fullmatch(r"[0-9]{1,9}", value):
        return max(1, int(value))
    return None


async def _call(client: httpx.AsyncClient, endpoint: str, *, params=None, payload=None) -> dict:
    try:
        if payload is None:
            response = await client.get(_BASE + endpoint, params=params)
        else:
            response = await client.post(_BASE + endpoint, json=payload)
    except httpx.RequestError:
        raise SlackRetry(uncertain=True) from None
    if response.status_code == 429:
        raise SlackRetry(_retry_after(response.headers.get("Retry-After")))
    if response.status_code >= 500 or response.status_code == 408:
        raise SlackRetry()
    if not response.is_success:
        raise SlackBlocked("Slack rejected the request")
    try:
        data = response.json()
    except ValueError:
        raise SlackRetry() from None
    if not isinstance(data, dict):
        raise SlackRetry()
    if data.get("ok") is not True:
        error = data.get("error")
        if isinstance(error, str) and error in _TRANSIENT:
            raise SlackRetry(_retry_after(response.headers.get("Retry-After")))
        raise SlackBlocked("Slack rejected the request")
    return data


async def _check_trusted(
    client: httpx.AsyncClient, channel: str, bot: str, allowed: set[str]
) -> None:
    cursor = ""
    seen_cursors = set()
    for _ in range(_MAX_PAGES):
        params = {"channel": channel, "limit": 200}
        if cursor:
            params["cursor"] = cursor
        page = await _call(client, "conversations.members", params=params)
        members = page.get("members")
        if not isinstance(members, list) or any(not isinstance(member, str) for member in members):
            raise SlackBlocked("Slack channel membership could not be verified")
        if any(member != bot and member not in allowed for member in members):
            raise SlackBlocked("Slack channel contains unapproved members")
        metadata = page.get("response_metadata", {})
        if not isinstance(metadata, dict):
            raise SlackBlocked("Slack channel membership could not be verified")
        cursor = metadata.get("next_cursor", "")
        if cursor == "":
            return
        if not isinstance(cursor, str) or len(cursor) > 1024 or cursor in seen_cursors:
            break
        seen_cursors.add(cursor)
    raise SlackBlocked("Slack channel membership could not be verified")


async def send_notice(
    config: dict, channel: str, *, label: str, trusted_members: set[str] | None = None,
    direct_message: bool = False, open_link: str | None = None,
    roster_links: list[tuple[str, str]] | None = None,
) -> str | None:
    """Send catalogue notices or a personal invitation exclusively by DM.

    Callers must first check the rule against their current tenant, group and
    approved Slack route. An uncertain network result is safe to retry but may
    have been accepted by Slack before the response was lost.
    """
    from src.app.i18n import tr
    from src.app.tenancy.context import current_tenant

    tenant = current_tenant()
    if tenant is not None and tenant.is_demo:
        raise SlackBlocked("External delivery is disabled in demo workspaces")
    if roster_links and not direct_message:
        raise SlackBlocked("Roster invitations require a direct message")
    pattern = _MEMBER if direct_message else _CHANNEL
    if not config.get("enabled") or not pattern.fullmatch(channel):
        raise SlackBlocked("Slack delivery is disabled or the channel is invalid")
    if direct_message and trusted_members is not None:
        raise SlackBlocked("Channel audience cannot be used for a direct message")
    bot = config.get("bot")
    if trusted_members is not None and (not bot or not trusted_members):
        raise SlackBlocked("Slack has no verified audience")
    key, encrypted = os.environ.get("FLOCKI_SLACK_KEY"), config.get("token")
    if not key or not isinstance(encrypted, str):
        raise SlackBlocked("Slack credentials are unavailable")
    try:
        token = Fernet(key.encode()).decrypt(encrypted.encode()).decode()
    except (ValueError, InvalidToken):
        raise SlackBlocked("Slack credentials are invalid") from None

    try:
        async with asyncio.timeout(20), httpx.AsyncClient(
            headers={"Authorization": "Bearer " + token},
            timeout=httpx.Timeout(5.0),
            follow_redirects=False,
            trust_env=False,
        ) as client:
            if not direct_message:
                response = await _call(client, "conversations.info", params={"channel": channel})
                info = response.get("channel")
                if (
                    not isinstance(info, dict) or info.get("id") != channel
                    or info.get("is_member") is not True
                    or any(info.get(flag) for flag in _UNSAFE_FLAGS)
                    or (trusted_members is not None and info.get("is_private") is not True)
                ):
                    raise SlackBlocked("Slack channel is unavailable or unsafe")
                if trusted_members is not None:
                    await _check_trusted(client, channel, bot, trusted_members)

            payload = {
                "channel": channel, "text": f"Flocki: {label}", "mrkdwn": False,
                "unfurl_links": False, "unfurl_media": False,
            }
            if direct_message and roster_links:
                payload["blocks"] = [
                    {"type": "section", "text": {"type": "plain_text", "text": payload["text"]}},
                    {"type": "section", "text": {"type": "mrkdwn", "text": "    ·    ".join(
                        f"<{url}|{name}>" for name, url in roster_links)}},
                    {"type": "context", "elements": [{"type": "plain_text",
                        "text": "Confirm your first reply without signing in. Changes require a Flocki login."}]},
                ]
            elif direct_message and open_link:
                payload["blocks"] = [
                    {"type": "section", "text": {"type": "plain_text", "text": payload["text"]}},
                    {"type": "section", "text": {"type": "mrkdwn", "text": f"<{open_link}|{tr('Open in Flocki')}>"}},
                ]
            posted = await _call(client, "chat.postMessage", payload=payload)
            return posted.get("ts") if isinstance(posted, dict) else None
    except TimeoutError:
        raise SlackRetry(uncertain=True) from None
