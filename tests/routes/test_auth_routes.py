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


def test_callback_releases_db_connection_before_idp_calls(app, auth_client, test_user):
    """A re-login with a session cookie runs the before_request entity lookup;
    its connection must be back in the pool before the IdP token exchange."""
    from unittest.mock import MagicMock, patch

    from lumen.blueprints.auth import routes as auth_routes
    with app.app_context():
        pool = db.engine.pool

    def authorize_access_token():
        assert pool.checkedout() == 0, "DB connection held across the IdP call"
        return {"userinfo": {"email": "testuser@example.com", "name": "Renamed User"}}

    provider = MagicMock()
    provider.authorize_access_token.side_effect = authorize_access_token
    with patch.object(auth_routes.oauth, "provider", provider, create=True):
        resp = auth_client.get("/callback", follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND
    assert urlparse(resp.headers["Location"]).path == "/chat"
    provider.authorize_access_token.assert_called_once()
    with app.app_context():
        user = db.session.get(Entity, test_user["id"])
        assert (user.name, user.initials) == ("Renamed User", "RU")


# ---------------------------------------------------------------------------
# Audit log: a new user writes a "signup" row, with one child per auto-join
# group; a plain login writes none
# ---------------------------------------------------------------------------

def _signup_row(email):
    user = db.session.execute(select(Entity).filter_by(email=email, entity_type="user")).scalar_one()
    return user, (user.id, "user", str(user.uuid), "signup", None, None, None)


def _auto_join_group(name, rule_value):
    from lumen.models.group import Group
    from lumen.models.group_rule import GroupRule
    group = Group(name=name, active=True, auto_join=True)
    db.session.add(group)
    db.session.flush()
    db.session.add(GroupRule(group_id=group.id, field="email", match="contains", value=rule_value))
    db.session.commit()
    return group


def test_devlogin_first_login_writes_one_signup_row_and_repeat_writes_none(app, client):
    from tests.conftest import assert_audit_free_of, audit_tree

    assert client.get("/devlogin").status_code == HTTPStatus.FOUND
    with app.app_context():
        user, signup = _signup_row("testuser@example.com")
        assert audit_tree() == [(signup, [])]

    client.get("/logout")
    assert client.get("/devlogin").status_code == HTTPStatus.FOUND
    with app.app_context():
        assert audit_tree() == [(signup, [])]
        assert_audit_free_of(user)


def test_devlogin_first_login_lists_its_dev_groups_under_signup(app, client):
    from lumen.models.group import Group
    from lumen.services.audit import group_ref
    from tests.conftest import assert_no_childless_parents, audit_tree

    original = app.config.get("DEV_USER_GROUPS", [])
    app.config["DEV_USER_GROUPS"] = ["dev-a", "dev-b"]
    try:
        with app.app_context():
            groups = [Group(name=name, active=True) for name in ("dev-a", "dev-b")]
            db.session.add_all(groups)
            db.session.commit()
        assert client.get("/devlogin").status_code == HTTPStatus.FOUND
    finally:
        app.config["DEV_USER_GROUPS"] = original
    with app.app_context():
        user, signup = _signup_row("testuser@example.com")
        ref = str(user.uuid)
        assert audit_tree() == [(signup, [
            (user.id, "user", ref, "group", None, group_ref(g), "auto-join")
            for g in sorted(db.session.scalars(select(Group)), key=lambda g: g.id)
        ])]
        assert_no_childless_parents()


def test_callback_first_login_writes_one_signup_row_and_repeat_writes_none(app, client):
    from tests.conftest import assert_audit_free_of, audit_tree

    userinfo = {"email": "joiner.jones@example.com", "name": "Joiner Jones"}
    assert _callback_with_userinfo(client, userinfo).status_code == HTTPStatus.FOUND
    with app.app_context():
        user, signup = _signup_row("joiner.jones@example.com")
        assert audit_tree() == [(signup, [])]

    client.get("/logout")
    assert _callback_with_userinfo(client, userinfo).status_code == HTTPStatus.FOUND
    with app.app_context():
        assert audit_tree() == [(signup, [])]
        assert_audit_free_of(user)


def test_callback_first_login_with_two_auto_join_groups_writes_signup_and_two_children(app, client):
    from lumen.services.audit import group_ref
    from tests.conftest import assert_audit_free_of, assert_no_childless_parents, audit_tree

    with app.app_context():
        staff = _auto_join_group("Staff Auto", "example.com")
        joiners = _auto_join_group("Joiners Auto", "joiner")
        expected_groups = [group_ref(staff), group_ref(joiners)]
    userinfo = {"email": "joiner.jones@example.com", "name": "Joiner Jones"}
    assert _callback_with_userinfo(client, userinfo).status_code == HTTPStatus.FOUND
    with app.app_context():
        user, signup = _signup_row("joiner.jones@example.com")
        ref = str(user.uuid)
        assert audit_tree() == [(signup, [
            (user.id, "user", ref, "group", None, group, "auto-join") for group in expected_groups
        ])]
        assert_no_childless_parents()

    client.get("/logout")
    assert _callback_with_userinfo(client, userinfo).status_code == HTTPStatus.FOUND
    with app.app_context():
        assert len(audit_tree()) == 1
        assert_audit_free_of(user)


def test_callback_refused_login_writes_nothing(app, client):
    from tests.conftest import audit_rows

    resp = _callback_with_userinfo(client, {"email": "nope@example.com", "email_verified": False, "name": "Nope"})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    with app.app_context():
        assert audit_rows() == []


def test_callback_display_name_change_is_audited_and_erased_with_user(app, client):
    from lumen.commands import erase_entity_cmd
    from tests.conftest import assert_audit_free_of, audit_tree

    userinfo = {"email": "rename.me@example.com", "name": "Old Name"}
    assert _callback_with_userinfo(client, userinfo).status_code == HTTPStatus.FOUND
    client.get("/logout")

    # Returning login with a different IdP display name records "(changed)", never the name itself.
    assert _callback_with_userinfo(client, {"email": "rename.me@example.com", "name": "New Name"}).status_code == HTTPStatus.FOUND
    with app.app_context():
        user, signup = _signup_row("rename.me@example.com")
        ref, uid = str(user.uuid), user.id
        assert audit_tree() == [
            (signup, []),
            ((uid, "user", ref, "name", None, "(changed)", None), []),
        ]
        assert_audit_free_of(user, "Old Name", "New Name")

    # Another login with the same name writes nothing more.
    client.get("/logout")
    assert _callback_with_userinfo(client, {"email": "rename.me@example.com", "name": "New Name"}).status_code == HTTPStatus.FOUND
    with app.app_context():
        assert len(audit_tree()) == 2

    # Erasing the user deletes both the signup row and the name-change row.
    result = app.test_cli_runner().invoke(erase_entity_cmd, [ref, "--yes"])
    assert result.exit_code == 0, result.output
    with app.app_context():
        assert audit_tree() == [((None, "user", None, "erased", None, None, None), [])]
        assert_audit_free_of("rename.me@example.com", "Old Name", "New Name", ref)


def test_first_login_records_initial_balance_under_signup_and_returning_standalone(app, client):
    from lumen.models.group import Group
    from lumen.models.group_limit import GroupLimit
    from lumen.models.group_member import GroupMember
    from tests.conftest import assert_no_childless_parents, audit_tree

    original = app.config.get("TOKEN_DEFAULTS")
    app.config["TOKEN_DEFAULTS"] = {"max": 50, "refresh": 5, "starting": 25}
    try:
        assert _callback_with_userinfo(client, {"email": "funded@example.com", "name": "Funded"}).status_code == HTTPStatus.FOUND
    finally:
        app.config["TOKEN_DEFAULTS"] = original
    with app.app_context():
        user, signup = _signup_row("funded@example.com")
        ref = str(user.uuid)
        assert audit_tree() == [(signup, [
            (user.id, "user", ref, "coins_left", None, "25", "initial balance"),
        ])]
        assert_no_childless_parents()

    # A user who signed up without a pool and later gains one gets a standalone row on next login.
    client.get("/logout")
    assert _callback_with_userinfo(client, {"email": "later@example.com", "name": "Later"}).status_code == HTTPStatus.FOUND
    with app.app_context():
        later, later_signup = _signup_row("later@example.com")
        later_id, later_ref = later.id, str(later.uuid)
        grp = Group(name="pool-group", active=True)
        db.session.add(grp)
        db.session.flush()
        db.session.add(GroupLimit(group_id=grp.id, max_coins=100, refresh_coins=10, starting_coins=40))
        db.session.add(GroupMember(group_id=grp.id, entity_id=later_id))
        db.session.commit()
    client.get("/logout")
    assert _callback_with_userinfo(client, {"email": "later@example.com", "name": "Later"}).status_code == HTTPStatus.FOUND
    with app.app_context():
        later_actions = [a for a in audit_tree() if a[0][2] == later_ref]
        assert later_actions == [
            (later_signup, []),
            ((later_id, "user", later_ref, "coins_left", None, "40", "initial balance"), []),
        ]
