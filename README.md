# AdPilot

An always-on agent that runs Amazon Sponsored Products accounts through the Amazon Ads API:
it pulls data near-continuously, decides against each account's goals (ROAS, ACoS, TACoS,
spend), acts on its own within hard limits, and explains and logs every change.

Until Amazon partner access lands, AdPilot talks to a **mock Amazon Ads API** (a market
simulator with the same endpoints, auth and limits). Switching to the real API is a
configuration change made by `python -m adpilot.connect login`, and it starts read-only. All data is synthetic, for fictional brands only.

## Demo in one command

```bash
docker compose up -d                 # Postgres
.venv/bin/python -m adpilot.demo     # builds six simulated days (~12 min), opens the dashboard
```

It starts its own mock API, builds a fresh `adpilot_demo` database with a 3 am stock-out
and a lost Buy Box to talk about, then opens the dashboard at http://localhost:8501.
Leave it running during the meeting (Revert needs the mock). The talk track is in
[DEMO.md](DEMO.md).

To host the demo at a password-protected https link (AWS Mumbai, Docker), see
[DEPLOY.md](DEPLOY.md).

## Quick start

```bash
uv venv && uv pip install -e . pytest ruff
cp .env.example .env      # defaults: mock Amazon API, Claude offline
docker compose up -d      # Postgres (adpilot + adpilot_test databases)
.venv/bin/pytest

# terminal 1: the mock Amazon Ads API
.venv/bin/uvicorn adpilot.mock_amazon.app:from_env --factory --port 8100
# terminal 2: first run loads 2 years of history (~1 min), then runs hourly cycles
.venv/bin/python -m adpilot.pipeline.worker --setup --cycles 24 --advance-hours 1
```

## Pipeline

`adpilot/pipeline/ingest.py` runs one cycle every 15 minutes (or one simulated hour per
cycle against the mock): sync entity state with a snapshot on every change, drain
Marketing Stream into hourly facts (de-duplicated), re-pull the last 3 days of daily
reports every 6 hours (conversions settle), pull total sales and inventory from the
Selling Partner API, then run health checks. Everything lands in Postgres
(`adpilot/store/schema.py`) and is kept forever. Health alerts, in plain English: stream
silent for over 2 hours, reports out of date, failed pulls (with the reason), malformed
rows rejected, and stream vs report spend mismatches over 3%. Alerts resolve themselves
when the condition clears.

## Mock Amazon Ads API

```bash
.venv/bin/uvicorn adpilot.mock_amazon.app:from_env --factory --port 8100
```

A market simulator for three fictional Amazon.in brands (Voltra, Kelvora Kitchen,
Mirevo Grooming) with two years of daily history and planted problems. It serves the
real API shapes: Login with Amazon tokens, `/v2/profiles`, Sponsored Products v3
(`/sp/{campaigns,adGroups,keywords,targets,negativeKeywords,productAds}`), Reporting v3
(async, gzipped JSON, 31-day range, 95-day retention), Marketing Stream subscriptions
(hourly `sp-traffic`, `sp-conversion` with conversions settling over 72 h, `budget-usage`),
and a minimal Selling Partner API (sales, inventory, listing status, Buy Box). It injects 429 throttling and 5xx
errors (`MOCK_ERROR_RATE`, `MOCK_THROTTLE_RPS`) and delays reports (`MOCK_REPORT_DELAY_S`).

Simulator-only controls live under `/_mock`: `POST /_mock/clock/advance {"hours": 24}`,
`POST /_mock/scenarios {"name": "cvr_crash" | "bid_war" | "stock_out" | "impressions_drop" |
"sale_event", "params": {...}}`, `GET /_mock/state` (lists the planted problems).

## Dashboard

```bash
.venv/bin/streamlit run adpilot/ui/app.py
```

Agency view (all brands side by side) or a single brand. Any date range, compared with the
previous period or the same period last year. KPI tiles (spend, ad sales, ROAS, ACoS, TACoS,
orders, CPC, CTR, CVR, organic sales), a live "today so far" strip from Marketing Stream,
daily trends, and tables by brand, campaign, product (organic vs ad sales, TACoS), placement
and search term. An optional cost sheet, entered in the app, switches on the margin
guardrail (break-even ACoS, profit after ads). Data health alerts show at the top.

## Configuration

