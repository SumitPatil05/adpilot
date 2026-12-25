"""Dashboard sign-in and roles.

Three roles:

* **admin**: everything, including the Users page and the kill switch.
* **analyst**: everything except managing users. Can revert, edit goals, rules and budgets.
* **viewer**: a brand's own people. Sees only their brands, read-only: no Settings pages,
  no revert buttons, no bulk edits. Can still ask AdPilot questions in the team chat.

Passwords are stored as scrypt hashes. Sign-in turns on as soon as one user exists; with no
users the dashboard stays open (or behind ADPILOT_DASHBOARD_PASSWORD), as before.

    python -m adpilot.auth add --email a@b.in --name Asha --role admin
    python -m adpilot.auth add --email k@kelvora.in --name Kiran --role viewer --brand "Kelvora Kitchen"
    python -m adpilot.auth list
"""
from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import hmac
import os
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.engine import Engine

from adpilot.store import schema as S

ROLES = ("admin", "analyst", "viewer")
ROLE_LABELS = {"admin": "Admin (agency)", "analyst": "Analyst (agency)",
               "viewer": "Brand viewer (read-only)"}
MIN_PASSWORD = 8
_N, _R, _P = 2 ** 14, 8, 1


@dataclass(frozen=True)
class User:
    id: int
    email: str
    name: str
    role: str
    profile_ids: tuple[int, ...] | None  # None = every brand

    @property
    def can_edit(self) -> bool:
        return self.role in ("admin", "analyst")

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    def sees(self, profile_id: int) -> bool:
        return self.profile_ids is None or int(profile_id) in self.profile_ids


def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(h).decode()


def check_password(pw: str, stored: str) -> bool:
    try:
        kind, salt, h = stored.split("$")
    except ValueError:
        return False
    if kind != "scrypt":
        return False
    got = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt), n=_N, r=_R, p=_P, dklen=32)
    return hmac.compare_digest(got, base64.b64decode(h))


def _user(r) -> User:
    pids = r["profile_ids"]
    return User(r["id"], r["email"], r["name"], r["role"],
                None if pids is None else tuple(int(p) for p in pids))


def any_users(db: Engine) -> bool:
    with db.connect() as cx:
        return bool(cx.execute(select(func.count()).select_from(S.users)
                               .where(S.users.c.active)).scalar())


def add_user(db: Engine, email: str, name: str, role: str, password: str,
             profile_ids: list[int] | None = None, now: datetime | None = None) -> User:
    email = email.strip().lower()
    if role not in ROLES:
        raise ValueError(f"role must be one of {', '.join(ROLES)}")
    if "@" not in email:
        raise ValueError("Use an email address to sign in with.")
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"Passwords need at least {MIN_PASSWORD} characters.")
    if role == "viewer" and not profile_ids:
        raise ValueError("A brand viewer needs at least one brand.")
    pids = None if role != "viewer" else sorted({int(p) for p in profile_ids})
    with db.begin() as cx:
        if cx.execute(select(S.users.c.id).where(S.users.c.email == email)).first():
            raise ValueError(f"{email} already has an account.")
        uid = cx.execute(S.users.insert().values(
            email=email, name=name.strip() or email, role=role, profile_ids=pids,
            password_hash=hash_password(password), active=True,
            created_at=now or datetime.now()).returning(S.users.c.id)).scalar()
    return User(uid, email, name, role, None if pids is None else tuple(pids))


def authenticate(db: Engine, email: str, password: str,
                 now: datetime | None = None) -> User | None:
    """The user, or None. Takes the same time whether or not the email exists."""
    with db.connect() as cx:
        r = cx.execute(select(S.users).where(S.users.c.email == email.strip().lower(),
                                             S.users.c.active)).mappings().first()
    ok = check_password(password, r["password_hash"] if r else _DUMMY)
    if not (r and ok):
        return None
    with db.begin() as cx:
        cx.execute(update(S.users).where(S.users.c.id == r["id"])
                   .values(last_login=now or datetime.now()))
    return _user(r)


