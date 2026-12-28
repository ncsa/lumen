"""Audit rows written by the groups pages and the admin edits (#862).

Each audited path writes the rows and parent/child structure of the plan's row
shapes: one change is a plain row, several are one action (a parent row with a
child per change), and a no-op save or a rejected request writes nothing. Users
are named only by token.
"""
from datetime import timedelta
from decimal import Decimal
from http import HTTPStatus

import pytest
from sqlalchemy import delete, select

from lumen.commands import erase_entity_cmd
from lumen.extensions import db
from lumen.models.entity import Entity
from lumen.models.entity_balance import EntityBalance
from lumen.models.entity_limit import EntityLimit
from lumen.models.group import Group
from lumen.models.group_limit import GroupLimit
from lumen.models.group_member import GroupMember
from lumen.models.model_config import ModelConfig
from lumen.services.audit import ERASED_USER_TOKEN
from lumen.services.token_refill import refill_coin_balances
from lumen.timeutils import utcnow
from tests.conftest import assert_audit_free_of, assert_no_childless_parents, audit_rows, audit_tree, make_project


def _tree(app):
    """Every action as ``(row, [children])``, after the shared name/email and structure checks.

    Rows are ``(actor_entity_id, target, target_ref, key, old_value, new_value, note)``.
    """
    with app.app_context():
        users = db.session.execute(select(Entity).where(Entity.entity_type == "user")).scalars().all()
        assert_audit_free_of(*users)
        assert_no_childless_parents()
        return audit_tree()


def _row(actor, target, ref, key, old=None, new=None, note=None):
    return (actor, target, ref, key, old, new, note)


def _plain(actor, target, ref, key, old=None, new=None, note=None):
    """A single-row action."""
    return (_row(actor, target, ref, key, old, new, note), [])


def _action(actor, target, ref, key, *children, note=None):
    """A parent row with children given as ``(key, old, new)`` on the same target."""
    return (_row(actor, target, ref, key, note=note), [_row(actor, target, ref, *c) for c in children])


def _group(app, name="staff", owner_id=None, members=(), auto_join=False):
    """A group; returns ``(id, uuid string)``."""
    with app.app_context():
        group = Group(name=name, active=True, auto_join=auto_join)
        db.session.add(group)
        db.session.flush()
        if owner_id:
            db.session.add(GroupMember(group_id=group.id, entity_id=owner_id, is_owner=True))
        for member_id in members:
            db.session.add(GroupMember(group_id=group.id, entity_id=member_id))
        db.session.commit()
        return group.id, str(group.uuid)


@pytest.fixture
def second_user(app):
    with app.app_context():
        e = Entity(entity_type="user", email="bertha.second@example.com", name="Bertha Second",
                   initials="BS", active=True)
        db.session.add(e)
        db.session.commit()
        return {"id": e.id, "uuid": str(e.uuid)}


@pytest.fixture
def owner_client(auth_client):
    """test_user, who owns the groups made with owner_id=test_user["id"]."""
    return auth_client


# ---------------------------------------------------------------------------
# Groups
# ---------------------------------------------------------------------------

def test_create_writes_a_created_action_with_its_initial_fields(app, admin_client, admin_user):
    resp = admin_client.post("/groups", json={"name": "staff"})
    assert resp.status_code == HTTPStatus.CREATED
    assert _tree(app) == [
        _action(admin_user["id"], "group", resp.get_json()["id"], "created",
                ("name", None, "(set)"), ("active", None, "on")),
    ]


def test_create_with_owner_rules_and_pool(app, admin_client, admin_user, test_user):
    resp = admin_client.post("/groups", json={
        "name": "lab", "description": "the lab", "owner_email": "testuser@example.com",
        "rules": [{"field": "affiliation", "match": "equals", "value": "staff"}],
        "max_coins": 100, "refresh_coins": 10,
    })
    assert resp.status_code == HTTPStatus.CREATED
    gid = resp.get_json()["id"]
    assert _tree(app) == [
        _action(admin_user["id"], "group", gid, "created",
                ("name", None, "(set)"), ("description", None, "(set)"), ("active", None, "on"),
                ("owner", None, f"[user:{test_user['uuid']}]"), ("rules", None, "1"),
                ("max_coins", None, "100"), ("refresh_coins", None, "10"), ("starting_coins", None, "100")),
    ]


@pytest.mark.parametrize("payload, status", [
    ({"name": ""}, HTTPStatus.BAD_REQUEST),
    ({"name": "x", "rules": "nope"}, HTTPStatus.BAD_REQUEST),
    ({"name": "x", "auto_join": True}, HTTPStatus.BAD_REQUEST),
    ({"name": "x", "owner_email": "nobody@example.com"}, HTTPStatus.NOT_FOUND),
    ({"name": "x", "max_coins": "lots"}, HTTPStatus.BAD_REQUEST),
])
def test_rejected_create_writes_nothing(app, admin_client, payload, status):
    resp = admin_client.post("/groups", json=payload)
    assert resp.status_code == status
    assert _tree(app) == []


