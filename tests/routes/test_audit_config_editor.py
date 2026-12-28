"""Audit rows written by the admin config editor's save (#862).

A save that changes the file is one ``config save`` action by the admin: one
``config`` child per changed path outside ``models`` (id = its top-level section)
and one ``model`` child per changed model field. A single change is a plain row.
Secrets show only as "(changed)". A save that changes nothing, a rejected save and
a failed write write nothing.
"""
from http import HTTPStatus
from unittest.mock import patch

import pytest
import yaml
from sqlalchemy import select

from lumen.commands import erase_entity_cmd, reassign_model_cmd, sync_models_from_yaml
from lumen.extensions import db
from lumen.models.conversation import Conversation
from lumen.models.entity import Entity
from lumen.services.audit import EMAIL_KEYS_PATH
from tests.conftest import assert_audit_free_of, assert_no_childless_parents, audit_rows, audit_tree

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


def _tree(app):
    """Every action (see audit_tree), after checking they are well formed and hold no name, email or secret."""
    with app.app_context():
        users = db.session.execute(select(Entity)).scalars().all()
        assert_audit_free_of(*users, OLD_SECRET, NEW_SECRET, ENDPOINT_KEY)
        assert_no_childless_parents()
        return audit_tree()


def _email_of(app, user):
    with app.app_context():
        return db.session.get(Entity, user["id"]).email


def _masked(data):
    """``data`` as the editor sends it back: every secret still the mask."""
    data["oauth2"]["client_secret"] = "********"
    data["models"][0]["endpoints"][0]["api_key"] = "********"
    return data


def test_a_save_is_one_action_by_the_admin(app, admin_client, admin_user, config_file):
    data = _masked(_config(name="After", chat="120 per minute"))
    data["oauth2"]["client_secret"] = NEW_SECRET
    data["models"][0]["input_cost_per_million"] = 0.056721
    resp = admin_client.post("/admin/api/config", json=data)
    assert resp.status_code == HTTPStatus.OK
    assert NEW_SECRET in config_file.read_text()
    admin = admin_user["id"]
    assert _tree(app) == [(
        (admin, "config", None, "config save", None, None, None),
        [
            # Sorted by key: the config editor's JSON has its keys sorted.
            (admin, "config", "app", "app.name", "Before", "After", None),
            (admin, "model", "m1", "input_cost_per_million", "1", "0.056721", None),
            (admin, "config", "oauth2", "oauth2.client_secret", None, "(changed)", None),
            (admin, "config", "rate_limiting", "rate_limiting.chat", "60 per minute", "120 per minute", None),
        ],
    )]


def test_a_save_with_one_change_is_a_plain_row(app, admin_client, admin_user, config_file):
    resp = admin_client.post("/admin/api/config", json=_masked(_config(chat="120 per minute")))
    assert resp.status_code == HTTPStatus.OK
    assert _tree(app) == [((admin_user["id"], "config", "rate_limiting", "rate_limiting.chat",
                            "60 per minute", "120 per minute", None), [])]


def test_a_save_that_changes_nothing_writes_nothing(app, admin_client, config_file):
    resp = admin_client.post("/admin/api/config", json=_masked(_config()))
    assert resp.status_code == HTTPStatus.OK
    assert _tree(app) == []


def test_saving_an_unquoted_date_back_unchanged_writes_nothing(app, admin_client, config_file):
    """An unquoted end_date loads as a date; the editor gets it, and sends it back, as text."""
    config_file.write_text(config_file.read_text().replace(
        "  input_cost_per_million: 1\n", "  input_cost_per_million: 1\n  end_date: 2026-12-31\n"))
    with admin_client.get("/admin/api/config") as resp:
        sent = resp.get_json()
    assert sent["models"][0]["end_date"] != "2026-12-31"  # not a YAML date any more
    resp = admin_client.post("/admin/api/config", json=sent)
    assert resp.status_code == HTTPStatus.OK
    assert _tree(app) == []


def test_a_rejected_save_writes_nothing(app, admin_client, config_file):
    resp = admin_client.post("/admin/api/config", json={**_config(name="After"), "version": 2})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert _tree(app) == []


def test_a_failed_write_writes_nothing(app, admin_client, config_file):
    with patch("lumen.blueprints.admin.routes.write_config_yaml", side_effect=OSError("disk full")):
        resp = admin_client.post("/admin/api/config", json=_masked(_config(name="After")))
    assert resp.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert _tree(app) == []


