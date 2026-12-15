"""The admin audit log page: /admin/audit and its data at /admin/api/audit."""
import uuid
from datetime import datetime, timedelta
from http import HTTPStatus

import pytest

from lumen.commands import erase_entity_cmd
from lumen.extensions import db
from lumen.models.api_key import APIKey
from lumen.models.audit_log import AuditLog
from lumen.models.entity import Entity
from lumen.models.group import Group
from lumen.services.audit import ERASED_USER_TOKEN, group_ref, project_ref, user_ref
from lumen.services.erasure import get_or_create_ghost
from tests.conftest import make_project

T0 = datetime(2026, 12, 1, 12, 0, 0)


def _row(n, category, message, actor=None, target_type=None, target_ref=None):
    db.session.add(AuditLog(created_at=T0 + timedelta(days=n), category=category, message=message,
                            actor_entity_id=actor, target_type=target_type, target_ref=target_ref))


@pytest.fixture
def log(app, admin_user, test_user, test_model):
    """One row per kind of actor and target, a day apart (row n at T0 + n days)."""
    with app.app_context():
        admin = db.session.get(Entity, admin_user["id"])
        user = db.session.get(Entity, test_user["id"])
        project = make_project("Audit Project", owner_id=admin.id)
        group = Group(name="audit-group")
        key = APIKey(entity_id=user.id, name="laptop key", key_hash="h" * 64)
        db.session.add_all([group, key])
        db.session.flush()
        ghost = get_or_create_ghost()
        model = test_model["model_name"]
        unknown_user = str(uuid.uuid4())
        _row(0, "model", "access: public → restricted", admin.id, "model", model)
        _row(1, "model", "input_cost: 1 → 2", user.id, "model", model)
        _row(2, "user", "active: on → off", admin.id, "user", str(user.uuid))
        _row(3, "user", "model test-model consented_at: — → 2026-12-04 (web)", user.id, "user", str(user.uuid))
        _row(4, "config", "rate_limiting.chat: 60/minute → 120/minute", None, "config", "rate_limiting")
        _row(5, "group", f"owner: {user_ref(admin)} → {user_ref(user)}", admin.id, "group", str(group.uuid))
        _row(6, "project", f"{project_ref(project)} name: a → Audit Project", admin.id, "project", str(project.uuid))
        _row(7, "key", "created normal key", user.id, "key", str(key.uuid))
        _row(8, "group", f"owner: {ERASED_USER_TOKEN} → {user_ref(admin)}", ghost.id, "group", str(group.uuid))
        _row(9, "user", "a user was erased", None, "user", None)
        _row(10, "group", f"added to {group_ref(group)}", admin.id, "user", unknown_user)
        _row(11, "project", "deleted (name gone)", admin.id, "project", str(uuid.uuid4()))
        _row(12, "group", f"owner: [user:{unknown_user}] → —", admin.id, "group", str(group.uuid))
        db.session.commit()
        return {
            "admin": str(admin.uuid), "user": str(user.uuid), "project": str(project.uuid),
            "group": str(group.uuid), "key": str(key.uuid), "model": model, "unknown_user": unknown_user,
        }


def _get(client, **params):
    resp = client.get("/admin/api/audit", query_string=params)
    assert resp.status_code == HTTPStatus.OK, resp.get_json()
    return resp.get_json()


def _days(data):
    """The row numbers of the entries, in the order returned."""
    return [(datetime.fromisoformat(e["time"].rstrip("Z")) - T0).days for e in data["entries"]]


# --------------------------------------------------------------------------- #
# Access                                                                       #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("url", ["/admin/audit", "/admin/api/audit", "/admin/api/audit/targets?type=group&q=au"])
def test_non_admins_are_refused(auth_client, url):
    assert auth_client.get(url).status_code == HTTPStatus.FORBIDDEN


def test_page_renders_filters_and_model_names(admin_client, test_model):
    resp = admin_client.get("/admin/audit")
    assert resp.status_code == HTTPStatus.OK
    html = resp.data.decode()
    assert '<option value="test-model">test-model</option>' in html
    assert '<option value="chat">chat</option>' in html
    assert '<option value="config">config</option>' in html