def test_duplicate_create_writes_nothing(app, admin_client):
    _group(app, "staff")
    resp = admin_client.post("/groups", json={"name": "staff"})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert _tree(app) == []


def test_non_admin_create_writes_nothing(app, auth_client):
    resp = auth_client.post("/groups", json={"name": "staff"})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert _tree(app) == []


def test_update_of_several_fields_writes_an_updated_action(app, owner_client, test_user):
    _, guuid = _group(app, "staff", owner_id=test_user["id"])
    resp = owner_client.patch(f"/groups/{guuid}", json={"name": "staff-2", "active": False})
    assert resp.status_code == HTTPStatus.OK
    resp = owner_client.patch(f"/groups/{guuid}", json={"description": "the staff"})
    assert resp.status_code == HTTPStatus.OK
    assert _tree(app) == [
        _action(test_user["id"], "group", guuid, "updated", ("name", None, "(changed)"), ("active", "on", "off")),
        _plain(test_user["id"], "group", guuid, "description", None, "(set)"),
    ]


def test_group_fields_and_pool_saved_together_are_one_action(app, admin_client, admin_user):
    _, guuid = _group(app, "staff")
    resp = admin_client.patch(f"/groups/{guuid}", json={"active": False, "max_coins": 100})
    assert resp.status_code == HTTPStatus.OK
    assert _tree(app) == [
        _action(admin_user["id"], "group", guuid, "updated", ("max_coins", None, "100"),
                ("refresh_coins", None, "0"), ("starting_coins", None, "100"), ("active", "on", "off")),
    ]


@pytest.mark.parametrize("pool", [{"max_coins": "lots"}, {"refresh_coins": 5}])
def test_group_fields_with_a_rejected_pool_are_rolled_back(app, admin_client, pool):
    """Valid group fields saved with a pool the edit rejects: nothing is saved or recorded."""
    gid, guuid = _group(app, "staff")
    resp = admin_client.patch(f"/groups/{guuid}", json={"name": "staff-2", "active": False, **pool})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert _tree(app) == []
    with app.app_context():
        group = db.session.get(Group, gid)
        assert (group.name, group.active) == ("staff", True)


def test_noop_update_writes_nothing(app, owner_client, test_user):
    _, guuid = _group(app, "staff", owner_id=test_user["id"])
    resp = owner_client.patch(f"/groups/{guuid}", json={"name": "staff", "active": True, "description": ""})
    assert resp.status_code == HTTPStatus.OK
    assert _tree(app) == []


@pytest.mark.parametrize("payload, status", [
    ({"name": ""}, HTTPStatus.BAD_REQUEST),
    ({"name": "taken"}, HTTPStatus.CONFLICT),
    ({"max_coins": 5}, HTTPStatus.FORBIDDEN),
])
def test_rejected_update_writes_nothing(app, owner_client, test_user, payload, status):
    _, guuid = _group(app, "staff", owner_id=test_user["id"])
    _group(app, "taken")
    resp = owner_client.patch(f"/groups/{guuid}", json=payload)
    assert resp.status_code == status
    assert _tree(app) == []


def test_update_by_a_non_owner_writes_nothing(app, auth_client):
    _, guuid = _group(app, "staff")
    resp = auth_client.patch(f"/groups/{guuid}", json={"name": "x"})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    resp = auth_client.post(f"/groups/{guuid}/toggle")
    assert resp.status_code == HTTPStatus.FORBIDDEN
    resp = auth_client.delete(f"/groups/{guuid}")
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert _tree(app) == []


def test_group_pool_edit_and_clear(app, admin_client, admin_user):
    _, guuid = _group(app, "staff")
    resp = admin_client.patch(f"/groups/{guuid}", json={"max_coins": 100, "refresh_coins": 10})
    assert resp.status_code == HTTPStatus.OK
    resp = admin_client.patch(f"/groups/{guuid}", json={"max_coins": 200, "refresh_coins": 20})
    assert resp.status_code == HTTPStatus.OK
    resp = admin_client.patch(f"/groups/{guuid}", json={"max_coins": "200", "refresh_coins": 20})
    assert resp.status_code == HTTPStatus.OK
    resp = admin_client.patch(f"/groups/{guuid}", json={"max_coins": -2})
    assert resp.status_code == HTTPStatus.OK
    resp = admin_client.patch(f"/groups/{guuid}", json={"max_coins": ""})
    assert resp.status_code == HTTPStatus.OK
    resp = admin_client.patch(f"/groups/{guuid}", json={"max_coins": ""})
    assert resp.status_code == HTTPStatus.OK
    resp = admin_client.patch(f"/groups/{guuid}", json={"max_coins": -5})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    who = (admin_user["id"], "group", guuid)
    assert _tree(app) == [
        _action(*who, "updated", ("max_coins", None, "100"), ("refresh_coins", None, "10"),
                ("starting_coins", None, "100")),
        _action(*who, "updated", ("max_coins", "100", "200"), ("refresh_coins", "10", "20"),
                ("starting_coins", "100", "200")),
        _plain(*who, "max_coins", "200", "unlimited"),
        _action(*who, "updated", ("max_coins", "unlimited", None), ("refresh_coins", "20", None),
                ("starting_coins", "200", None)),
    ]