def get_user(db: Engine, user_id: int) -> User | None:
    with db.connect() as cx:
        r = cx.execute(select(S.users).where(S.users.c.id == user_id, S.users.c.active)
                       ).mappings().first()
    return _user(r) if r else None


def list_users(db: Engine) -> list[dict]:
    with db.connect() as cx:
        return [dict(r) for r in cx.execute(
            select(S.users.c.id, S.users.c.email, S.users.c.name, S.users.c.role,
                   S.users.c.profile_ids, S.users.c.active, S.users.c.last_login)
            .order_by(S.users.c.id)).mappings()]


def set_active(db: Engine, user_id: int, active: bool) -> None:
    with db.begin() as cx:
        if not active:
            r = cx.execute(select(S.users.c.role).where(S.users.c.id == user_id)).scalar()
            admins = cx.execute(select(func.count()).select_from(S.users).where(
                S.users.c.role == "admin", S.users.c.active)).scalar()
            if r == "admin" and admins <= 1:
                raise ValueError("Keep at least one active admin.")
        cx.execute(update(S.users).where(S.users.c.id == user_id).values(active=active))


def set_password(db: Engine, user_id: int, password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"Passwords need at least {MIN_PASSWORD} characters.")
    with db.begin() as cx:
        cx.execute(update(S.users).where(S.users.c.id == user_id)
                   .values(password_hash=hash_password(password)))


_DUMMY = hash_password("not-a-real-password")

SESSION_HOURS = 12
_PROCESS_SECRET = os.urandom(32)


def _secret() -> bytes:
    s = os.getenv("ADPILOT_SESSION_SECRET")
    return s.encode() if s else _PROCESS_SECRET  # without it, a restart signs everyone out


def session_token(user: User, now: datetime | None = None) -> str:
    """A signed "stay signed in" token for a browser cookie: user id and expiry."""
    exp = int((now or datetime.now()).timestamp()) + SESSION_HOURS * 3600
    body = f"{user.id}.{exp}"
    sig = hmac.new(_secret(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def user_from_token(db: Engine, token: str | None, now: datetime | None = None) -> User | None:
    try:
        uid, exp, sig = (token or "").split(".")
        good = hmac.new(_secret(), f"{uid}.{exp}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, good):
            return None
        if int(exp) < (now or datetime.now()).timestamp():
            return None
        return get_user(db, int(uid))
    except ValueError:
        return None


def main(argv=None) -> None:
    from adpilot.config import get_settings
    ap = argparse.ArgumentParser(prog="python -m adpilot.auth")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add", help="add a user")
    a.add_argument("--email", required=True)
    a.add_argument("--name", default="")
    a.add_argument("--role", choices=ROLES, required=True)
    a.add_argument("--brand", action="append", default=[],
                   help="viewer only: a brand name they may see (repeat for more)")
    sub.add_parser("list", help="list users")
    args = ap.parse_args(argv)
    db = S.make_engine(get_settings().database_url)
    S.create_all(db)
    if args.cmd == "list":
        for u in list_users(db):
            print(f"{u['id']:>3}  {u['email']:<30} {u['role']:<8} "
                  f"{'active' if u['active'] else 'off'}  brands={u['profile_ids'] or 'all'}")
        return
    pids = []
    if args.brand:
        with db.connect() as cx:
            names = dict(cx.execute(select(S.accounts.c.name, S.accounts.c.profile_id)).all())
        missing = [b for b in args.brand if b not in names]
        if missing:
            raise SystemExit(f"No brand called {', '.join(missing)}. Brands: {', '.join(names)}")
        pids = [names[b] for b in args.brand]
    pw = os.getenv("ADPILOT_NEW_USER_PASSWORD") or getpass.getpass("Password: ")
    try:
        u = add_user(db, args.email, args.name, args.role, pw, pids)
    except ValueError as e:
        raise SystemExit(str(e)) from None
    print(f"Added {u.email} as {ROLE_LABELS[u.role]}.")


if __name__ == "__main__":
    main()
