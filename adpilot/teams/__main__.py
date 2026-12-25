"""Run AdPilot's Microsoft Teams bot: ``python -m adpilot.teams``.

Needs an Azure Bot (Microsoft Entra app registration) and a Teams app package that points
at it; see TEAMS.md. Environment:

* ``CLIENT_ID``, ``CLIENT_SECRET``, ``TENANT_ID``: the bot's app registration;
* the usual ``ADPILOT_*`` settings (database, Amazon connection, agent name);
* ``PORT`` (default 3978). Teams posts to ``https://<your host>/api/messages``.

The bot answers each message in the same turn, and every 30 seconds sends what the worker
queued for Teams chats since (scheduled reports, task updates, the morning plan and the
end-of-day note).
"""
from __future__ import annotations

import asyncio
import logging
import os

from adpilot import teams as T
from adpilot.assistant.core import Assistant
from adpilot.config import get_settings
from adpilot.pipeline.worker import build
from adpilot.store import schema as S

log = logging.getLogger("adpilot.teams")
SEND_EVERY_S = 30


def main() -> None:
    from microsoft_teams.api import MessageActivity, MessageActivityInput, TypingActivityInput
    from microsoft_teams.apps import ActivityContext, App

    logging.basicConfig(level=logging.INFO)
    s = get_settings()
    pipe, _ = build()
    S.create_all(pipe.db)
    helper = Assistant(pipe.db, s, api=pipe.api, refresh=pipe.sync_entities)
    app = App()

    @app.on_message
    async def on_message(ctx: ActivityContext[MessageActivity]):
        a = ctx.activity
        await ctx.reply(TypingActivityInput())
        conv = a.conversation
        kind = getattr(conv, "conversation_type", None) or "personal"
        user = getattr(a.from_, "name", None) or "Teams user"
        reply = await asyncio.to_thread(
            T.on_message, helper, pipe.clock.now(), conv.id, user, a.text or "", kind,
            getattr(conv, "name", None), getattr(a, "service_url", None), a.id)
        if reply:
            await ctx.send(MessageActivityInput(text=T.to_teams_markdown(reply)))

    async def deliver():
        while True:
            await asyncio.sleep(SEND_EVERY_S)
            try:
                for m in await asyncio.to_thread(T.outbox, pipe.db):
                    await app.send(m["teams_id"],
                                   MessageActivityInput(text=T.to_teams_markdown(m["text"])),
                                   service_url=m["service_url"])
                    T.mark_sent(pipe.db, m["id"], pipe.clock.now())
            except Exception:  # keep the bot up; the message stays queued
                log.exception("sending queued Teams messages failed")

    async def run():
        task = asyncio.create_task(deliver())
        try:
            await app.start(int(os.environ.get("PORT", "3978")))
        finally:
            task.cancel()

    log.info("%s is starting in Teams", s.agent_name)
    asyncio.run(run())


if __name__ == "__main__":
    main()
