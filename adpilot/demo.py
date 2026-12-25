"""One command for a ready-to-show demo, on the mock Amazon Ads API.

    python -m adpilot.demo            # build the demo (about 12 minutes), then open it
    python -m adpilot.demo --reuse    # open the demo built last time, instantly

It starts its own copy of the mock API, builds a fresh ``adpilot_demo`` database with two
years of history for the three fictional brands, and lets AdPilot run 6 simulated days
and nights with nobody watching, long enough for its first changes to be judged in the
Impact tab. Two things go wrong on the last night, so the dashboard opens on a morning
with a story to tell:

* 03:00  Kelvora's mixer grinder sells out. AdPilot pauses its ads within the hour.
* 07:00  Another seller takes the Buy Box on Voltra's smartwatch. AdPilot alerts.

The dashboard then opens at http://localhost:8501 (``--no-ui`` to skip). The demo
script for the meeting is DEMO.md.

    python -m adpilot.demo --serve    # hosted: build, serve on 0.0.0.0, keep running

``--serve`` is what the Docker image runs (see DEPLOY.md). After building, the dashboard
listens on all interfaces and AdPilot keeps working: one simulated hour every
``ADPILOT_DEMO_PACE`` real seconds (default 3600, so the demo moves in real time). Each
restart rebuilds the demo, so the story starts fresh.
"""
from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

import httpx

DB_NAME = "adpilot_demo"
HOURS = 6 * 24 + 10  # six days, ending at 10 am: the 9 am brief is in the chat
EVENTS = [  # (hours after the start, scenario)
    (HOURS - 7, {"id": "demo-oos", "name": "stock_out", "params": {"sku": "KEL-MG1"}}),
    (HOURS - 3, {"id": "demo-bb", "name": "buy_box_lost", "params": {"sku": "VOL-SW1"}}),
    # from day 2 Mirevo's hair dryer converts far worse: a wave of bad reviews
    (24, {"id": "demo-reviews", "name": "cvr_crash", "params": {
        "profile_id": 3_100_000_003, "sku": "MIR-HD1", "factor": 0.4,
        "review_topic": "overheats and smells of burning"}}),
]
ROOT = Path(__file__).resolve().parent.parent


def _free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def _db_url(base: str, name: str) -> str:
    return base.rsplit("/", 1)[0] + "/" + name


def _check_postgres(url: str) -> None:
    from sqlalchemy import create_engine, text
    try:
        with create_engine(url).connect() as cx:
            cx.execute(text("select 1"))
    except Exception as e:  # noqa: BLE001
        raise SystemExit(f"Can't reach Postgres ({type(e).__name__}). Start it with "
                         "`docker compose up -d` and try again.") from None


def start_mock(port: int) -> subprocess.Popen:
    if not _free(port):
        raise SystemExit(f"Port {port} is busy. Stop whatever runs there, or pass "
                         f"--mock-port with a free port.")
    env = os.environ | {"MOCK_ERROR_RATE": "0", "MOCK_REPORT_DELAY_S": "0"}
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "adpilot.mock_amazon.app:from_env", "--factory",
         "--port", str(port), "--log-level", "warning"], env=env, cwd=ROOT)
    for _ in range(120):
        try:
            httpx.get(f"http://127.0.0.1:{port}/_mock/state", timeout=2).raise_for_status()
            return proc
        except httpx.HTTPError:
            if proc.poll() is not None:
                raise SystemExit("The mock API failed to start; see the output above.")
            time.sleep(1)
    proc.terminate()
    raise SystemExit("The mock API did not start within 2 minutes.")


def build(base_db: str, mock_port: int, say=print) -> None:
    from adpilot.proof import fresh_db
    fresh_db(base_db, DB_NAME)  # drops and recreates only the demo database
    os.environ.update({"ADPILOT_DATABASE_URL": _db_url(base_db, DB_NAME),
                       "ADPILOT_AMAZON_MODE": "mock",
                       "ADPILOT_AMAZON_BASE_URL": f"http://127.0.0.1:{mock_port}"})
    from adpilot.config import get_settings
    get_settings.cache_clear()
    from adpilot.pipeline import worker
    say("Loading two years of history for Voltra, Kelvora Kitchen and Mirevo Grooming...")
    pipe, clock = worker.build()
    pipe.setup()
    from adpilot.engine.goals import seed_demo_goals
    seed_demo_goals(pipe.db)
    start = clock.now()
    seed_demo_pacing(pipe.db, start)
    seed_demo_users(pipe.db)
    seed_demo_contacts(pipe.db, start)
    for after, sc in [*EVENTS, *_brand_attack(pipe.db)]:
        r = pipe.api.http.post("/_mock/scenarios", json=sc | {
            "start": (start + timedelta(hours=after)).isoformat()})
        r.raise_for_status()
    say(f"Running AdPilot for {HOURS} simulated hours (one cycle per hour)...")
    done = 0
    for at, act in TEAM_SCRIPT:
        if at > done:
            worker.main(["--cycles", str(at - done), "--advance-hours", "1"],
                        built=(pipe, clock))
            done = at
        act(pipe, clock.now())
    worker.main(["--cycles", str(HOURS - done), "--advance-hours", "1"], built=(pipe, clock))
    say("Demo ready.")


