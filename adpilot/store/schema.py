"""Postgres schema: everything AdPilot pulls is stored here, forever.

Amazon keeps report data for only 95 days, so multi-year history exists only
because AdPilot keeps every pull. Tables fall into four groups:

* accounts and entity state (current state plus a snapshot row on every change),
* performance facts (daily from Reporting v3, hourly from Marketing Stream),
* seller data from the Selling Partner API (total sales, inventory),
* pipeline bookkeeping (pull runs, health alerts, processed stream messages).
"""
from __future__ import annotations

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Engine

metadata = MetaData()
JSONT = JSON().with_variant(JSONB(), "postgresql")
MONEY = Numeric(14, 2)


def _measures():
    return [Column("impressions", BigInteger, nullable=False, default=0),
            Column("clicks", BigInteger, nullable=False, default=0),
            Column("cost", MONEY, nullable=False, default=0),
            Column("orders", Integer, nullable=False, default=0),
            Column("units", Integer, nullable=False, default=0),
            Column("sales", MONEY, nullable=False, default=0)]


accounts = Table(
    "accounts", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("name", String, nullable=False),
    Column("seller_id", String),
    Column("marketplace_id", String),
    Column("currency", String(3)),
    Column("timezone", String),
    Column("sp_refresh_token_ref", String),  # reference to a secret; mock token in mock mode
    Column("active", Boolean, nullable=False, default=True),
    Column("created_at", DateTime, server_default=func.now()),
)

entities = Table(
    "entities", metadata,
    Column("profile_id", BigInteger, nullable=False),
    Column("entity_type", String, nullable=False),  # campaign, adGroup, keyword, target, ...
    Column("entity_id", String, nullable=False),
    Column("campaign_id", String),
    Column("ad_group_id", String),
    Column("name", String),  # campaign/ad group name, keyword text or target expression
    Column("state", String),
    Column("bid", Float),
    Column("budget", Float),
    Column("data", JSONT, nullable=False),
    Column("synced_at", DateTime, nullable=False),
    UniqueConstraint("entity_type", "entity_id", name="uq_entities"),
)

entity_snapshots = Table(
    "entity_snapshots", metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("profile_id", BigInteger, nullable=False),
    Column("entity_type", String, nullable=False),
    Column("entity_id", String, nullable=False, index=True),
    Column("data", JSONT, nullable=False),
    Column("observed_at", DateTime, nullable=False),  # account-local time of the sync
)

fact_target_daily = Table(
    "fact_target_daily", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("date", Date, primary_key=True),
    Column("target_id", String, primary_key=True),
    Column("campaign_id", String, nullable=False, index=True),
    Column("ad_group_id", String),
    Column("target_kind", String),  # KEYWORD | TARGETING_EXPRESSION
    Column("targeting", String),
    Column("match_type", String),
    *_measures(),
    Column("top_is", Numeric(7, 4)),  # top-of-search impression share (Amazon's metric)
    Column("source", String, nullable=False),  # report | backfill
    Column("pulled_at", DateTime, nullable=False),
)

fact_search_term_daily = Table(
    "fact_search_term_daily", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("date", Date, primary_key=True),
    Column("target_id", String, primary_key=True),
    Column("search_term", String, primary_key=True),
    Column("campaign_id", String, nullable=False, index=True),
    Column("ad_group_id", String),
    *_measures(),
    Column("source", String, nullable=False),
    Column("pulled_at", DateTime, nullable=False),
)

fact_placement_daily = Table(
    "fact_placement_daily", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("date", Date, primary_key=True),
    Column("campaign_id", String, primary_key=True),
    Column("placement", String, primary_key=True),
    *_measures(),
    Column("source", String, nullable=False),
    Column("pulled_at", DateTime, nullable=False),
)

fact_product_daily = Table(
    "fact_product_daily", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("date", Date, primary_key=True),
    Column("ad_group_id", String, primary_key=True),
    Column("sku", String, primary_key=True),
    Column("campaign_id", String, nullable=False, index=True),
    Column("asin", String),
    *_measures(),
    Column("source", String, nullable=False),
    Column("pulled_at", DateTime, nullable=False),
)

stream_hourly = Table(
    "stream_hourly", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("hour", DateTime, primary_key=True),  # account-local hour start
    Column("target_id", String, primary_key=True),
    Column("placement", String, primary_key=True),
    Column("campaign_id", String, nullable=False, index=True),
    Column("ad_group_id", String),
    *_measures(),
    Column("updated_at", DateTime, nullable=False),
)

