"""Async Telegram delivery for catalogue notices. Never logs tokens or bodies."""
from __future__ import annotations

import html
import logging

import httpx

from src.app.telegram.crypto import decrypt_token, redact

log = logging.getLogger(__name__)
LIMIT = 4096
TIMEOUT = 8


class TelegramBlocked(Exception):
    """Permanent configuration, destination, or Telegram request failure."""

    def __init__(self, message="Telegram delivery is unavailable", *, unhealthy=False,
                 blocked_user=None, removed_chat=None):
        super().__init__(message)
        self.unhealthy = unhealthy
        self.blocked_user = blocked_user
        self.removed_chat = removed_chat


class TelegramRetry(Exception):
    def __init__(self, retry_after: int | None = None, *, uncertain: bool = False, migrate_to=None):
        super().__init__("Telegram delivery temporarily unavailable")
        self.retry_after = retry_after
        self.uncertain = uncertain
        self.migrate_to = migrate_to


def escape(text: str) -> str:
    return html.escape(text or "", quote=False)


def split_message(text: str, limit: int = LIMIT) -> list[str]:
    value = text or ""
    if len(value) <= limit:
        return [value]
    chunks = []
    rest = value
    while rest:
        if len(rest) <= limit:
            chunks.append(rest)
            break
        window = rest[:limit]
        cut = max(window.rfind("\n"), window.rfind(" "))
        if cut < limit // 2:
            cut = limit
        chunk = rest[:cut]
        amp = chunk.rfind("&")
        if amp != -1 and ";" not in chunk[amp:]:
            cut = amp or cut
            chunk = rest[:cut]
        chunks.append(chunk.rstrip() or rest[:limit])
        rest = rest[len(chunks[-1]):].lstrip()
    return chunks


def _retry_after(data: dict, headers) -> int | None:
    params = data.get("parameters") if isinstance(data, dict) else None
    if isinstance(params, dict) and type(params.get("retry_after")) is int:
        return max(1, params["retry_after"])
    raw = headers.get("Retry-After") if headers is not None else None
    if raw and str(raw).isdigit():
        return max(1, int(raw))
    return None


def classify_error(status_code: int, data: dict | None, *, chat_id=None, user_id=None):
    payload = data if isinstance(data, dict) else {}
    description = str(payload.get("description") or "").lower()
    error_code = payload.get("error_code") or status_code
    params = payload.get("parameters") if isinstance(payload.get("parameters"), dict) else {}
    if error_code == 429 or status_code == 429:
        return TelegramRetry(_retry_after(payload, None))
    if status_code >= 500 or error_code >= 500 or status_code == 408:
        return TelegramRetry()
    if error_code == 401 or "unauthorized" in description:
        return TelegramBlocked("Telegram credentials were rejected", unhealthy=True)
    if params.get("migrate_to_chat_id"):
        return TelegramRetry(migrate_to=int(params["migrate_to_chat_id"]))
    if "blocked by the user" in description or "user is deactivated" in description:
        return TelegramBlocked("Telegram user blocked the bot", blocked_user=user_id or chat_id)
    if "bot was kicked" in description or "chat not found" in description or "bot is not a member" in description:
        return TelegramBlocked("Telegram bot was removed from the chat", removed_chat=chat_id)
    if "can't parse" in description or "message is too long" in description or error_code == 400:
        return TelegramBlocked("Telegram rejected the message content")
    return TelegramBlocked("Telegram rejected the request")


async def send_message(token_encrypted: str, chat_id: int, text: str, *, thread_id=None, user_id=None,
                       reply_markup=None):
    from src.app.tenancy.context import current_tenant

    tenant = current_tenant()
    if tenant is not None and tenant.is_demo:
        raise TelegramBlocked("External delivery is disabled in demo workspaces")
    try:
        token = decrypt_token(token_encrypted)
    except Exception:
        raise TelegramBlocked("Telegram credentials are unavailable", unhealthy=True) from None
    chunks = split_message(text)
    last_id = None
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(TIMEOUT), follow_redirects=False, trust_env=False) as client:
            for chunk in chunks:
                payload = {
                    "chat_id": chat_id,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                }
                if thread_id:
                    payload["message_thread_id"] = thread_id
                if reply_markup and chunk == chunks[-1]:
                    payload["reply_markup"] = reply_markup
                try:
                    response = await client.post(url, json=payload)
                except httpx.RequestError:
                    log.warning("Telegram sendMessage failed")
                    raise TelegramRetry(uncertain=True) from None
                try:
                    data = response.json()
                except ValueError:
                    raise TelegramRetry() from None
                if response.status_code == 429 or (isinstance(data, dict) and data.get("error_code") == 429):
                    raise TelegramRetry(_retry_after(data if isinstance(data, dict) else {}, response.headers))
                if not isinstance(data, dict) or data.get("ok") is not True:
                    raise classify_error(response.status_code, data if isinstance(data, dict) else {},
                                         chat_id=chat_id, user_id=user_id)
                result = data.get("result") if isinstance(data.get("result"), dict) else {}
                last_id = result.get("message_id")
    except TimeoutError:
        raise TelegramRetry(uncertain=True) from None
    except (TelegramBlocked, TelegramRetry):
        raise
    except Exception as exc:
        log.warning("Telegram sendMessage failed (%s)", type(exc).__name__)
        raise TelegramRetry(uncertain=True) from None
    return str(last_id) if last_id is not None else None


async def edit_message(token_encrypted: str, chat_id: int, message_id: int, text: str, *, reply_markup=None):
    from src.app.tenancy.context import current_tenant

    tenant = current_tenant()
    if tenant is not None and tenant.is_demo:
        raise TelegramBlocked("External delivery is disabled in demo workspaces")
    try:
        token = decrypt_token(token_encrypted)
    except Exception:
        raise TelegramBlocked("Telegram credentials are unavailable", unhealthy=True) from None
    payload = {
        "chat_id": chat_id,
        "message_id": int(message_id),
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    url = f"https://api.telegram.org/bot{token}/editMessageText"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(TIMEOUT), follow_redirects=False, trust_env=False) as client:
            try:
                response = await client.post(url, json=payload)
            except httpx.RequestError:
                log.warning("Telegram editMessageText failed")
                raise TelegramRetry(uncertain=True) from None
            try:
                data = response.json()
            except ValueError:
                raise TelegramRetry() from None
            if response.status_code == 429 or (isinstance(data, dict) and data.get("error_code") == 429):
                raise TelegramRetry(_retry_after(data if isinstance(data, dict) else {}, response.headers))
            if not isinstance(data, dict) or data.get("ok") is not True:
                description = str((data or {}).get("description") or "").lower() if isinstance(data, dict) else ""
                if "message is not modified" in description:
                    return str(message_id)
                raise classify_error(response.status_code, data if isinstance(data, dict) else {}, chat_id=chat_id)
    except TimeoutError:
        raise TelegramRetry(uncertain=True) from None
    except (TelegramBlocked, TelegramRetry):
        raise
    except Exception as exc:
        log.warning("Telegram editMessageText failed (%s)", type(exc).__name__)
        raise TelegramRetry(uncertain=True) from None
    return str(message_id)


def sanitise(value) -> str:
    return redact(value)
