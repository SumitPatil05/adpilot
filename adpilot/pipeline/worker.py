"""Background worker: runs pipeline cycles forever (or N times).

  python -m adpilot.pipeline.worker --setup            # first run: accounts, stream, history
  python -m adpilot.pipeline.worker --every 900        # production cadence: every 15 minutes
  python -m adpilot.pipeline.worker --cycles 48 --advance-hours 1   # mock: 2 simulated days
"""
from __future__ import annotations

import argparse
import logging
import time
from datetime import timedelta

import httpx

from adpilot.amazon.client import AmazonAdsClient, SqsStreamConsumer, StreamConsumer
from adpilot.chat import TeamChat
from adpilot.config import AmazonMode, get_settings
from adpilot.engine.monitors import open_alerts as monitor_alerts
from adpilot.engine.run import run_engine
from adpilot.execute.executor import Executor
from adpilot.pipeline.ingest import MockClock, Pipeline, SystemClock
from adpilot.store.schema import create_all, make_engine

log = logging.getLogger("adpilot.worker")


def build(settings=None) -> tuple[Pipeline, MockClock | None]:
    s = settings or get_settings()
    engine = make_engine(s.database_url)
    create_all(engine)
    http = httpx.Client(base_url=s.amazon_base_url, timeout=60)
    client = AmazonAdsClient(s, http=http)
    if s.amazon_mode is AmazonMode.MOCK:
        clock = MockClock(http)
        return Pipeline(engine, client, clock, StreamConsumer(http), s), clock
    # Real mode: Marketing Stream arrives in your SQS queue; without one, reports only.
    consumer = (SqsStreamConsumer(s.amazon_stream_queue_url, s.amazon_aws_region)
                if s.amazon_stream_queue_url else None)
    return Pipeline(engine, client, SystemClock(), consumer, s), None


def main(argv=None, built=None):
    """``built``: an already built (pipeline, clock) pair, for callers such as the demo."""
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--setup", action="store_true", help="discover accounts and backfill history")
    p.add_argument("--backfill-days", type=int, default=730)
    p.add_argument("--cycles", type=int, default=0, help="0 = run forever")
    p.add_argument("--every", type=float, default=900, help="seconds between cycles")
    p.add_argument("--advance-hours", type=int, default=0,
                   help="mock only: advance the simulator this many hours before each cycle")
    p.add_argument("--pace", type=float, default=0,
                   help="mock only: real seconds to wait between simulated cycles (hosted demo)")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    pipe, clock = built or build()
    if a.setup:
        pipe.setup(backfill_days=a.backfill_days)
        if get_settings().amazon_mode is AmazonMode.MOCK:
            from adpilot.engine.goals import load_account_policies, seed_demo_goals
            if not any(p.default_goal for p in load_account_policies(pipe.db).values()):
                log.info("seeded %d demo goals", seed_demo_goals(pipe.db))
        log.info("setup done: %d accounts", len(pipe.accounts()))
    n = 0
    while a.cycles == 0 or n < a.cycles:
        if a.advance_hours and clock:
            clock.advance(a.advance_hours)
        res = pipe.run_cycle()
        n += 1
        # the decision engine runs after every pull: optimisers, rules and monitors
        now = pipe.clock.now()
        ds = run_engine(pipe.db, now)
        acted = sum(d.status == "proposed" for d in ds)
        done = Executor(pipe.db, pipe.api, refresh=pipe.sync_entities).execute_open(now)
        TeamChat(pipe.db, api=pipe.api).after_cycle(now, done)
        from adpilot.client_reports import run_scheduled
        for m in run_scheduled(pipe.db, now):
            log.info("weekly report for %s: %s", m["profile_id"], m["status"])
        from adpilot.assistant.core import Assistant
        helper = Assistant(pipe.db, api=pipe.api, refresh=pipe.sync_entities)
        helper.run_due(now)
        if now.minute < 15 or a.advance_hours:  # meeting transcripts: about every hour
            from adpilot.meetings.sources import configured, poll
            if configured(helper.s):
                try:
                    poll(helper, now, now - timedelta(days=2))
                except Exception:
                    log.exception("reading meeting transcripts failed")
        log.info("executed %d, shadow %d, blocked %d, failed %d",
                 *(sum(o.status == s for o in done) for s in ("executed", "shadow", "blocked",
                                                               "failed")))
        for al in pipe.open_alerts():
            log.warning("FEED [%s] %s", al["severity"], al["message"])
        for al in monitor_alerts(pipe.db):
            log.warning("ALERT [%s] %s: %s", al["severity"], al["title"], al["message"])
        log.info("engine: %d decisions", acted)
        log.info("cycle %d at %s: %d open alerts", n, clock.now() if clock else "-",
                     res["alerts_open"])
        if a.cycles == 0 or n < a.cycles:
            time.sleep(a.pace if a.advance_hours else a.every)


if __name__ == "__main__":
    main()
