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
    amazon_writes: bool | None = None
    """Send changes to Amazon. Defaults to on with the mock and OFF with the real API, so
    a first live connection is read-only ("shadow mode": AdPilot decides and explains,
    but sends nothing) until this is set to true."""
    amazon_profile_ids: list[int] = Field(default_factory=list)
    """Real API: only these advertising profiles (empty = every India profile)."""
    amazon_stream_queue_url: str | None = None
    """Real API: the SQS queue Marketing Stream delivers to (empty = reports only)."""
    amazon_stream_destination_arn: str | None = None
    amazon_aws_region: str = "eu-west-1"
    amazon_sp_client_id: str | None = None
    """Real API: the Selling Partner API app (a separate registration from the Ads app)."""
    amazon_sp_client_secret: SecretStr | None = None
    amazon_sp_refresh_token: SecretStr | None = None

    ai_mode: AIMode = AIMode.OFFLINE
    anthropic_api_key: SecretStr | None = None
    ai_model: str = "claude-opus-5-5"
    ai_chat_model: str = "claude-opus-5-5"

    agent_name: str = "Asha"
    """The name AdPilot works under in chats and meetings. It still says it is an AI if asked."""
    agent_role: str = "account executive"
    work_start: str = "09:30"
    """Working hours for routine messages (morning plan, end-of-day update, non-urgent news).
    AdPilot keeps working round the clock; urgent alerts go out at any hour."""
    work_end: str = "18:30"
    work_days: str = "0,1,2,3,4,5"
    """Days with routine messages, 0 = Monday."""

    teams_meeting_organizers: str | None = None
    """Teams meetings: Entra user ids (comma-separated) whose meeting transcripts AdPilot
    reads. Uses the bot's app registration (CLIENT_ID, CLIENT_SECRET, TENANT_ID)."""
    zoom_account_id: str | None = None
    zoom_client_id: str | None = None
    zoom_client_secret: SecretStr | None = None
    google_client_id: str | None = None
    google_client_secret: SecretStr | None = None
    google_refresh_token: SecretStr | None = None
    meeting_recap_to: str | None = None
    """Where meeting recaps go: a chat id such as "teams:19:...@thread.v2"; empty = the
    dashboard's team chat."""

    smtp_host: str | None = None
    """Client emails (weekly reports). Without it, emails wait in the dashboard's outbox."""
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: SecretStr | None = None
    email_from: str = "AdPilot <reports@adpilot.local>"
    email_daily_cap: int = 10
    """Most client emails per brand per day, whatever the schedule asks for."""

    database_url: str = "postgresql+psycopg://adpilot:adpilot@127.0.0.1:5432/adpilot"

    limits: HardLimits = Field(default_factory=HardLimits)

    @model_validator(mode="after")
    def _check(self) -> Settings:
        if self.amazon_mode is AmazonMode.REAL and self.amazon_base_url == MOCK_HOST:
            # Switching to the real API should be one setting; pick the India host for it.
            self.amazon_base_url = AMAZON_EU_HOST
        return self

    @property
    def writes_allowed(self) -> bool:
        if self.amazon_writes is not None:
            return self.amazon_writes
        return self.amazon_mode is AmazonMode.MOCK

    @property
    def ai_enabled(self) -> bool:
        return self.ai_mode is AIMode.CLAUDE


@lru_cache
def get_settings() -> Settings:
    return Settings()