def _says(user: str, text: str):
    """A manager messages AdPilot in the team chat at this point of the demo."""
    def act(pipe, now):
        from adpilot.assistant.core import Assistant
        Assistant(pipe.db, api=pipe.api, refresh=pipe.sync_entities).handle(now, user, text)
    return act


def _meeting(pipe, now):
    """A Zoom call with Kelvora's account manager; AdPilot reads the transcript after."""
    from adpilot.assistant.core import Assistant
    from adpilot.meetings import Meeting, process
    said = [
        ("Rohan Mehta", ("Thanks all. Kelvora had a decent week, but the mixer grinder is "
                         "running low on stock, so let's watch that.")),
        ("Neha Rao", "Search terms look messy again, lots of used and second hand traffic."),
        ("Rohan Mehta", ("Asha, please add 'second hand' as a negative for Kelvora. And can "
                         "you send me Kelvora's wasted spend report tomorrow morning?")),
        ("Asha", "Sure, I'll take both."),
        ("Rohan Mehta", ("Also let's push the air fryer, increase budgets on the air fryer "
                         "by 20% for 2 days.")),
    ]
    m = Meeting("zoom", f"demo-{now:%Y%m%d}", "Kelvora weekly sync", now, said)
    process(Assistant(pipe.db, api=pipe.api, refresh=pipe.sync_entities), m, now)


TEAM_SCRIPT = [  # (hours after the start, what happens): the demo's team chat story
    (10, _says("Priya Shah", "Morning Asha! Send me the pacing update for all brands every "
                             "day at 6pm")),
    (11, _says("Priya Shah", "Also, bring ACoS down to 14% please")),
    (11, _says("Priya Shah", "Mirevo")),
    (35, _meeting),
    (59, _says("Priya Shah", "cut Voltra budgets by 10% for 2 days, we're ahead of plan")),
    (83, _says("Neha Rao", "hey, are you a bot?")),
    (84, _says("Neha Rao", "what's on your plate?")),
]


PACE_FACTORS = {"Voltra": 0.85, "Kelvora Kitchen": 1.0, "Mirevo Grooming": 1.25}


def _brand_attack(db) -> list:
    """From day 2, a rival bids hard on Kelvora's brand-name searches."""
    from adpilot import analytics as A
    from adpilot.engine.share import branded_keywords
    acc = A.accounts(db)
    kel = acc[acc["name"] == "Kelvora Kitchen"]
    if not len(kel):
        return []
    pid = int(kel["profile_id"].iloc[0])
    terms = sorted(set(branded_keywords(db, pid, "Kelvora Kitchen")["keyword"].str.lower()))
    return [(48, {"id": "demo-brand", "name": "bid_war",
                  "params": {"profile_id": pid, "queries": terms, "factor": 2.6}})] if terms \
        else []


def seed_demo_contacts(db, start) -> None:
    """Fictional client contacts (reserved .example domains) and a weekly report that falls
    on the demo's fourth day, so the outbox has one to show."""
    from adpilot import analytics as A
    from adpilot import client_reports as C
    day = (start + timedelta(days=3)).weekday()
    people = {"Voltra": [("ravi@voltra.example", "Ravi"), ("meera@voltra.example", "Meera")],
              "Kelvora Kitchen": [("anil@kelvora.example", "Anil")],
              "Mirevo Grooming": [("sana@mirevo.example", "Sana")]}
    for pid, name in zip(A.accounts(db)["profile_id"], A.accounts(db)["name"]):
        for email, who in people.get(name, []):
            C.add_contact(db, int(pid), email, who, by="demo", now=start)
        C.set_schedule(db, int(pid), True, weekday=day, hour=9, by="demo", now=start)


