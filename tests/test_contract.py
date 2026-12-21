"""Step D14 contract tests: the same read-only checks run against the mock (always) and
against the real Amazon Ads API (when ADPILOT_CONTRACT_REAL=1 and .env holds a real
connection, on a computer that can reach Amazon). Also covers the connect script."""
import json
import os
import stat
from urllib.parse import parse_qs

import httpx
import pytest

from adpilot import connect
from adpilot.amazon.client import AmazonAdsClient
from adpilot.config import Settings
from adpilot.contract import passed, run_checks
from tests.test_monitors import Autopilot
from tests.test_pipeline import engine  # noqa: F401


def test_mock_passes_the_contract(engine):  # noqa: F811
    a = Autopilot(engine)  # setup has subscribed to Marketing Stream
    checks = run_checks(a.client, a.client.s, today=a.clock.now().date())
    for c in checks:
        print(c.line())
    assert passed(checks)
    assert all(c.ok for c in checks), [c.line() for c in checks if not c.ok]
    assert any("rows for" in c.detail for c in checks)


@pytest.mark.skipif(os.environ.get("ADPILOT_CONTRACT_REAL") != "1",
                    reason="set ADPILOT_CONTRACT_REAL=1 to run against the real API")
def test_real_api_passes_the_contract():
    s = Settings()
    assert s.amazon_mode == "real", "ADPILOT_AMAZON_MODE must be real"
    api = AmazonAdsClient(s, http=httpx.Client(base_url=s.amazon_base_url, timeout=60))
    checks = run_checks(api, s)
    for c in checks:
        print(c.line())
    assert passed(checks)


def test_contract_reports_a_report_that_does_not_match(engine):  # noqa: F811
    a = Autopilot(engine)
    real_get = a.client.get_report

    def renamed(*args, **kw):  # e.g. Amazon renames a column
        return [{("spend" if k == "cost" else k): v for k, v in r.items()}
                for r in real_get(*args, **kw)]
    a.client.get_report = renamed
    checks = run_checks(a.client, a.client.s, today=a.clock.now().date())
    bad = [c for c in checks if not c.ok]
    assert not passed(checks) and bad[0].name.startswith("Daily report")
    assert "missing cost" in bad[0].detail


# ---------------------------------------------------------------- connect login
def test_login_saves_a_private_env_and_starts_read_only(tmp_path):
    env = tmp_path / ".env"
    env.write_text("ADPILOT_DATABASE_URL=postgresql+psycopg://x/y\n")
    seen = {}

    def lwa(req):
        seen.update({k: v[0] for k, v in parse_qs(req.content.decode()).items()})
        return httpx.Response(200, json={"refresh_token": "Atzr|real", "access_token": "a",
                                         "expires_in": 3600})

    def ads(req):
        if req.url.path == "/auth/o2/token":
            return httpx.Response(200, json={"access_token": "a", "expires_in": 3600})
        return httpx.Response(200, json=[
            {"profileId": 11, "countryCode": "UK", "accountInfo": {"name": "UK brand"}},
            {"profileId": 22, "countryCode": "IN", "accountInfo": {"name": "Test brand",
                                                                   "type": "seller"}}])
    answers = iter(["amzn1.client", None, "1"])
    out: list[str] = []

    def ask(prompt):
        a = next(answers)
        if a is None:  # the consent step: pretend Amazon redirected the browser
            url = next(o for o in out if "eu.account.amazon.com" in o).split()[-1]
            st = parse_qs(url.split("?", 1)[1])["state"][0]
            return f"https://amazon.com/?code=CODE123&scope=x&state={st}"
        return a
    connect.login(env, "https://amazon.com",
                  http=httpx.Client(transport=httpx.MockTransport(lwa)),
                  api_http=httpx.Client(base_url="https://advertising-api-eu.amazon.com",
                                        transport=httpx.MockTransport(ads)),
                  ask=ask, ask_secret=lambda _: "s3cret", say=out.append)
    assert seen["code"] == "CODE123" and seen["grant_type"] == "authorization_code"
    saved = connect.read_env(env)
    assert saved["ADPILOT_AMAZON_MODE"] == "real"
    assert saved["ADPILOT_AMAZON_WRITES"] == "false"
    assert saved["ADPILOT_AMAZON_REFRESH_TOKEN"] == "Atzr|real"
    assert json.loads(saved["ADPILOT_AMAZON_PROFILE_IDS"]) == [22]  # India only
    assert saved["ADPILOT_DATABASE_URL"] == "postgresql+psycopg://x/y"  # kept
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    assert not any("s3cret" in o or "Atzr|real" in o for o in out)  # never printed
    s = Settings(_env_file=str(env))
    assert s.amazon_profile_ids == [22] and not s.writes_allowed


def test_login_rejects_an_address_from_another_sign_in():
    with pytest.raises(SystemExit):
        connect.code_from_redirect("https://amazon.com/?code=X&state=other", "mine")
    assert connect.code_from_redirect("  RAWCODE ", "mine") == "RAWCODE"
