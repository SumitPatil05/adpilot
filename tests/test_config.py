import pytest

from adpilot.config import AMAZON_EU_HOST, AIMode, AmazonMode, Settings


def test_defaults_are_mock_and_offline(monkeypatch):
    for k in ("ADPILOT_AMAZON_MODE", "ADPILOT_AI_MODE", "ADPILOT_AMAZON_BASE_URL"):
        monkeypatch.delenv(k, raising=False)
    s = Settings(_env_file=None)
    assert s.amazon_mode is AmazonMode.MOCK
    assert s.ai_mode is AIMode.OFFLINE and not s.ai_enabled
    assert s.limits.max_bid_change_pct == 0.20
    assert s.limits.daily_spend_ceiling_pct == 1.10
    assert s.limits.kill_switch is False


def test_claude_mode_with_key_or_cli_sign_in(monkeypatch):
    # without a key the Anthropic SDK uses `ant auth login` (or ANTHROPIC_API_KEY)
    monkeypatch.setenv("ADPILOT_AI_MODE", "claude")
    monkeypatch.delenv("ADPILOT_ANTHROPIC_API_KEY", raising=False)
    assert Settings(_env_file=None).ai_enabled
    monkeypatch.setenv("ADPILOT_ANTHROPIC_API_KEY", "sk-test")
    assert Settings(_env_file=None).anthropic_api_key.get_secret_value() == "sk-test"


def test_real_mode_switches_to_india_host(monkeypatch):
    monkeypatch.delenv("ADPILOT_AMAZON_BASE_URL", raising=False)
    monkeypatch.setenv("ADPILOT_AMAZON_MODE", "real")
    assert Settings(_env_file=None).amazon_base_url == AMAZON_EU_HOST


def test_limits_from_env(monkeypatch):
    monkeypatch.setenv("ADPILOT_MAX_BID_CHANGE_PCT", "0.1")
    monkeypatch.setenv("ADPILOT_KILL_SWITCH", "true")
    s = Settings(_env_file=None)
    assert s.limits.max_bid_change_pct == 0.1 and s.limits.kill_switch


def test_limits_reject_unsafe_values(monkeypatch):
    monkeypatch.setenv("ADPILOT_MAX_BID_CHANGE_PCT", "1.5")
    with pytest.raises(ValueError):
        Settings(_env_file=None)