| Setting | Default | Meaning |
|---|---|---|
| `ADPILOT_AMAZON_MODE` | `mock` | `mock` (local simulator) or `real` (India on the EU host) |
| `ADPILOT_AI_MODE` | `offline` | `offline` = template explanations, no key; `claude` needs `ADPILOT_ANTHROPIC_API_KEY` |
| `ADPILOT_MAX_BID_CHANGE_PCT` | `0.20` | Largest bid change in one step |
| `ADPILOT_DAILY_SPEND_CEILING_PCT` | `1.10` | Daily spend may not exceed 110% of budget |
| `ADPILOT_KILL_SWITCH` | `false` | Stop all changes; monitoring continues |
| `ADPILOT_AMAZON_WRITES` | on for mock, **off for real** | Send changes to Amazon. Off = shadow mode |
| `ADPILOT_AMAZON_PROFILE_IDS` | all India | Real API: only these accounts, e.g. `[1234567890]` |
| `ADPILOT_AMAZON_STREAM_QUEUE_URL` | none | Real API: SQS queue for Marketing Stream (none = reports only) |
| `ADPILOT_AMAZON_STREAM_DESTINATION_ARN` | none | Real API: that queue's ARN, used when subscribing |
| `ADPILOT_AMAZON_SP_CLIENT_ID` / `_SECRET` / `_REFRESH_TOKEN` | none | Selling Partner API app, for total sales, stock, listing status and Buy Box (optional) |

## Decision engine

After every pipeline cycle the worker runs `adpilot/engine/run.py` for every account.
Each module returns decisions with a trigger, the numbers behind it, the goal it
serves, the expected effect and a plain-English explanation, or a "why I didn't act"
note. Every change respects the hard limits (bid step, budget step, min/max bid, spend
ceiling, protected campaigns, kill switch); a brand can only make limits stricter.

- `goals.py`: per-campaign and per-brand goals (target ACoS, ROAS, TACoS, daily spend
  cap, growth) and brand hard limits.
- `optimise.py`: bids, budget pacing and reallocation, placement adjustments, dayparting.
- `targeting.py`: search-term harvesting, negatives, custom rules (rule builder in the app),
  and the same for product pages: a competitor ASIN that converts through an auto
  campaign becomes a product target, one that spends without selling becomes a negative
  product target.
- `pacing.py`: monthly budgets per brand or campaign. Forecasts month-end spend (sale days
  weighted), trims the least efficient campaigns when the month heads over budget, holds
  budget raises, and runs flights (campaigns that switch on and off on set dates).
- `share.py`: share of voice. Top-of-search impression share per keyword (Ads reports)
  and Brand Analytics Search Query Performance (impression, click and purchase share per
  search query, weekly, Selling Partner API). When a rival bids on a brand's own name,
  AdPilot raises those bids one capped step a day and alerts the team.
