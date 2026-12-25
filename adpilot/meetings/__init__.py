"""Tasks from meetings: AdPilot reads the transcript of a Teams, Zoom or Google Meet call,
picks out what the manager asked for, starts on it, and posts a short recap in the chat.

Transcripts arrive after the call (each platform makes one once the meeting ends):

* Teams: Microsoft Graph ``getAllTranscripts`` for the organisers you list, VTT content;
* Zoom: cloud-recording transcripts (``TRANSCRIPT`` files, VTT) via Server-to-Server OAuth;
* Google Meet: Meet REST API ``conferenceRecords/*/transcripts/*/entries`` (kept 30 days).

See ``sources.py`` for the clients and TEAMS.md for the setup. This module turns a
transcript into tasks and is the same for all three.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from adpilot.store import schema as S

CUES = re.compile(
    r"\b(can you|could you|would you|please|pls|let's|lets|we need to|we should|need you to|"
    r"i want|i'd like|make sure|go ahead|send|share|set|bring|pause|stop|resume|increase|"
    r"raise|cut|reduce|lower|add|block|keep an eye|let me know|tell me|ping me|target|push)\b",
    re.IGNORECASE)


@dataclass
class Meeting:
    source: str  # teams | zoom | meet
    id: str
    title: str
    started_at: datetime | None
    utterances: list[tuple[str, str]] = field(default_factory=list)  # (speaker, text)


def parse_vtt(vtt: str) -> list[tuple[str, str]]:
    """WebVTT from Teams (``<v Name>text</v>``) or Zoom (``Name: text``), merged by speaker."""
    out: list[tuple[str, str]] = []
    for block in re.split(r"\n\s*\n", vtt.replace("\r", "")):
        lines = [ln for ln in block.split("\n") if ln.strip() and "-->" not in ln
                 and ln.strip() != "WEBVTT" and not re.fullmatch(r"[\w-]+|\d+", ln.strip())]
        if not lines:
            continue
        text = " ".join(lines).strip()
        m = re.match(r"<v ([^>]+)>(.*?)(?:</v>)?$", text)
        if m:
            who, said = m.group(1).strip(), m.group(2).strip()
        else:
            m = re.match(r"([^:]{2,40}):\s+(.*)$", text)
            who, said = (m.group(1).strip(), m.group(2).strip()) if m else ("Unknown", text)
        if out and out[-1][0] == who:
            out[-1] = (who, out[-1][1] + " " + said)
        else:
            out.append((who, said))
    return out


def sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.?!])\s+", text) if s.strip()]


def candidate_asks(m: Meeting, agent_name: str) -> list[tuple[str, str]]:
    """(speaker, sentence) pairs that sound like a request, from anyone but AdPilot."""
    out = []
    for who, said in m.utterances:
        if who.lower().startswith(agent_name.lower()):
            continue
        for s in sentences(said):
            if CUES.search(s) and len(s.split()) >= 4:
                out.append((who, s))
    return out


def seen(db, source: str, meeting_id: str) -> bool:
    t = S.meetings_seen
    with db.connect() as cx:
        return cx.execute(select(t.c.id).where((t.c.source == source) &
                                               (t.c.meeting_id == meeting_id))).first() is not None


def _mark(db, m: Meeting, now: datetime, tasks: int) -> None:
    with db.begin() as cx:
        cx.execute(pg_insert(S.meetings_seen).values(
            source=m.source, meeting_id=m.id, title=m.title, processed_at=now,
            tasks=tasks).on_conflict_do_nothing())


def process(assistant, m: Meeting, now: datetime, conversation: str | None = None,
            profile_id: int | None = None) -> str | None:
    """Start the tasks asked for in a meeting and post the recap. Returns the recap."""
    db = assistant.db
    if seen(db, m.source, m.id):
        return None
    asks = candidate_asks(m, assistant.name)
    lines, started, questions = [], 0, []
    for who, s in asks:
        req = assistant.read(s, now)
        if req.kind in ("question", "smalltalk", "status", "is_ai", "cancel"):
            continue
        reply, task_id = assistant.take(now, who, s, conversation=conversation,
                                        profile_id=profile_id, source="meeting",
                                        source_ref=f"{m.source}:{m.id}")
        if task_id is None:
            continue
        task = assistant._task(task_id)
        if task["status"] == "needs_info":
            questions.append(f"• {task['summary']}: {reply}")
        else:
            started += 1
            lines.append(f"• {task['summary']}{_status(task, now)}")
    _mark(db, m, now, started + len(questions))
    if not lines and not questions:
        recap = (f"I went through the notes from \"{m.title}\". I didn't catch any tasks for "
                 "me; tell me here if I missed something.")
    else:
        recap = [f"Thanks for the call. From \"{m.title}\", here's what I picked up:"]
        if lines:
            recap += ["", "On it:"] + lines
        if questions:
            recap += ["", "Need a quick answer on:"] + questions
        recap += ["", "Correct me here if I got anything wrong, and I'll fix it."]
        recap = "\n".join(recap)
    assistant.say(now, recap, profile_id, conversation, kind="meeting",
                  ref=f"meeting:{m.source}:{m.id}")
    return recap


def _status(task: dict, now: datetime) -> str:
    from adpilot.assistant import when as W
    if task["kind"] == "report" and task["next_run_at"]:
        return f" (first one {W.when_text(task['next_run_at'], now)})"
    if task["kind"] == "goal" and task["next_run_at"]:
        return f" (set; progress update {W.on_text(task['next_run_at'], now)})"
    if task["kind"] == "watch":
        return " (watching)"
    if task["status"] in ("done", "active"):
        return " (done)"
    return ""
