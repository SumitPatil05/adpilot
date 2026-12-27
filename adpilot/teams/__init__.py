"""AdPilot in Microsoft Teams.

People message AdPilot in a 1:1 chat, a group chat or a channel (by @mentioning it), the
same way they message a colleague. Each message goes through the same ``Assistant`` as the
dashboard's team chat; replies, scheduled reports, follow-ups, the morning plan and the
end-of-day note go back to the Teams chat they belong to.

This module has no Teams SDK code, so it can be tested without Teams:

* ``on_message`` handles an incoming message and returns the reply to send now;
* ``outbox`` lists AdPilot messages for Teams chats that are not sent yet (posted later by
  the worker: reports, updates, alerts); ``mark_sent`` records that they went out.

``python -m adpilot.teams`` runs the bot itself (see ``__main__``).
"""
from __future__ import annotations

import re
from datetime import datetime

from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Engine

from adpilot.store import schema as S

PREFIX = "teams:"
HELD = "I can't share that in this chat."


def safe_for(db: Engine, profile_id: int | None, text: str) -> bool:
    """A chat linked to one brand (often with the client in it) never gets another brand's
    name, products or campaigns. Unlinked chats are the agency's own."""
    if profile_id is None:
        return True
    from adpilot.ai.gateway import foreign_terms
    return not foreign_terms(db, int(profile_id), text)


def conv_id(teams_conversation_id: str) -> str:
    return PREFIX + teams_conversation_id


def clean(text: str) -> str:
    """Drop the <at>AdPilot</at> mention and HTML Teams wraps channel messages in."""
    t = re.sub(r"<at>[^<]*</at>", "", text or "")
    t = re.sub(r"<[^>]+>", "", t)
    return re.sub(r"\s+", " ", t).strip()


def remember(db: Engine, conversation: str, kind: str, title: str | None,
             service_url: str | None, now: datetime) -> dict:
    c = S.conversations
    with db.begin() as cx:
        cx.execute(pg_insert(c).values(
            id=conversation, kind=kind or "personal", title=title, service_url=service_url,
            daily_notes=True, created_at=now, last_seen_at=now).on_conflict_do_update(
            index_elements=["id"], set_={
                "last_seen_at": now,
                "service_url": func.coalesce(pg_insert(c).excluded.service_url, c.c.service_url),
                "title": func.coalesce(pg_insert(c).excluded.title, c.c.title)}))
        return dict(cx.execute(select(c).where(c.c.id == conversation)).one()._mapping)


def _link(db: Engine, conversation: str, text: str, brands: dict[str, int]) -> str | None:
    """"link this chat to Voltra" / "this chat is for Kelvora" / "unlink"."""
    t = text.lower()
    c = S.conversations
    if re.search(r"\b(unlink|not just for|all brands)\b", t) and "chat" in t:
        with db.begin() as cx:
            cx.execute(c.update().where(c.c.id == conversation).values(profile_id=None))
        return "Got it, this chat now covers all brands."
    if re.search(r"\b(link|connect|use|set|make)\b.*\b(chat|channel|group)\b.*\b(to|for|with)\b|"
                 r"\b(this|the) (chat|channel|group) is (for|about)\b", t):
        for name, pid in brands.items():
            if name.lower().split()[0] in t:
                with db.begin() as cx:
                    cx.execute(c.update().where(c.c.id == conversation).values(profile_id=pid))
                return (f"Done, this chat is now for {name}. Tasks here default to {name}, "
                        "and my morning plan and end-of-day note here will cover just "
                        f"{name}.")
    if re.search(r"\b(no|stop|mute|skip) (the )?(morning|daily|eod|end of day)", t):
        with db.begin() as cx:
            cx.execute(c.update().where(c.c.id == conversation).values(daily_notes=False))
        return "Sure, I'll skip the morning plan and end-of-day note in this chat."
    if re.search(r"\b(send|start|resume) (the )?(morning|daily|eod|end of day)", t):
        with db.begin() as cx:
            cx.execute(c.update().where(c.c.id == conversation).values(daily_notes=True))
        return "Sure, I'll post my morning plan and end-of-day note here."
    return None


def on_message(assistant, now: datetime, teams_conversation_id: str, user_name: str,
               text: str, kind: str = "personal", title: str | None = None,
               service_url: str | None = None, message_id: str | None = None) -> str:
    """Handle one Teams message; returns the reply, already saved as delivered."""
    db = assistant.db
    conv = conv_id(teams_conversation_id)
    info = remember(db, conv, kind, title, service_url, now)
    text = clean(text)
    if not text:
        return ""
    m = S.chat_messages
    with db.connect() as cx:
        before = cx.execute(select(func.coalesce(func.max(m.c.id), 0))).scalar()
    linked = _link(db, conv, text, assistant._brands())
    if linked:
        from adpilot.chat.feed import TeamChat
        chat = TeamChat(db)
        chat.post(now, info["profile_id"], f"user:{user_name}", "question", text,
                  conversation=conv)
        assistant.say(now, linked, info["profile_id"], conv)
        reply = linked
    else:
        reply = assistant.handle(now, user_name, text, conversation=conv,
                                 profile_id=info["profile_id"], source="teams",
                                 source_ref=message_id)
    mark_sent_after(db, conv, before, now)  # the reply goes back in this same turn
    if not safe_for(db, info["profile_id"], reply):
        return HELD
    return reply


def outbox(db: Engine, limit: int = 50) -> list[dict]:
    """AdPilot's messages for Teams chats that have not gone out yet, oldest first."""
    m, c = S.chat_messages, S.conversations
    with db.connect() as cx:
        rows = cx.execute(select(m.c.id, m.c.conversation, m.c.text, c.c.service_url,
                                 c.c.profile_id).join(
            c, c.c.id == m.c.conversation).where(and_(
                m.c.conversation.like(PREFIX + "%"), m.c.author == "adpilot",
                m.c.delivered_at.is_(None))).order_by(m.c.id).limit(limit)).all()
    out = []
    for r in rows:
        if not safe_for(db, r[4], r[2]):  # held back for good: marked as handled, not sent
            mark_sent(db, r[0], datetime.now())
            continue
        out.append({"id": r[0], "conversation": r[1], "teams_id": r[1][len(PREFIX):],
                    "text": r[2], "service_url": r[3]})
    return out


def mark_sent(db: Engine, message_id: int, now: datetime) -> None:
    m = S.chat_messages
    with db.begin() as cx:
        cx.execute(m.update().where(m.c.id == message_id).values(delivered_at=now))


def mark_sent_after(db: Engine, conversation: str, after_id: int, now: datetime) -> None:
    m = S.chat_messages
    with db.begin() as cx:
        cx.execute(m.update().where(and_(m.c.conversation == conversation, m.c.id > after_id,
                                         m.c.delivered_at.is_(None))).values(delivered_at=now))


def to_teams_markdown(text: str) -> str:
    """Teams renders a subset of Markdown; single newlines need two spaces or a blank line."""
    return re.sub(r"(?<!\n)\n(?!\n)", "  \n", text)
