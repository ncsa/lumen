"""The admin audit log page: /admin/audit and its data at /admin/api/audit."""
import uuid
from datetime import datetime, timedelta
from http import HTTPStatus

import pytest
from sqlalchemy import event, select

from lumen.commands import erase_entity_cmd
from lumen.extensions import db
from lumen.models.api_key import APIKey
from lumen.models.entity import Entity
from lumen.models.group import Group
from lumen.services import audit_view
from lumen.services.audit import ERASED_USER_TOKEN, group_ref, project_ref, record_audit, user_ref
from lumen.services.erasure import get_or_create_ghost
from tests.conftest import make_project

T0 = datetime(2026, 12, 1, 12, 0, 0)


def _action(n, target, key=None, old=None, new=None, note=None, actor=None, children=()):
    """One action at T0 + n days: a single row, or a parent with ``children`` as (target, key, old, new, note)."""
    parent = record_audit(target, key, old, new, note=note, actor=actor, created_at=T0 + timedelta(days=n))
    for child in children:
        record_audit(*child[:4], note=child[4] if len(child) > 4 else None, part_of=parent)


@pytest.fixture
def log(app, admin_user, test_user, test_model):
    """One action per kind of actor and target, a day apart (action n at T0 + n days)."""
    with app.app_context():
        admin = db.session.get(Entity, admin_user["id"])
        user = db.session.get(Entity, test_user["id"])
        project = make_project("Audit Project", owner_id=admin.id)
        group = Group(name="audit-group")
        key = APIKey(entity_id=user.id, name="laptop key", key_hash="h" * 64)
        db.session.add_all([group, key])
        db.session.flush()
        ghost = get_or_create_ghost()
        model = ("model", test_model["model_name"])
        unknown_user = str(uuid.uuid4())
        _action(0, model, "access", "public", "restricted", actor=admin)
        _action(1, model, "input_cost_per_million", "1", "2", actor=user)
        _action(2, user, "active", True, False, actor=admin)
        _action(3, user, "consent", actor=user, children=[
            (user, "consented_at", None, "2026-12-04", "test-model, web"),
            (user, "early_access_at", None, "2026-12-04", "test-model, web"),
        ])
        _action(4, "config", "config.yaml reload", note="reload", children=[
            (("config", "rate_limiting"), "rate_limiting.chat", "60/minute", "120/minute"),
            (model, "input_cost_per_million", "2", "3"),
        ])
        _action(5, group, "owner", user_ref(admin), user_ref(user), actor=admin)
        _action(6, project, "name", "a", "Audit Project", actor=admin)
        _action(7, key, "created", note="via OAuth", actor=user, children=[
            (key, "owner", None, user_ref(user)),
            (key, "key_type", None, "normal"),
        ])
        _action(8, group, "owner", ERASED_USER_TOKEN, user_ref(admin), actor=ghost)
        _action(9, "user", "erased")
        _action(10, ("user", unknown_user), "group", None, group_ref(group), actor=admin)
        _action(11, ("project", str(uuid.uuid4())), "deleted", actor=admin)
        _action(12, group, "owner", f"[user:{unknown_user}]", None, actor=admin)
        db.session.commit()
        return {
            "admin": str(admin.uuid), "user": str(user.uuid), "project": str(project.uuid),
            "group": str(group.uuid), "key": str(key.uuid), "model": test_model["model_name"],
            "unknown_user": unknown_user,
        }


def _get(client, **params):
    resp = client.get("/admin/api/audit", query_string=params)
    assert resp.status_code == HTTPStatus.OK, resp.get_json()
    return resp.get_json()


def _days(data):
    """The action numbers of the actions, in the order returned."""
    return [(datetime.fromisoformat(a["time"].rstrip("Z")) - T0).days for a in data["actions"]]


def _by_day(data):
    return dict(zip(_days(data), data["actions"]))


# --------------------------------------------------------------------------- #
# Access                                                                       #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("url", ["/admin/audit", "/admin/api/audit", "/admin/api/audit/targets?type=group&q=au"])
def test_non_admins_are_refused(auth_client, url):
    assert auth_client.get(url).status_code == HTTPStatus.FORBIDDEN


def test_page_renders_targets_model_names_and_keys(admin_client, log):
    resp = admin_client.get("/admin/audit")
    assert resp.status_code == HTTPStatus.OK
    html = resp.data.decode()
    assert '<option value="test-model">test-model</option>' in html
    for target in ("user", "project", "group", "key", "model", "config"):
        assert f'<option value="{target}">{target}</option>' in html
    # The keys present in the log are offered for the key filter.
    for key in ("access", "consented_at", "rate_limiting.chat", "config.yaml reload"):
        assert f'<option value="{key}"></option>' in html


