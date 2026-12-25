"""How AdPilot talks: short, warm and specific, like a good account executive.

Phrases vary (picked by a stable seed, so tests are repeatable) and never pretend:
AdPilot works under a name, and says it is an AI whenever someone asks.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, time

ACK = ["Sure, on it.", "Got it.", "Will do.", "On it.", "Noted, doing it now.",
       "Sure thing."]
ACK_LATER = ["Sure, I'll take care of it.", "Got it, it's on my list.", "Noted.",
             "Will do."]
DONE = ["Done.", "All done.", "That's done.", "Done!"]
THANKS = ["Anytime!", "Happy to help.", "No problem!", "Sure thing."]
HELLO = ["Hi! What can I pick up for you?", "Hey! What do you need?",
         "Hi there, what's up?"]
CLOSE = ["I'll keep you posted.", "I'll keep an eye on it.", "Will update you here."]


def pick(options: list[str], seed: object) -> str:
    h = int(hashlib.sha1(str(seed).encode()).hexdigest(), 16)
    return options[h % len(options)]


def greeting(now: datetime) -> str:
    return "Good morning" if now.hour < 12 else "Good afternoon" if now.hour < 17 else \
        "Good evening"


def is_ai_answer(name: str, role: str) -> str:
    return (f"Yes, I'm an AI. I'm {name}, the AdPilot {role} on this account. I run the "
            "day-to-day work (pacing, optimisation, monitoring and reports) within the "
            "limits your team set, and a person can undo anything I do. Ask me anything "
            "or give me a task, same as you would anyone on the team.")


def hm(s: str) -> time:
    h, m = (int(x) for x in s.split(":"))
    return time(h, m)


def first_name(user: str) -> str:
    return (user or "").split()[0].split("@")[0].title() if user else ""
