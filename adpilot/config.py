"""Runtime configuration.

Everything that changes between the laptop demo and production lives here and is
read from environment variables (prefix ``ADPILOT_``) or a local ``.env`` file:

* which Amazon Ads API to talk to (the local mock or the real one),
* whether Claude is called at all (``offline`` mode needs no API key),
* the database, and
* the default hard limits the agent may never exceed.
"""
from __future__ import annotations

from enum import StrEnum
from functools import lru_cache

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

AMAZON_EU_HOST = "https://advertising-api-eu.amazon.com"  # India is served from the EU host
MOCK_HOST = "http://127.0.0.1:8100"


class AmazonMode(StrEnum):
    MOCK = "mock"
    REAL = "real"


class AIMode(StrEnum):
    OFFLINE = "offline"  # template explanations, no network, no key
    CLAUDE = "claude"


class HardLimits(BaseSettings):
    """Limits enforced in code just before any change is sent to Amazon."""

    model_config = SettingsConfigDict(env_prefix="ADPILOT_", env_file=".env", extra="ignore")

    max_bid_change_pct: float = Field(0.20, gt=0, le=1.0)
    """Largest bid change allowed in one step, as a fraction of the current bid."""

    daily_spend_ceiling_pct: float = Field(1.10, ge=1.0, le=2.0)
    """Daily spend may not exceed this multiple of the account's daily budget."""

    min_bid: float = Field(1.0, gt=0)
    """Amazon India minimum keyword bid in INR."""

    max_budget_change_pct: float = Field(0.25, gt=0, le=1.0)
    """Largest daily-budget change allowed in one step."""

    max_bid: float = Field(150.0, gt=0)
    """Highest keyword bid the agent may set (INR)."""

    min_clicks_for_bid_change: int = Field(15, ge=1)
    """Minimum clicks in the lookback before a bid is changed on performance."""

    max_actions_per_day: int = Field(200, ge=0)
    """Per-account cap on agent changes per day."""

    kill_switch: bool = False
    """When true, the agent makes no changes at all (it still monitors and alerts)."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ADPILOT_", env_file=".env", extra="ignore")

    amazon_mode: AmazonMode = AmazonMode.MOCK
    amazon_base_url: str = MOCK_HOST
    amazon_client_id: str = "adpilot-mock-client"
    amazon_client_secret: SecretStr = SecretStr("mock-secret")
    amazon_refresh_token: SecretStr = SecretStr("mock-refresh-token")

    ai_mode: AIMode = AIMode.OFFLINE
    anthropic_api_key: SecretStr | None = None
    ai_model: str = "claude-opus-5-5"
    ai_chat_model: str = "claude-sonnet-5-5"

    database_url: str = "postgresql+psycopg://adpilot:adpilot@127.0.0.1:5432/adpilot"

    limits: HardLimits = Field(default_factory=HardLimits)

    @model_validator(mode="after")
    def _check(self) -> Settings:
        if self.ai_mode is AIMode.CLAUDE and not (
            self.anthropic_api_key and self.anthropic_api_key.get_secret_value()
        ):
            raise ValueError("ADPILOT_AI_MODE=claude needs ADPILOT_ANTHROPIC_API_KEY")
        if self.amazon_mode is AmazonMode.REAL and self.amazon_base_url == MOCK_HOST:
            # Switching to the real API should be one setting; pick the India host for it.
            self.amazon_base_url = AMAZON_EU_HOST
        return self

    @property
    def ai_enabled(self) -> bool:
        return self.ai_mode is AIMode.CLAUDE


@lru_cache
def get_settings() -> Settings:
    return Settings()