def test_toggle_writes_one_row(app, owner_client, test_user):
    _, guuid = _group(app, "staff", owner_id=test_user["id"])
    resp = owner_client.post(f"/groups/{guuid}/toggle")
    assert resp.status_code == HTTPStatus.OK
    resp = owner_client.post(f"/groups/{guuid}/toggle")
    assert resp.status_code == HTTPStatus.OK
    assert _tree(app) == [
        _plain(test_user["id"], "group", guuid, "active", "on", "off"),
        _plain(test_user["id"], "group", guuid, "active", "off", "on"),
    ]


def test_delete_keeps_the_owner_and_a_repeat_writes_nothing(app, owner_client, test_user):
    _, guuid = _group(app, "staff", owner_id=test_user["id"])
    resp = owner_client.delete(f"/groups/{guuid}")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    resp = owner_client.delete(f"/groups/{guuid}")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    assert _tree(app) == [
        _action(test_user["id"], "group", guuid, "deleted", ("active", "on", None),
                ("owner", f"[user:{test_user['uuid']}]", None)),
    ]


def test_delete_of_an_ownerless_group_lists_only_active(app, admin_client, admin_user):
    _, guuid = _group(app, "staff")
    resp = admin_client.delete(f"/groups/{guuid}")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    assert _tree(app) == [_action(admin_user["id"], "group", guuid, "deleted", ("active", "on", None))]


def test_delete_lists_the_last_rules_and_pool(app, admin_client, admin_user):
    gid, guuid = _group(app, "auto")
    resp = admin_client.put(f"/groups/{guuid}/rules", json={
        "auto_join": True, "rules": [{"field": "affiliation", "match": "equals", "value": "staff"}]})
    assert resp.status_code == HTTPStatus.OK
    with app.app_context():
        db.session.add(GroupLimit(group_id=gid, max_coins=50, refresh_coins=10, starting_coins=50))
        db.session.commit()
    resp = admin_client.delete(f"/groups/{guuid}")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    who = (admin_user["id"], "group", guuid)
    assert _tree(app)[1:] == [
        _action(*who, "deleted", ("active", "on", None), ("auto_join", "on", None), ("rules", "1", None),
                ("max_coins", "50", None), ("refresh_coins", "10", None), ("starting_coins", "50", None)),
    ]


def test_rules_write_one_row_and_a_repeat_writes_nothing(app, admin_client, admin_user):
    _, guuid = _group(app, "staff")
    payload = {"auto_join": True, "rules": [
        {"field": "affiliation", "match": "equals", "value": "staff"},
        {"field": "email", "match": "contains", "value": "@x.edu"},
    ]}
    resp = admin_client.put(f"/groups/{guuid}/rules", json=payload)
    assert resp.status_code == HTTPStatus.OK
    resp = admin_client.put(f"/groups/{guuid}/rules", json=payload)
    assert resp.status_code == HTTPStatus.OK
    payload["rules"] = payload["rules"][:1]
    payload["auto_join"] = False
    resp = admin_client.put(f"/groups/{guuid}/rules", json=payload)
    assert resp.status_code == HTTPStatus.OK
    who = (admin_user["id"], "group", guuid)
    assert _tree(app) == [
        _action(*who, "updated", ("auto_join", "off", "on"), ("rules", "0", "2")),
        _action(*who, "updated", ("auto_join", "on", "off"), ("rules", "2", "1")),
    ]


def test_a_rule_change_that_keeps_the_count_records_a_change_and_a_reorder_records_nothing(app, admin_client, admin_user):
    _, guuid = _group(app, "staff")
    rules = [{"field": "affiliation", "match": "equals", "value": "staff"},
             {"field": "email", "match": "contains", "value": "@x.edu"}]
    for payload in (rules, rules[::-1], [rules[0], {**rules[1], "value": "@y.edu"}]):
        resp = admin_client.put(f"/groups/{guuid}/rules", json={"auto_join": True, "rules": payload})
        assert resp.status_code == HTTPStatus.OK
    who = (admin_user["id"], "group", guuid)
    assert _tree(app) == [
        _action(*who, "updated", ("auto_join", "off", "on"), ("rules", "0", "2")),
        _plain(*who, "rules", None, "(changed)"),
    ]