budget_usage = Table(
    "budget_usage", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("campaign_id", String, primary_key=True),
    Column("observed_at", DateTime, primary_key=True),
    Column("budget", Float),
    Column("usage_pct", Float),
)

stream_seen = Table(
    "stream_seen", metadata,
    Column("idempotency_id", String, primary_key=True),
    Column("received_at", DateTime, nullable=False),
)

sales_daily = Table(
    "sales_daily", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("date", Date, primary_key=True),
    Column("sku", String, primary_key=True),
    Column("units", Integer, nullable=False),
    Column("sales", MONEY, nullable=False),
    Column("pulled_at", DateTime, nullable=False),
)

inventory = Table(
    "inventory", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("observed_at", DateTime, primary_key=True),
    Column("sku", String, primary_key=True),
    Column("asin", String),
    Column("product_name", String),
    Column("quantity", Integer, nullable=False),
)

listing_status = Table(  # Selling Partner API: listing health and Buy Box, each cycle
    "listing_status", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("observed_at", DateTime, primary_key=True),
    Column("sku", String, primary_key=True),
    Column("asin", String),
    Column("buyable", Boolean, nullable=False),
    Column("issues", JSONT),  # errors that suppress the listing, as Amazon words them
    Column("has_buy_box", Boolean),  # None when nobody holds it (e.g. out of stock)
    Column("featured_seller", String),
    Column("featured_price", Numeric(14, 2)),
)

search_query_share = Table(  # Brand Analytics Search Query Performance, weekly per ASIN
    "search_query_share", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("week_start", Date, primary_key=True),  # Sunday
    Column("asin", String, primary_key=True),
    Column("search_query", String, primary_key=True),
    Column("query_volume", BigInteger),
    Column("total_impressions", BigInteger),
    Column("asin_impressions", BigInteger),
    Column("total_clicks", BigInteger),
    Column("asin_clicks", BigInteger),
    Column("total_purchases", BigInteger),
    Column("asin_purchases", BigInteger),
    Column("pulled_at", DateTime, nullable=False),
)

pull_runs = Table(
    "pull_runs", metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("profile_id", BigInteger),
    Column("feed", String, nullable=False),  # entities, stream, report:spTargeting, sales, ...
    Column("window", String),
    Column("started_at", DateTime, nullable=False),
    Column("finished_at", DateTime),
    Column("status", String, nullable=False),  # ok | rejected_rows | failed
    Column("rows", Integer, default=0),
    Column("rejected", Integer, default=0),
    Column("error", Text),
)

health_alerts = Table(
    "health_alerts", metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("profile_id", BigInteger),
    Column("feed", String, nullable=False),
    Column("kind", String, nullable=False),  # stale | failed | invalid_rows | mismatch
    Column("severity", String, nullable=False),  # warning | critical
    Column("message", Text, nullable=False),
    Column("details", JSONT),
    Column("opened_at", DateTime, nullable=False),  # account-local time
    Column("last_seen_at", DateTime, nullable=False),
    Column("resolved_at", DateTime),
)

sku_costs = Table(  # optional margin guardrail, entered in the app (never uploaded)
    "sku_costs", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("sku", String, primary_key=True),
    Column("selling_price", Float, nullable=False),
    Column("cogs", Float, nullable=False),
    Column("gst_pct", Float, nullable=False, default=0.18),
    Column("amazon_fee_pct", Float, nullable=False, default=0.15),
    Column("shipping_per_unit", Float, nullable=False, default=60.0),
    Column("return_rate", Float, nullable=False, default=0.05),
    Column("updated_at", DateTime, server_default=func.now()),
)

goals = Table(  # what each account or campaign is steering toward
    "goals", metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("profile_id", BigInteger, nullable=False, index=True),
    Column("campaign_id", String),  # null = account-wide default
    Column("kind", String, nullable=False),  # target_acos|target_roas|target_tacos|spend_cap|growth
    Column("value", Float, nullable=False),
    Column("acos_ceiling", Float),  # growth mode: buy share while ACoS stays under this
    Column("daily_spend_cap", Float),  # optional INR cap on top of any goal
    Column("note", Text),
    Column("updated_at", DateTime, server_default=func.now()),
    UniqueConstraint("profile_id", "campaign_id", name="uq_goal_scope"),
)

brand_policies = Table(  # each brand's hard limits; can only tighten the global defaults
    "brand_policies", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("max_bid_change_pct", Float),
    Column("daily_spend_ceiling_pct", Float),
    Column("max_budget_change_pct", Float),
    Column("min_bid", Float),
    Column("max_bid", Float),
    Column("min_clicks_for_bid_change", Integer),
    Column("max_actions_per_day", Integer),
    Column("protected_campaign_ids", JSONT),  # never changed by the agent
    Column("kill_switch", Boolean, nullable=False, default=False),
    Column("updated_at", DateTime, server_default=func.now()),
)