def test_key_suggestions_leave_out_bracketed_keys_and_are_capped(app, admin_client, log, monkeypatch):
    with app.app_context():
        _action(20, ("config", "app"), "endpoints[0].url", "a", "b")
        _action(21, ("config", "app"), f"role [user:{log['user']}]", "a", "b")
        db.session.commit()
    html = admin_client.get("/admin/audit").data.decode()
    assert "endpoints[0].url" not in html and "role [user:" not in html
    monkeypatch.setattr(audit_view, "AUDIT_KEYS_LIMIT", 2)
    html = admin_client.get("/admin/audit").data.decode()
    datalist = html.split('<datalist id="f-key-options">')[1].split("</datalist>")[0]
    assert datalist.count("<option") == 2


def test_nav_links_to_the_audit_log(admin_client):
    assert 'href="/admin/audit">Audit log</a>' in admin_client.get("/admin/users").data.decode()


def test_user_profile_links_to_the_log_as_actor_and_as_id(admin_client, test_user):
    html = admin_client.get(f"/admin/users/{test_user['uuid']}/profile").data.decode()
    assert f'href="/admin/audit?actor={test_user["uuid"]}"' in html
    assert f'href="/admin/audit?target=user&amp;id={test_user["uuid"]}"' in html


# --------------------------------------------------------------------------- #
# Actions, order and paging                                                    #
# --------------------------------------------------------------------------- #

def test_newest_action_first_by_default_and_order_flips(admin_client, log):
    data = _get(admin_client)
    assert data["order"] == "desc" and data["total"] == 13 and data["filtered"] is False
    assert _days(data) == list(range(12, -1, -1))
    assert _days(_get(admin_client, order="asc")) == list(range(13))


def test_an_action_carries_its_children_oldest_first(admin_client, log):
    reload = _by_day(_get(admin_client))[4]
    assert (reload["target"], reload["id"], reload["key"], reload["note"]) == (
        "config", None, "config.yaml reload", "reload")
    assert [(c["target"], c["id"], c["key"], c["old_value"], c["new_value"]) for c in reload["children"]] == [
        ("config", "rate_limiting", "rate_limiting.chat", "60/minute", "120/minute"),
        ("model", log["model"], "input_cost_per_million", "2", "3"),
    ]
    # Children share the action's time and actor; unfiltered nothing is marked.
    assert {c["time"] for c in reload["children"]} == {reload["time"]}
    assert all(c["actor"] is None and c["match"] is False for c in reload["children"])
    single = _by_day(_get(admin_client))[2]
    assert single["children"] == [] and (single["key"], single["old_value"], single["new_value"]) == (
        "active", "on", "off")


def test_no_integer_ids_are_sent(admin_client, log):
    action = _by_day(_get(admin_client))[7]
    assert set(action) == {"time", "actor", "target", "id", "ref", "key", "old_value", "new_value", "note",
                           "match", "children", "summary"}
    assert action["id"] == log["key"]


@pytest.mark.parametrize("per_page", ["7", "abc", "0"])
def test_invalid_per_page_falls_back_to_25(admin_client, per_page):
    assert _get(admin_client, per_page=per_page)["per_page"] == 25


def test_pages_count_actions_not_rows(app, admin_client):
    with app.app_context():
        for n in range(30):
            _action(n, "config", "config save", children=[
                (("config", "app"), "app.name", str(n), str(n + 1)),
                (("config", "app"), "app.title", str(n), str(n + 1)),
            ])
        db.session.commit()
    data = _get(admin_client, page=2, per_page=25)
    assert data["total"] == 30 and data["page"] == 2
    assert _days(data) == [4, 3, 2, 1, 0]
    assert all(len(a["children"]) == 2 for a in data["actions"])
    assert len(_get(admin_client, per_page=50)["actions"]) == 30


@pytest.mark.parametrize("page", ["3", "9999999999999999999", str(2 ** 200)])
def test_a_page_past_the_last_is_empty_without_an_overflow(app, admin_client, page):
    with app.app_context():
        for n in range(30):
            _action(n, ("config", "app"), "app.name", str(n), str(n + 1))
        db.session.commit()
    data = _get(admin_client, page=page, per_page=25)
    assert data["actions"] == [] and data["refs"] == {}
    assert data["total"] == 30 and data["page"] == int(page)


# --------------------------------------------------------------------------- #
# Filters                                                                      #
# --------------------------------------------------------------------------- #

