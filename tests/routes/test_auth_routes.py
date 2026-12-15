from http import HTTPStatus
from urllib.parse import urlparse

import pytest
from sqlalchemy import select

from lumen.extensions import db
from lumen.models.entity import Entity


def test_landing_unauthenticated(client):
    resp = client.get("/")
    assert resp.status_code == HTTPStatus.OK
    assert b"testuser" in resp.data or b"login" in resp.data.lower()


def test_landing_authenticated_redirects_to_chat(auth_client):
    resp = auth_client.get("/")
    assert resp.status_code == HTTPStatus.FOUND
    assert "/chat" in resp.headers["Location"]


def test_devlogin_creates_user(app, client):
    resp = client.get("/devlogin", follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND
    assert "/chat" in resp.headers["Location"]

    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        entity = db.session.execute(select(Entity).filter_by(email="testuser@example.com")).scalar_one_or_none()
        assert entity is not None
        assert entity.active is True


def test_devlogin_sets_session(client):
    with client.session_transaction() as sess:
        assert "entity_uuid" not in sess
    client.get("/devlogin")
    with client.session_transaction() as sess:
        assert "entity_uuid" in sess


def test_devlogin_reuses_existing_user(app, client):
    client.get("/devlogin")
    with client.session_transaction() as sess:
        first_id = sess["entity_uuid"]

    # Second login should reuse same entity
    client.get("/logout")
    client.get("/devlogin")
    with client.session_transaction() as sess:
        second_id = sess["entity_uuid"]

    assert first_id == second_id


def test_devlogin_assigns_dev_groups(app, client):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        from lumen.models.group import Group
        from lumen.models.group_member import GroupMember
        db.session.add(Group(name="dev-group", active=True))
        db.session.commit()

    original = app.config.get("DEV_USER_GROUPS", [])
    app.config["DEV_USER_GROUPS"] = ["dev-group"]
    try:
        client.get("/devlogin")
    finally:
        app.config["DEV_USER_GROUPS"] = original

    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        from lumen.models.group import Group
        from lumen.models.group_member import GroupMember
        entity = db.session.execute(select(Entity).filter_by(email="testuser@example.com")).scalar_one_or_none()
        group = db.session.execute(select(Group).filter_by(name="dev-group")).scalar_one_or_none()
        member = db.session.execute(select(GroupMember).filter_by(entity_id=entity.id, group_id=group.id)).scalar_one_or_none()
        assert member is not None


def test_logout_clears_session(auth_client):
    with auth_client.session_transaction() as sess:
        assert "entity_uuid" in sess

    resp = auth_client.get("/logout", follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND

    with auth_client.session_transaction() as sess:
        assert "entity_uuid" not in sess


def test_logout_redirects_to_landing(auth_client):
    resp = auth_client.get("/logout", follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND
    assert urlparse(resp.headers["Location"]).path == "/"


def test_devlogin_returns_403_when_not_configured(app, client):
    """devlogin must return 403 when DEV_USER is not set in config."""
    original = app.config.pop("DEV_USER", None)
    try:
        resp = client.get("/devlogin")
        assert resp.status_code == HTTPStatus.FORBIDDEN
    finally:
        if original is not None:
            app.config["DEV_USER"] = original


def test_devlogin_returns_404_when_not_debug(app, client):
    """Dev login is restricted to debug mode even when DEV_USER is set."""
    app.config["DEBUG"] = False
    try:
        resp = client.get("/devlogin")
        assert resp.status_code == HTTPStatus.NOT_FOUND
    finally:
        app.config["DEBUG"] = True


# ---------------------------------------------------------------------------
# OAuth callback — email_verified gate
# ---------------------------------------------------------------------------

def _callback_with_userinfo(client, userinfo):
    from unittest.mock import MagicMock, patch

    from lumen.blueprints.auth import routes as auth_routes
    provider = MagicMock()
    provider.authorize_access_token.return_value = {"userinfo": userinfo}
    with patch.object(auth_routes.oauth, "provider", provider, create=True):
        return client.get("/callback", follow_redirects=False)


@pytest.mark.parametrize(
    ("email_verified", "email"),
    [
        (False, "unv-bool@example.com"),
        ("false", "unv-str@example.com"),
        ("False", "unv-cap@example.com"),
        (" false ", "unv-pad@example.com"),
    ],
)
def test_callback_rejects_explicitly_unverified_email(app, client, email_verified, email):
    resp = _callback_with_userinfo(client, {"email": email, "email_verified": email_verified, "name": "U"})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    with app.app_context():
        assert db.session.execute(select(Entity).filter_by(email=email)).scalar_one_or_none() is None


@pytest.mark.parametrize(
    ("email_verified", "email"),
    [(False, "unv2-bool@example.com"), ("false", "unv2-str@example.com")],
)
def test_callback_allows_unverified_email_when_configured(app, client, email_verified, email):
    app.config["OAUTH2_ALLOW_UNVERIFIED_EMAIL"] = True
    try:
        resp = _callback_with_userinfo(client, {"email": email, "email_verified": email_verified, "name": "U"})
        assert resp.status_code == HTTPStatus.FOUND
        assert "/chat" in resp.headers["Location"]
    finally:
        app.config["OAUTH2_ALLOW_UNVERIFIED_EMAIL"] = False


def test_callback_allows_missing_email_verified_claim(client):
    resp = _callback_with_userinfo(client, {"email": "miss@example.com", "name": "U"})
    assert resp.status_code == HTTPStatus.FOUND
    assert "/chat" in resp.headers["Location"]


@pytest.mark.parametrize(
    ("email_verified", "email"),
    [(True, "ver-bool@example.com"), ("true", "ver-str@example.com")],
)
def test_callback_allows_verified_email(client, email_verified, email):
    resp = _callback_with_userinfo(client, {"email": email, "email_verified": email_verified, "name": "U"})
    assert resp.status_code == HTTPStatus.FOUND
    assert "/chat" in resp.headers["Location"]


# ---------------------------------------------------------------------------
# Audit log: a new user writes one "joined" row; a plain login writes none
# ---------------------------------------------------------------------------

def _joined_row(email):
    user = db.session.execute(select(Entity).filter_by(email=email, entity_type="user")).scalar_one()
    return user, ("user", user.id, "user", str(user.uuid), "joined")


def test_devlogin_first_login_writes_one_joined_row_and_repeat_writes_none(app, client):
    from tests.conftest import assert_audit_free_of, audit_rows

    assert client.get("/devlogin").status_code == HTTPStatus.FOUND
    with app.app_context():
        user, joined = _joined_row("testuser@example.com")
        assert audit_rows() == [joined]

    client.get("/logout")
    assert client.get("/devlogin").status_code == HTTPStatus.FOUND
    with app.app_context():
        assert audit_rows() == [joined]
        assert_audit_free_of(user)


def test_callback_first_login_writes_one_joined_row_and_repeat_writes_none(app, client):
    from tests.conftest import assert_audit_free_of, audit_rows

    userinfo = {"email": "joiner.jones@example.com", "name": "Joiner Jones"}
    assert _callback_with_userinfo(client, userinfo).status_code == HTTPStatus.FOUND
    with app.app_context():
        user, joined = _joined_row("joiner.jones@example.com")
        assert audit_rows() == [joined]

    client.get("/logout")
    assert _callback_with_userinfo(client, userinfo).status_code == HTTPStatus.FOUND
    with app.app_context():
        assert audit_rows() == [joined]
        assert_audit_free_of(user)


def test_callback_refused_login_writes_nothing(app, client):
    from tests.conftest import audit_rows

    resp = _callback_with_userinfo(client, {"email": "nope@example.com", "email_verified": False, "name": "Nope"})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    with app.app_context():
        assert audit_rows() == []