def test_nav_links_to_the_audit_log(admin_client):
    assert 'href="/admin/audit">Audit log</a>' in admin_client.get("/admin/users").data.decode()


def test_user_profile_links_to_the_log_as_actor_and_as_target(admin_client, test_user):
    html = admin_client.get(f"/admin/users/{test_user['uuid']}/profile").data.decode()
    assert f'href="/admin/audit?actor={test_user["uuid"]}"' in html
    assert f'href="/admin/audit?target_type=user&amp;target={test_user["uuid"]}"' in html


# --------------------------------------------------------------------------- #
# Order and paging                                                             #
# --------------------------------------------------------------------------- #

def test_newest_first_by_default_and_order_flips(admin_client, log):
    data = _get(admin_client)
    assert data["order"] == "desc"
    assert _days(data) == list(range(12, -1, -1))
    assert _days(_get(admin_client, order="asc")) == list(range(13))


@pytest.mark.parametrize("per_page", ["7", "abc", "0"])
def test_invalid_per_page_falls_back_to_25(admin_client, per_page):
    assert _get(admin_client, per_page=per_page)["per_page"] == 25


def test_paging(app, admin_client):
    with app.app_context():
        for n in range(30):
            _row(n, "config", f"change {n}", None, "config", "app")
        db.session.commit()
    data = _get(admin_client, page=2, per_page=25)
    assert data["total"] == 30 and data["page"] == 2
    assert _days(data) == [4, 3, 2, 1, 0]
    assert len(_get(admin_client, per_page=50)["entries"]) == 30


@pytest.mark.parametrize("page", ["3", "9999999999999999999", str(2 ** 200)])
def test_a_page_past_the_last_is_empty_without_an_overflow(app, admin_client, page):
    with app.app_context():
        for n in range(30):
            _row(n, "config", f"change {n}", None, "config", "app")
        db.session.commit()
    data = _get(admin_client, page=page, per_page=25)
    assert data["entries"] == [] and data["refs"] == {}
    assert data["total"] == 30 and data["page"] == int(page)


# --------------------------------------------------------------------------- #
# Filters                                                                      #
# --------------------------------------------------------------------------- #

def test_category_and_actor_give_that_users_model_changes(admin_client, log):
    assert _days(_get(admin_client, category="model", actor=log["user"])) == [1]
    assert _days(_get(admin_client, category="model")) == [1, 0]
    assert _days(_get(admin_client, actor=log["user"])) == [7, 3, 1]


def test_target_user_gives_the_rows_done_to_that_user(admin_client, log):
    data = _get(admin_client, target_type="user", target=log["user"])
    assert _days(data) == [3, 2]
    # Done by the admin, and by the user themselves; not the user's change to a model.
    assert [e["actor"] for e in data["entries"]] == [f"user:{log['user']}", f"user:{log['admin']}"]


def test_target_model_combined_with_category(admin_client, log):
    assert _days(_get(admin_client, target_type="model", target=log["model"], category="model")) == [1, 0]
    assert _days(_get(admin_client, target_type="model", target=log["model"], category="user")) == []
    assert _days(_get(admin_client, target_type="model")) == [1, 0]


def test_target_project_group_and_key(admin_client, log):
    assert _days(_get(admin_client, target_type="project", target=log["project"])) == [6]
    assert _days(_get(admin_client, target_type="group", target=log["group"])) == [12, 8, 5]
    assert _days(_get(admin_client, target_type="key", target=log["key"].upper())) == [7]


def test_target_config_is_a_path_prefix(admin_client, log):
    assert _days(_get(admin_client, target_type="config", target="rate")) == [4]
    assert _days(_get(admin_client, target_type="config", target="chat")) == []
    # LIKE wildcards are matched literally.
    assert _days(_get(admin_client, target_type="config", target="%")) == []


def test_involves_matches_the_users_token_in_the_message(admin_client, log):
    assert _days(_get(admin_client, involves=log["user"])) == [5]
    assert _days(_get(admin_client, involves=log["admin"])) == [8, 5]


