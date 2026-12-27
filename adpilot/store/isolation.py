"""Brand isolation in the database: each brand's rows can only be read inside that brand.

AdPilot's own worker connects as the database owner and sees every brand, because it
manages them all. Anything that acts for ONE brand (a brand user's dashboard, a Claude
call, a brand-linked Teams chat, the MCP connector for a brand) connects through
``brand_engine(pid)`` instead: a separate Postgres login role per brand, with row-level
security on every table that holds brand data.

Why this holds even if code above it has a bug:

* The policy compares each row's ``profile_id`` with the brand of the *login* role
  (``session_user``), looked up in ``brand_db_roles``. A brand session cannot change its
  login role, and it cannot read or write ``brand_db_roles``, so nothing it runs can widen
  what it sees: not a wrong filter, not a ``SET`` command, not a query a model wrote.
* Rows with no brand (cross-brand chat, users, meeting bookkeeping) are not visible at all.
* Writes are checked the same way (``WITH CHECK``): a brand session can only write rows of
  its own brand.

Setting it up needs a database user that may create roles (``CREATEROLE`` or superuser;
the Docker setup's user is a superuser). Without that, ``available()`` is False, callers
fall back to filtering in Python, and ``python -m adpilot.store.isolation check`` says so.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
from functools import lru_cache

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

log = logging.getLogger(__name__)

GROUP = "adpilot_brands"
REGISTRY = "brand_db_roles"
# tables that hold no brand's rows, or must never be read from a brand session
NOT_BRAND_TABLES = {REGISTRY, "users", "meetings_seen", "stream_seen"}


class IsolationUnavailable(RuntimeError):
    """The database user may not create roles, so brand sessions can't be made."""


def role_name(profile_id: int) -> str:
    return f"adpilot_brand_{int(profile_id)}"


def _role_password(owner_url: str, profile_id: int) -> str:
    key = os.getenv("ADPILOT_DB_ROLE_SECRET") or make_url(owner_url).password or owner_url
    return hmac.new(key.encode(), f"brand-role:{int(profile_id)}".encode(),
                    hashlib.sha256).hexdigest()


def brand_tables(db: Engine) -> list[str]:
    from adpilot.store import schema as S
    return [t.name for t in S.metadata.sorted_tables
            if "profile_id" in t.c and t.name not in NOT_BRAND_TABLES]


def _can_create_roles(cx) -> bool:
    return bool(cx.execute(text(
        "SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname = current_user")).scalar())