def test_users_named_in_the_config_leave_no_trace_after_erasure(app, admin_client, admin_user, test_user,
                                                                 config_file, restore_config):
    """A user's email anywhere in config.yaml never reaches the log, through the editor,
    the watcher's reload with the real model sync, or reassign-model: identity settings
    show only (set) / (changed) / (cleared), other values and keys are hidden the same
    way or hold "(email)", and a model named by an address is stored without an id. No
    row holds the address before erase-entity, and none holds the user's name, email or
    uuid after it."""
    from tests.unit.test_audit_system import _watch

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
    _watch(app, config_file)  # the real sync creates both models

    with app.app_context():
        db.session.add(Conversation(entity_id=admin_user["id"], model=email))
        db.session.commit()
    result = app.test_cli_runner().invoke(reassign_model_cmd, [email, "m1"])
    assert result.exit_code == 0, result.output

    with app.app_context():
        assert_no_childless_parents()
        rows = audit_rows()
        changes = {(r[1], r[2], r[3], r[5]) for r in rows}
        assert ("config", "admins", "admins", "(set)") in changes
        assert ("config", "app", "app.email_themes", "(set)") in changes
        assert ("config", "app", "app.dev_user", "(set)") in changes
        assert ("config", "app", "app.dev_user", "(changed)") in changes
        assert ("config", "app", "app.support", "(set)") in changes
        # The root key holding the address is opaque; the unrelated change beside it is kept.
        assert ("config", EMAIL_KEYS_PATH, EMAIL_KEYS_PATH, "(set)") in changes
        assert ("config", "app", "app.name", "After") in changes
        # The model named by the address, created by the reload's sync and then reassigned, has no id.
        ((_, reload_children),) = [action for action in audit_tree() if action[0][3] == "config.yaml reload"]
        assert (None, "model", None, "created", None, None, None) in reload_children
        assert rows[-1][1:] == ("model", None, "reassigned to", None, "m1", None)
        assert_audit_free_of(email)
        assert not any("@" in str(v) for row in rows for v in row if v is not None)
        user = db.session.get(Entity, test_user["id"])
        traces = (user.name, user.email, test_user["uuid"])

    result = app.test_cli_runner().invoke(erase_entity_cmd, [test_user["uuid"], "--yes"])
    assert result.exit_code == 0, result.output
    with app.app_context():
        assert_audit_free_of(*traces)
        assert_no_childless_parents()


def test_an_email_alias_or_endpoint_in_a_model_change_is_redacted(app, config_file, restore_config, test_user):
    """A changed model's rows never hold an address or a URL credential, whatever field it came from.

    An endpoint URL with user info (an address) or a query records only as a change
    marker; an alias holding an address records "(email)".
    """
    email = _email_of(app, test_user)
    model = _config()["models"][0]
    with app.app_context():
        sync_models_from_yaml({"models": [model]}, "startup")
        changed = {**model, "aliases": [f"m1-{email}"],
                   "endpoints": [{"url": f"http://{email}/v1", "api_key": ENDPOINT_KEY},
                                 {"url": f"http://b/v1?key={ENDPOINT_KEY}", "api_key": ENDPOINT_KEY}]}
        sync_models_from_yaml({"models": [changed]}, "reload")
        assert audit_tree()[-1][1] == [
            (None, "model", "m1", "endpoints[http://example.com/v1].url", None, "(set)", None),
            (None, "model", "m1", "endpoints[http://b/v1].url", None, "(set)", None),
            (None, "model", "m1", "endpoints[http://a/v1].url", "http://a/v1", None, None),
            (None, "model", "m1", "alias", None, "(email)", None),
        ]
        assert_audit_free_of(email, ENDPOINT_KEY)
        assert_no_childless_parents()


def test_setting_a_key_to_null_and_removing_it_are_both_recorded(app, admin_client, admin_user, config_file):
    """app.config_editor: null differs from an absent key (absent means true), so both saves write a row."""
    with_null = _masked(_config())
    with_null["app"]["config_editor"] = None
    assert admin_client.post("/admin/api/config", json=with_null).status_code == HTTPStatus.OK
    assert admin_client.post("/admin/api/config", json=_masked(_config())).status_code == HTTPStatus.OK
    assert [(r[0][3], r[0][4], r[0][5]) for r in _tree(app)] == [
        ("app.config_editor", None, "null"),
        ("app.config_editor", "null", None),
    ]