def test_system_actor(admin_client, log):
    data = _get(admin_client, actor="system")
    assert _days(data) == [9, 4]
    assert all(e["actor"] is None for e in data["entries"])


def test_q_is_a_case_insensitive_message_substring(admin_client, log):
    assert _days(_get(admin_client, q="RATE_limiting.chat")) == [4]
    assert _days(_get(admin_client, q="100%")) == []


def test_dates(admin_client, log):
    assert _days(_get(admin_client, **{"from": "2026-12-03", "to": "2026-12-05"})) == [4, 3, 2]
    # A datetime bound (what the page sends for a local day) is exact; aware times are converted to UTC.
    assert _days(_get(admin_client, **{"from": "2026-12-03T13:00:00Z", "to": "2026-12-05T07:00:00-06:00"})) == [4, 3]
    combined = _get(admin_client, **{"from": "2026-12-01", "to": "2026-12-08", "actor": log["user"], "q": "key"})
    assert _days(combined) == [7]


@pytest.mark.parametrize("query", [
    "from=yesterday", "to=2026-13-01", "from=9999-12-31T23:00:00-05:00", "to=0001-01-01T00:00:00+01:00",
])
def test_malformed_or_unrepresentable_date_is_a_bad_request(admin_client, query):
    resp = admin_client.get(f"/admin/api/audit?{query}")
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json() == {"error": "from and to must be ISO dates"}


def test_a_timestamp_bound_is_exact_and_only_a_bare_date_is_a_whole_day(admin_client, log):
    # Row 2 is at 2026-12-03 12:00; a space-separated timestamp before it excludes it.
    assert _days(_get(admin_client, **{"from": "2026-12-03", "to": "2026-12-03 11:00:00"})) == []
    assert _days(_get(admin_client, **{"from": "2026-12-03", "to": "2026-12-03 12:00:01"})) == [2]
    assert _days(_get(admin_client, **{"from": "2026-12-03", "to": "2026-12-03"})) == [2]
    assert _days(_get(admin_client, **{"from": "2026-12-03 12:00:01", "to": "2026-12-04"})) == [3]


def test_the_last_representable_day_as_to_means_no_upper_bound(admin_client, log):
    assert _get(admin_client, to="9999-12-31")["total"] == 13
    assert _get(admin_client, **{"from": "9999-12-31", "to": "9999-12-31"})["total"] == 0


@pytest.mark.parametrize("field", ["actor", "target", "involves"])
@pytest.mark.parametrize("value", ["unknown", "not-a-uuid"])
def test_unknown_or_malformed_uuid_gives_an_empty_result(admin_client, log, field, value):
    value = str(uuid.uuid4()) if value == "unknown" else value
    params = {field: value, "target_type": "user"} if field == "target" else {field: value}
    data = _get(admin_client, **params)
    assert data["entries"] == [] and data["total"] == 0


@pytest.mark.parametrize("params", [
    {"target_type": "user", "target": "unknown_user"},
    {"target": "unknown_user"},
    {"target_type": "nonsense", "target": "unknown_user"},
    {"involves": "unknown_user"},
    {"actor": "unknown_user"},
])
def test_a_stored_uuid_of_no_user_matches_nothing(admin_client, log, params):
    """Row 10 targets, and row 12 names, a user uuid that resolves to no user (an erased one, say)."""
    params = {k: log[v] if v == "unknown_user" else v for k, v in params.items()}
    data = _get(admin_client, **params)
    assert data["entries"] == [] and data["total"] == 0
    # Unfiltered, both rows are still listed, showing "Erased user".
    by_day = dict(zip(_days(_get(admin_client)), _get(admin_client)["entries"]))
    assert by_day[10]["target"] == f"user:{log['unknown_user']}"
    assert f"[user:{log['unknown_user']}]" in by_day[12]["message"]


@pytest.mark.parametrize("target", ["project", "group", "key", "model"])
def test_a_target_without_its_type_matches_nothing(admin_client, log, target):
    assert _get(admin_client, target=log[target])["total"] == 0
    assert _get(admin_client, target_type=target, target=log[target])["total"] > 0


