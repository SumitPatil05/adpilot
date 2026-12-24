"""Plain-English explanations for decisions.

Offline mode (no Anthropic key) uses these templates, so every action is explained
from day one. Phase C swaps in Claude for richer wording, using the same numbers.
"""
from __future__ import annotations

from adpilot.engine.decisions import Decision

VERBS = {"set_bid": "bid", "set_budget": "daily budget", "set_placement_top":
         "top-of-search bid adjustment", "set_daypart_schedule": "hour-of-day bid schedule"}


def _money(v) -> str:
    return f"₹{v:,.2f}" if isinstance(v, (int, float)) and v < 100 else (
        f"₹{v:,.0f}" if isinstance(v, (int, float)) else str(v))


def template(d: Decision) -> str:
    label = d.label or d.entity_id
    if d.status == "skipped":
        return f"No change to {label}: {d.skip_reason}"
    what = VERBS.get(d.action, d.action.replace("_", " "))
    if d.action in ("set_bid", "set_budget"):
        cur, new = float(d.current_value), float(d.proposed_value)
        direction = "Raising" if new > cur else "Lowering"
        change = f"from {_money(cur)} to {_money(new)} ({(new - cur) / cur:+.0%})"
    elif d.action == "set_placement_top":
        direction = "Raising" if d.proposed_value > d.current_value else "Lowering"
        change = f"from {d.current_value}% to {d.proposed_value}%"
    elif d.action == "create_keyword":
        v = d.proposed_value
        return (f"Adding {label} as an exact keyword at ₹{v['bid']:,.2f}: it {d.trigger}."
                + (f" Goal: {d.goal}." if d.goal else "")
                + (f" Expected effect: {d.expected_effect}." if d.expected_effect else ""))
    elif d.action == "create_target":
        v = d.proposed_value
        return (f"Adding product page {label} as a product target at ₹{v['bid']:,.2f}: it "
                f"{d.trigger}." + (f" Goal: {d.goal}." if d.goal else "")
                + (f" Expected effect: {d.expected_effect}." if d.expected_effect else ""))
    elif d.action == "create_negative_target":
        head = (f"Blocking product page {label} in this ad group {d.trigger}."
                if d.trigger.startswith("so ") else
                f"Blocking product page {label} in this ad group: it {d.trigger}.")
        return head + (
            f" Expected effect: {d.expected_effect}." if d.expected_effect else "")
    elif d.action == "create_negative":
        if d.trigger.startswith("so "):
            head = f"Adding {label} as a negative exact keyword {d.trigger}."
        elif d.trigger.startswith("matched"):
            head = f"Adding {label} as a negative exact keyword: {d.trigger}."
        else:
            head = f"Adding {label} as a negative exact keyword: it {d.trigger}."
        return head + (
            f" Expected effect: {d.expected_effect}." if d.expected_effect else "")
    elif d.action == "set_state":
        direction, change = ("Pausing" if d.proposed_value == "PAUSED" else "Enabling"), ""
        return f"{direction} {label}: {d.trigger}." + (
            f" Expected effect: {d.expected_effect}." if d.expected_effect else "")
    elif d.action == "set_daypart_schedule":
        direction, change = "Updating", "(lower bids in weak hours, higher in strong ones)"
    else:
        direction, change = "Changing", f"to {d.proposed_value}"
    if d.module == "budget" and d.trigger.startswith(("hit", "is on pace")):
        text = f"{direction} the {what} for {label} {change}, because it {d.trigger}."
    else:
        text = f"{direction} the {what} for {label} {change}: {d.trigger}."
    ev = d.evidence or {}
    if ev.get("step_capped"):
        text += (f" A full correction would be {_money(ev['ideal_bid'])}; AdPilot moves at most "
                 f"{ev['max_step_pct']:.0%} per step and will look again once new data is in.")
    if ev.get("funded_from"):
        text += " Funded by moving unused budget from " + ", ".join(ev["funded_from"]) + "."
    if d.goal:
        text += f" Goal: {d.goal}."
    if d.expected_effect:
        text += f" Expected effect: {d.expected_effect}."
    return text