def test_rule_values_never_reach_the_log_before_or_after_erasure(app, admin_client, test_user, second_user):
    """A rule value can be an email or a secret; it is never written, so erasure has nothing to miss."""
    secret, other_secret = "rule-secret-QX7Z", "rule-secret-W4KP"
    resp = admin_client.post("/groups", json={"name": "lab", "auto_join": True, "rules": [
        {"field": "email", "match": "equals", "value": "testuser@example.com"},
        {"field": "client_secret", "match": "equals", "value": secret},
    ]})
    assert resp.status_code == HTTPStatus.CREATED
    guuid = resp.get_json()["id"]
    resp = admin_client.put(f"/groups/{guuid}/rules", json={"auto_join": True, "rules": [
        {"field": "email", "match": "equals", "value": "bertha.second@example.com"},
        {"field": "client_secret", "match": "equals", "value": other_secret},
    ]})
    assert resp.status_code == HTTPStatus.OK
    with app.app_context():
        users = [db.session.get(Entity, test_user["id"]), db.session.get(Entity, second_user["id"])]
        traces = [(u.name, u.email) for u in users]
        assert_audit_free_of(*users, secret, other_secret)
        assert [(r[3], r[4], r[5]) for r in audit_rows()] == [
            ("created", None, None), ("name", None, "(set)"), ("active", None, "on"), ("auto_join", None, "on"),
            ("rules", None, "2"), ("rules", None, "(changed)"),
        ]

    result = app.test_cli_runner().invoke(erase_entity_cmd, [test_user["uuid"], "--yes"])

    assert result.exit_code == 0, result.output
    with app.app_context():
        assert_audit_free_of(*(t for pair in traces for t in pair), test_user["uuid"], secret, other_secret)
        assert len(audit_rows()) == 7
        assert_no_childless_parents()


def test_group_free_text_never_reaches_the_log_before_or_after_erasure(app, admin_client, test_user, second_user):
    """A name, description or rule field can hold an email or a secret; none of that text is written."""
    secret = "group-secret-H2NV"
    resp = admin_client.post("/groups", json={
        "name": "Contact testuser@example.com", "description": f"Ask Test User, key {secret}",
        "auto_join": True, "rules": [{"field": "testuser@example.com", "match": "equals", "value": "x"}],
    })
    assert resp.status_code == HTTPStatus.CREATED
    guuid = resp.get_json()["id"]
    resp = admin_client.patch(f"/groups/{guuid}", json={
        "name": "Contact bertha.second@example.com", "description": "Ask Bertha Second",
    })
    assert resp.status_code == HTTPStatus.OK
    resp = admin_client.put(f"/groups/{guuid}/rules", json={"auto_join": True, "rules": [
        {"field": "bertha.second@example.com", "match": "equals", "value": "x"},
    ]})
    assert resp.status_code == HTTPStatus.OK
    resp = admin_client.patch(f"/groups/{guuid}", json={"description": ""})
    assert resp.status_code == HTTPStatus.OK
    with app.app_context():
        users = [db.session.get(Entity, test_user["id"]), db.session.get(Entity, second_user["id"])]
        traces = [t for u in users for t in (u.name, u.email)]
        assert_audit_free_of(*users, secret, "Contact", "Ask")
        assert [(r[3], r[4], r[5]) for r in audit_rows()] == [
            ("created", None, None), ("name", None, "(set)"), ("description", None, "(set)"),
            ("active", None, "on"), ("auto_join", None, "on"), ("rules", None, "1"),
            ("updated", None, None), ("name", None, "(changed)"), ("description", None, "(changed)"),
            ("rules", None, "(changed)"),
            ("description", None, "(cleared)"),
        ]

    result = app.test_cli_runner().invoke(erase_entity_cmd, [test_user["uuid"], "--yes"])

    assert result.exit_code == 0, result.output
    with app.app_context():
        assert_audit_free_of(*traces, test_user["uuid"], secret, "Contact", "Ask")
        assert len(audit_rows()) == 12
        assert_no_childless_parents()


@pytest.mark.parametrize("payload, status", [
    ({"rules": [{"field": "a", "match": "like", "value": "b"}]}, HTTPStatus.BAD_REQUEST),
    ({"auto_join": True, "rules": []}, HTTPStatus.BAD_REQUEST),
    ({"auto_join": True, "rules": [{"field": "a", "match": "equals", "value": "b"}]}, HTTPStatus.CONFLICT),
])
def test_rejected_rules_write_nothing(app, admin_client, test_user, payload, status):
    _, guuid = _group(app, "staff", owner_id=test_user["id"])
    resp = admin_client.put(f"/groups/{guuid}/rules", json=payload)
    assert resp.status_code == status
    assert _tree(app) == []


def test_member_add_and_remove_target_the_member(app, owner_client, test_user, second_user):
    _, guuid = _group(app, "staff", owner_id=test_user["id"])
    resp = owner_client.post(f"/groups/{guuid}/members", json={"entity_id": second_user["uuid"]})
    assert resp.status_code == HTTPStatus.CREATED
    resp = owner_client.delete(f"/groups/{guuid}/members/{second_user['uuid']}")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    who = (test_user["id"], "user", second_user["uuid"])
    assert _tree(app) == [
        _plain(*who, "group", None, f"[group:{guuid}]"),
        _plain(*who, "group", f"[group:{guuid}]", None),
    ]


