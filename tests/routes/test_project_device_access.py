"""A project device grant authenticates the CLI, not its approving browser."""
from datetime import timedelta
from http import HTTPStatus
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from flask import redirect
from sqlalchemy import select

from lumen.blueprints.api import routes as api_routes
from lumen.extensions import db, oauth
from lumen.models.api_key import APIKey
from lumen.models.entity import Entity
from lumen.models.entity_manager import ProjectInvitation
from lumen.models.request_log import RequestLog
from lumen.services.crypto import hash_api_key
from lumen.timeutils import utcnow
from tests.conftest import make_project
from tests.routes.test_api_auth import _capturing_openai, _chat_post, _NonStreamResponse
from tests.routes.test_oauth_device import _issue, _poll, _request_row, _set_expiry
from tests.routes.test_preflight_queries import _own_limit

EMAIL = "maya@external.example"


@pytest.fixture
def flow(app, admin_client, monkeypatch):
    monkeypatch.setitem(app.config, "OAUTH2_PARAMS", {"idphint": "home", "skin": "campus"})
    provider = MagicMock()
    provider.authorize_redirect.side_effect = lambda **params: redirect("/mock-idp")
    provider.authorize_access_token.return_value = {"userinfo": {
        "email": EMAIL, "email_verified": True,
    }}
    monkeypatch.setattr(oauth, "provider", provider, raising=False)
    with app.app_context():
        project = make_project("Project A")
        sid = str(project.uuid)
        project_id = project.id
    # admin_client, approving browser, and polling CLI must not share cookies.
    browser, cli = app.test_client(), app.test_client()
    invited = admin_client.post(f"/projects/{sid}/users", json={"email": EMAIL})
    assert invited.status_code == HTTPStatus.CREATED
    assert EMAIL.encode() in admin_client.get(f"/projects/{sid}").data
    body = _issue(cli).get_json()
    path = f"/device?code={body['user_code']}"
    assert b"Approve a project API key" in browser.get(path, follow_redirects=True).data
    assert browser.get(path + "&project=1").location == "/mock-idp"
    params = provider.authorize_redirect.call_args.kwargs
    assert params["idphint"] == "home" and params["skin"] == "campus"
    return (browser, cli, provider, params["state"], sid, project_id, body, invited.json["invitation_id"])


@pytest.mark.parametrize("remove_before_claim", [False, True])
def test_project_device_round_trip(app, admin_client, flow, monkeypatch, test_model, test_model_endpoint, remove_before_claim):
    browser, cli, _, state, sid, project_id, body, _ = flow
    page = browser.get("/callback", query_string={"state": state}, follow_redirects=True)
    assert page.status_code == HTTPStatus.OK and b"Project A" in page.data
    with browser.session_transaction() as sess:
        assert "entity_uuid" not in sess
    assert browser.get("/chat").status_code == HTTPStatus.FOUND

    data = {"request_id": str(_request_row(app, body["user_code"]).uuid), "action": "approve"}
    assert browser.post("/oauth/project-consent", data={**data, "project": str(uuid4())}).status_code == HTTPStatus.FORBIDDEN
    assert b"Key approved" in browser.post("/oauth/project-consent", data={**data, "project": sid}).data
    with app.app_context():
        member = db.session.scalar(select(Entity).filter_by(email=EMAIL))
        member_id, member_uuid = member.id, member.uuid
        assert db.session.scalar(select(ProjectInvitation.id).filter_by(email=EMAIL)) is None
    remove_url = f"/projects/{sid}/users/{member_uuid}"
    if remove_before_claim:
        assert admin_client.delete(remove_url).status_code == HTTPStatus.NO_CONTENT
        assert _poll(cli, body).json["error"] == "access_denied"
        return
    token = _poll(cli, body).json["access_token"]
    _own_limit(app, project_id)
    _capturing_openai(monkeypatch, api_routes, lambda **kwargs: _NonStreamResponse())
    resp = _chat_post(cli, token, test_model["model_name"], False)
    assert resp.status_code == HTTPStatus.OK, resp.json
    with app.app_context():
        log = db.session.scalars(select(RequestLog)).one()
        key = db.session.get(APIKey, log.api_key_id)
        assert log.entity_id == key.entity_id == project_id
        assert key.created_by_entity_id == member_id
        member = db.session.get(Entity, member_id)
        member.active = False
        db.session.commit()
    headers = {"Authorization": f"Bearer {token}"}
    assert cli.get("/v1/models", headers=headers).status_code == HTTPStatus.UNAUTHORIZED
    with app.app_context():
        db.session.get(Entity, member_id).active = True
        db.session.commit()
    assert cli.get("/v1/models", headers=headers).status_code == HTTPStatus.OK
    assert admin_client.delete(remove_url).status_code == HTTPStatus.NO_CONTENT
    assert cli.get("/v1/models", headers={"Authorization": f"Bearer {token}"}).status_code == HTTPStatus.UNAUTHORIZED
    # A separate normal login still succeeds if the provider accepts this
    # user, even without a project membership or affiliation claim.
    assert "/chat" in browser.get("/callback").location
    with browser.session_transaction() as sess:
        assert sess["entity_uuid"] == str(member_uuid)