bid_recommendations = Table(  # Amazon's suggested bid range per keyword/target
    "bid_recommendations", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("target_id", String, primary_key=True),
    Column("low", Float),
    Column("median", Float),
    Column("high", Float),
    Column("fetched_at", DateTime, nullable=False),
)

rules = Table(  # custom if-this-then-that rules, alongside the AI
    "rules", metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("profile_id", BigInteger),  # null = every account
    Column("name", String, nullable=False),
    Column("scope", String, nullable=False),  # keyword | campaign | search_term
    Column("window_days", Integer, nullable=False, default=14),
    Column("conditions", JSONT, nullable=False),  # [{"metric","op","value"}]
    Column("action", JSONT, nullable=False),  # {"type": ..., "value": ...}
    Column("campaign_filter", String),  # substring of campaign name, optional
    Column("enabled", Boolean, nullable=False, default=True),
    Column("created_at", DateTime, server_default=func.now()),
)

decisions = Table(  # every decision the engine makes, including "why I didn't act"
    "decisions", metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("profile_id", BigInteger, nullable=False, index=True),
    Column("created_at", DateTime, nullable=False),  # account-local time
    Column("module", String, nullable=False),  # bids|budget|placement|daypart|harvest|...
    Column("entity_type", String, nullable=False),
    Column("entity_id", String, nullable=False),
    Column("campaign_id", String),
    Column("ad_group_id", String),
    Column("action", String, nullable=False),
    Column("current_value", JSONT),
    Column("proposed_value", JSONT),
    Column("trigger", Text, nullable=False),  # what fired, in words
    Column("evidence", JSONT),  # the numbers
    Column("goal", Text),
    Column("expected_effect", Text),
    Column("confidence", Float),
    Column("status", String, nullable=False),  # proposed|skipped|superseded|executed|blocked|reverted
    Column("skip_reason", Text),
    Column("explanation", Text),  # plain-English, from Claude or the offline template
    Column("updated_at", DateTime),
)

daypart_schedules = Table(  # learned hour-of-day bid multipliers per account
    "daypart_schedules", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("multipliers", JSONT, nullable=False),  # 24 floats
    Column("evidence", JSONT),
    Column("learned_at", DateTime, nullable=False),
)

budget_baselines = Table(  # total daily budget at the start of each day (for the spend ceiling)
    "budget_baselines", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("date", Date, primary_key=True),
    Column("total_budget", Float, nullable=False),
)

monitor_alerts = Table(  # business alerts from the monitors (data-feed health is separate)
    "monitor_alerts", metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("profile_id", BigInteger, nullable=False, index=True),
    Column("kind", String, nullable=False),  # cvr_drop | ctr_drop | cpc_jump | spend_spike | ...
    Column("scope_id", String, nullable=False),  # account, campaign or SKU it is about
    Column("severity", String, nullable=False),  # info | warning | critical
    Column("title", String, nullable=False),
    Column("message", Text, nullable=False),
    Column("details", JSONT),
    Column("opened_at", DateTime, nullable=False),  # account-local time
    Column("last_seen_at", DateTime, nullable=False),
    Column("resolved_at", DateTime),
)

audit_log = Table(  # one row per change AdPilot made, blocked, failed or reverted
    "audit_log", metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("at", DateTime, nullable=False, index=True),  # account-local time
    Column("profile_id", BigInteger, nullable=False, index=True),
    Column("decision_id", BigInteger),
    Column("entity_type", String, nullable=False),
    Column("entity_id", String, nullable=False),
    Column("campaign_id", String),
    Column("label", String),  # keyword text, campaign name...
    Column("action", String, nullable=False),  # set_bid ... or revert:set_bid
    Column("before", JSONT),
    Column("after", JSONT),
    Column("status", String, nullable=False),  # executed | blocked | failed | reverted
    Column("trigger", Text),
    Column("reason", Text),  # the explanation shown to people
    Column("evidence", JSONT),
    Column("block_reason", Text),
    Column("actor", String, nullable=False),  # agent | user:<name>
    Column("api_request_id", String),
    Column("reverts_audit_id", BigInteger),
)