def test_member_add_of_a_project_targets_the_project(app, owner_client, test_user):
    _, guuid = _group(app, "staff", owner_id=test_user["id"])
    with app.app_context():
        project_uuid = str(make_project("Lab Bot").uuid)
    resp = owner_client.post(f"/groups/{guuid}/members", json={"entity_id": project_uuid})
    assert resp.status_code == HTTPStatus.CREATED
    assert _tree(app) == [_plain(test_user["id"], "project", project_uuid, "group", None, f"[group:{guuid}]")]


def test_rejected_member_changes_write_nothing(app, owner_client, test_user, second_user):
    gid, guuid = _group(app, "staff", owner_id=test_user["id"], members=[second_user["id"]])
    url = f"/groups/{guuid}/members"
    resp = owner_client.post(url, json={})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    resp = owner_client.post(url, json={"entity_id": "not-a-uuid"})
    assert resp.status_code == HTTPStatus.NOT_FOUND
    resp = owner_client.post(url, json={"entity_id": second_user["uuid"]})
    assert resp.status_code == HTTPStatus.CONFLICT
    resp = owner_client.delete(f"{url}/{test_user['uuid']}")
    assert resp.status_code == HTTPStatus.CONFLICT
    resp = owner_client.delete(f"{url}/00000000-0000-0000-0000-000000000000")
    assert resp.status_code == HTTPStatus.NOT_FOUND
    with app.app_context():
        db.session.get(Entity, second_user["id"]).active = False
        db.session.execute(delete(GroupMember).where(GroupMember.group_id == gid,
                                                     GroupMember.entity_id == second_user["id"]))
        db.session.commit()
    resp = owner_client.post(url, json={"entity_id": second_user["uuid"]})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert _tree(app) == []


def test_owner_transfer_writes_both_tokens(app, owner_client, test_user, second_user):
    _, guuid = _group(app, "staff", owner_id=test_user["id"], members=[second_user["id"]])
    resp = owner_client.post(f"/groups/{guuid}/owner", json={"entity_id": second_user["uuid"]})
    assert resp.status_code == HTTPStatus.OK
    assert _tree(app) == [
        _plain(test_user["id"], "group", guuid, "owner", f"[user:{test_user['uuid']}]", f"[user:{second_user['uuid']}]"),
    ]


def test_owner_transfer_of_an_ownerless_group(app, admin_client, admin_user, second_user):
    _, guuid = _group(app, "staff", members=[second_user["id"]])
    resp = admin_client.post(f"/groups/{guuid}/owner", json={"entity_id": second_user["uuid"]})
    assert resp.status_code == HTTPStatus.OK
    assert _tree(app) == [_plain(admin_user["id"], "group", guuid, "owner", None, f"[user:{second_user['uuid']}]")]


def test_rejected_owner_transfers_write_nothing(app, owner_client, test_user, second_user):
    _, guuid = _group(app, "staff", owner_id=test_user["id"])
    url = f"/groups/{guuid}/owner"
    resp = owner_client.post(url, json={})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    resp = owner_client.post(url, json={"entity_id": second_user["uuid"]})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    resp = owner_client.post(url, json={"entity_id": test_user["uuid"]})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert _tree(app) == []


# ---------------------------------------------------------------------------
# Admin user edits
# ---------------------------------------------------------------------------

def test_admin_toggle_writes_one_row(app, admin_client, admin_user, test_user):
    resp = admin_client.post(f"/admin/users/{test_user['uuid']}/toggle")
    assert resp.status_code == HTTPStatus.OK
    assert _tree(app) == [_plain(admin_user["id"], "user", test_user["uuid"], "active", "on", "off")]


def test_admin_toggle_of_an_unknown_user_writes_nothing(app, admin_client):
    resp = admin_client.post("/admin/users/00000000-0000-0000-0000-000000000000/toggle")
    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert _tree(app) == []


def test_admin_edit_writes_one_row_per_kind_of_change(app, admin_client, admin_user, test_user):
    _group(app, "g1", members=[test_user["id"]])
    _, g2_uuid = _group(app, "g2")
    _, g3_uuid = _group(app, "g3", members=[test_user["id"]])
    resp = admin_client.patch(f"/admin/users/{test_user['uuid']}", json={
        "active": False, "max_coins": 100, "refresh_coins": 5,
        "add_group_ids": [g2_uuid], "remove_group_ids": [g3_uuid],
    })
    assert resp.status_code == HTTPStatus.OK
    who = (admin_user["id"], "user", test_user["uuid"])
    assert _tree(app) == [
        _action(*who, "updated", ("max_coins", None, "100"), ("refresh_coins", None, "5"),
                ("starting_coins", None, "100"), ("active", "on", "off")),
        _action(*who, "groups", ("group", None, f"[group:{g2_uuid}]"), ("group", f"[group:{g3_uuid}]", None)),
    ]