def test_a_filter_matching_only_a_child_returns_the_whole_action_with_that_child_marked(admin_client, log):
    data = _get(admin_client, key="rate_limiting.chat")
    assert data["filtered"] is True and data["total"] == 1
    action = data["actions"][0]
    assert action["key"] == "config.yaml reload" and action["match"] is False
    assert [(c["key"], c["match"]) for c in action["children"]] == [
        ("rate_limiting.chat", True), ("input_cost_per_million", False)]


def test_key_is_an_exact_match(admin_client, log):
    assert _days(_get(admin_client, key="input_cost_per_million")) == [4, 1]
    assert _days(_get(admin_client, key="input_cost")) == []
    assert _days(_get(admin_client, key="created")) == [7]


def test_target_alone(admin_client, log):
    # Action 4 counts as a model action through its model child.
    assert _days(_get(admin_client, target="model")) == [4, 1, 0]
    assert _days(_get(admin_client, target="config")) == [4]
    assert _days(_get(admin_client, target="nonsense")) == []


def test_actor_and_target_give_that_users_model_changes(admin_client, log):
    assert _days(_get(admin_client, target="model", actor=log["user"])) == [1]
    assert _days(_get(admin_client, actor=log["user"])) == [7, 3, 1]


def test_id_user_gives_the_actions_done_to_that_user(admin_client, log):
    data = _get(admin_client, target="user", id=log["user"])
    assert _days(data) == [3, 2]
    # Done by the user themselves, and by the admin.
    assert [a["actor"] for a in data["actions"]] == [f"user:{log['user']}", f"user:{log['admin']}"]


def test_id_model_project_group_and_key(admin_client, log):
    assert _days(_get(admin_client, target="model", id=log["model"])) == [4, 1, 0]
    assert _days(_get(admin_client, target="model", id=log["model"], actor="system")) == [4]
    assert _days(_get(admin_client, target="project", id=log["project"])) == [6]
    assert _days(_get(admin_client, target="group", id=log["group"])) == [12, 8, 5]
    assert _days(_get(admin_client, target="key", id=log["key"].upper())) == [7]


def test_id_config_is_a_section_prefix(admin_client, log):
    assert _days(_get(admin_client, target="config", id="rate")) == [4]
    assert _days(_get(admin_client, target="config", id="chat")) == []
    # LIKE wildcards are matched literally.
    assert _days(_get(admin_client, target="config", id="%")) == []


def test_involves_matches_the_users_token_in_key_old_new_or_note(app, admin_client, log):
    assert _days(_get(admin_client, involves=log["user"])) == [7, 5]
    assert _days(_get(admin_client, involves=log["admin"])) == [8, 5]
    with app.app_context():
        _action(20, ("config", "app"), "app.name", note=f"asked by {log['admin']} [user:{log['admin']}]")
        db.session.commit()
    assert _days(_get(admin_client, involves=log["admin"])) == [20, 8, 5]
    # A user named in the key counts too.
    with app.app_context():
        _action(21, ("config", "app"), f"role [user:{log['admin']}]", "member", "manager")
        db.session.commit()
    assert _days(_get(admin_client, involves=log["admin"])) == [21, 20, 8, 5]


def test_system_actor(admin_client, log):
    data = _get(admin_client, actor="system")
    assert _days(data) == [9, 4]
    assert all(a["actor"] is None for a in data["actions"])


def test_q_is_a_case_insensitive_substring_of_key_values_and_note(admin_client, log):
    assert _days(_get(admin_client, q="RATE_limiting.chat")) == [4]  # a child's key
    assert _days(_get(admin_client, q="120/MINUTE")) == [4]  # a child's new value
    assert _days(_get(admin_client, q="restricted")) == [0]
    assert _days(_get(admin_client, q="via oauth")) == [7]  # a note
    assert _days(_get(admin_client, q="100%")) == []


def test_dates(admin_client, log):
    assert _days(_get(admin_client, **{"from": "2026-12-03", "to": "2026-12-05"})) == [4, 3, 2]
    # A datetime bound (what the page sends for a local day) is exact; aware times are converted to UTC.
    assert _days(_get(admin_client, **{"from": "2026-12-03T13:00:00Z", "to": "2026-12-05T07:00:00-06:00"})) == [4, 3]
    combined = _get(admin_client, **{"from": "2026-12-01", "to": "2026-12-09", "actor": log["user"], "q": "normal"})
    assert _days(combined) == [7]


def test_filters_combine_with_and(admin_client, log):
    assert _days(_get(admin_client, target="group", id=log["group"], key="owner", actor=log["admin"],
                      involves=log["user"])) == [5]
    assert _days(_get(admin_client, target="group", id=log["group"], key="name")) == []


