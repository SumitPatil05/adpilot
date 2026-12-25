"""Dashboard sign-in and roles."""
import pytest

from adpilot import auth
from tests.test_pipeline import engine  # noqa: F401


def test_sign_in_roles_and_brand_scope(engine):  # noqa: F811
    assert not auth.any_users(engine)
    admin = auth.add_user(engine, "Asha@Agency.in", "Asha", "admin", "correct-horse")
    assert auth.any_users(engine) and admin.email == "asha@agency.in"
    viewer = auth.add_user(engine, "kiran@kelvora.in", "Kiran", "viewer", "kitchen-123",
                           [222, 222])
    assert auth.authenticate(engine, "ASHA@agency.in", "correct-horse").is_admin
    assert auth.authenticate(engine, "asha@agency.in", "wrong-password") is None
    assert auth.authenticate(engine, "nobody@x.in", "correct-horse") is None
    v = auth.authenticate(engine, "kiran@kelvora.in", "kitchen-123")
    assert v.id == viewer.id and not v.can_edit and v.profile_ids == (222,)
    assert v.sees(222) and not v.sees(111) and admin.sees(111)
    stored = auth.list_users(engine)[0]
    assert "correct-horse" not in str(stored) and stored["last_login"] is not None

    with pytest.raises(ValueError, match="already"):
        auth.add_user(engine, "asha@agency.in", "A", "analyst", "another-pass")
    with pytest.raises(ValueError, match="brand"):
        auth.add_user(engine, "x@y.in", "X", "viewer", "long-enough")
    with pytest.raises(ValueError, match="characters"):
        auth.add_user(engine, "x@y.in", "X", "analyst", "short")
    with pytest.raises(ValueError, match="admin"):
        auth.set_active(engine, admin.id, False)  # the last admin stays

    auth.set_active(engine, viewer.id, False)
    assert auth.authenticate(engine, "kiran@kelvora.in", "kitchen-123") is None
    auth.set_password(engine, admin.id, "new-password-1")
    assert auth.authenticate(engine, "asha@agency.in", "new-password-1")
    assert auth.authenticate(engine, "asha@agency.in", "correct-horse") is None


def test_session_token(engine):  # noqa: F811
    from datetime import datetime, timedelta
    u = auth.add_user(engine, "a@b.in", "A", "analyst", "long-enough-1")
    now = datetime(2026, 12, 25, 9)
    t = auth.session_token(u, now)
    assert auth.user_from_token(engine, t, now).id == u.id
    assert auth.user_from_token(engine, t, now + timedelta(hours=13)) is None  # expired
    uid, exp, sig = t.split(".")
    assert auth.user_from_token(engine, f"{int(uid) + 1}.{exp}.{sig}", now) is None  # forged
    assert auth.user_from_token(engine, "junk", now) is None
    assert auth.user_from_token(engine, None, now) is None
