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

from lumen.commands import erase_entity_cmd
from lumen.extensions import db
from lumen.models.entity import Entity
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


def test_users_named_in_the_config_leave_no_trace_after_erasure(app, admin_client, test_user, config_file,
                                                                 restore_config):
    """Emails in admins, app.email_themes, app.dev_user (both forms) or any other value are
    recorded only as "(changed)", in editor and watcher rows alike, so erasing the user
    leaves nothing in the log that identifies them."""
    from tests.unit.test_audit_system import _watch_once

    email = test_user_email = _email_of(app, test_user)
    saves = [
        {"admins": ["admin@example.com", email]},
        {"app": {"name": "Before", "email_themes": {email: "uic", "@example.org": "illinois"}}},
        {"app": {"name": "Before", "dev_user": email}},
        {"app": {"name": "Before", "dev_user": {"email": email, "groups": ["staff"]}}},
        {"app": {"name": "Before", "support": f"Write to {email}"}},
        {"models": [{**_config()["models"][0], "name": email}]},
    ]
    for change in saves:
        data = _masked({**_config(), **change})
        if "models" in change:  # a renamed model's masked key cannot be restored: send it as is
            data["models"][0]["endpoints"][0]["api_key"] = ENDPOINT_KEY
        resp = admin_client.post("/admin/api/config", json=data)
        assert resp.status_code == HTTPStatus.OK, resp.get_json()
    app.config["YAML_DATA"] = _config()
    _watch_once(app, config_file, sync=lambda data, source: db.session.commit())

    with app.app_context():
        rows = audit_rows()
        messages = [r[4] for r in rows]
        assert len(rows) == len(saves) + 1
        assert "admins: (changed)" in messages[0]
        assert "app.email_themes: (changed)" in messages[1]
        assert "app.dev_user: (changed)" in messages[2] and "app.dev_user: (changed)" in messages[3]
        assert "app.support: (changed)" in messages[4]
        assert_audit_free_of(test_user_email)
        user = db.session.get(Entity, test_user["id"])
        traces = (user.name, user.email, test_user["uuid"])

    result = app.test_cli_runner().invoke(erase_entity_cmd, [test_user["uuid"], "--yes"])
    assert result.exit_code == 0, result.output
    with app.app_context():
        assert_audit_free_of(*traces)


def test_setting_a_key_to_null_and_removing_it_are_both_recorded(app, admin_client, admin_user, config_file):
    """app.config_editor: null differs from an absent key (absent means true), so both saves write a row."""
    with_null = _masked(_config())
    with_null["app"]["config_editor"] = None
    assert admin_client.post("/admin/api/config", json=with_null).status_code == HTTPStatus.OK
    assert admin_client.post("/admin/api/config", json=_masked(_config())).status_code == HTTPStatus.OK
    assert [r[4] for r in _rows(app)] == ["app.config_editor: (unset) → null", "app.config_editor: null → (unset)"]
