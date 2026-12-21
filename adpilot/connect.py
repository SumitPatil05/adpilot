"""Connect AdPilot to a real Amazon Ads account, then check the connection.

Run these on your own computer. Your secrets are written only to the .env file next to
this project (readable by you alone) and are never printed or sent anywhere except Amazon.

  python -m adpilot.connect login    # one time: sign in with Amazon and pick the account
  python -m adpilot.connect check    # health check: sign-in, accounts, data, report, stream

A new connection is read-only ("shadow mode"): AdPilot pulls data, decides and explains,
but sends no changes until you set ADPILOT_AMAZON_WRITES=true in .env.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import secrets
import stat
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from adpilot.amazon.client import REAL_LWA_URL

# India uses the EU (Europe) region of Amazon Ads: sign-in page and API host
CONSENT_URL = "https://eu.account.amazon.com/ap/oa"
ADS_SCOPE = "advertising::campaign_management"
DEFAULT_REDIRECT = "https://amazon.com"
LIVE_DB = "postgresql+psycopg://adpilot:adpilot@127.0.0.1:5432/adpilot_live"


# ------------------------------------------------------------------ .env file
def read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if line.strip() and not line.lstrip().startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return out


def write_env(path: Path, updates: dict[str, str]) -> None:
    """Merge ``updates`` into the .env file and make it readable by the owner only."""
    env = read_env(path) | updates
    body = "# AdPilot settings. Keep this file private: it holds your Amazon sign-in.\n"
    body += "".join(f"{k}={v}\n" for k, v in sorted(env.items()))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(body)
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


# --------------------------------------------------------- Login with Amazon
def consent_url(client_id: str, redirect_uri: str, state: str) -> str:
    return CONSENT_URL + "?" + urlencode({
        "client_id": client_id, "scope": ADS_SCOPE, "response_type": "code",
        "redirect_uri": redirect_uri, "state": state})


def code_from_redirect(pasted: str, state: str) -> str:
    """Accept either the whole address Amazon sent you to, or just the code."""
    pasted = pasted.strip()
    if "://" not in pasted:
        return pasted
    q = parse_qs(urlparse(pasted).query)
    if "error" in q:
        raise SystemExit(f"Amazon said: {q.get('error_description', q['error'])[0]}")
    if q.get("state", [state])[0] != state:
        raise SystemExit("That address is from a different sign-in. Please start again.")
    if "code" not in q:
        raise SystemExit("No code found in that address. Paste the full address bar.")
    return q["code"][0]


def exchange_code(http: httpx.Client, code: str, client_id: str, secret: str,
                  redirect_uri: str) -> str:
    r = http.post(REAL_LWA_URL, data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
        "client_id": client_id, "client_secret": secret})
    if r.status_code != 200:
        raise SystemExit(f"Amazon refused the sign-in code ({r.status_code}): {r.text[:300]}")
    return r.json()["refresh_token"]


def login(env_path: Path, redirect_uri: str, http: httpx.Client | None = None,
          api_http: httpx.Client | None = None, ask=input, ask_secret=getpass.getpass,
          say=print) -> dict[str, str]:
    from adpilot.amazon.client import AmazonAdsClient
    from adpilot.config import Settings
    from adpilot.contract import india_profiles

    http = http or httpx.Client(timeout=60)
    env = read_env(env_path)
    client_id = ask(f"Login with Amazon client ID [{env.get('ADPILOT_AMAZON_CLIENT_ID', '')}]: "
                    ).strip() or env.get("ADPILOT_AMAZON_CLIENT_ID", "")
    secret = ask_secret("Client secret (hidden; Enter keeps the saved one): ").strip() or \
        env.get("ADPILOT_AMAZON_CLIENT_SECRET", "")
    if not client_id or not secret:
        raise SystemExit("A client ID and secret are needed (Amazon Ads console, under your "
                         "Login with Amazon security profile).")
    state = secrets.token_urlsafe(16)
    say("\n1. Open this address, sign in with the Amazon account that manages the ads, "
        "and allow access:\n\n   " + consent_url(client_id, redirect_uri, state) + "\n")
    say(f"2. Amazon then sends you to {redirect_uri} (the page may not load; that's fine).")
    code = code_from_redirect(ask("   Paste the full address from the address bar: "), state)
    refresh = exchange_code(http, code, client_id, secret, redirect_uri)
    updates = {
        "ADPILOT_AMAZON_MODE": "real",
        "ADPILOT_AMAZON_CLIENT_ID": client_id,
        "ADPILOT_AMAZON_CLIENT_SECRET": secret,
        "ADPILOT_AMAZON_REFRESH_TOKEN": refresh,
        "ADPILOT_AMAZON_WRITES": env.get("ADPILOT_AMAZON_WRITES", "false"),
        "ADPILOT_DATABASE_URL": env.get("ADPILOT_DATABASE_URL", LIVE_DB),
    }
    s = Settings(_env_file=None, amazon_mode="real", amazon_client_id=client_id,
                 amazon_client_secret=secret, amazon_refresh_token=refresh)
    api = AmazonAdsClient(s, http=api_http or httpx.Client(base_url=s.amazon_base_url,
                                                           timeout=60))
    profiles = india_profiles(api)
    if not profiles:
        say("\nSigned in, but this Amazon login has no India advertising account.")
    else:
        say("\nIndia advertising accounts:")
        for i, p in enumerate(profiles, 1):
            say(f"  {i}. {p['accountInfo']['name']}  (profile {p['profileId']}, "
                f"{p['accountInfo'].get('type', '')})")
        pick = ask("Which one should AdPilot use for the test? [1]: ").strip() or "1"
        chosen = [int(profiles[int(x) - 1]["profileId"]) for x in pick.replace(" ", "").split(",")]
        updates["ADPILOT_AMAZON_PROFILE_IDS"] = json.dumps(chosen)
    write_env(env_path, updates)
    say(f"\nSaved to {env_path} (only you can read it). Writes to Amazon are "
        f"{'ON' if updates['ADPILOT_AMAZON_WRITES'] == 'true' else 'OFF (shadow mode)'}.")
    say("Next: python -m adpilot.connect check")
    return updates


# ------------------------------------------------------------------- check
def check(report: bool = True, say=print) -> bool:
    from adpilot.amazon.client import AmazonAdsClient
    from adpilot.config import Settings
    from adpilot.contract import passed, run_checks

    s = Settings()
    if s.amazon_mode != "real":
        say("Note: ADPILOT_AMAZON_MODE is not 'real', so this checks the mock API.")
    api = AmazonAdsClient(s, http=httpx.Client(base_url=s.amazon_base_url, timeout=60))
    say(f"Checking {s.amazon_base_url} (read-only, nothing is changed)...\n")
    today = None
    if s.amazon_mode == "mock":  # the simulator keeps its own clock
        from adpilot.pipeline.ingest import MockClock
        today = MockClock(api.http).now().date()
    checks = run_checks(api, s, today=today, report=report)
    try:
        from sqlalchemy import text

        from adpilot.store.schema import make_engine
        with make_engine(s.database_url).connect() as cx:
            cx.execute(text("select 1"))
        from adpilot.contract import Check
        checks.append(Check("Database", True, "reachable"))
    except Exception as e:  # noqa: BLE001
        from adpilot.contract import Check
        checks.append(Check("Database", False, (
            f"can't open {s.database_url.rsplit('@', 1)[-1]} ({type(e).__name__}). "
            "Create it first, e.g. createdb -U adpilot adpilot_live")))
    for c in checks:
        say(c.line())
    ok = passed(checks)
    say("\nAll required checks passed. Next: python -m adpilot.pipeline.worker --setup"
        if ok else "\nSome required checks failed; see the FAIL lines above.")
    return ok


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    lg = sub.add_parser("login", help="sign in with Amazon and save the connection")
    lg.add_argument("--env-file", default=".env")
    lg.add_argument("--redirect-uri", default=DEFAULT_REDIRECT,
                    help="must be listed under Allowed Return URLs in your security profile")
    ck = sub.add_parser("check", help="read-only health check of the connection")
    ck.add_argument("--skip-report", action="store_true",
                    help="skip the report round trip (it can take a few minutes)")
    a = p.parse_args(argv)
    if a.cmd == "login":
        login(Path(a.env_file), a.redirect_uri)
    else:
        sys.exit(0 if check(report=not a.skip_report) else 1)


if __name__ == "__main__":
    main()