def apply(db: Engine) -> bool:
    """Create the group role, the registry, the policies and the grants. Idempotent; runs
    from ``create_all``. Returns False (and changes nothing) when roles can't be made."""
    if db.dialect.name != "postgresql":
        return False
    with db.begin() as cx:
        if not _can_create_roles(cx):
            return False
        if not cx.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :g"),
                          {"g": GROUP}).scalar():
            cx.execute(text(f"CREATE ROLE {GROUP} NOLOGIN"))
        cx.execute(text(f"CREATE TABLE IF NOT EXISTS {REGISTRY} ("
                        "role_name text PRIMARY KEY, profile_id bigint NOT NULL UNIQUE)"))
        cx.execute(text(f"REVOKE ALL ON {REGISTRY} FROM PUBLIC"))
        # the brand of the LOGIN role; SECURITY DEFINER so brand sessions need no access
        cx.execute(text(f"""
            CREATE OR REPLACE FUNCTION adpilot_scope() RETURNS bigint
            LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS
            $$ SELECT profile_id FROM {REGISTRY} WHERE role_name = session_user $$"""))
        cx.execute(text("REVOKE ALL ON FUNCTION adpilot_scope() FROM PUBLIC"))
        cx.execute(text(f"GRANT EXECUTE ON FUNCTION adpilot_scope() TO {GROUP}"))
        cx.execute(text(f"GRANT USAGE ON SCHEMA public TO {GROUP}"))
        for t in brand_tables(db):
            cx.execute(text(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY"))
            cx.execute(text(f"DROP POLICY IF EXISTS brand_only ON {t}"))
            cx.execute(text(
                f"CREATE POLICY brand_only ON {t} TO {GROUP} "
                "USING (profile_id = adpilot_scope()) WITH CHECK (profile_id = adpilot_scope())"))
            cx.execute(text(f"GRANT SELECT, INSERT, UPDATE ON {t} TO {GROUP}"))
        for t in NOT_BRAND_TABLES:
            if cx.execute(text("SELECT to_regclass(:t)"), {"t": t}).scalar():
                cx.execute(text(f"REVOKE ALL ON {t} FROM {GROUP}, PUBLIC"))
        cx.execute(text(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {GROUP}"))
    return True


def available(db: Engine) -> bool:
    if db.dialect.name != "postgresql":
        return False
    with db.connect() as cx:
        return bool(cx.execute(text("SELECT to_regprocedure('adpilot_scope()')")).scalar()) \
            and _can_create_roles(cx)


def ensure_role(db: Engine, profile_id: int) -> tuple[str, str]:
    """The login role for one brand, created on first use. Returns (name, password)."""
    name, pw = role_name(profile_id), _role_password(str(db.url.render_as_string(False)),
                                                     profile_id)
    assert pw.isalnum()  # hex digest: safe to put in the statement (DDL takes no parameters)
    with db.begin() as cx:
        if not _can_create_roles(cx):
            raise IsolationUnavailable(
                "the database user can't create roles; run "
                "`python -m adpilot.store.isolation setup` as a database admin")
        if cx.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :n"), {"n": name}).scalar():
            cx.execute(text(f"ALTER ROLE {name} WITH LOGIN PASSWORD '{pw}'"))
        else:
            cx.execute(text(f"CREATE ROLE {name} WITH LOGIN PASSWORD '{pw}'"))
        cx.execute(text(f"GRANT {GROUP} TO {name}"))
        cx.execute(text(
            f"INSERT INTO {REGISTRY} (role_name, profile_id) VALUES (:n, :p) "
            "ON CONFLICT (role_name) DO UPDATE SET profile_id = EXCLUDED.profile_id"),
            {"n": name, "p": int(profile_id)})
    return name, pw


@lru_cache(maxsize=64)
def _engine_for(owner_url: str, name: str, pw: str) -> Engine:
    url = make_url(owner_url).set(username=name, password=pw)
    return create_engine(url, pool_pre_ping=True, pool_size=2, max_overflow=2, future=True)


def brand_engine(db: Engine, profile_id: int) -> Engine:
    """An engine that can only see and write one brand's rows (see module docstring)."""
    name, pw = ensure_role(db, profile_id)
    eng = _engine_for(db.url.render_as_string(False), name, pw)
    eng.adpilot_profile_id = int(profile_id)  # type: ignore[attr-defined]
    return eng


def scope_of(db: Engine) -> int | None:
    """The brand an engine is locked to, or None for the owner engine."""
    return getattr(db, "adpilot_profile_id", None)


def main(argv=None) -> None:
    import argparse

    from adpilot.config import get_settings
    from adpilot.store.schema import create_all, make_engine
    p = argparse.ArgumentParser(description="Brand isolation in the database")
    p.add_argument("command", choices=["setup", "check"])
    p.add_argument("--admin-url", help="a database URL whose user may create roles "
                   "(defaults to ADPILOT_DATABASE_URL)")
    a = p.parse_args(argv)
    db = make_engine(a.admin_url or get_settings().database_url)
    if a.command == "setup":
        create_all(db)
        ok = apply(db)
        print("brand isolation is on" if ok else
              "this database user can't create roles: rerun with --admin-url")
        return
    if not available(db):
        print("OFF: brand sessions fall back to filtering in Python. Run setup as an admin.")
        return
    from sqlalchemy import select

    from adpilot.store import schema as S
    with db.connect() as cx:
        pids = [r[0] for r in cx.execute(select(S.accounts.c.profile_id))]
    for pid in pids:
        with brand_engine(db, pid).connect() as cx:
            seen = {r[0] for r in cx.execute(select(S.accounts.c.profile_id))}
        print(f"brand {pid}: sees {sorted(seen)}", "OK" if seen == {pid} else "LEAK")


if __name__ == "__main__":
    main()
