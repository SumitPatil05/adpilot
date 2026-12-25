"""Times in a manager's words: "every evening at 6", "by Monday 11am", "till Sunday",
"for the weekend", "tomorrow morning", "in 2 hours".

All times are account-local (India), naive datetimes, like the rest of AdPilot.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_DAY_RE = r"(mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)(?:day|nesday|sday|urday)?"
PARTS = {"morning": time(10, 0), "noon": time(12, 0), "afternoon": time(15, 0),
         "evening": time(18, 0), "eod": time(18, 30), "end of day": time(18, 30),
         "night": time(21, 0), "tonight": time(21, 0)}


@dataclass
class Schedule:
    """When to do something. ``every`` is None (once), "day", "weekday" or a day name."""
    at: time
    every: str | None = None
    first: datetime | None = None  # once: the time; recurring: the first run

    def next_after(self, now: datetime) -> datetime:
        if self.every is None:
            return self.first or now
        d = now.date()
        for i in range(8):
            day = d + timedelta(days=i)
            cand = datetime.combine(day, self.at)
            if cand <= now:
                continue
            if self.every == "day":
                return cand
            if self.every == "weekday" and day.weekday() < 5:
                return cand
            if self.every in DAYS and day.weekday() == DAYS.index(self.every):
                return cand
        return datetime.combine(d + timedelta(days=1), self.at)

    def describe(self) -> str:
        t = clock(self.at)
        if self.every == "day":
            return f"every day at {t}"
        if self.every == "weekday":
            return f"every weekday at {t}"
        if self.every in DAYS:
            return f"every {self.every.title()} at {t}"
        return when_text(self.first) if self.first else "now"


def clock(t: time) -> str:
    h = t.hour % 12 or 12
    ampm = "am" if t.hour < 12 else "pm"
    return f"{h}{ampm}" if t.minute == 0 else f"{h}:{t.minute:02d}{ampm}"


def when_text(dt: datetime, now: datetime | None = None) -> str:
    now = now or dt
    if dt.time() == time(0, 0) and dt > now:  # midnight: name the day it starts
        if dt.date() == now.date() + timedelta(days=1):
            return "tomorrow"
        if 0 < (dt.date() - now.date()).days < 7:
            return DAYS[dt.weekday()].title()
        return f"{dt.day} {dt.strftime('%b')}"
    if dt.date() == now.date():
        return f"today at {clock(dt.time())}"
    if dt.date() == now.date() + timedelta(days=1):
        return f"tomorrow at {clock(dt.time())}"
    if 0 < (dt.date() - now.date()).days < 7:
        return f"{DAYS[dt.weekday()].title()} at {clock(dt.time())}"
    return f"{dt.day} {dt.strftime('%b')} at {clock(dt.time())}"


def on_text(dt: datetime, now: datetime | None = None) -> str:
    """when_text, ready to follow a verb: "on Monday at 10am", "today at 6pm"."""
    w = when_text(dt, now)
    return w if w.startswith(("today", "tomorrow")) else f"on {w}"


def _day_name(word: str) -> str | None:
    w = word.lower()[:3]
    for d in DAYS:
        if d.startswith(w):
            return d
    return None


def _time_of(text: str) -> time | None:
    t = text.lower()
    m = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)", t)
    if m:
        h = int(m.group(1)) % 12 + (12 if m.group(3).startswith("p") else 0)
        return time(h, int(m.group(2) or 0))
    m = re.search(r"\bat\s+(\d{1,2})(?::(\d{2}))?\b(?!\s*(?:%|lakh|l\b|k\b|days?|hours?))", t)
    if m:
        h = int(m.group(1))
        if h < 8:  # "at 6" in an office means 6 pm
            h += 12
        return time(h % 24, int(m.group(2) or 0))
    for word, tt in PARTS.items():
        if re.search(rf"\b{word}\b", t):
            return tt
    return None


def _next_day(today: date, name: str, allow_today: bool = False) -> date:
    delta = (DAYS.index(name) - today.weekday()) % 7
    if delta == 0 and not allow_today:
        delta = 7
    return today + timedelta(days=delta)


def schedule_in(text: str, now: datetime) -> Schedule | None:
    """A recurring or one-off time mentioned in ``text``, or None if there is none."""
    t = text.lower()
    at = _time_of(t)
    m = re.search(rf"\bevery\s+{_DAY_RE}\b", t) or re.search(rf"\b{_DAY_RE}s\b", t) \
        if re.search(r"\bevery\b|\b(mon|tues|wednes|thurs|fri|satur|sun)days\b", t) else None
    if m and _day_name(m.group(1)):
        return Schedule(at or time(10, 0), _day_name(m.group(1)))
    if re.search(r"\bevery\s*weekday|\bweekdays\b|\bmonday to friday\b", t):
        return Schedule(at or time(10, 0), "weekday")
    if re.search(r"\b(every|each)\s*(day|morning|evening|afternoon|night)\b|\bdaily\b|"
                 r"\bevery\s*eod\b", t):
        return Schedule(at or time(18, 0), "day")
    if re.search(r"\b(every|each)\s*week\b|\bweekly\b", t):
        return Schedule(at or time(10, 0), "monday")
    first = due_in(t, now)
    if first:
        return Schedule(first.time(), None, first)
    return None


def due_in(text: str, now: datetime) -> datetime | None:
    """A one-off time: "by 5pm", "tomorrow morning", "on Monday", "in 2 hours", "now"."""
    t = text.lower()
    m = re.search(r"\bin\s+(\d+|an?|half an)\s*(hour|hr|minute|min)s?\b", t)
    if m:
        n = {"a": 1, "an": 1, "half an": 0.5}.get(m.group(1)) or float(m.group(1))
        mins = n * 60 if m.group(2).startswith("h") else n
        return now + timedelta(minutes=mins)
    if re.search(r"\b(right now|now|asap|immediately|right away)\b", t):
        return now
    at = _time_of(t)
    day = None
    if "day after tomorrow" in t:
        day = now.date() + timedelta(days=2)
    elif "tomorrow" in t or "tmrw" in t:
        day = now.date() + timedelta(days=1)
    elif re.search(r"\b(today|tonight|eod|end of day|this evening|this afternoon)\b", t):
        day = now.date()
    else:
        m = re.search(rf"\b(?:by|on|this|next|before)?\s*{_DAY_RE}\b", t)
        if m and _day_name(m.group(1)):
            day = _next_day(now.date(), _day_name(m.group(1)), allow_today=False)
    if day is None and at is None:
        return None
    day = day or now.date()
    dt = datetime.combine(day, at or time(10, 0))
    if dt <= now and day == now.date() and at is not None and "today" not in t:
        dt += timedelta(days=1)  # "by 9am" said at 2 pm means tomorrow
    return max(dt, now)


def until_in(text: str, now: datetime) -> datetime | None:
    """The end of a temporary change: "till Monday", "for the weekend", "for 3 days",
    "today only", "until the sale ends" is not understood (None)."""
    t = text.lower()
    m = re.search(r"\bfor\s+(?:the\s+)?(?:next\s+)?(\d+|a|one|two|three)\s+(day|week)s?\b", t)
    if m:
        n = {"a": 1, "one": 1, "two": 2, "three": 3}.get(m.group(1)) or int(m.group(1))
        days = n * (7 if m.group(2) == "week" else 1)
        return datetime.combine(now.date() + timedelta(days=days), time(0, 0))
    if re.search(r"\b(for|over|this|the)\s+(the\s+)?weekend\b", t):
        mon = _next_day(now.date(), "monday", allow_today=False)
        return datetime.combine(mon, time(0, 0))
    if re.search(r"\b(today only|just today|for today|for the day|rest of (the )?day)\b", t):
        return datetime.combine(now.date() + timedelta(days=1), time(0, 0))
    if re.search(r"\b(this week|rest of (the )?week)\b", t):
        return datetime.combine(_next_day(now.date(), "monday"), time(0, 0))
    m = re.search(rf"\b(?:till|until|untill|upto|up to|through)\s+(?:next\s+)?{_DAY_RE}\b", t)
    if m and _day_name(m.group(1)):
        # "pause till Monday": back on Monday morning
        return datetime.combine(_next_day(now.date(), _day_name(m.group(1))), time(0, 0))
    m = re.search(r"\b(?:till|until|upto|up to)\s+(tomorrow|tonight|\d{1,2}\s*(?:am|pm))", t)
    if m:
        d = due_in(m.group(1), now)
        if d and m.group(1) == "tomorrow":
            d = datetime.combine(now.date() + timedelta(days=2), time(0, 0))
        return d
    return None
