"""Audit rows written by the admin config editor's save (#862).

One ``config`` row per save that changes the file, with the admin as actor, the
first changed top-level section as target and every changed dotted path as
old → new. Secrets show only as "(changed)". A save that changes nothing, a
rejected save and a failed write write nothing.
"""
from http import HTTPStatus
from unittest.mock import patch

import pytest
import yaml
from sqlalchemy import select

from lumen.commands import erase_entity_cmd, reassign_model_cmd
from lumen.extensions import db
from lumen.models.conversation import Conversation
from lumen.models.entity import Entity
from lumen.services.audit import EMAIL_KEYS_PATH
from tests.conftest import assert_audit_free_of, audit_rows

OLD_SECRET = "client-secret-old-R4T6"
NEW_SECRET = "client-secret-new-W8N1"
ENDPOINT_KEY = "sk-endpoint-key-H2J5"


def _config(name="Before", secret=OLD_SECRET, chat="60 per minute"):
    return {
        "version": 3,
        "app": {"name": name},
        "oauth2": {"client_id": "lumen", "client_secret": secret},
        "rate_limiting": {"chat": chat},
        "models": [{"name": "m1", "input_cost_per_million": 1, "output_cost_per_million": 2,
                    "endpoints": [{"url": "http://a/v1", "api_key": ENDPOINT_KEY}]}],
    }


@pytest.fixture
def config_file(app, tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.dump(_config(), sort_keys=False))
    original = app.config["CONFIG_YAML"]
    app.config["CONFIG_YAML"] = str(cfg)
    yield cfg
    app.config["CONFIG_YAML"] = original


def _rows(app):
    with app.app_context():
        users = db.session.execute(select(Entity)).scalars().all()
        assert_audit_free_of(*users, OLD_SECRET, NEW_SECRET, ENDPOINT_KEY)
        return audit_rows()


def _email_of(app, user):
    with app.app_context():
        return db.session.get(Entity, user["id"]).email


def _masked(data):
    """``data`` as the editor sends it back: every secret still the mask."""
    data["oauth2"]["client_secret"] = "********"
    data["models"][0]["endpoints"][0]["api_key"] = "********"
    return data


def test_a_save_writes_one_row_with_the_admin_as_actor(app, admin_client, admin_user, config_file):
    data = _masked(_config(name="After", chat="120 per minute"))
    data["oauth2"]["client_secret"] = NEW_SECRET
    resp = admin_client.post("/admin/api/config", json=data)
    assert resp.status_code == HTTPStatus.OK
    assert NEW_SECRET in config_file.read_text()
    assert _rows(app) == [(
        "config", admin_user["id"], "config", "app",
        "app.name: Before → After; oauth2.client_secret: (changed); "
        "rate_limiting.chat: 60 per minute → 120 per minute",
    )]


def test_a_save_that_changes_nothing_writes_nothing(app, admin_client, config_file):
    resp = admin_client.post("/admin/api/config", json=_masked(_config()))
    assert resp.status_code == HTTPStatus.OK
    assert _rows(app) == []


def test_a_rejected_save_writes_nothing(app, admin_client, config_file):
    resp = admin_client.post("/admin/api/config", json={**_config(name="After"), "version": 2})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert _rows(app) == []


def test_a_failed_write_writes_nothing(app, admin_client, config_file):
    with patch("lumen.blueprints.admin.routes.write_config_yaml", side_effect=OSError("disk full")):
        resp = admin_client.post("/admin/api/config", json=_masked(_config(name="After")))
    assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert _rows(app) == []