@pytest.mark.parametrize("case", ["withdrawn", "different-email", "missing-verification"])
def test_project_callback_denied(app, admin_client, flow, case):
    browser, _, provider, state, sid, _, _, invitation = flow
    claims = provider.authorize_access_token.return_value["userinfo"]
    if case == "withdrawn":
        assert admin_client.delete(f"/projects/{sid}/invitations/{invitation}").status_code == HTTPStatus.NO_CONTENT
    elif case == "different-email":
        claims["email"] = "someone-else@external.example"
    else:
        del claims["email_verified"]
    assert browser.get("/callback", query_string={"state": state}).status_code == HTTPStatus.FORBIDDEN
    with browser.session_transaction() as sess:
        assert "entity_uuid" not in sess and "project_approval" not in sess
    with app.app_context():
        assert db.session.scalar(select(APIKey.id)) is None


def test_project_key_collision_and_member_limit(app, flow):
    browser, cli, provider, state, sid, project_id, body, _ = flow
    def approve(body, state, overwrite=False):
        assert browser.get("/callback", query_string={"state": state}, follow_redirects=True).status_code == HTTPStatus.OK
        data = {"request_id": str(_request_row(app, body["user_code"]).uuid),
                "action": "approve", "project": sid}
        if overwrite:
            data["overwrite"] = "on"
        assert b"Key approved" in browser.post("/oauth/project-consent", data=data).data
        return _poll(cli, body).json

    def start(name):
        body = _issue(cli, name=name).json
        browser.get("/device", query_string={"code": body["user_code"], "project": "1"})
        return body, provider.authorize_redirect.call_args.kwargs["state"]

    # Even explicit overwrite may not rotate a different creator's same-name key.
    with app.app_context():
        owner_id = db.session.get(Entity, project_id).owner_entity_id
        other_key = APIKey(entity_id=project_id, created_by_entity_id=owner_id, name="opencode",
                           client_id="cli", key_hash=hash_api_key("another-member-key"))
        db.session.add(other_key)
        db.session.commit()
    first = approve(body, state, overwrite=True)["access_token"]
    assert approve(*start("another-name"))["error"] == "access_denied"
    assert approve(*start("opencode"))["error"] == "invalid_grant"
    replacement = approve(*start("opencode"), overwrite=True)["access_token"]
    for token, status in ((first, HTTPStatus.UNAUTHORIZED), ("another-member-key", HTTPStatus.OK), (replacement, HTTPStatus.OK)):
        assert cli.get("/v1/models", headers={"Authorization": f"Bearer {token}"}).status_code == status


def test_project_consent_requires_same_browser_and_live_request(app, flow):
    browser, cli, _, state, sid, _, body, _ = flow
    browser.get("/callback", query_string={"state": state}, follow_redirects=True)
    data = {"action": "approve", "project": sid, "request_id": str(_request_row(app, body["user_code"]).uuid)}
    assert cli.post("/oauth/project-consent", data=data).status_code == HTTPStatus.BAD_REQUEST
    assert browser.post("/oauth/consent", data=data).status_code == HTTPStatus.FOUND
    other = _issue(cli).json
    assert browser.post("/oauth/project-consent", data={
        **data, "request_id": str(_request_row(app, other["user_code"]).uuid),
    }).status_code == HTTPStatus.BAD_REQUEST
    _set_expiry(app, body["user_code"], utcnow() - timedelta(seconds=1))
    assert browser.post("/oauth/project-consent", data=data).status_code == HTTPStatus.FORBIDDEN
    assert _poll(cli, body).json["error"] == "expired_token"
