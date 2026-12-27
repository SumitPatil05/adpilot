"""The one door to Claude. Every model call in AdPilot goes through ``call``.

Rules it enforces, before anything leaves AdPilot:

1. **One brand per call.** A call must name the brand it is for. Calls without one are
   refused, so an "all brands" question is never sent to a model.
2. **Nothing from another brand.** The whole request (system prompt, messages, tool
   results, schema) is scanned for any other brand's identifiers: brand name, product
   names, SKUs, ASINs and campaign names. One hit and the call is blocked; the caller falls
   back to AdPilot's built-in (offline) logic.
3. **Every call is logged** in ``ai_calls``: when, which brand, what for, the model, the
   size, and whether it was sent or blocked. The log keeps no message content.

A test (tests/test_isolation.py) fails if any code calls the model outside this module.
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.engine import Engine

from adpilot.config import Settings
from adpilot.store import schema as S

log = logging.getLogger(__name__)

CACHE_SECONDS = 600
_terms_cache: dict[str, tuple[float, dict[int, set[str]]]] = {}


class Blocked(RuntimeError):
    """The call was not sent: no brand named, or another brand's data was in it."""


def new_client(s: Settings):
    import anthropic
    key = s.anthropic_api_key
    return anthropic.Anthropic(api_key=key.get_secret_value()) if key else anthropic.Anthropic()


def _brand_terms(db: Engine) -> dict[int, set[str]]:
    """Identifiers per brand, lower case. Read with the owner engine: the gateway runs inside
    AdPilot, and only uses these to check outgoing requests."""
    key = db.url.render_as_string(True)
    hit = _terms_cache.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]
    out: dict[int, set[str]] = {}

    def add(pid, *vals, min_len=4):
        for v in vals:
            v = (v or "").strip().lower()
            if len(v) >= min_len:
                out.setdefault(int(pid), set()).add(v)

    with db.connect() as cx:
        for r in cx.execute(select(S.accounts.c.profile_id, S.accounts.c.name)):
            add(r.profile_id, r.name, (r.name or "").split()[0] if r.name else "",
                str(r.profile_id))  # "Kelvora Kitchen" is often just "Kelvora"
        for r in cx.execute(select(S.inventory.c.profile_id, S.inventory.c.sku,
                                   S.inventory.c.product_name, S.inventory.c.asin).distinct()):
            add(r.profile_id, r.sku, r.product_name, r.asin)
        for r in cx.execute(select(S.entities.c.profile_id, S.entities.c.name).where(
                S.entities.c.entity_type == "campaign").distinct()):
            add(r.profile_id, r.name, min_len=8)
    _terms_cache[key] = (time.monotonic(), out)
    return out


def foreign_terms(db: Engine, profile_id: int, text: str) -> list[int]:
    """The other brands whose identifiers appear in ``text`` (empty = clean)."""
    terms = _brand_terms(db)
    mine = terms.get(int(profile_id), set())
    low = text.lower()
    found = []
    for pid, ts in terms.items():
        if pid == int(profile_id):
            continue
        for t in ts - mine:  # a word both brands use (e.g. a shared product type) is fine
            if re.search(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])", low):
                found.append(pid)
                break
    return found


def _dump(obj) -> str:
    def enc(o):
        if hasattr(o, "model_dump"):
            return o.model_dump()
        return str(o)
    return json.dumps(obj, default=enc, ensure_ascii=False)


def _log(db: Engine, profile_id, purpose: str, model: str, size: int, status: str,
         other_brands: int = 0) -> None:
    try:
        with db.begin() as cx:
            cx.execute(S.ai_calls.insert().values(
                at=datetime.now(), profile_id=profile_id, purpose=purpose, model=model,
                request_bytes=size, status=status, other_brands=other_brands))
    except Exception:
        log.exception("could not log the AI call")


def call(db: Engine, client, *, profile_id: int | None, purpose: str, **kw):
    """Send one request to Claude for ONE brand, after the checks above."""
    model = kw.get("model", "")
    body = _dump({k: kw.get(k) for k in ("system", "messages", "tools", "output_config")})
    if profile_id is None:
        _log(db, None, purpose, model, len(body), "blocked: no brand")
        raise Blocked("a model call must be for one brand")
    other = foreign_terms(db, int(profile_id), body)
    if other:
        _log(db, profile_id, purpose, model, len(body), "blocked: other brand's data",
             len(other))
        raise Blocked("the request held another brand's data")
    _log(db, profile_id, purpose, model, len(body), "sent")
    return client.beta.messages.create(**kw)
