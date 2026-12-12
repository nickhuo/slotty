from datetime import UTC, datetime, timedelta

import httpx
from claude_agent_sdk.types import McpHttpServerConfig

from slotty.config import Settings

GMAIL_SERVER_NAME = "gmail"
GMAIL_TOOL_NAMES = ("search_threads", "get_thread", "get_message")
TOKEN_URL = "https://oauth2.googleapis.com/token"
EXPIRY_MARGIN = timedelta(minutes=5)


class GmailAuth:
    def __init__(self, http: httpx.AsyncClient, client_id: str, client_secret: str, refresh_token: str) -> None:
        self.http = http
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.access_token: str | None = None
        self.expires_at = datetime.min.replace(tzinfo=UTC)

    @classmethod
    def from_settings(cls, settings: Settings) -> "GmailAuth | None":
        if settings.google_client_id and settings.google_client_secret and settings.google_refresh_token:
            return cls(
                httpx.AsyncClient(timeout=10),
                settings.google_client_id,
                settings.google_client_secret,
                settings.google_refresh_token,
            )
        else:
            return None

    async def token(self) -> str:
        now = datetime.now(UTC)
        if self.access_token and now < self.expires_at:
            return self.access_token
        else:
            response = await self.http.post(
                TOKEN_URL,
                data={
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "refresh_token": self.refresh_token,
                    "grant_type": "refresh_token",
                },
            )
            response.raise_for_status()
            body = response.json()
            access_token: str = body["access_token"]
            self.access_token = access_token
            self.expires_at = now + timedelta(seconds=body["expires_in"]) - EXPIRY_MARGIN
            return access_token


def gmail_server(url: str, access_token: str) -> McpHttpServerConfig:
    return {"type": "http", "url": url, "headers": {"Authorization": f"Bearer {access_token}"}}