chat_messages = Table(  # the internal team chat: AdPilot's posts and people's messages
    "chat_messages", metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("at", DateTime, nullable=False, index=True),  # account-local time
    Column("profile_id", BigInteger, index=True),  # None = agency-wide
    Column("author", String, nullable=False),  # adpilot | user:<name>
    Column("kind", String, nullable=False),  # actions | alert | brief | question | answer | revert
    Column("text", Text, nullable=False),
    Column("items", JSONT),  # actions: [{audit_id, line, status}] for one-tap revert
    Column("ref", String),  # dedupe key, e.g. brief:<pid>:<day>, alert:<id>
    Column("conversation", String),  # null = the in-app team chat; "teams:<id>" etc.
    Column("task_id", BigInteger),  # the task a message is about, if any
    Column("delivered_at", DateTime),  # sent to Teams (in-app messages need no delivery)
    UniqueConstraint("ref", name="uq_chat_ref"),
)

meetings_seen = Table(  # meeting transcripts already turned into tasks
    "meetings_seen", metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("source", String, nullable=False),  # teams | zoom | meet
    Column("meeting_id", String, nullable=False),
    Column("title", String),
    Column("processed_at", DateTime, nullable=False),
    Column("tasks", Integer, nullable=False, default=0),
    UniqueConstraint("source", "meeting_id", name="uq_meeting_seen"),
)

conversations = Table(  # chats outside the dashboard that AdPilot works in (Teams for now)
    "conversations", metadata,
    Column("id", String, primary_key=True),  # "teams:<conversation id>"
    Column("kind", String, nullable=False),  # personal | group | channel | meeting
    Column("title", String),
    Column("profile_id", BigInteger),  # the brand this chat is about, if linked
    Column("service_url", String),  # Teams: where to send proactive messages
    Column("daily_notes", Boolean, nullable=False, default=True),  # morning plan / EOD here
    Column("created_at", DateTime, nullable=False),
    Column("last_seen_at", DateTime, nullable=False),
)

tasks = Table(  # what managers asked AdPilot to do, in chat, Teams or a meeting
    "tasks", metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("profile_id", BigInteger, index=True),  # null = agency-wide or not known yet
    Column("requested_by", String, nullable=False),  # the manager's name
    Column("source", String, nullable=False),  # chat | teams | meeting
    Column("conversation", String),  # where to reply (null = in-app team chat)
    Column("source_ref", String),  # chat message id, meeting id ...
    Column("kind", String, nullable=False),  # report | goal | monthly_budget | ...
    Column("request", JSONT, nullable=False),  # the understood request
    Column("summary", Text, nullable=False),  # one line, in plain words
    Column("status", String, nullable=False),  # needs_info|scheduled|active|done|cancelled|failed
    Column("next_run_at", DateTime, index=True),  # when AdPilot next acts on it
    Column("ends_at", DateTime),  # a temporary change is undone then
    Column("state", JSONT),  # what was done, to undo or report on
    Column("created_at", DateTime, nullable=False),
    Column("updated_at", DateTime, nullable=False),
    Column("done_at", DateTime),
)

preferences = Table(  # standing team preferences AdPilot respects (from undos, notes, learning)
    "preferences", metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("profile_id", BigInteger, nullable=False, index=True),
    Column("scope", String, nullable=False),  # brand | campaign | sku | entity
    Column("scope_id", String),  # campaign id, SKU or keyword/target id; None for brand
    Column("scope_label", String),
    Column("change", String, nullable=False),  # bid_down | bid_up | budget_down | ... | any
    Column("during", String, nullable=False, default="always"),  # always | sale_events | dates
    Column("start_date", Date),
    Column("end_date", Date),
    Column("note", Text),
    Column("source", String, nullable=False),  # undo | learned | manual
    Column("source_audit_id", BigInteger),
    Column("created_by", String, nullable=False),
    Column("created_at", DateTime, nullable=False),
    Column("active", Boolean, nullable=False, default=True),
)

monthly_budgets = Table(  # what a brand (campaign_id "") or campaign may spend in a month
    "monthly_budgets", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("campaign_id", String, primary_key=True),  # "" = the whole brand
    Column("month", Date, primary_key=True),  # first day of the month
    Column("amount", Float, nullable=False),
    Column("updated_by", String),
    Column("updated_at", DateTime, nullable=False),
)

flights = Table(  # campaigns that should only run between two dates
    "flights", metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("profile_id", BigInteger, nullable=False, index=True),
    Column("campaign_id", String, nullable=False),
    Column("start_date", Date, nullable=False),
    Column("end_date", Date, nullable=False),
    Column("note", Text),
    Column("created_by", String),
    Column("created_at", DateTime, nullable=False),
    Column("active", Boolean, nullable=False, default=True),
)