def test_a_project_uuid_is_not_a_user(admin_client, log):
    assert _get(admin_client, target_type="user", target=log["project"])["total"] == 0
    assert _get(admin_client, involves=log["project"])["total"] == 0


def test_ghost_uuid_as_actor_names_nobody(app, admin_client, log):
    """Erased users are never told apart, not even as one shared ghost."""
    with app.app_context():
        ghost_uuid = str(get_or_create_ghost().uuid)
    assert _get(admin_client, actor=ghost_uuid)["entries"] == []


# --------------------------------------------------------------------------- #
# refs                                                                         #
# --------------------------------------------------------------------------- #

def test_refs_resolve_every_kind(admin_client, log, admin_user, test_user):
    data = _get(admin_client)
    refs = data["refs"]
    assert refs[f"user:{log['admin']}"] == {
        "type": "user", "name": "Admin User", "email": "admin@example.com",
        "url": f"/admin/users/{log['admin']}/profile",
    }
    assert refs[f"user:{log['user']}"]["name"] == "Test User"
    assert refs[f"project:{log['project']}"] == {
        "type": "project", "name": "Audit Project", "url": f"/projects/{log['project']}"}
    assert refs[f"group:{log['group']}"] == {"type": "group", "name": "audit-group", "url": f"/groups/{log['group']}"}
    # A key links to its owner's page.
    assert refs[f"key:{log['key']}"] == {
        "type": "key", "name": "laptop key", "url": f"/admin/users/{log['user']}/profile"}
    assert refs[f"model:{log['model']}"] == {"type": "model", "name": "test-model", "url": "/models/test-model"}
    assert refs["config:rate_limiting"] == {"type": "config", "name": "rate_limiting", "url": None}
    by_day = dict(zip(_days(data), data["entries"]))
    assert by_day[6]["target"] == f"project:{log['project']}" and by_day[6]["target_ref"] == log["project"]
    assert by_day[6]["message"] == f"[project:{log['project']}] name: a → Audit Project"


def test_erased_users_all_show_as_erased_user_without_a_link(admin_client, log):
    data = _get(admin_client)
    refs = data["refs"]
    erased = {"type": "user", "name": "Erased user", "email": None, "url": None}
    by_day = dict(zip(_days(data), data["entries"]))
    # The ghost actor and the [user:erased] token.
    assert by_day[8]["actor"] == "user:erased"
    assert refs["user:erased"] == erased
    # The NULL target of "a user was erased".
    assert by_day[9]["target"] == "user:erased" and by_day[9]["target_ref"] is None
    # A user uuid that does not resolve.
    assert refs[f"user:{log['unknown_user']}"] == erased
    # A project that does not resolve.
    assert refs[by_day[11]["target"]] == {"type": "project", "name": "deleted project", "url": None}


def test_refs_name_the_filtered_users_and_targets(admin_client, log):
    refs = _get(admin_client, actor=log["admin"], involves=log["user"],
                target_type="group", target=log["group"])["refs"]
    assert refs[f"user:{log['admin']}"]["name"] == "Admin User"
    assert refs[f"user:{log['user']}"]["name"] == "Test User"
    assert refs[f"group:{log['group']}"]["name"] == "audit-group"


def test_deleted_group_key_and_model(app, admin_client, log):
    with app.app_context():
        for n, kind in enumerate(("group", "key", "model")):
            _row(20 + n, kind, "gone", None, kind, str(uuid.uuid4()) if kind != "model" else "no-such-model")
        db.session.commit()
    data = _get(admin_client, actor="system")
    names = {data["refs"][e["target"]]["name"] for e in data["entries"] if e["target"]}
    assert {"deleted group", "deleted key", "deleted model"} <= names


def test_a_ghost_owned_key_has_no_link(app, admin_client):
    with app.app_context():
        ghost = get_or_create_ghost()
        key = APIKey(entity_id=ghost.id, name="ghost key", key_hash="g" * 64)
        db.session.add(key)
        db.session.flush()
        _row(0, "key", "rotated", None, "key", str(key.uuid))
        db.session.commit()
        ref = f"key:{key.uuid}"
    assert _get(admin_client)["refs"][ref] == {"type": "key", "name": "ghost key", "url": None}