@pytest.mark.parametrize("query", [
    "from=yesterday", "to=2026-13-01", "from=9999-12-31T23:00:00-05:00", "to=0001-01-01T00:00:00+01:00",
])
def test_malformed_or_unrepresentable_date_is_a_bad_request(admin_client, query):
    resp = admin_client.get(f"/admin/api/audit?{query}")
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json() == {"error": "from and to must be ISO dates"}


def test_a_timestamp_bound_is_exact_and_only_a_bare_date_is_a_whole_day(admin_client, log):
    # Action 2 is at 2026-12-03 12:00; a space-separated timestamp before it excludes it.
    assert _days(_get(admin_client, **{"from": "2026-12-03", "to": "2026-12-03 11:00:00"})) == []
    assert _days(_get(admin_client, **{"from": "2026-12-03", "to": "2026-12-03 12:00:01"})) == [2]
    assert _days(_get(admin_client, **{"from": "2026-12-03", "to": "2026-12-03"})) == [2]
    assert _days(_get(admin_client, **{"from": "2026-12-03 12:00:01", "to": "2026-12-04"})) == [3]


def test_the_last_representable_day_as_to_means_no_upper_bound(admin_client, log):
    assert _get(admin_client, to="9999-12-31")["total"] == 13
    assert _get(admin_client, **{"from": "9999-12-31", "to": "9999-12-31"})["total"] == 0


@pytest.mark.parametrize("field", ["actor", "id", "involves"])
@pytest.mark.parametrize("value", ["unknown", "not-a-uuid"])
def test_unknown_or_malformed_uuid_gives_an_empty_result(admin_client, log, field, value):
    value = str(uuid.uuid4()) if value == "unknown" else value
    params = {field: value, "target": "user"} if field == "id" else {field: value}
    data = _get(admin_client, **params)
    assert data["actions"] == [] and data["total"] == 0


@pytest.mark.parametrize("params", [
    {"target": "user", "id": "unknown_user"},
    {"id": "unknown_user"},
    {"target": "nonsense", "id": "unknown_user"},
    {"involves": "unknown_user"},
    {"actor": "unknown_user"},
])
def test_a_stored_uuid_of_no_user_matches_nothing(admin_client, log, params):
    """Action 10 is about, and action 12 names, a user uuid that resolves to no user (an erased one, say)."""
    params = {k: log[v] if v == "unknown_user" else v for k, v in params.items()}
    data = _get(admin_client, **params)
    assert data["actions"] == [] and data["total"] == 0
    # Unfiltered, both actions are still listed, showing "Erased user".
    by_day = _by_day(_get(admin_client))
    assert by_day[10]["ref"] == f"user:{log['unknown_user']}"
    assert by_day[12]["old_value"] == f"[user:{log['unknown_user']}]"


@pytest.mark.parametrize("target", ["project", "group", "key", "model"])
def test_an_id_without_its_target_matches_nothing(admin_client, log, target):
    assert _get(admin_client, id=log[target])["total"] == 0
    assert _get(admin_client, target=target, id=log[target])["total"] > 0


def test_a_project_uuid_is_not_a_user(admin_client, log):
    assert _get(admin_client, target="user", id=log["project"])["total"] == 0
    assert _get(admin_client, involves=log["project"])["total"] == 0


def test_a_project_actor_is_named_as_that_project(app, admin_client, log):
    with app.app_context():
        project = db.session.execute(select(Entity).where(Entity.name == "Audit Project")).scalar_one()
        _action(20, ("config", "app"), "app.name", "a", "b", actor=project)
        db.session.commit()
    data = _get(admin_client)
    actor = data["actions"][0]["actor"]
    assert actor == f"project:{log['project']}"
    assert data["refs"][actor]["name"] == "Audit Project"


def test_ghost_uuid_as_actor_names_nobody(app, admin_client, log):
    """Erased users are never told apart, not even as one shared ghost."""
    with app.app_context():
        ghost_uuid = str(get_or_create_ghost().uuid)
    assert _get(admin_client, actor=ghost_uuid)["actions"] == []


# --------------------------------------------------------------------------- #
# refs                                                                         #
# --------------------------------------------------------------------------- #

def test_refs_resolve_every_kind(admin_client, log):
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
    # A child's object is resolved too.
    assert refs["config:rate_limiting"] == {"type": "config", "name": "rate_limiting", "url": None}
    by_day = _by_day(data)
    assert by_day[6]["ref"] == f"project:{log['project']}" and by_day[6]["id"] == log["project"]
    # Tokens in a child's value are resolved.
    assert by_day[7]["children"][0]["new_value"] == f"[user:{log['user']}]"


