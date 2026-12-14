from datetime import datetime, timedelta
from urllib.parse import quote, urlencode

import httpx
from pydantic import BaseModel

from slotty.calcom import error_message
from slotty.config import Settings


class Tokens(BaseModel):
    access_token: str
    refresh_token: str
    expires_in: int

    def expires_at(self, now: datetime) -> datetime:
        return now + timedelta(seconds=self.expires_in)


class OAuthError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"cal.com returned HTTP {status_code}: {message}")
        self.status_code = status_code


def authorize_url(settings: Settings, state: str) -> str:
    query = {
        "client_id": settings.cal_oauth_client_id,
        "redirect_uri": settings.cal_oauth_redirect_uri,
        "scope": "BOOKING_READ BOOKING_WRITE EVENT_TYPE_READ",
        "state": state,
    }
    return f"{settings.cal_oauth_authorize_url}?{urlencode(query, quote_via=quote)}"


async def request_tokens(http: httpx.AsyncClient, settings: Settings, grant: dict[str, str]) -> Tokens:
    response = await http.post(
        "/auth/oauth2/token",
        json={"client_id": settings.cal_oauth_client_id, "client_secret": settings.cal_oauth_client_secret} | grant,
    )
    if response.is_success:
        return Tokens.model_validate(response.json())
    else:
        raise OAuthError(response.status_code, error_message(response))


async def exchange_code(http: httpx.AsyncClient, settings: Settings, code: str) -> Tokens:
    grant = {"grant_type": "authorization_code", "code": code, "redirect_uri": settings.cal_oauth_redirect_uri}
    return await request_tokens(http, settings, grant)


async def refresh_tokens(http: httpx.AsyncClient, settings: Settings, refresh_token: str) -> Tokens:
    return await request_tokens(http, settings, {"grant_type": "refresh_token", "refresh_token": refresh_token})