def test_admin_edit_of_one_group_or_one_field_writes_a_plain_row(app, admin_client, admin_user, test_user):
    _, g1_uuid = _group(app, "g1")
    url = f"/admin/users/{test_user['uuid']}"
    resp = admin_client.patch(url, json={"add_group_ids": [g1_uuid]})
    assert resp.status_code == HTTPStatus.OK
    resp = admin_client.patch(url, json={"active": False})
    assert resp.status_code == HTTPStatus.OK
    who = (admin_user["id"], "user", test_user["uuid"])
    assert _tree(app) == [
        _plain(*who, "group", None, f"[group:{g1_uuid}]"),
        _plain(*who, "active", "on", "off"),
    ]


def test_admin_edit_that_changes_nothing_writes_nothing(app, admin_client, test_user):
    _, g1_uuid = _group(app, "g1", members=[test_user["id"]])
    _, g2_uuid = _group(app, "g2")
    with app.app_context():
        db.session.add(EntityLimit(entity_id=test_user["id"], max_coins=100, refresh_coins=5, starting_coins=100))
        db.session.commit()
    resp = admin_client.patch(f"/admin/users/{test_user['uuid']}", json={
        "active": True, "max_coins": "100.0", "refresh_coins": 5,
        "add_group_ids": [g1_uuid], "remove_group_ids": [g2_uuid],
    })
    assert resp.status_code == HTTPStatus.OK
    assert _tree(app) == []


def test_admin_clearing_a_user_pool(app, admin_client, admin_user, test_user):
    with app.app_context():
        db.session.add(EntityLimit(entity_id=test_user["id"], max_coins=100, refresh_coins=5, starting_coins=100))
        db.session.commit()
    resp = admin_client.patch(f"/admin/users/{test_user['uuid']}", json={"max_coins": ""})
    assert resp.status_code == HTTPStatus.OK
    resp = admin_client.patch(f"/admin/users/{test_user['uuid']}", json={"max_coins": ""})
    assert resp.status_code == HTTPStatus.OK
    assert _tree(app) == [
        _action(admin_user["id"], "user", test_user["uuid"], "updated", ("max_coins", "100", None),
                ("refresh_coins", "5", None), ("starting_coins", "100", None)),
    ]


def test_saving_the_same_max_on_a_managed_pool_records_starting_coins_and_management(app, admin_client,
                                                                                      admin_user, test_user):
    """Same max_coins still resets starting_coins to it and takes the pool out of config.yaml: both are recorded."""
    with app.app_context():
        db.session.add(EntityLimit(entity_id=test_user["id"], max_coins=50, refresh_coins=10, starting_coins=10,
                                   config_managed=True))
        db.session.commit()
    resp = admin_client.patch(f"/admin/users/{test_user['uuid']}", json={"max_coins": 50})
    assert resp.status_code == HTTPStatus.OK
    assert _tree(app) == [
        _action(admin_user["id"], "user", test_user["uuid"], "updated", ("starting_coins", "10", "50"),
                ("config_managed", "on", "off")),
    ]
    with app.app_context():
        limit = db.session.execute(select(EntityLimit).filter_by(entity_id=test_user["id"])).scalar_one()
        assert (limit.max_coins, limit.starting_coins, limit.config_managed) == (50, 50, False)


def test_saving_the_same_max_on_a_group_pool_records_starting_coins(app, admin_client, admin_user):
    gid, guuid = _group(app, "staff")
    with app.app_context():
        db.session.add(GroupLimit(group_id=gid, max_coins=50, refresh_coins=10, starting_coins=10))
        db.session.commit()
    resp = admin_client.patch(f"/groups/{guuid}", json={"max_coins": 50})
    assert resp.status_code == HTTPStatus.OK
    assert _tree(app) == [_plain(admin_user["id"], "group", guuid, "starting_coins", "10", "50")]
    with app.app_context():
        limit = db.session.execute(select(GroupLimit).filter_by(group_id=gid)).scalar_one()
        assert (limit.max_coins, limit.starting_coins) == (50, 50)


def test_a_signed_zero_save_over_a_zero_pool_writes_nothing(app, admin_client, test_user):
    """-0 and 0.000000 store as 0, so saving them over an all-zero pool changes nothing."""
    gid, guuid = _group(app, "staff")
    with app.app_context():
        db.session.add(EntityLimit(entity_id=test_user["id"], max_coins=0, refresh_coins=0, starting_coins=0))
        db.session.add(GroupLimit(group_id=gid, max_coins=0, refresh_coins=0, starting_coins=0))
        db.session.commit()
    for url in (f"/admin/users/{test_user['uuid']}", f"/groups/{guuid}"):
        resp = admin_client.patch(url, json={"max_coins": "-0", "refresh_coins": "-0.000000"})
        assert resp.status_code == HTTPStatus.OK
    assert _tree(app) == []
    with app.app_context():
        user_pool = db.session.execute(select(EntityLimit).filter_by(entity_id=test_user["id"])).scalar_one()
        group_pool = db.session.execute(select(GroupLimit).filter_by(group_id=gid)).scalar_one()
        for pool in (user_pool, group_pool):
            assert (pool.max_coins, pool.refresh_coins, pool.starting_coins) == (0, 0, 0)