def test_erased_users_all_show_as_erased_user_without_a_link(admin_client, log):
    data = _get(admin_client)
    refs = data["refs"]
    erased = {"type": "user", "name": "Erased user", "email": None, "url": None}
    by_day = _by_day(data)
    # The ghost actor and the [user:erased] token.
    assert by_day[8]["actor"] == "user:erased"
    assert by_day[8]["old_value"] == ERASED_USER_TOKEN
    assert refs["user:erased"] == erased
    # The erased row names nobody.
    assert by_day[9]["ref"] == "user:erased" and by_day[9]["id"] is None and by_day[9]["key"] == "erased"
    # A user uuid that does not resolve.
    assert refs[f"user:{log['unknown_user']}"] == erased
    # A project that does not resolve.
    assert refs[by_day[11]["ref"]] == {"type": "project", "name": "deleted project", "url": None}


def test_refs_name_the_filtered_users_and_targets(admin_client, log):
    refs = _get(admin_client, actor=log["admin"], involves=log["user"], target="group", id=log["group"])["refs"]
    assert refs[f"user:{log['admin']}"]["name"] == "Admin User"
    assert refs[f"user:{log['user']}"]["name"] == "Test User"
    assert refs[f"group:{log['group']}"]["name"] == "audit-group"


def test_deleted_group_key_and_model(app, admin_client, log):
    with app.app_context():
        for n, kind in enumerate(("group", "key", "model")):
            _action(20 + n, (kind, str(uuid.uuid4()) if kind != "model" else "no-such-model"), "deleted")
        db.session.commit()
    data = _get(admin_client, actor="system")
    names = {data["refs"][a["ref"]]["name"] for a in data["actions"] if a["ref"]}
    assert {"deleted group", "deleted key", "deleted model"} <= names


def test_a_ghost_owned_key_has_no_link(app, admin_client):
    with app.app_context():
        ghost = get_or_create_ghost()
        key = APIKey(entity_id=ghost.id, name="ghost key", key_hash="g" * 64)
        db.session.add(key)
        db.session.flush()
        _action(0, key, "rotated")
        db.session.commit()
        ref = f"key:{key.uuid}"
    assert _get(admin_client)["refs"][ref] == {"type": "key", "name": "ghost key", "url": None}


def test_a_project_key_links_to_its_project(app, admin_client, admin_user):
    with app.app_context():
        project = make_project("Keyed Project", owner_id=admin_user["id"])
        key = APIKey(entity_id=project.id, name="ci key", key_hash="p" * 64)
        db.session.add(key)
        db.session.flush()
        _action(0, key, "created", note=project_ref(project))
        db.session.commit()
        ref, url = f"key:{key.uuid}", f"/projects/{project.uuid}"
    data = _get(admin_client)
    assert data["refs"][ref]["url"] == url
    assert data["refs"][f"project:{project.uuid}"]["name"] == "Keyed Project"


def test_a_fixed_number_of_queries_per_page(app, admin_client, log):
    """refs are looked up in batches and an action's rows in one query: the cost of a page is fixed."""
    statements = []
    with app.app_context():
        engine = db.engine

    def count(*args):
        statements.append(args[2])

    event.listen(engine, "before_cursor_execute", count)
    try:
        _get(admin_client, per_page=200)
        unfiltered = list(statements)
        statements.clear()
        _get(admin_client, per_page=200, q="e")
    finally:
        event.remove(engine, "before_cursor_execute", count)
    for run in (unfiltered, statements):
        selects = [s for s in run if s.lstrip().upper().startswith("SELECT")]
        # Count, page of action ids, (matched rows), the actions' rows.
        assert len([s for s in selects if "audit_logs" in s]) <= 4, selects
        # Session user, admin check, and users / projects / groups / keys / models.
        assert len([s for s in selects if "audit_logs" not in s]) <= 9, selects


# --------------------------------------------------------------------------- #
# Erasure                                                                      #
# --------------------------------------------------------------------------- #

