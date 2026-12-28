from http import HTTPStatus
from urllib.parse import urlparse


def test_admin_required_returns_403_for_non_admin(app, auth_client, test_user):
    """Non-admin user should get 403 from admin endpoints."""
    resp = auth_client.get("/admin/users")
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_admin_required_redirects_unauthenticated(client):
    """Unauthenticated user is redirected rather than getting 403."""
    resp = client.get("/admin/users", follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND


def test_login_required_redirects_unauthenticated(client):
    resp = client.get("/chat", follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND
    assert urlparse(resp.headers["Location"]).path == "/"


def test_login_required_allows_authenticated(auth_client):
    resp = auth_client.get("/chat", follow_redirects=False)
    assert resp.status_code == HTTPStatus.OK


def test_inactive_user_redirected(app, client):
    """An inactive user should be redirected even with a valid session."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        entity = Entity(
            entity_type="user", email="inactive@example.com",
            name="Inactive", initials="IN", active=False,
        )
        db.session.add(entity)
        db.session.commit()
        public_id = str(entity.uuid)

    with client.session_transaction() as sess:
        sess["entity_uuid"] = public_id

    resp = client.get("/chat", follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND


def test_admin_required_rejects_inactive_admin(app, admin_client, admin_user):
    """A deactivated admin with admin mode still on is logged out of admin pages.

    Deactivation must take effect immediately: the session (including
    admin_mode) is cleared and the request is redirected to the landing page,
    as login_required does for inactive users.
    """
    from urllib.parse import urlparse

    from lumen.extensions import db
    from lumen.models.entity import Entity

    assert admin_client.get("/admin/users").status_code == HTTPStatus.OK

    with app.app_context():
        entity = db.session.get(Entity, admin_user["id"])
        entity.active = False
        db.session.commit()

    resp = admin_client.get("/admin/users", follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND
    assert urlparse(resp.headers["Location"]).path == "/"

    with admin_client.session_transaction() as sess:
        assert "entity_uuid" not in sess
        assert "admin_mode" not in sess


def test_admin_required_rejects_admin_mode_without_eligibility(auth_client):
    """Admin mode alone does not grant admin access without config eligibility.

    A user outside the YAML admins list whose session carries admin_mode is
    still forbidden, for both HTML and JSON clients.
    """
    with auth_client.session_transaction() as sess:
        sess["admin_mode"] = True

    resp = auth_client.get("/admin/users")
    assert resp.status_code == HTTPStatus.FORBIDDEN

    resp = auth_client.get("/admin/users", headers={"Accept": "application/json"})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert resp.get_json() == {"error": "Forbidden"}


def test_admin_removed_from_admins_loses_access_next_request(app, admin_client, monkeypatch):
    """Removing an admin from the config revokes access on the next request.

    The admin_mode flag stays in the session, so access must hinge on the
    config eligibility check, not on the session flag alone.
    """
    assert admin_client.get("/admin/users").status_code == HTTPStatus.OK

    monkeypatch.setitem(app.config, "YAML_DATA", {**app.config["YAML_DATA"], "admins": []})

    resp = admin_client.get("/admin/users")
    assert resp.status_code == HTTPStatus.FORBIDDEN

    with admin_client.session_transaction() as sess:
        assert sess.get("admin_mode") is True
