"""The weekly client report: built from the brand report and emailed to the brand's contacts.

Safety rules, enforced here in code:

* Emails go only to the brand's own contact list (Reports page), never anywhere else.
* At most ``email_daily_cap`` emails per brand per day.
* The brand's kill switch holds emails too.
* Every email is logged in the outbox with its recipients, text and status.

Without a mail server (``ADPILOT_SMTP_HOST``) emails are built and kept in the outbox as
"queued", so the demo shows exactly what would be sent.
"""
from __future__ import annotations

import logging
import smtplib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from email.message import EmailMessage

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Engine

from adpilot import reports as R
from adpilot.config import Settings, get_settings
from adpilot.store import schema as S

log = logging.getLogger(__name__)
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
REPORT_DAYS = 7


@dataclass
class Schedule:
    enabled: bool = False
    weekday: int = 0
    hour: int = 9


# --------------------------------------------------------------------------- contacts
def contacts(db: Engine, profile_id: int, active_only: bool = True) -> list[dict]:
    t = S.client_contacts
    q = select(t).where(t.c.profile_id == profile_id).order_by(t.c.id)
    if active_only:
        q = q.where(t.c.active)
    with db.connect() as cx:
        return [dict(r) for r in cx.execute(q).mappings()]


def add_contact(db: Engine, profile_id: int, email: str, name: str = "", by: str = "Team",
                now: datetime | None = None) -> None:
    email = email.strip().lower()
    if "@" not in email or " " in email or email.startswith("@") or email.endswith("@"):
        raise ValueError(f"'{email}' is not an email address.")
    t = S.client_contacts
    with db.begin() as cx:
        cx.execute(pg_insert(t).values(
            profile_id=profile_id, email=email, name=name.strip() or None, active=True,
            added_by=by, added_at=now or datetime.now()).on_conflict_do_update(
            constraint="uq_contact", set_={"active": True, "name": name.strip() or None}))


def remove_contact(db: Engine, profile_id: int, email: str) -> None:
    t = S.client_contacts
    with db.begin() as cx:
        cx.execute(delete(t).where(t.c.profile_id == profile_id,
                                   t.c.email == email.strip().lower()))


# --------------------------------------------------------------------------- schedule
def schedule(db: Engine, profile_id: int) -> Schedule:
    t = S.report_schedules
    with db.connect() as cx:
        r = cx.execute(select(t).where(t.c.profile_id == profile_id)).mappings().first()
    return Schedule(r["enabled"], r["weekday"], r["hour"]) if r else Schedule()


def set_schedule(db: Engine, profile_id: int, enabled: bool, weekday: int = 0, hour: int = 9,
                 by: str = "Team", now: datetime | None = None) -> None:
    if not (0 <= weekday <= 6 and 0 <= hour <= 23):
        raise ValueError("weekday 0-6 and hour 0-23")
    t = S.report_schedules
    vals = {"enabled": enabled, "weekday": weekday, "hour": hour, "updated_by": by,
            "updated_at": now or datetime.now()}
    with db.begin() as cx:
        cx.execute(pg_insert(t).values(profile_id=profile_id, **vals).on_conflict_do_update(
            index_elements=["profile_id"], set_=vals))


def outbox(db: Engine, profile_ids: list[int] | None = None, limit: int = 50) -> list[dict]:
    t = S.outbox
    q = select(t).order_by(t.c.id.desc()).limit(limit)
    if profile_ids is not None:
        q = q.where(t.c.profile_id.in_(profile_ids))
    with db.connect() as cx:
        return [dict(r) for r in cx.execute(q).mappings()]


# --------------------------------------------------------------------------- the email
def week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def build_email(db: Engine, profile_id: int, now: datetime, s: Settings | None = None
                ) -> tuple[EmailMessage, dict]:
    """The weekly email for a brand: summary in the body, PDF and Excel attached."""
    s = s or get_settings()
    end = now.date() - timedelta(days=1)
    start = end - timedelta(days=REPORT_DAYS - 1)
    r = R.brand_report(db, profile_id, start, end, now=now)
    brand = r["brand"]
    period = f"{start:%d %b} to {end:%d %b %Y}"
    lines = R.summary_lines(r)
    body = "\n".join([
        "Hello,", "",
        f"Here is {brand}'s Amazon Ads summary for {period}.", "",
        *[f"- {x}" for x in lines], "",
        ("The attached PDF is the one-page report and the Excel file has the detail: "
         "campaigns, search terms, wasted spend, products and every change AdPilot made."), "",
        "Reply to this email to reach the team.", "",
        "Sent automatically by AdPilot.",
    ])
    msg = EmailMessage()
    msg["Subject"] = f"{brand}: Amazon Ads weekly report, {period}"
    msg["From"] = s.email_from
    msg.set_content(body)
    stem = f"{brand} weekly report {start:%d %b}-{end:%d %b %Y}"
    msg.add_attachment(R.to_pdf(r), maintype="application", subtype="pdf",
                       filename=f"{stem}.pdf")
    msg.add_attachment(R.to_xlsx(r), maintype="application",
                       subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                       filename=f"{stem}.xlsx")
    return msg, r