FACT_TABLES = {
    "spTargeting": fact_target_daily,
    "spSearchTerm": fact_search_term_daily,
    "spCampaigns": fact_placement_daily,
    "spAdvertisedProduct": fact_product_daily,
}


def make_engine(url: str) -> Engine:
    return create_engine(url, pool_pre_ping=True, future=True)


# columns added after a table first shipped: create_all does not add them to old databases
fact_sbsd_daily = Table(  # Sponsored Brands and Display, per keyword/target per day
    "fact_sbsd_daily", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("date", Date, primary_key=True),
    Column("target_id", String, primary_key=True),  # SB keyword id or SD target id
    Column("ad_product", String, nullable=False),  # SB | SD
    Column("campaign_id", String, nullable=False, index=True),
    Column("targeting", String),
    *_measures(),
    Column("ntb_orders", Integer, nullable=False, default=0),  # new-to-brand
    Column("ntb_sales", MONEY, nullable=False, default=0),
    Column("pulled_at", DateTime, nullable=False),
)

review_topics = Table(  # Customer Feedback API: review topics per ASIN, weekly
    "review_topics", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("asin", String, primary_key=True),
    Column("week", Date, primary_key=True),
    Column("topic", String, primary_key=True),
    Column("sentiment", String, nullable=False),  # positive | negative
    Column("mentions_pct", Float),  # share of reviews that mention it
    Column("star_impact", Float),  # Amazon's estimate of its effect on the star rating
    Column("pulled_at", DateTime, nullable=False),
)

users = Table(  # people who sign in to the dashboard
    "users", metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("email", String, nullable=False, unique=True),
    Column("name", String, nullable=False),
    Column("role", String, nullable=False),  # admin | analyst | viewer
    Column("profile_ids", JSON),  # viewer: the brands they may see; None = every brand
    Column("password_hash", String, nullable=False),
    Column("active", Boolean, nullable=False, default=True),
    Column("created_at", DateTime, nullable=False),
    Column("last_login", DateTime),
)

client_contacts = Table(  # who at each brand may receive AdPilot's emails
    "client_contacts", metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("profile_id", BigInteger, nullable=False, index=True),
    Column("email", String, nullable=False),
    Column("name", String),
    Column("active", Boolean, nullable=False, default=True),
    Column("added_by", String),
    Column("added_at", DateTime, nullable=False),
    UniqueConstraint("profile_id", "email", name="uq_contact"),
)

report_schedules = Table(  # the weekly client report, per brand
    "report_schedules", metadata,
    Column("profile_id", BigInteger, primary_key=True),
    Column("enabled", Boolean, nullable=False, default=False),
    Column("weekday", Integer, nullable=False, default=0),  # 0 = Monday
    Column("hour", Integer, nullable=False, default=9),
    Column("updated_by", String),
    Column("updated_at", DateTime, nullable=False),
)

outbox = Table(  # every client email AdPilot sends or tries to send
    "outbox", metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("profile_id", BigInteger, nullable=False, index=True),
    Column("kind", String, nullable=False),  # weekly_report | manual_report
    Column("ref", String, unique=True),  # weekly_report:<pid>:<week start>, sent once
    Column("recipients", JSON, nullable=False),
    Column("subject", String, nullable=False),
    Column("body", Text, nullable=False),
    Column("attachments", JSON),  # file names only; the files are rebuilt on demand
    Column("status", String, nullable=False),  # sent | queued (no mail server) | failed
    Column("error", Text),
    Column("created_at", DateTime, nullable=False),
    Column("sent_at", DateTime),
    Column("created_by", String, nullable=False),
)

LATER_COLUMNS = [("fact_target_daily", "top_is", "numeric(7,4)"),
                 ("chat_messages", "conversation", "varchar"),
                 ("chat_messages", "task_id", "bigint"),
                 ("chat_messages", "delivered_at", "timestamp")]


ai_calls = Table(  # every model call (adpilot.ai.gateway): no content, only the facts
    "ai_calls", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("at", DateTime, nullable=False, index=True),
    Column("profile_id", BigInteger, index=True),  # the one brand the call was for
    Column("purpose", String, nullable=False),
    Column("model", String),
    Column("request_bytes", Integer),
    Column("status", String, nullable=False),  # sent | blocked: ...
    Column("other_brands", Integer, nullable=False, default=0),
)


def create_all(engine: Engine) -> None:
    metadata.create_all(engine)
    from sqlalchemy import text
    with engine.begin() as cx:
        for table, col, typ in LATER_COLUMNS:
            cx.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {typ}"))
    from adpilot.store import isolation
    isolation.apply(engine)  # brand row-level security, when the user may create roles