def test_coin_values_beyond_six_decimals_are_refused(app, admin_client, admin_user, test_user):
    """The column keeps 6 decimals: a 7th would be rounded away after the row claimed a change."""
    gid, guuid = _group(app, "staff")
    with app.app_context():
        db.session.add(EntityLimit(entity_id=test_user["id"], max_coins=50, refresh_coins=10, starting_coins=50))
        db.session.add(GroupLimit(group_id=gid, max_coins=50, refresh_coins=10, starting_coins=50))
        db.session.commit()
    for url in (f"/admin/users/{test_user['uuid']}", f"/groups/{guuid}"):
        resp = admin_client.patch(url, json={"max_coins": "50.0000001"})
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert resp.get_json()["error"] == "coin values allow at most 6 decimal places"
        resp = admin_client.patch(url, json={"refresh_coins": "10.0000001"})
        assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert _tree(app) == []
    resp = admin_client.patch(f"/admin/users/{test_user['uuid']}", json={"max_coins": "50.000001"})
    assert resp.status_code == HTTPStatus.OK
    assert _tree(app) == [
        _action(admin_user["id"], "user", test_user["uuid"], "updated", ("max_coins", "50", "50.000001"),
                ("starting_coins", "50", "50.000001")),
    ]
    with app.app_context():
        limit = db.session.execute(select(EntityLimit).filter_by(entity_id=test_user["id"])).scalar_one()
        assert limit.max_coins == Decimal("50.000001")
        assert db.session.execute(select(GroupLimit.max_coins).filter_by(group_id=gid)).scalar_one() == 50


def test_rejected_admin_edits_write_nothing(app, admin_client, test_user, second_user):
    _, owned_uuid = _group(app, "owned", owner_id=test_user["id"])
    _, auto_uuid = _group(app, "auto", auto_join=True)
    url = f"/admin/users/{test_user['uuid']}"
    for payload, status in [
        ({"max_coins": "lots"}, HTTPStatus.BAD_REQUEST),
        ({"active": False, "max_coins": 5, "add_group_ids": ["00000000-0000-0000-0000-000000000000"]},
         HTTPStatus.BAD_REQUEST),
        ({"active": False, "max_coins": 5, "remove_group_ids": [owned_uuid]}, HTTPStatus.CONFLICT),
        ({"add_group_ids": [auto_uuid]}, HTTPStatus.CONFLICT),
    ]:
        resp = admin_client.patch(url, json=payload)
        assert resp.status_code == status, payload
    resp = admin_client.patch("/admin/users/00000000-0000-0000-0000-000000000000", json={"active": False})
    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert _tree(app) == []


def test_non_admin_edits_write_nothing(app, auth_client, test_user):
    resp = auth_client.post(f"/admin/users/{test_user['uuid']}/toggle")
    assert resp.status_code == HTTPStatus.FORBIDDEN
    resp = auth_client.patch(f"/admin/users/{test_user['uuid']}", json={"active": False})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    resp = auth_client.post(f"/admin/users/{test_user['uuid']}/reset-tokens")
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert _tree(app) == []


def test_project_pool_edit_targets_the_project(app, admin_client, admin_user):
    with app.app_context():
        project = make_project("Lab Bot")
        project_uuid = str(project.uuid)
    resp = admin_client.patch(f"/projects/{project_uuid}", json={"max_coins": 50})
    assert resp.status_code == HTTPStatus.OK
    assert _tree(app) == [
        _action(admin_user["id"], "project", project_uuid, "updated", ("max_coins", None, "50"),
                ("refresh_coins", None, "0"), ("starting_coins", None, "50")),
    ]


# ---------------------------------------------------------------------------
# Reset coins and the hourly refill
# ---------------------------------------------------------------------------

def _pool(app, entity_id, coins_left, max_coins=50):
    with app.app_context():
        db.session.add(EntityLimit(entity_id=entity_id, max_coins=max_coins, refresh_coins=10,
                                   starting_coins=max_coins))
        if coins_left is not None:
            db.session.add(EntityBalance(entity_id=entity_id, coins_left=coins_left,
                                         last_refill_at=utcnow() - timedelta(hours=3)))
        db.session.commit()


def test_reset_coins_writes_a_coins_row(app, admin_client, admin_user, test_user):
    _pool(app, test_user["id"], 12.5)
    resp = admin_client.post(f"/admin/users/{test_user['uuid']}/reset-tokens")
    assert resp.status_code == HTTPStatus.OK
    assert _tree(app) == [_plain(admin_user["id"], "user", test_user["uuid"], "coins_left", "12.5", "50", "admin reset")]


def test_reset_coins_of_a_project_and_without_a_balance(app, admin_client, admin_user):
    with app.app_context():
        project = make_project("Lab Bot")
        project_id, project_uuid = project.id, str(project.uuid)
    _pool(app, project_id, None)
    resp = admin_client.post(f"/admin/entities/{project_uuid}/reset-tokens")
    assert resp.status_code == HTTPStatus.OK
    assert _tree(app) == [_plain(admin_user["id"], "project", project_uuid, "coins_left", None, "50", "admin reset")]


