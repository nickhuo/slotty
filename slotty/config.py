from functools import lru_cache
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    cal_api_key: str
    cal_event_type_id: int
    user_timezone: str = "America/Los_Angeles"
    cal_api_base_url: str = "https://api.cal.com/v2"
    database_url: str
    slotty_model: str = "claude-opus-5-5"
    slotty_effort: Literal["low", "medium", "high", "xhigh", "max"] = "low"
    slotty_max_turns: int = 12
    slotty_work_dir: str = "/tmp/slotty"
    claude_config_dir: str | None = None
    anthropic_api_key: str | None = None
    google_client_id: str | None = None
    google_client_secret: str | None = None
    google_refresh_token: str | None = None
    gmail_mcp_url: str = "https://gmailmcp.googleapis.com/mcp/v1self"

    @property
    def timezone(self) -> ZoneInfo:
        return ZoneInfo(self.user_timezone)


@lru_cache
def get_settings() -> Settings:
    return Settings()  # pyright: ignore[reportCallIssue]