def smtp_send(msg: EmailMessage, s: Settings) -> None:
    with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=30) as smtp:
        smtp.starttls()
        if s.smtp_user and s.smtp_password:
            smtp.login(s.smtp_user, s.smtp_password.get_secret_value())
        smtp.send_message(msg)


def _held_reason(db: Engine, profile_id: int, now: datetime, s: Settings) -> str | None:
    from adpilot.engine.goals import load_account_policies
    pol = load_account_policies(db).get(profile_id)
    if pol and pol.limits.kill_switch:
        return "The brand's kill switch is on, so AdPilot sends nothing for it."
    day0 = datetime.combine(now.date(), datetime.min.time())
    t = S.outbox
    with db.connect() as cx:
        n = cx.execute(select(func.count()).select_from(t).where(
            t.c.profile_id == profile_id, t.c.created_at >= day0,
            t.c.status.in_(["sent", "queued"]))).scalar()
    if n >= s.email_daily_cap:
        return f"Already {n} emails to this brand today (the daily cap is {s.email_daily_cap})."
    return None


def send_report(db: Engine, profile_id: int, now: datetime, by: str = "adpilot",
                kind: str = "manual_report", ref: str | None = None,
                send: Callable[[EmailMessage, Settings], None] | None = None,
                s: Settings | None = None) -> dict | None:
    """Build and send (or queue) the report to the brand's contact list. Returns the outbox
    row, or None when there is no one to send to or ``ref`` was already sent."""
    s = s or get_settings()
    to = [c["email"] for c in contacts(db, profile_id)]
    if not to:
        return None
    t = S.outbox
    if ref:
        with db.connect() as cx:
            if cx.execute(select(t.c.id).where(t.c.ref == ref)).first():
                return None
    msg, r = build_email(db, profile_id, now, s)
    msg["To"] = ", ".join(to)  # only the brand's own contacts, never anyone else
    files = [p.get_filename() for p in msg.iter_attachments()]
    row = {"profile_id": profile_id, "kind": kind, "ref": ref, "recipients": to,
           "subject": msg["Subject"], "body": msg.get_body(("plain",)).get_content(),
           "attachments": files, "created_at": now, "created_by": by}
    held = _held_reason(db, profile_id, now, s)
    if held:
        row.update(status="held", error=held)
    elif send is None and not s.smtp_host:
        row.update(status="queued", error="No mail server set (ADPILOT_SMTP_HOST), so the "
                                          "email waits here.")
    else:
        try:
            (send or smtp_send)(msg, s)
            row.update(status="sent", sent_at=now)
        except Exception as e:  # noqa: BLE001 - logged and shown, never crashes the worker
            log.warning("email to %s failed: %s", to, e)
            row.update(status="failed", error=str(e)[:500])
    with db.begin() as cx:
        if db.dialect.name == "postgresql" and ref:
            oid = cx.execute(pg_insert(t).values(**row).on_conflict_do_nothing(
                index_elements=["ref"]).returning(t.c.id)).scalar()
        else:
            oid = cx.execute(t.insert().values(**row).returning(t.c.id)).scalar()
    if oid is None:
        return None
    row["id"] = oid
    _tell_team(db, now, row, r["brand"])
    return row


def _tell_team(db: Engine, now: datetime, row: dict, brand: str) -> None:
    from adpilot.chat import TeamChat
    n, err = len(row["recipients"]), row.get("error")
    who = f"{n} contact{'s' * (n != 1)}"
    text = {
        "sent": f"Emailed {brand}'s weekly report to {who}: {', '.join(row['recipients'])}.",
        "queued": f"{brand}'s weekly report for {who} is ready in the outbox (Reports page). "
                  "No mail server is set, so it was not sent.",
        "held": f"Held {brand}'s weekly report. {err}",
        "failed": f"Could not email {brand}'s weekly report: {err}",
    }[row["status"]]
    TeamChat(db).post(now, row["profile_id"], "adpilot", "email", text,
                      ref=f"email:{row['id']}")


def run_scheduled(db: Engine, now: datetime,
                  send: Callable[[EmailMessage, Settings], None] | None = None,
                  s: Settings | None = None) -> list[dict]:
    """Every worker cycle: send each brand's weekly report once, at its day and hour."""
    t = S.report_schedules
    with db.connect() as cx:
        due = [r for r in cx.execute(select(t).where(t.c.enabled)).mappings()
               if now.weekday() == r["weekday"] and now.hour >= r["hour"]]
    out = []
    for r in due:
        pid = r["profile_id"]
        ref = f"weekly_report:{pid}:{week_start(now.date())}"
        row = send_report(db, pid, now, kind="weekly_report", ref=ref, send=send, s=s)
        if row:
            out.append(row)
    return out