def test_reset_coins_that_changes_nothing_or_is_refused_writes_nothing(app, admin_client, test_user, second_user):
    _pool(app, test_user["id"], 50)
    _pool(app, second_user["id"], 1, max_coins=-2)
    resp = admin_client.post(f"/admin/users/{test_user['uuid']}/reset-tokens")
    assert resp.status_code == HTTPStatus.OK
    resp = admin_client.post(f"/admin/users/{second_user['uuid']}/reset-tokens")
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    resp = admin_client.post("/admin/users/00000000-0000-0000-0000-000000000000/reset-tokens")
    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert _tree(app) == []


def test_an_hourly_refill_pass_writes_nothing(app, test_user):
    _pool(app, test_user["id"], 1)
    with app.app_context():
        assert refill_coin_balances(now=utcnow()) == 1
    assert _tree(app) == []


# ---------------------------------------------------------------------------
# Model access
# ---------------------------------------------------------------------------

def test_model_access_edit_writes_one_row(app, admin_client, admin_user, test_user, test_model):
    url = "/admin/api/models/test-model/access"
    resp = admin_client.patch(url, json={"owner_email": "TestUser@example.com"})
    assert resp.status_code == HTTPStatus.OK
    resp = admin_client.patch(url, json={"owner_email": "testuser@example.com"})
    assert resp.status_code == HTTPStatus.OK
    resp = admin_client.patch(url, json={"owner_email": ""})
    assert resp.status_code == HTTPStatus.OK
    resp = admin_client.patch(url, json={"owner_email": None})
    assert resp.status_code == HTTPStatus.OK
    resp = admin_client.patch(url, json={"group_ids": []})
    assert resp.status_code == HTTPStatus.OK
    who = (admin_user["id"], "model", "test-model")
    token = f"[user:{test_user['uuid']}]"
    assert _tree(app) == [
        _action(*who, "updated", ("owner", None, token), ("access", "public", "restricted")),
        _action(*who, "updated", ("owner", token, None), ("access", "restricted", "public")),
    ]


def test_model_owner_change_between_users_writes_a_plain_row(app, admin_client, admin_user, test_user,
                                                             second_user, test_model):
    url = "/admin/api/models/test-model/access"
    resp = admin_client.patch(url, json={"owner_email": "testuser@example.com"})
    assert resp.status_code == HTTPStatus.OK
    resp = admin_client.patch(url, json={"owner_email": "bertha.second@example.com"})
    assert resp.status_code == HTTPStatus.OK
    assert _tree(app)[1:] == [
        _plain(admin_user["id"], "model", "test-model", "owner", f"[user:{test_user['uuid']}]",
               f"[user:{second_user['uuid']}]"),
    ]


def test_rejected_model_access_edits_write_nothing(app, admin_client, test_model):
    url = "/admin/api/models/test-model/access"
    resp = admin_client.patch(url, json={"owner_email": "nobody@example.com"})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    resp = admin_client.patch(url, data="[]", content_type="application/json")
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    resp = admin_client.patch("/admin/api/models/missing/access", json={"owner_email": ""})
    assert resp.status_code == HTTPStatus.NOT_FOUND
    with app.app_context():
        assert db.session.execute(select(ModelConfig.owner_entity_id).where(
            ModelConfig.model_name == "test-model")).scalar_one() is None
    assert _tree(app) == []


# ---------------------------------------------------------------------------
# Erasure
# ---------------------------------------------------------------------------

def test_erasing_a_user_removes_their_rows_and_scrubs_owner_changes(app, admin_client, admin_user, test_user,
                                                                     second_user):
    """Rows targeting the user go; a group owner change that names them shows [user:erased]."""
    _, guuid = _group(app, "staff", owner_id=test_user["id"], members=[second_user["id"]])
    _, other_uuid = _group(app, "other")
    resp = admin_client.post(f"/groups/{guuid}/owner", json={"entity_id": second_user["uuid"]})
    assert resp.status_code == HTTPStatus.OK
    resp = admin_client.post(f"/groups/{other_uuid}/members", json={"entity_id": test_user["uuid"]})
    assert resp.status_code == HTTPStatus.CREATED
    resp = admin_client.post(f"/admin/users/{test_user['uuid']}/toggle")
    assert resp.status_code == HTTPStatus.OK
    with app.app_context():
        erased = db.session.get(Entity, test_user["id"])
        traces = (erased.name, erased.email, test_user["uuid"])

    result = app.test_cli_runner().invoke(erase_entity_cmd, [test_user["uuid"], "--yes"])

    assert result.exit_code == 0, result.output
    with app.app_context():
        assert audit_tree() == [
            _plain(admin_user["id"], "group", guuid, "owner", ERASED_USER_TOKEN, f"[user:{second_user['uuid']}]"),
            _plain(None, "user", None, "erased"),
        ]
        assert_audit_free_of(*traces)
        assert_no_childless_parents()