def test_after_erasure_the_user_is_gone_from_the_page(app, admin_client, admin_user):
    with app.app_context():
        erin = Entity(entity_type="user", email="erin.erasable@example.com", name="Erin Erasable",
                      initials="EE", active=True)
        group = Group(name="ops-group")
        db.session.add_all([erin, group])
        db.session.flush()
        admin = db.session.get(Entity, admin_user["id"])
        erin_uuid = str(erin.uuid)
        _action(0, erin, "signup", actor=erin, children=[(erin, "group", None, group_ref(group), "auto-join")])
        _action(1, group, "active", True, False, actor=erin)
        _action(2, group, "owner", user_ref(erin), None, actor=admin)
        db.session.commit()
    assert _get(admin_client, actor=erin_uuid)["total"] == 2

    result = app.test_cli_runner().invoke(erase_entity_cmd, [erin_uuid, "--yes"])
    assert result.exit_code == 0, result.output

    for params in ({"actor": erin_uuid}, {"target": "user", "id": erin_uuid}, {"involves": erin_uuid}):
        data = _get(admin_client, **params)
        assert data["actions"] == [] and data["total"] == 0
    data = _get(admin_client)
    text = str(data).lower()
    assert erin_uuid not in text and "erin" not in text
    assert [(a["key"], a["old_value"], a["actor"], a["ref"]) for a in data["actions"]] == [
        ("erased", None, None, "user:erased"),
        ("owner", ERASED_USER_TOKEN, f"user:{admin_user['uuid']}", data["actions"][1]["ref"]),
        ("active", "on", "user:erased", data["actions"][2]["ref"]),
    ]
    assert data["refs"]["user:erased"]["name"] == "Erased user"


# --------------------------------------------------------------------------- #
# Pickers                                                                      #
# --------------------------------------------------------------------------- #

def test_user_search_returns_the_uuid(admin_client, test_user):
    users = admin_client.get("/admin/api/users/search?q=test").get_json()["users"]
    assert users == [{"id": test_user["uuid"], "name": "Test User", "email": "testuser@example.com"}]


def test_user_search_treats_wildcards_as_text(admin_client, test_user):
    assert admin_client.get("/admin/api/users/search?q=%25%25").get_json()["users"] == []
    assert admin_client.get("/admin/api/users/search?q=__").get_json()["users"] == []


def test_target_search_resolves_project_and_group_names_to_uuids(admin_client, log):
    projects = admin_client.get("/admin/api/audit/targets?type=project&q=audit").get_json()["users"]
    assert projects == [{"id": log["project"], "name": "Audit Project"}]
    groups = admin_client.get("/admin/api/audit/targets?type=group&q=AUDIT-").get_json()["users"]
    assert groups == [{"id": log["group"], "name": "audit-group"}]


@pytest.mark.parametrize("query", ["type=group&q=a", "type=user&q=test", "type=project&q=%25%25"])
def test_target_search_needs_a_project_or_group_and_two_characters(admin_client, log, query):
    assert admin_client.get(f"/admin/api/audit/targets?{query}").get_json()["users"] == []


# --------------------------------------------------------------------------- #
# Action summaries                                                             #
# --------------------------------------------------------------------------- #

def test_api_audit_includes_human_readable_summaries(admin_client, log):
    by_day = _by_day(_get(admin_client))
    assert by_day[0]["summary"] == "Model access changed"
    assert by_day[1]["summary"] == "Model updated"
    assert by_day[2]["summary"] == "User deactivated"
    assert by_day[3]["summary"] == "Model acknowledged"
    assert by_day[4]["summary"] == "Config reloaded"
    assert by_day[5]["summary"] == "Group owner changed"
    assert by_day[6]["summary"] == "Project updated"
    assert by_day[7]["summary"] == "API key created via OAuth"
    assert by_day[9]["summary"] == "User erased"
    assert by_day[10]["summary"] == "Group member added"
    assert by_day[11]["summary"] == "Project deleted"