- `monitors.py`: anomaly alerts (conversion crash, click-through drop, CPC jump, spend
  spike, campaign stopped serving, out of budget), stock-aware actions (cut bids when
  stock is low, pause at stock-out, resume on restock) and event mode (ramp budgets
  before a sale using last year's lift for the same sale, hourly pacing during it,
  cool-down after), listing health (Buy Box lost or listing suppressed, from the Selling
  Partner API: alert within the hour, since Amazon stops that product's ads) and a nudge
  when a protected campaign runs far inside its goal. Monitors win over routine
  optimisation on the same keyword.

## The agent (Phase C)

- **Execution** (`adpilot/execute/executor.py`): after the engine, the worker executes every
  open proposal through the Amazon Ads API. Each one is checked against the hard limits
  again, in code, just before it is sent; a change that would break one is blocked and
  logged, never sent. Every change, block, failure and revert is a row in `audit_log`
  (before and after, trigger, reason, Amazon request id). Revert sends the reverse call;
  after a person reverts or changes something, AdPilot leaves it alone for 7 days. A
  change waits for its effect to show before AdPilot changes it again (bids 48 h,
  budgets 20 h). The kill switch (global or per brand) blocks every change.
- **Claude layer** (`adpilot/ai/`): the analyst answers questions with figures from tool
  calls on the data (Claude tool use; an offline parser when there is no API key), and
  the writer polishes explanations and briefs, keeping a rewrite only if every number
  survives.
- **Team chat** (`adpilot/chat/`, the dashboard's first tab): AdPilot posts after every cycle
  in which it acted (each change with its reason and a Revert button), when an alert
  opens or clears, and a morning brief per brand. Anyone can ask it questions. No
  external chat app is connected for now.
- **Impact** (`adpilot/impact.py`): each change is judged on equal windows before and after
  it (up to 7 days, hour-matched) once its sales have settled, as helped, no clear
  difference or hurt. Also revert and edit rates, and a weekly impact report per brand
  (dashboard tab "Impact").
- **Bulk edits and templates** (`adpilot/execute/bulk.py`, tab "Bulk edit"): change many
  bids at once, or build a campaign set from a template (Exact + Broad launch with
  cross-negatives, or brand defence). Both pass the same hard limits and audit log.
- **Proof run** (`adpilot/proof.py`): a simulated month, AdPilot against a once-a-day
  human baseline; see below.
- **Reports** (`adpilot/reports.py`, page "Reports"): a one-page PDF per brand for a
  client or a boss, and an Excel workbook with every campaign, search term, product and
  AdPilot change. Every table in the dashboard also has an Excel download.

## AdPilot for other AI agents (MCP)

`adpilot/mcp_server.py` makes AdPilot an MCP server, so another AI agent (Claude Desktop,
Claude Code, an agency's own agent) can read AdPilot's data and act through it:

```bash
pip install -e ".[mcp]"
python -m adpilot.mcp_server                                   # read-only
ADPILOT_MCP_WRITES=true python -m adpilot.mcp_server --client "Agency agent"
```

For Claude Desktop, add it under `mcpServers` in `claude_desktop_config.json` with
`"command": "python", "args": ["-m", "adpilot.mcp_server"]` and the same `ADPILOT_*`
environment as the worker. Read tools: brands, KPIs, comparisons, rankings, explanations
of a change, alerts, AdPilot's recent changes, budget pace, share of voice. Change tools
(only with `ADPILOT_MCP_WRITES=true`): bids, budgets, pause or enable, negative keywords,
undo. Every change passes the same hard limits as AdPilot's own, is in the audit log
with the client's name, and can be reverted.

## Keeping each brand's data to itself

Each brand's rows are locked in the database (a Postgres login per brand with row-level
security), every Claude call is for one brand only and is checked for other brands' data
before it is sent, and brand users, brand-linked Teams chats and a brand-locked MCP connector
all work inside one brand. Details and setup: [SECURITY.md](SECURITY.md).

## Connecting the real Amazon Ads API (Phase D)

Run this on your own computer once Amazon has approved API access. Your secrets go only
into `.env` in this folder (readable by you alone, never committed).

1. In the Amazon Ads console, open your Login with Amazon security profile and add
   `https://amazon.com` under *Allowed Return URLs*.
2. Create a separate database so live data never mixes with the demo:
   `createdb -U adpilot adpilot_live`
3. `python -m adpilot.connect login`: enter the client ID and secret, open the sign-in
   link, allow access, paste back the address Amazon sends you to, and pick the India
   account to test with.
4. `python -m adpilot.connect check`: a read-only health check (sign-in, accounts,
   campaign settings, one daily report, Marketing Stream, Selling Partner API, database).
   The same checks run against the mock in the test suite, so a FAIL line means the real
   API differs from what AdPilot expects. `ADPILOT_CONTRACT_REAL=1 pytest
   tests/test_contract.py` runs them as a test.
5. `python -m adpilot.pipeline.worker --setup` then `python -m adpilot.pipeline.worker`.

**Shadow mode.** A real connection starts read-only: AdPilot pulls data, decides and
writes every change it *would* make to the audit log and team chat ("Would do: ..."),
with the same cool-downs as real changes, but sends nothing. Two separate locks enforce
it (the executor, and the API client refuses any write). Review the shadow log for a few
days, then set `ADPILOT_AMAZON_WRITES=true` in `.env` to let it act.

**Optional extras.** Marketing Stream (hourly data, needed for the fastest monitors)
needs an AWS SQS queue that Amazon can deliver to: set the queue URL and ARN, install
`pip install -e .[live]` (boto3), and give the usual AWS credentials; the worker confirms
the subscription itself. Without it AdPilot runs on daily reports. Total sales (TACoS)
and stock levels need a Selling Partner API app; without it the ads data still works.

AdPilot keeps Sponsored Products v3 and Reporting v3, which Amazon still supports. Ads
API v1 and Amazon's MCP server are later options once they leave beta.

## Build status

Phase A (foundation and data)
- [x] 1. Repo, configuration, tests, core KPI metrics
- [x] 2. Mock Amazon Ads API
- [x] 3. Pipeline, storage and health checks
- [x] 4. Metrics and dashboards

Phase B (decision engine)
- [x] 5. Goals and brand hard limits
- [x] 6. Optimisers: bids, budgets, placements, dayparting
- [x] 7. Search-term harvesting, negatives, custom rules
- [x] 8. Monitors: anomalies, stock-aware, event mode

Phase C (the agent)
- [x] 9. Claude layer: analyst chat, explanations, history lookups
- [x] 10. Execution, audit log, revert, kill switch
- [x] 11. Internal team chat (instead of Slack/Teams for now)
- [x] 12. Impact tracker, bulk edits, campaign templates, weekly impact report
- [x] 13. 24x7 proof run

Phase D (real Amazon Ads API)
- [x] 14. Real-mode configuration, shadow mode, Marketing Stream over SQS, contract tests,
  connect and health-check script
- [ ] Live run: one real test account syncs and passes the health check (waiting for API access)

After the build order (features from the Skai, Pacvue and Hector comparison)
- [x] Learning from undos and team notes (preferences)
- [x] Monthly budget pacing, month-end forecast and flights
- [x] Downloadable PDF and Excel reports
- [x] Product (ASIN) harvesting and negative product targets
- [x] Share of voice and brand-term defence
- [x] MCP server for other AI agents

Additional features (2026-12-25)
- [x] Sign-in with roles: agency admin, analyst, brand viewer (sees only their own brands,
  read-only). Create the first admin with `python -m adpilot.auth add --role admin --email you@agency.in`;
  more users on Settings > Users. Until a user exists, the old shared password applies.
- [x] Weekly client report, sent automatically: PDF and Excel to each brand's own contact
  list only (Reports page), daily cap `ADPILOT_EMAIL_DAILY_CAP`, stopped by the kill switch,
  every email in the outbox. Without `ADPILOT_SMTP_HOST` emails are queued, not sent.
- [x] Sponsored Brands and Sponsored Display: pulled through the API, optimised (bids,
  budgets) inside the same hard limits, audited and revertible; page "Brands and Display ads".
- [x] Product sales slumps (e.g. after bad reviews): alert when a product's orders fall far
  below normal while its ad clicks hold. Review topics come from Amazon's Customer Feedback
  API, which does not cover India yet; the slump alert works everywhere.
- [x] Claude analyst: covers all ad types, pacing and share of voice. Switch on with
  `ant auth login` (or `ADPILOT_ANTHROPIC_API_KEY`) and `ADPILOT_AI_MODE=claude`; test with
  `python -m adpilot.ai.check`. Model `claude-opus-5-5`.

AdPilot as a team member (2026-12-25, see TEAMS.md)
- [x] Takes tasks in chat like a colleague: confirms, asks when something is missing, does
  it now or on schedule (reports, goals, monthly budgets, timed budget changes and pauses,
  negatives, "let me know if ..."), follows up, and reports back; "what's on your plate?"
  and "stop ..." work too. Works under a name (`ADPILOT_AGENT_NAME`, default Asha), posts a
  morning plan and an end-of-day note, and says it is an AI if asked.
- [x] Microsoft Teams bot (`python -m adpilot.teams`, Teams SDK for Python)
- [x] Tasks from Teams, Zoom and Google Meet meeting transcripts, with a recap in the chat

## Proof run results (simulated month, rerun 2026-12-21)

Same simulated accounts, goals, brand policies and events for both arms; figures from
the simulator's ground truth. AdPilot ran every hour; the human baseline reviewed
reports once a day at 10 am and, like AdPilot, leaves protected campaigns alone.

| | AdPilot | Human |
|---|---|---|
| Ad spend | ₹62.0 lakh | ₹39.2 lakh |
| Ad sales | ₹535 lakh | ₹396 lakh |
| Total sales (ad + organic) | ₹1,040 lakh | ₹890 lakh |
| ACoS | 11.6% | 9.9% |
| ROAS | 8.64 | 10.09 |
| Wasted spend (terms that never sold) | ₹20,102 | ₹79,758 |

AdPilot spends up to each brand's goal (ACoS 25%, ROAS 5, TACoS 6%) and grows sales:
the extra ₹22.8 lakh of spend returned ₹140 lakh of ad sales, a 16% ACoS on the
increment, inside every goal. A brand that wants a lower ACoS sets a tighter goal.

The first run (2026-12-19) had the human ahead on Mirevo because the baseline raised
bids on Mirevo's protected brand-defence campaign, which AdPilot is not allowed to touch.
The baseline now follows the same brand policy, and AdPilot raises an info alert when a
protected campaign runs far inside its goal (room to grow).

Single-product crash: the planted crash cut one smartwatch's visible orders by about
40% for 30 hours (most purchases land hours to days after the click). A per-product
detector tested on a simulated week could not tell that apart from normal swings
without false alarms on other products, and the human baseline missed it too. The
usual causes on Amazon are a lost Buy Box or a suppressed listing, and AdPilot now
reads those directly from the Selling Partner API every cycle and alerts within the
hour (`tests/test_monitors.py`). A drop with no listing cause (say, a bad review)
still needs about a day of data on one product.
