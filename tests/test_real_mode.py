"""Phase D: what changes when AdPilot points at the real Amazon Ads API.

Real mode starts read-only ("shadow mode"): AdPilot pulls data, decides and explains, but
sends nothing to Amazon until writes are switched on. Marketing Stream arrives through an
SQS queue, and the Selling Partner token stays in settings, never in the database."""
import json

import httpx
import pytest
from sqlalchemy import select

from adpilot.amazon.client import AmazonAdsClient, ReadOnlyError, SqsStreamConsumer
from adpilot.config import AMAZON_EU_HOST, AmazonMode, Settings
from adpilot.execute.executor import Executor, audit_rows
from adpilot.pipeline.ingest import Pipeline
from adpilot.store import schema as S
from tests.test_execution import LIM, kw
from tests.test_monitors import Autopilot
from tests.test_pipeline import engine  # noqa: F401


# ------------------------------------------------------------------ settings
def test_real_mode_is_read_only_until_writes_are_switched_on():
    mock = Settings(_env_file=None)
    real = Settings(_env_file=None, amazon_mode=AmazonMode.REAL)
    on = Settings(_env_file=None, amazon_mode=AmazonMode.REAL, amazon_writes=True)
    assert mock.writes_allowed and not real.writes_allowed and on.writes_allowed
    assert real.amazon_base_url == AMAZON_EU_HOST  # India is served by the EU host


def test_client_refuses_writes_when_read_only():
    calls = []
    s = Settings(_env_file=None, amazon_writes=False)
    http = httpx.Client(base_url="http://x", transport=httpx.MockTransport(
        lambda r: calls.append(r) or httpx.Response(500)))
    with pytest.raises(ReadOnlyError):
        AmazonAdsClient(s, http=http).update_keyword_bids(1, {"k": 1.0})
    assert not calls  # nothing left the machine, not even a token request


# ---------------------------------------------------------------- shadow mode
@pytest.fixture
def shadow(engine):  # noqa: F811
    a = Autopilot(engine)
    a.exe = Executor(engine, a.client, refresh=a.pipe.sync_entities, global_limits=LIM,
                     writes=False)
    a.shadow = True
    return a


def test_shadow_mode_decides_and_logs_but_changes_nothing(shadow):
    a = shadow
    before = kw(a, "smartwatch for men").bid
    n_kw = len(a.app.state.mock.world.keywords)
    now, _ = a.hour()
    done = a.exe.execute_open(now)
    assert done and {o.status for o in done} <= {"shadow", "blocked", "deferred"}
    assert sum(o.status == "shadow" for o in done) > 20
    # the simulator (standing in for Amazon) is untouched
    assert kw(a, "smartwatch for men").bid == before
    assert len(a.app.state.mock.world.keywords) == n_kw
    log = {r["label"]: r for r in audit_rows(a.db, limit=None)}
    row = log["smartwatch for men (exact)"]
    assert row["status"] == "shadow" and float(row["after"]) < before
    assert not row["api_request_id"]
    with a.db.connect() as cx:
        assert not cx.execute(select(S.decisions).where(
            S.decisions.c.status == "proposed")).all()
    # the next cycle respects the same cool-down as a real change, so the shadow log
    # shows what AdPilot would really have done, not the same step every hour
    _, ds2 = a.hour()
    again = [d for d in ds2 if d.label == "smartwatch for men (exact)" and d.module == "bids"]
    assert not again or again[0].status == "skipped"
    # new keywords and negatives aren't proposed again either, though they never got made
    made = {(r["entity_id"], r["action"]) for r in audit_rows(a.db, limit=None)
            if r["action"].startswith("create_")}
    assert made
    redo = [d for d in ds2 if d.status == "proposed" and (str(d.entity_id), d.action) in made]
    assert not redo, [d.label for d in redo]


def test_team_chat_says_nothing_was_sent(shadow):
    from adpilot.chat import TeamChat
    a = shadow
    now, _ = a.hour()
    done = a.exe.execute_open(now)
    TeamChat(a.db, api=a.client).after_cycle(now, done)
    text = " ".join(m["text"] for m in TeamChat(a.db).messages(limit=50))
    assert "shadow mode: nothing was sent to Amazon" in text
    assert "Would " in json.dumps(TeamChat(a.db).messages(limit=50), default=str)