@pytest.mark.parametrize(("action", "expected"), [
    ({"target": "config", "key": "config.yaml reload", "old_value": None, "new_value": None, "note": "reload", "children": []}, "Config reloaded"),
    ({"target": "config", "key": "config.yaml sync", "old_value": None, "new_value": None, "note": "startup", "children": []}, "Models synced at startup"),
    ({"target": "config", "key": "config.yaml sync", "old_value": None, "new_value": None, "note": "init-db", "children": []}, "Models synced via init-db"),
    ({"target": "config", "key": "config.yaml sync", "old_value": None, "new_value": None, "note": None, "children": []}, "Models synced"),
    ({"target": "config", "key": "config save", "old_value": None, "new_value": None, "note": None, "children": []}, "Config saved"),
    ({"target": "config", "key": "rate_limiting.chat", "old_value": "1", "new_value": "2", "note": None, "children": []}, "Config updated"),
    ({"target": "user", "key": "signup", "old_value": None, "new_value": None, "note": None, "children": []}, "User signed up"),
    ({"target": "user", "key": "erased", "old_value": None, "new_value": None, "note": None, "children": []}, "User erased"),
    ({"target": "user", "key": "auto-join", "old_value": None, "new_value": None, "note": None, "children": []}, "User login"),
    ({"target": "user", "key": "group", "old_value": None, "new_value": "[group:g]", "note": "auto-join", "children": []}, "User login"),
    ({"target": "user", "key": "active", "old_value": "off", "new_value": "on", "note": None, "children": []}, "User activated"),
    ({"target": "user", "key": "active", "old_value": "on", "new_value": "off", "note": None, "children": []}, "User deactivated"),
    ({"target": "user", "key": "name", "old_value": None, "new_value": "(changed)", "note": None, "children": []}, "User name updated"),
    ({"target": "user", "key": "groups", "old_value": None, "new_value": None, "note": None, "children": []}, "User groups updated"),
    ({"target": "user", "key": "group", "old_value": None, "new_value": "[group:g]", "note": None, "children": []}, "Group member added"),
    ({"target": "user", "key": "group", "old_value": "[group:g]", "new_value": None, "note": None, "children": []}, "Group member removed"),
    ({"target": "user", "key": "role", "old_value": None, "new_value": "manager", "note": None, "children": []}, "Project member added"),
    ({"target": "user", "key": "role", "old_value": "manager", "new_value": None, "note": None, "children": []}, "Project member removed"),
    ({"target": "user", "key": "role", "old_value": "user", "new_value": "manager", "note": None, "children": []}, "Project member role changed"),
    ({"target": "user", "key": "coins_left", "old_value": "5", "new_value": "100", "note": None, "children": []}, "User coins reset"),
    ({"target": "user", "key": "coins_left", "old_value": None, "new_value": "25", "note": "initial balance", "children": []}, "Initial coin balance set"),
    ({"target": "user", "key": "max_coins", "old_value": "10", "new_value": "20", "note": None, "children": []}, "User coin pool updated"),
    ({"target": "user", "key": "consented_at", "old_value": None, "new_value": "2026", "note": None, "children": []}, "Model acknowledged"),
    ({"target": "user", "key": "oauth_consent", "old_value": None, "new_value": "approved", "note": "device, cli", "children": []}, "OAuth request approved"),
    ({"target": "user", "key": "oauth_consent", "old_value": None, "new_value": "denied", "note": "device, cli", "children": []}, "OAuth request denied"),
    ({"target": "user", "key": "conversation", "old_value": None, "new_value": "(deleted)", "note": None, "children": []}, "Conversation deleted"),
    ({"target": "user", "key": "conversations", "old_value": "3", "new_value": "0", "note": None, "children": []}, "All conversations deleted"),
    ({"target": "user", "key": "store_conversations", "old_value": "off", "new_value": "on", "note": None, "children": []}, "Conversation storage enabled"),
    ({"target": "user", "key": "store_conversations", "old_value": "on", "new_value": "off", "note": None, "children": []}, "Conversation storage disabled"),
    ({"target": "user", "key": "updated", "old_value": None, "new_value": None, "note": None, "children": []}, "User updated"),
    ({"target": "group", "key": "created", "old_value": None, "new_value": None, "note": None, "children": []}, "Group created"),
    ({"target": "group", "key": "deleted", "old_value": None, "new_value": None, "note": None, "children": []}, "Group deleted"),
    ({"target": "group", "key": "active", "old_value": "off", "new_value": "on", "note": None, "children": []}, "Group activated"),
    ({"target": "group", "key": "active", "old_value": "on", "new_value": "off", "note": None, "children": []}, "Group deactivated"),
    ({"target": "group", "key": "owner", "old_value": None, "new_value": "[user:u]", "note": None, "children": []}, "Group owner changed"),
    ({"target": "group", "key": "rules", "old_value": "0", "new_value": "2", "note": None, "children": []}, "Group rules updated"),
    ({"target": "group", "key": "max_coins", "old_value": "10", "new_value": "20", "note": None, "children": []}, "Group coin pool updated"),
    ({"target": "group", "key": "group", "old_value": None, "new_value": "[user:u]", "note": None, "children": []}, "Group member added"),
    ({"target": "group", "key": "group", "old_value": "[user:u]", "new_value": None, "note": None, "children": []}, "Group member removed"),
    ({"target": "group", "key": "name", "old_value": None, "new_value": "(changed)", "note": None, "children": []}, "Group updated"),
    ({"target": "project", "key": "created", "old_value": None, "new_value": None, "note": None, "children": []}, "Project created"),
    ({"target": "project", "key": "deleted", "old_value": None, "new_value": None, "note": None, "children": []}, "Project deleted"),
    ({"target": "project", "key": "active", "old_value": "off", "new_value": "on", "note": None, "children": []}, "Project activated"),
    ({"target": "project", "key": "active", "old_value": "on", "new_value": "off", "note": None, "children": []}, "Project deactivated"),
    ({"target": "project", "key": "owner", "old_value": None, "new_value": "[user:u]", "note": None, "children": []}, "Project owner changed"),
    ({"target": "project", "key": "coins_left", "old_value": "5", "new_value": "100", "note": None, "children": []}, "Project coins reset"),
    ({"target": "project", "key": "max_coins", "old_value": "10", "new_value": "20", "note": None, "children": []}, "Project coin pool updated"),
    ({"target": "project", "key": "consent", "old_value": None, "new_value": None, "note": None, "children": []}, "Model acknowledged"),
    ({"target": "project", "key": "oauth_consent", "old_value": None, "new_value": "approved", "note": "device, cli", "children": []}, "OAuth request approved"),
    ({"target": "project", "key": "oauth_consent", "old_value": None, "new_value": "denied", "note": "device, cli", "children": []}, "OAuth request denied"),
    ({"target": "project", "key": "updated", "old_value": None, "new_value": None, "note": None, "children": []}, "Project updated"),
    ({"target": "key", "key": "created", "old_value": None, "new_value": None, "note": None, "children": []}, "API key created"),
    ({"target": "key", "key": "created", "old_value": None, "new_value": None, "note": "via OAuth", "children": []}, "API key created via OAuth"),
    ({"target": "key", "key": "rotated", "old_value": None, "new_value": None, "note": None, "children": []}, "API key rotated"),
    ({"target": "key", "key": "rotated", "old_value": None, "new_value": None, "note": "via OAuth", "children": []}, "API key rotated via OAuth"),
    ({"target": "key", "key": "revoked_at", "old_value": None, "new_value": "2026", "note": None, "children": []}, "API key revoked"),
    ({"target": "key", "key": "revoked_at", "old_value": None, "new_value": "2026", "note": "OAuth code replay", "children": []}, "API key revoked (OAuth code replay)"),
    ({"target": "key", "key": "expires_at", "old_value": None, "new_value": "2026", "note": None, "children": []}, "API key expiry changed"),
    ({"target": "key", "key": "max TTL clamp", "old_value": None, "new_value": None, "note": None, "children": []}, "API key expiry clamped"),
    ({"target": "key", "key": "other", "old_value": None, "new_value": None, "note": None, "children": []}, "API key updated"),
    ({"target": "model", "key": "created", "old_value": None, "new_value": None, "note": None, "children": []}, "Model created"),
    ({"target": "model", "key": "deleted", "old_value": None, "new_value": None, "note": None, "children": []}, "Model deleted"),
    ({"target": "model", "key": "reassigned to", "old_value": None, "new_value": "m2", "note": None, "children": []}, "Model history reassigned"),
    ({"target": "model", "key": "updated", "old_value": None, "new_value": None, "note": None,
      "children": [{"key": "owner"}, {"key": "access"}]}, "Model access changed"),
    ({"target": "model", "key": "updated", "old_value": None, "new_value": None, "note": "user erased",
      "children": [{"key": "owner"}, {"key": "disabled"}]}, "Model access changed"),
    ({"target": "model", "key": "input_cost_per_million", "old_value": "1", "new_value": "2", "note": None, "children": []}, "Model updated"),
    ({"target": "system", "key": "upgrade", "old_value": None, "new_value": None, "note": "upgrade", "children": []}, "Database upgraded"),
    ({"target": "system", "key": "schema", "old_value": "rev1", "new_value": "rev2", "note": "upgrade", "children": []}, "Database upgraded"),
    ({"target": "system", "key": "backfill-aggregate", "old_value": None, "new_value": "2026-01", "note": None, "children": []}, "Aggregate backfilled"),
    ({"target": "system", "key": "check-stats --fix", "old_value": None, "new_value": "1 row repaired", "note": None, "children": []}, "Stats drift repaired"),
    ({"target": "system", "key": "other", "old_value": None, "new_value": None, "note": None, "children": []}, "System updated"),
    ({"target": "other", "key": "x", "old_value": None, "new_value": None, "note": None, "children": []}, "Other updated"),
])
def test_describe_action_covers_every_event_shape(action, expected):
    assert audit_view._describe_action(action) == expected


def test_system_target_resolves_and_filters_by_prefix(app, admin_client):
    with app.app_context():
        record_audit(("system", "database"), "schema", "rev1", "rev2", note="upgrade", actor=None)
        record_audit(("system", "stats"), "check-stats --fix", None, "2 rows repaired", actor=None)
        db.session.commit()
    data = _get(admin_client, target="system", id="data")
    assert len(data["actions"]) == 1
    assert data["actions"][0]["summary"] == "Database upgraded"
    assert data["refs"]["system:database"] == {"type": "system", "name": "database", "url": None}
