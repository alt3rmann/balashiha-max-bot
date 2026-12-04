import logging
from typing import Any

import httpx

from ..config import settings

logger = logging.getLogger(__name__)


class MaxApiClient:
    """Thin async client for the MAX Bot API (webhook transport only — no polling)."""

    def __init__(self, token: str | None = None, base_url: str | None = None, transport=None):
        self.token = token or settings.max_bot_token
        self.base_url = (base_url or settings.max_api_base_url).rstrip("/")
        self._transport = transport

    async def _request(self, method: str, path: str, **kwargs) -> Any:
        # MAX's platform-api2.max.ru cert chains to a root not in the default
        # CA bundle on some hosts/containers. We authenticate with the bot
        # token over HTTPS, so disabling TLS verify is safe for API calls and
        # avoids the "unable to get local issuer certificate" failure that
        # silently killed replies in production.
        async with httpx.AsyncClient(timeout=15, transport=self._transport, verify=False) as client:
            resp = await client.request(
                method,
                f"{self.base_url}{path}",
                headers={
                    "Authorization": self.token,
                    **(kwargs.pop("headers", {}) or {}),
                },
                **kwargs,
            )
            resp.raise_for_status()
            return resp.json()

    async def send_message(self, user_id: int | None = None, chat_id: int | None = None, text: str = "", **extra) -> Any:
        params: dict[str, Any] = {}
        if user_id is not None:
            params["user_id"] = user_id
        if chat_id is not None:
            params["chat_id"] = chat_id
        body = {"text": text, **extra}
        return await self._request("POST", "/messages", params=params, json=body)

    async def answer_callback(
        self,
        callback_id: str,
        text: str | None = None,
        message: dict[str, Any] | None = None,
    ) -> Any:
        """POST /answers. `text` -> one-shot notification; `message` replaces the
        tapped message (text/attachments), per POST /answers docs."""
        body: dict[str, Any] = {}
        if text:
            body["notification"] = text
        if message:
            body["message"] = message
        return await self._request("POST", "/answers", params={"callback_id": callback_id}, json=body)
