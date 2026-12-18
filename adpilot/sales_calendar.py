"""Big Amazon.in sale windows, shared by the simulator and AdPilot's event mode.

Dates are invented approximations (the real dates are announced a few weeks ahead
each year). ``series`` links the same sale across years, so event mode can compare
this year's sale with last year's. ``traffic``/``cvr`` are only used by the simulator.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class SaleEvent:
    name: str
    series: str
    start: date
    end: date
    traffic: float = 1.0
    cvr: float = 1.0

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1


EVENTS: list[SaleEvent] = [
    SaleEvent("Republic Day sale 2025", "republic_day", date(2025, 1, 13), date(2025, 1, 19),
              1.6, 1.15),
    SaleEvent("Prime Day 2025", "prime_day", date(2025, 7, 12), date(2025, 7, 14), 2.2, 1.25),
    SaleEvent("Great Indian Festival 2025", "gif", date(2025, 9, 23), date(2025, 10, 6),
              3.5, 1.4),
    SaleEvent("Republic Day sale 2026", "republic_day", date(2026, 1, 16), date(2026, 1, 22),
              1.6, 1.15),
    SaleEvent("Prime Day 2026", "prime_day", date(2026, 7, 11), date(2026, 7, 13), 2.3, 1.25),
    SaleEvent("Great Indian Festival 2026", "gif", date(2026, 9, 23), date(2026, 10, 8),
              3.6, 1.4),
    SaleEvent("Republic Day sale 2027", "republic_day", date(2027, 1, 15), date(2027, 1, 21),
              1.6, 1.15),
]


def event_on(d: date, events=None) -> SaleEvent | None:
    return next((e for e in (events or EVENTS) if e.start <= d <= e.end), None)


def previous_of(e: SaleEvent, events=None) -> SaleEvent | None:
    """The same sale one edition earlier (e.g. last year's Republic Day sale)."""
    earlier = [x for x in (events or EVENTS) if x.series == e.series and x.end < e.start]
    return max(earlier, key=lambda x: x.start) if earlier else None