def test_a_project_key_links_to_its_project(app, admin_client, admin_user):
    with app.app_context():
        project = make_project("Keyed Project", owner_id=admin_user["id"])
        key = APIKey(entity_id=project.id, name="ci key", key_hash="p" * 64)
        db.session.add(key)
        db.session.flush()
        _row(0, "key", "created", None, "key", str(key.uuid))
        db.session.commit()
        ref, url = f"key:{key.uuid}", f"/projects/{project.uuid}"
    assert _get(admin_client)["refs"][ref]["url"] == url


def test_one_query_per_reference_type(app, admin_client, log):
    """refs are looked up in batches: a page of 12 rows costs a fixed number of queries."""
    from sqlalchemy import event
    statements = []
    with app.app_context():
        engine = db.engine

    def count(*args):
        statements.append(args[2])

    event.listen(engine, "before_cursor_execute", count)
    try:
        _get(admin_client, per_page=200)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    # Session user, admin check, count, page, and users / projects / groups / keys / models.
    assert len([s for s in selects if "audit_logs" not in s]) <= 9, selects


# --------------------------------------------------------------------------- #
# Erasure                                                                      #
# --------------------------------------------------------------------------- #

def test_after_erasure_the_user_is_gone_from_the_page(app, admin_client, admin_user):
    with app.app_context():
        erin = Entity(entity_type="user", email="erin.erasable@example.com", name="Erin Erasable",
                      initials="EE", active=True)
        db.session.add(erin)
        group = Group(name="ops-group")
        db.session.add(group)
        db.session.flush()
        erin_uuid = str(erin.uuid)
        _row(0, "user", "joined", erin.id, "user", erin_uuid)
        _row(1, "group", "active: on → off", erin.id, "group", str(group.uuid))
        _row(2, "group", f"owner: {user_ref(erin)} → —", admin_user["id"], "group", str(group.uuid))
        db.session.commit()
    assert _get(admin_client, actor=erin_uuid)["total"] == 2

    result = app.test_cli_runner().invoke(erase_entity_cmd, [erin_uuid, "--yes"])
    assert result.exit_code == 0, result.output

    for params in ({"actor": erin_uuid}, {"target_type": "user", "target": erin_uuid}, {"involves": erin_uuid}):
        data = _get(admin_client, **params)
        assert data["entries"] == [] and data["total"] == 0
    data = _get(admin_client)
    text = str(data).lower()
    assert erin_uuid not in text and "erin" not in text
    assert [(e["message"], e["actor"], e["target"]) for e in data["entries"]] == [
        ("a user was erased", None, "user:erased"),
        (f"owner: {ERASED_USER_TOKEN} → —", f"user:{admin_user['uuid']}", data["entries"][1]["target"]),
        ("active: on → off", "user:erased", data["entries"][2]["target"]),
    ]
    assert data["refs"]["user:erased"]["name"] == "Erased user"


# --------------------------------------------------------------------------- #
# Pickers                                                                      #
# --------------------------------------------------------------------------- #

def test_user_search_returns_the_uuid(admin_client, test_user):
    users = admin_client.get("/admin/api/users/search?q=test").get_json()["users"]
    assert users == [{"id": test_user["uuid"], "name": "Test User", "email": "testuser@example.com"}]


def test_target_search_resolves_project_and_group_names_to_uuids(admin_client, log):
    projects = admin_client.get("/admin/api/audit/targets?type=project&q=audit").get_json()["users"]
    assert projects == [{"id": log["project"], "name": "Audit Project"}]
    groups = admin_client.get("/admin/api/audit/targets?type=group&q=AUDIT-").get_json()["users"]
    assert groups == [{"id": log["group"], "name": "audit-group"}]


@pytest.mark.parametrize("query", ["type=group&q=a", "type=user&q=test", "type=project&q=%25%25"])
def test_target_search_needs_a_project_or_group_and_two_characters(admin_client, log, query):
    assert admin_client.get(f"/admin/api/audit/targets?{query}").get_json()["users"] == []