# -------------------------------------------------------- Marketing Stream over SQS
class FakeSqs:
    def __init__(self, bodies):
        self.queue = [{"Body": b, "ReceiptHandle": f"h{i}"} for i, b in enumerate(bodies)]
        self.deleted: list[str] = []

    def receive_message(self, QueueUrl, MaxNumberOfMessages, **_):
        out = [m for m in self.queue if m["ReceiptHandle"] not in self.deleted]
        out = out[:MaxNumberOfMessages]
        self.queue = [m for m in self.queue if m not in out]
        return {"Messages": out} if out else {}

    def delete_message_batch(self, QueueUrl, Entries):
        self.deleted += [e["ReceiptHandle"] for e in Entries]
        return {"Successful": [{"Id": e["Id"]} for e in Entries]}


def test_sqs_consumer_unwraps_sns_and_confirms_subscriptions():
    data = {"dataset_id": "sp-traffic", "idempotency_id": "abc", "cost": 1.5}
    confirm = {"Type": "SubscriptionConfirmation",
               "SubscribeURL": "https://sns.eu-west-1.amazonaws.com/?Action=ConfirmSubscription"}
    bodies = [json.dumps(confirm), json.dumps(data),
              json.dumps({"Type": "Notification", "Message": json.dumps(data | {
                  "idempotency_id": "def"})})]
    bodies += [json.dumps(data | {"idempotency_id": f"x{i}"}) for i in range(12)]
    opened = []
    http = httpx.Client(transport=httpx.MockTransport(
        lambda r: opened.append(str(r.url)) or httpx.Response(200)))
    sqs = FakeSqs(bodies)
    c = SqsStreamConsumer("https://sqs.eu-west-1.amazonaws.com/1/q", "eu-west-1",
                          sqs=sqs, http=http)
    msgs = c.receive()
    assert [m["idempotency_id"] for _, m in msgs][:2] == ["abc", "def"]
    assert len(msgs) == 14 and c.confirmed == 1
    assert opened == [confirm["SubscribeURL"]]
    assert sqs.deleted == ["h0"]  # the confirmation is acknowledged straight away
    assert c.ack([h for h, _ in msgs]) == 14
    assert c.receive() == []


def test_sqs_consumer_ignores_a_non_https_confirmation_link():
    opened = []
    http = httpx.Client(transport=httpx.MockTransport(
        lambda r: opened.append(r) or httpx.Response(200)))
    c = SqsStreamConsumer("q", "eu-west-1", http=http, sqs=FakeSqs([json.dumps({
        "Type": "SubscriptionConfirmation", "SubscribeURL": "http://evil.example/"})]))
    assert c.receive() == [] and not opened and c.confirmed == 0


# ------------------------------------------------------------- Selling Partner token
def test_sp_token_stays_in_settings(engine):  # noqa: F811
    s = Settings(_env_file=None, amazon_mode=AmazonMode.REAL,
                 amazon_sp_refresh_token="Atzr|secret")
    p = Pipeline(engine, client=None, clock=None, consumer=None, settings=s)
    ref = p._sp_ref({"accountInfo": {"name": "Voltra"}})
    assert ref == "settings"
    assert p._sp_token({"sp_refresh_token_ref": ref}) == "Atzr|secret"
    none = Settings(_env_file=None, amazon_mode=AmazonMode.REAL)
    assert Pipeline(engine, None, None, None, none)._sp_ref({}) is None


def test_switching_writes_on_ignores_the_shadow_log(shadow):
    a = shadow
    now, _ = a.hour()
    a.exe.execute_open(now)
    logged = {(r["entity_id"], r["action"]) for r in audit_rows(a.db, limit=None)}
    # writes switched on: the same changes are now really made, not held back
    a.shadow, a.exe.writes = False, True
    now, _ = a.hour()
    done = a.exe.execute_open(now)
    real = {(r["entity_id"], r["action"]) for r in audit_rows(a.db, limit=None)
            if r["status"] == "executed"}
    assert len(real & logged) > 20
    assert kw(a, "smartwatch for men").bid < before_bid(a)
    assert any(o.status == "executed" for o in done)


def before_bid(a):
    with a.db.connect() as cx:
        return float(cx.execute(select(S.audit_log.c.before).where(
            S.audit_log.c.label == "smartwatch for men (exact)",
            S.audit_log.c.status == "shadow")).scalars().first())
