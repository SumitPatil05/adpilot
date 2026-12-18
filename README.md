# AdPilot

An always-on agent that runs Amazon Sponsored Products accounts through the Amazon Ads API:
it pulls data near-continuously, decides against each account's goals (ROAS, ACoS, TACoS,
spend), acts on its own within hard limits, and explains and logs every change.

Until Amazon partner access lands, AdPilot talks to a **mock Amazon Ads API** (a market
simulator with the same endpoints, auth and limits). Switching to the real API is a
configuration change. All data is synthetic, for fictional brands only.

## Quick start

```bash
uv venv && uv pip install -e . pytest ruff
cp .env.example .env      # defaults: mock Amazon API, Claude offline
.venv/bin/pytest
```

## Configuration

| Setting | Default | Meaning |
|---|---|---|
| `ADPILOT_AMAZON_MODE` | `mock` | `mock` (local simulator) or `real` (India on the EU host) |
| `ADPILOT_AI_MODE` | `offline` | `offline` = template explanations, no key; `claude` needs `ADPILOT_ANTHROPIC_API_KEY` |
| `ADPILOT_MAX_BID_CHANGE_PCT` | `0.20` | Largest bid change in one step |
| `ADPILOT_DAILY_SPEND_CEILING_PCT` | `1.10` | Daily spend may not exceed 110% of budget |
| `ADPILOT_KILL_SWITCH` | `false` | Stop all changes; monitoring continues |

## Build status

Phase A (foundation and data)
- [x] 1. Repo, configuration, tests, core KPI metrics
- [ ] 2. Mock Amazon Ads API
- [ ] 3. Pipeline, storage and health checks
- [ ] 4. Metrics and dashboards