def test_users_named_in_the_config_leave_no_trace_after_erasure(app, admin_client, admin_user, test_user,
                                                                 config_file, restore_config):
    """A user's email anywhere in config.yaml never reaches the log, through the editor,
    the watcher's reload with the real model sync, or reassign-model: identity settings
    show only "(changed)", other values and keys hold "(email)" instead, and a model
    named by an address is stored without a target id. No row holds the address before
    erase-entity, and none holds the user's name, email or uuid after it."""
    from tests.unit.test_audit_system import _watch_once

    email = _email_of(app, test_user)
    model = _config()["models"][0]
    by_email = {**model, "name": email, "aliases": [f"alias-{email}"],
                "endpoints": [{"url": f"http://{email}/v1", "api_key": ENDPOINT_KEY}]}
    saves = [
        {"admins": ["admin@example.com", email]},
        {"app": {"name": "Before", "email_themes": {email: "uic", "@example.org": "illinois"}}},
        {"app": {"name": "Before", "dev_user": email}},
        {"app": {"name": "Before", "dev_user": {"email": email, "groups": ["staff"]}}},
        {"app": {"name": "Before", "support": f"Write to {email}"}},
        {"app": {"name": "After"}, email: {"theme": "uic"}, "models": [model, by_email]},
    ]
    for change in saves:
        data = _masked({**_config(), **change})
        for m in data["models"]:  # a new model's masked key cannot be restored: send it as is
            m["endpoints"][0]["api_key"] = ENDPOINT_KEY
        resp = admin_client.post("/admin/api/config", json=data)
        assert resp.status_code == HTTPStatus.OK, resp.get_json()
    app.config["YAML_DATA"] = _config()
    _watch_once(app, config_file)  # the real sync creates both models

    with app.app_context():
        db.session.add(Conversation(entity_id=admin_user["id"], model=email))
        db.session.commit()
    result = app.test_cli_runner().invoke(reassign_model_cmd, [email, "m1"])
    assert result.exit_code == 0, result.output

    with app.app_context():
        rows = audit_rows()
        messages = [r[4] for r in rows]
        assert "admins: (changed)" in messages[0]
        assert "app.email_themes: (changed)" in messages[1]
        assert "app.dev_user: (changed)" in messages[2] and "app.dev_user: (changed)" in messages[3]
        assert "app.support: (changed)" in messages[4]
        # The root key holding the address is opaque; the unrelated change beside it is kept.
        assert messages[5].startswith(f"{EMAIL_KEYS_PATH}: (changed); app.name: Before → After")
        watcher, created_m1, created_by_email, reassigned = rows[6:]
        assert watcher[:4] == ("config", None, "config", EMAIL_KEYS_PATH)
        assert "app.name: Before → After" in watcher[4]
        assert created_m1 == ("model", None, "model", "m1", "config.yaml sync (reload): created")
        assert created_by_email == ("model", None, "model", None, "config.yaml sync (reload): created")
        # Its actor is covered in test_audit_system; this test's admin requests can leave
        # a request context behind that the CLI runner reuses.
        assert reassigned[2:] == ("model", None, "history reassigned to m1")
        assert len(rows) == 10
        assert_audit_free_of(email)
        assert not any("@" in str(v) for row in rows for v in row if v is not None)
        user = db.session.get(Entity, test_user["id"])
        traces = (user.name, user.email, test_user["uuid"])

    result = app.test_cli_runner().invoke(erase_entity_cmd, [test_user["uuid"], "--yes"])
    assert result.exit_code == 0, result.output
    with app.app_context():
        assert_audit_free_of(*traces)


def test_an_email_alias_or_endpoint_in_a_model_change_is_redacted(app, config_file, restore_config, test_user):
    """A changed model's message never holds an address, whatever field it came from."""
    from lumen.commands import sync_models_from_yaml
    email = _email_of(app, test_user)
    model = _config()["models"][0]
    with app.app_context():
        sync_models_from_yaml({"models": [model]}, "startup")
        changed = {**model, "aliases": [f"m1-{email}"],
                   "endpoints": [{"url": f"http://{email}/v1", "api_key": ENDPOINT_KEY}]}
        sync_models_from_yaml({"models": [changed]}, "reload")
        assert audit_rows()[-1] == (
            "model", None, "model", "m1",
            "config.yaml sync (reload): endpoints: +http://(email)/v1, −http://a/v1; aliases: (email)")
        assert_audit_free_of(email)


def test_setting_a_key_to_null_and_removing_it_are_both_recorded(app, admin_client, admin_user, config_file):
    """app.config_editor: null differs from an absent key (absent means true), so both saves write a row."""
    with_null = _masked(_config())
    with_null["app"]["config_editor"] = None
    assert admin_client.post("/admin/api/config", json=with_null).status_code == HTTPStatus.OK
    assert admin_client.post("/admin/api/config", json=_masked(_config())).status_code == HTTPStatus.OK
    assert [r[4] for r in _rows(app)] == ["app.config_editor: (unset) → null", "app.config_editor: null → (unset)"]