def seed_demo_users(db) -> None:
    """Hosted demo: an admin from ADPILOT_ADMIN_EMAIL / ADPILOT_ADMIN_PASSWORD, so sign-in
    survives the demo rebuilding its database. Without them the shared password applies."""
    import os

    from adpilot import auth
    email, pw = os.getenv("ADPILOT_ADMIN_EMAIL"), os.getenv("ADPILOT_ADMIN_PASSWORD")
    if email and pw and not auth.any_users(db):
        auth.add_user(db, email, "Admin", "admin", pw)
        print(f"Sign-in on: admin {email}", flush=True)


def seed_demo_pacing(db, start) -> None:
    """Monthly budgets that put one brand over pace, one on pace and one under, plus a
    flight that starts two days into the demo."""
    import calendar

    from adpilot import analytics as A
    from adpilot.engine import pacing as P
    today = start.date()
    month_days = calendar.monthrange(today.year, today.month)[1]
    accts = A.accounts(db)
    for pid, name in zip(accts["profile_id"], accts["name"]):
        f = P.forecast(db, int(pid), 1.0, today)
        amount = round(f.run_rate * month_days * PACE_FACTORS.get(name, 1.0), -4)
        if amount:
            P.set_budget(db, int(pid), today, amount, by="user:Demo", now=start)
    kel = accts[accts["name"] == "Kelvora Kitchen"]["profile_id"]
    if len(kel):
        m = A.campaigns_meta(db, [int(kel.iloc[0])])
        m = m[m["state"] == "Enabled"].sort_values("name")
        if len(m):
            P.add_flight(db, int(kel.iloc[0]), m["campaign_id"].iloc[0],
                         today + timedelta(days=2), today + timedelta(days=20), "user:Demo",
                         start, note="New Year sale")


def serve(env: dict, ui_port: int) -> None:
    """Hosted demo: dashboard on all interfaces, AdPilot keeps running at a steady pace."""
    if not env.get("ADPILOT_DASHBOARD_PASSWORD"):
        print("Warning: ADPILOT_DASHBOARD_PASSWORD is not set, so anyone with the link can "
              "open the dashboard.", flush=True)
    ui = subprocess.Popen(
        [sys.executable, "-m", "streamlit", "run", str(ROOT / "adpilot" / "ui" / "app.py"),
         "--server.port", str(ui_port), "--server.address", "0.0.0.0",
         "--server.headless", "true"], env=env, cwd=ROOT)
    pace = float(os.getenv("ADPILOT_DEMO_PACE", "3600"))
    print(f"Dashboard on port {ui_port}. AdPilot runs one simulated hour every "
          f"{pace:.0f} s.", flush=True)
    from adpilot.pipeline import worker
    try:
        worker.main(["--advance-hours", "1", "--pace", str(pace)])
    finally:
        ui.terminate()


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--reuse", action="store_true", help="open the last demo without rebuilding")
    p.add_argument("--no-ui", action="store_true", help="build only, don't open the dashboard")
    p.add_argument("--mock-port", type=int, default=8199)
    p.add_argument("--ui-port", type=int, default=8501)
    p.add_argument("--serve", action="store_true",
                   help="hosted: build, serve the dashboard on 0.0.0.0 and keep AdPilot running")
    p.add_argument("--db", default=os.getenv(
        "ADPILOT_DATABASE_URL", "postgresql+psycopg://adpilot:adpilot@127.0.0.1:5432/adpilot"),
        help="any database URL on the Postgres server to use (the demo makes its own)")
    a = p.parse_args(argv)
    import logging
    logging.basicConfig(level=logging.WARNING)
    _check_postgres(a.db)
    mock = start_mock(a.mock_port)  # the dashboard's revert and bulk edits need it too
    try:
        if a.reuse:
            os.environ["ADPILOT_DATABASE_URL"] = _db_url(a.db, DB_NAME)
            print("Reusing the last demo. Note: the mock API restarted, so undoing changes "
                  "from the dashboard works only after a rebuild.")
        else:
            build(a.db, a.mock_port)
        if a.no_ui:
            return
        env = os.environ | {"ADPILOT_DATABASE_URL": _db_url(a.db, DB_NAME),
                            "ADPILOT_AMAZON_BASE_URL": f"http://127.0.0.1:{a.mock_port}"}
        if a.serve:
            serve(env, a.ui_port)
            return
        print(f"Opening the dashboard at http://localhost:{a.ui_port} (Ctrl+C to stop).")
        subprocess.run([sys.executable, "-m", "streamlit", "run",
                        str(ROOT / "adpilot" / "ui" / "app.py"), "--server.port",
                        str(a.ui_port), "--server.headless", "true"], env=env, cwd=ROOT,
                       check=False)
    except KeyboardInterrupt:
        pass
    finally:
        mock.terminate()


if __name__ == "__main__":
    main()
