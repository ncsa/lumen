"""Tests for the projects blueprint (/projects/*)."""
import re
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from http import HTTPStatus

import pytest
from sqlalchemy import func, select

from lumen.timeutils import utcnow
from tests.conftest import entity_uuid, key_by_public_id, key_uuid, make_project

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def service_project(app):
    """An active service (project) entity, owned by a dedicated owner user."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        c = make_project("test-svc", initials="TS")
        return {"id": c.id, "uuid": str(c.uuid), "name": c.name, "owner_id": c.owner_entity_id,
                "owner_uuid": str(db.session.get(Entity, c.owner_entity_id).uuid)}


@pytest.fixture
def managed_project(app, service_project, test_user):
    """service_project with test_user as manager (non-owner)."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_manager import EntityManager
        db.session.add(EntityManager(
            user_entity_id=test_user["id"],
            project_entity_id=service_project["id"],
        ))
        db.session.commit()
    return service_project


@pytest.fixture
def owned_project(app, service_project, test_user):
    """service_project with test_user as its owner and only manager."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        from lumen.models.entity_manager import EntityManager
        db.session.add(EntityManager(
            user_entity_id=test_user["id"],
            project_entity_id=service_project["id"],
        ))
        db.session.get(Entity, service_project["id"]).owner_entity_id = test_user["id"]
        db.session.flush()
        db.session.delete(db.session.execute(
            select(EntityManager).filter_by(
                user_entity_id=service_project["owner_id"], project_entity_id=service_project["id"],
            )
        ).scalar_one())
        db.session.commit()
    return {**service_project, "owner_id": test_user["id"]}


@pytest.fixture
def owner_auth_client(auth_client, owned_project):
    """auth_client with test_user as owner of owned_project."""
    return auth_client


@pytest.fixture
def second_user(app):
    """A second user for transfer/add-manager tests."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        entity = Entity(
            entity_type="user",
            email="second@example.com",
            name="Second User",
            initials="SU",
            gravatar_hash="ghi789",
            active=True,
        )
        db.session.add(entity)
        db.session.commit()
        db.session.refresh(entity)
        return {"id": entity.id, "uuid": str(entity.uuid), "name": entity.name, "email": entity.email}


@pytest.fixture
def managed_auth_client(auth_client, managed_project):
    """auth_client fixture with test_user already managing managed_project."""
    return auth_client


@pytest.fixture
def make_api_key(app):
    """Factory: create an APIKey row for any entity_id. Returns (key_id, raw_key)."""
    def _make(entity_id, raw_key="sk_test00000000000000000key12345678", name="test-key"):
        with app.app_context():
            from lumen.extensions import db
            from lumen.models.api_key import APIKey
            from lumen.services.crypto import hash_api_key
            key = APIKey(
                entity_id=entity_id,
                name=name,
                key_hash=hash_api_key(raw_key),
                key_hint=f"{raw_key[:8]}...{raw_key[-4:]}",
            )
            db.session.add(key)
            db.session.commit()
            return key.id, raw_key
    return _make


@pytest.fixture
def make_ack_access(app):
    """Factory: mark the (public) model needs_ack so consent is required."""
    def _make(entity_id, model_config_id):
        with app.app_context():
            from lumen.extensions import db
            from lumen.models.model_config import ModelConfig
            db.session.get(ModelConfig, model_config_id).needs_ack = True
            db.session.commit()
    return _make


@pytest.fixture
def unlimited_pool(app, managed_project):
    """Grant managed_project an unlimited coin pool."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_limit import EntityLimit
        db.session.add(EntityLimit(
            entity_id=managed_project["id"], max_coins=-2, refresh_coins=0, starting_coins=0,
        ))
        db.session.commit()


# ---------------------------------------------------------------------------
# List page access
# ---------------------------------------------------------------------------

def test_projects_list_requires_login(client):
    resp = client.get("/projects", follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND


def test_projects_list_empty_for_non_manager(auth_client):
    resp = auth_client.get("/projects")
    assert resp.status_code == HTTPStatus.OK


def test_projects_list_shows_managed_project(managed_auth_client, managed_project):
    resp = managed_auth_client.get("/projects")
    assert resp.status_code == HTTPStatus.OK
    # Rows are loaded via the /projects/data API, not embedded in the page.
    data = managed_auth_client.get("/projects/data").get_json()
    assert managed_project["name"] in [c["name"] for c in data["projects"]]


def test_projects_list_admin_sees_all(app, admin_client, service_project):
    resp = admin_client.get("/projects")
    assert resp.status_code == HTTPStatus.OK
    data = admin_client.get("/projects/data").get_json()
    assert service_project["name"] in [c["name"] for c in data["projects"]]


def test_projects_list_shows_entity_stats(app, admin_client, service_project, test_model):
    """Project listing reads usage from entity_stats, not a live GROUP BY."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_stat import EntityStat
        db.session.add(EntityStat(
            entity_id=service_project["id"],
            requests=42, input_tokens=1000, output_tokens=500, cost="0.05",
        ))
        db.session.commit()

    resp = admin_client.get("/projects/data")
    assert resp.status_code == HTTPStatus.OK
    row = next(p for p in resp.get_json()["projects"] if p["id"] == service_project["uuid"])
    assert row["requests"] == 42
    assert row["tokens"] == 1500
    assert row["cost"] == pytest.approx(0.05)


def test_projects_list_zero_stats_without_entity_stat(admin_client, service_project):
    """Projects with no entity_stats row show zero usage, not an error."""
    resp = admin_client.get("/projects/data")
    assert resp.status_code == HTTPStatus.OK
    row = next(p for p in resp.get_json()["projects"] if p["id"] == service_project["uuid"])
    assert row["requests"] == 0
    assert row["tokens"] == 0
    assert row["cost"] == 0.0


# ---------------------------------------------------------------------------
# Detail page access
# ---------------------------------------------------------------------------

def test_detail_requires_login(client, service_project):
    resp = client.get(f"/projects/{service_project['uuid']}", follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND


def test_detail_forbidden_for_non_manager(auth_client, service_project):
    resp = auth_client.get(f"/projects/{service_project['uuid']}")
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_detail_loads_for_manager(managed_auth_client, managed_project):
    resp = managed_auth_client.get(f"/projects/{managed_project['uuid']}")
    assert resp.status_code == HTTPStatus.OK
    assert managed_project["name"].encode() in resp.data


def test_detail_only_embeds_visible_model_metadata(app, managed_auth_client, managed_project):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        from lumen.models.model_config import ModelConfig

        owner = Entity(entity_type="user", email="model-owner@example.com", name="Model Owner", active=True)
        blocked = ModelConfig(
            model_name="project-blocked-model",
            owner=owner,
            input_cost_per_million=1,
            output_cost_per_million=1,
        )
        disabled = ModelConfig(
            model_name="project-disabled-model",
            disabled=True,
            input_cost_per_million=1,
            output_cost_per_million=1,
        )
        needs_ack = ModelConfig(
            model_name="project-needs-ack-model",
            needs_ack=True,
            input_cost_per_million=1,
            output_cost_per_million=1,
        )
        db.session.add_all([owner, blocked, disabled, needs_ack])
        db.session.commit()

    resp = managed_auth_client.get(f"/projects/{managed_project['uuid']}")
    assert resp.status_code == HTTPStatus.OK
    assert b"project-blocked-model" not in resp.data
    assert b"project-disabled-model" not in resp.data
    assert b"project-needs-ack-model" in resp.data


def test_detail_loads_for_admin(admin_client, service_project):
    resp = admin_client.get(f"/projects/{service_project['uuid']}")
    assert resp.status_code == HTTPStatus.OK


def test_detail_links_members_to_admin_profile_by_uuid(admin_client, service_project):
    html = admin_client.get(f"/projects/{service_project['uuid']}").get_data(as_text=True)
    assert f'href="/admin/users/{service_project["owner_uuid"]}/profile"' in html
    assert f"/admin/users/{service_project['owner_id']}/" not in html


def test_detail_404_for_unknown(admin_client):
    resp = admin_client.get(f"/projects/{uuid.uuid4()}")
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_detail_404_for_old_integer_url(admin_client, service_project):
    """Projects are addressed by uuid only; the sequential id no longer resolves."""
    resp = admin_client.get(f"/projects/{service_project['id']}")
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_detail_404_for_user_uuid(admin_client, test_user):
    """A user's uuid is not a project uuid."""
    resp = admin_client.get(f"/projects/{test_user['uuid']}")
    assert resp.status_code == HTTPStatus.NOT_FOUND


@pytest.mark.parametrize("method,suffix", [
    ("patch", ""), ("post", "/toggle"), ("delete", ""), ("get", "/users/search?q=ab"), ("post", "/users"),
    ("post", "/owner"), ("post", "/keys"),
])
def test_old_integer_project_urls_404(admin_client, service_project, method, suffix):
    resp = getattr(admin_client, method)(f"/projects/{service_project['id']}{suffix}", json={})
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_member_routes_404_for_integer_user_id(admin_client, managed_project, test_user):
    url = f"/projects/{managed_project['uuid']}/users/{test_user['id']}"
    deleted = admin_client.delete(url)
    patched = admin_client.patch(url, json={"role": "manager"})
    assert deleted.status_code == HTTPStatus.NOT_FOUND
    assert patched.status_code == HTTPStatus.NOT_FOUND


def test_member_routes_404_for_unknown_user_uuid(admin_client, managed_project):
    url = f"/projects/{managed_project['uuid']}/users/{uuid.uuid4()}"
    deleted = admin_client.delete(url)
    patched = admin_client.patch(url, json={"role": "manager"})
    assert deleted.status_code == HTTPStatus.NOT_FOUND
    assert patched.status_code == HTTPStatus.NOT_FOUND


def test_other_users_project_uuid_still_forbidden(auth_client, service_project):
    """Knowing another project's uuid grants nothing: the access checks still run."""
    sid = service_project["uuid"]
    assert auth_client.get(f"/projects/{sid}").status_code == HTTPStatus.FORBIDDEN
    assert auth_client.patch(f"/projects/{sid}", json={"name": "x"}).status_code == HTTPStatus.FORBIDDEN
    assert auth_client.post(f"/projects/{sid}/toggle").status_code == HTTPStatus.FORBIDDEN
    assert auth_client.get(f"/projects/{sid}/users/search?q=ab").status_code == HTTPStatus.FORBIDDEN


# ---------------------------------------------------------------------------
# Create project
# ---------------------------------------------------------------------------

def test_create_project_requires_admin(auth_client):
    resp = auth_client.post("/projects", json={"name": "new-svc"})
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_create_project_succeeds(app, admin_client, test_user):
    resp = admin_client.post("/projects", json={"name": "created-svc", "owner_email": "testuser@example.com"})
    assert resp.status_code == HTTPStatus.CREATED
    data = resp.get_json()
    assert data["name"] == "created-svc"
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        c = db.session.execute(select(Entity).filter_by(name="created-svc", entity_type="project")).scalar_one_or_none()
        assert c is not None
        assert c.active is True


def test_create_project_empty_name_returns_400(admin_client):
    resp = admin_client.post("/projects", json={"name": "  "})
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_create_project_duplicate_name_returns_409(admin_client, service_project):
    resp = admin_client.post("/projects", json={"name": service_project["name"]})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert resp.get_json()["error"] == "A project with this name already exists"


def test_create_project_without_owner_returns_400(admin_client):
    """Owner is mandatory: the API rejects a project with no owner email."""
    resp = admin_client.post("/projects", json={"name": "no-owner"})
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_create_dialog_renders_owner_lookup_and_disabled_create(admin_client):
    """The create dialog offers a user typeahead for the owner and Create starts disabled."""
    from bs4 import BeautifulSoup

    resp = admin_client.get("/projects")
    assert resp.status_code == HTTPStatus.OK
    soup = BeautifulSoup(resp.data, "html.parser")
    assert soup.find(id="project-owner-suggestions") is not None
    assert soup.find(id="project-owner-input").get("aria-controls") == "project-owner-suggestions"
    assert soup.find(id="create-project-btn").has_attr("disabled")


# ---------------------------------------------------------------------------
# Toggle project
# ---------------------------------------------------------------------------

def test_toggle_requires_admin(managed_auth_client, managed_project):
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/toggle")
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_toggle_deactivates_active_project(app, admin_client, service_project):
    resp = admin_client.post(f"/projects/{service_project['uuid']}/toggle")
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json()["active"] is False
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        c = db.session.get(Entity, service_project["id"])
        assert c.active is False


def test_toggle_reactivates_inactive_project(app, admin_client, service_project):
    admin_client.post(f"/projects/{service_project['uuid']}/toggle")  # deactivate
    resp = admin_client.post(f"/projects/{service_project['uuid']}/toggle")  # reactivate
    assert resp.get_json()["active"] is True


# ---------------------------------------------------------------------------
# Update project (PATCH)
# ---------------------------------------------------------------------------

def test_update_project_requires_owner_or_admin(managed_auth_client, managed_project):
    resp = managed_auth_client.patch(f"/projects/{managed_project['uuid']}", json={"name": "nope"})
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_update_project_owner_renames_and_toggles(app, owner_auth_client, owned_project):
    resp = owner_auth_client.patch(
        f"/projects/{owned_project['uuid']}", json={"name": "renamed-svc", "active": False}
    )
    assert resp.status_code == HTTPStatus.OK
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        c = db.session.get(Entity, owned_project["id"])
        assert c.name == "renamed-svc"
        assert c.initials == "RE"
        assert c.active is False


def test_update_project_owner_cannot_set_coins(owner_auth_client, owned_project):
    resp = owner_auth_client.patch(
        f"/projects/{owned_project['uuid']}", json={"max_coins": 100, "refresh_coins": 1}
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_update_project_admin_sets_coins(app, admin_client, service_project):
    resp = admin_client.patch(
        f"/projects/{service_project['uuid']}", json={"max_coins": 100, "refresh_coins": 2}
    )
    assert resp.status_code == HTTPStatus.OK
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_limit import EntityLimit
        limit = db.session.execute(
            select(EntityLimit).filter_by(entity_id=service_project["id"])
        ).scalar_one_or_none()
        assert limit is not None
        assert float(limit.max_coins) == 100.0
        assert float(limit.refresh_coins) == 2.0
        assert float(limit.starting_coins) == 100.0
        assert limit.config_managed is False


def test_update_project_lowering_max_clamps_balance(app, admin_client, service_project):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_balance import EntityBalance
        from lumen.models.entity_limit import EntityLimit
        from lumen.timeutils import utcnow
        db.session.add(EntityLimit(
            entity_id=service_project["id"], max_coins=100, refresh_coins=1, starting_coins=100,
        ))
        db.session.add(EntityBalance(
            entity_id=service_project["id"], coins_left=80, last_refill_at=utcnow(),
        ))
        db.session.commit()
    resp = admin_client.patch(f"/projects/{service_project['uuid']}", json={"max_coins": 50})
    assert resp.status_code == HTTPStatus.OK
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_balance import EntityBalance
        balance = db.session.execute(
            select(EntityBalance).filter_by(entity_id=service_project["id"])
        ).scalar_one_or_none()
        assert float(balance.coins_left) == 50.0


def test_update_project_unlimited_max_accepted(admin_client, service_project):
    resp = admin_client.patch(
        f"/projects/{service_project['uuid']}", json={"max_coins": -2, "refresh_coins": 0}
    )
    assert resp.status_code == HTTPStatus.OK


def test_update_project_new_pool_defaults_refresh_to_zero(app, admin_client, service_project):
    resp = admin_client.patch(f"/projects/{service_project['uuid']}", json={"max_coins": 100})
    assert resp.status_code == HTTPStatus.OK
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_limit import EntityLimit
        limit = db.session.execute(
            select(EntityLimit).filter_by(entity_id=service_project["id"])
        ).scalar_one_or_none()
        assert float(limit.max_coins) == 100.0
        assert float(limit.refresh_coins) == 0.0


def test_update_project_refresh_alone_requires_existing_pool(admin_client, service_project):
    resp = admin_client.patch(f"/projects/{service_project['uuid']}", json={"refresh_coins": 5})
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_update_project_invalid_values_return_400(admin_client, service_project):
    for payload in (
        {"max_coins": -1, "refresh_coins": 0},
        {"max_coins": 10, "refresh_coins": -1},
        {"max_coins": "abc", "refresh_coins": 1},
        {"max_coins": 10000000, "refresh_coins": 1},
        {"name": "   "},
    ):
        resp = admin_client.patch(f"/projects/{service_project['uuid']}", json=payload)
        assert resp.status_code == HTTPStatus.BAD_REQUEST, payload


def test_update_project_duplicate_name_returns_409(app, admin_client, service_project):
    with app.app_context():
        make_project("other-svc", initials="OS")
    resp = admin_client.patch(f"/projects/{service_project['uuid']}", json={"name": "other-svc"})
    assert resp.status_code == HTTPStatus.CONFLICT


# ---------------------------------------------------------------------------
# Project data API (pagination)
# ---------------------------------------------------------------------------

def test_projects_data_requires_login(client):
    resp = client.get("/projects/data", follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND


def test_projects_data_lists_active_project(admin_client, service_project):
    resp = admin_client.get("/projects/data")
    assert resp.status_code == HTTPStatus.OK
    data = resp.get_json()
    assert data["page"] == 1
    assert data["per_page"] == 25
    names = [c["name"] for c in data["projects"]]
    assert service_project["name"] in names


def test_projects_data_manager_count_excludes_users(app, admin_client, managed_project, test_user):
    """managers counts only role='manager' rows (the owner and test_user), not 'user' members."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        from lumen.models.entity_manager import EntityManager
        member = Entity(entity_type="user", email="member@example.com", name="Member", initials="ME", active=True)
        db.session.add(member)
        db.session.flush()
        db.session.add(EntityManager(user_entity_id=member.id, project_entity_id=managed_project["id"], role="user"))
        db.session.commit()
    resp = admin_client.get("/projects/data")
    row = next(c for c in resp.get_json()["projects"] if c["name"] == managed_project["name"])
    assert row["managers"] == 2


def test_projects_data_includes_disabled(admin_client, service_project):
    admin_client.post(f"/projects/{service_project['uuid']}/toggle")  # deactivate
    resp = admin_client.get("/projects/data")
    row = next(c for c in resp.get_json()["projects"] if c["name"] == service_project["name"])
    assert row["active"] is False


def test_projects_data_includes_edit_fields(app, owner_auth_client, owned_project):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_limit import EntityLimit
        db.session.add(EntityLimit(
            entity_id=owned_project["id"], max_coins=75, refresh_coins=1.5, starting_coins=75,
        ))
        db.session.commit()
    resp = owner_auth_client.get("/projects/data")
    row = next(c for c in resp.get_json()["projects"] if c["name"] == owned_project["name"])
    assert row["is_owner"] is True
    assert row["max_coins"] == 75.0
    assert row["refresh_coins"] == 1.5


def test_projects_data_edit_fields_default(managed_auth_client, managed_project):
    resp = managed_auth_client.get("/projects/data")
    row = next(c for c in resp.get_json()["projects"] if c["name"] == managed_project["name"])
    assert row["is_owner"] is False
    assert row["max_coins"] is None
    assert row["refresh_coins"] is None
    assert row["coins_available"] == 0.0
    assert row["last_used"] is None


def test_projects_data_unlimited_coins_available(admin_client, managed_project, unlimited_pool):
    resp = admin_client.get("/projects/data")
    row = next(c for c in resp.get_json()["projects"] if c["name"] == managed_project["name"])
    assert row["coins_available"] == -2


def test_projects_data_shows_default_inherited_unlimited_pool(app, admin_client, managed_project):
    previous_defaults = app.config.get("TOKEN_DEFAULTS")
    app.config["TOKEN_DEFAULTS"] = {"max": -2, "refresh": 0, "starting": 0}
    try:
        resp = admin_client.get("/projects/data")
    finally:
        app.config["TOKEN_DEFAULTS"] = previous_defaults
    row = next(c for c in resp.get_json()["projects"] if c["name"] == managed_project["name"])
    assert row["max_coins"] is None
    assert row["coins_available"] == -2


def test_reset_project_tokens(app, admin_client, service_project):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_balance import EntityBalance
        from lumen.models.entity_limit import EntityLimit
        db.session.add(EntityLimit(
            entity_id=service_project["id"], max_coins=100, refresh_coins=1, starting_coins=100,
        ))
        db.session.add(EntityBalance(entity_id=service_project["id"], coins_left=3))
        db.session.commit()
    resp = admin_client.post(f"/admin/entities/{service_project['uuid']}/reset-tokens")
    assert resp.status_code == HTTPStatus.OK
    assert float(resp.get_json()["coins_available"]) == 100.0


def test_reset_project_tokens_404_for_integer_or_non_project_id(admin_client, service_project, test_user):
    for eid in (service_project["id"], test_user["uuid"], uuid.uuid4()):
        resp = admin_client.post(f"/admin/entities/{eid}/reset-tokens")
        assert resp.status_code == HTTPStatus.NOT_FOUND


def test_projects_data_manager_sees_disabled_project(app, owner_auth_client, owned_project):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        db.session.get(Entity, owned_project["id"]).active = False
        db.session.commit()
    resp = owner_auth_client.get("/projects/data")
    row = next(c for c in resp.get_json()["projects"] if c["name"] == owned_project["name"])
    assert row["active"] is False


def test_projects_data_invalid_per_page_falls_back(admin_client, service_project):
    resp = admin_client.get("/projects/data?per_page=7")
    assert resp.get_json()["per_page"] == 25


# ---------------------------------------------------------------------------
# Delete (soft) project
# ---------------------------------------------------------------------------

def test_delete_project_requires_admin(managed_auth_client, managed_project):
    resp = managed_auth_client.delete(f"/projects/{managed_project['uuid']}")
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_delete_project_soft_deletes(app, admin_client, service_project):
    resp = admin_client.delete(f"/projects/{service_project['uuid']}")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        c = db.session.get(Entity, service_project["id"])
        assert c.active is False


# ---------------------------------------------------------------------------
# Manager management
# ---------------------------------------------------------------------------

def test_add_member_requires_membership(auth_client, service_project):
    resp = auth_client.post(
        f"/projects/{service_project['uuid']}/users",
        json={"email": "anyone@example.com"},
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_add_manager_succeeds(app, admin_client, service_project, test_user):
    resp = admin_client.post(
        f"/projects/{service_project['uuid']}/users",
        json={"email": "testuser@example.com"},
    )
    assert resp.status_code == HTTPStatus.CREATED
    data = resp.get_json()
    assert data["email"] == "testuser@example.com"
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_manager import EntityManager
        assoc = db.session.execute(
            select(EntityManager).filter_by(user_entity_id=test_user["id"], project_entity_id=service_project["id"])
        ).scalar_one_or_none()
        assert assoc is not None
        assert assoc.role == "user"  # role defaults to user


def test_add_manager_unknown_email_returns_404(admin_client, service_project):
    resp = admin_client.post(
        f"/projects/{service_project['uuid']}/users",
        json={"email": "nobody@example.com"},
    )
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_add_manager_duplicate_returns_409(admin_client, managed_project, test_user):
    resp = admin_client.post(
        f"/projects/{managed_project['uuid']}/users",
        json={"email": "testuser@example.com"},
    )
    assert resp.status_code == HTTPStatus.CONFLICT


def test_add_manager_missing_email_returns_400(admin_client, service_project):
    resp = admin_client.post(f"/projects/{service_project['uuid']}/users", json={})
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_remove_manager_requires_admin(managed_auth_client, managed_project, test_user):
    resp = managed_auth_client.delete(
        f"/projects/{managed_project['uuid']}/users/{test_user['uuid']}"
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_remove_manager_succeeds(app, admin_client, managed_project, test_user):
    resp = admin_client.delete(
        f"/projects/{managed_project['uuid']}/users/{test_user['uuid']}"
    )
    assert resp.status_code == HTTPStatus.NO_CONTENT
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_manager import EntityManager
        assoc = db.session.execute(
            select(EntityManager).filter_by(user_entity_id=test_user["id"], project_entity_id=managed_project["id"])
        ).scalar_one_or_none()
        assert assoc is None


def test_remove_manager_not_found_returns_404(admin_client, service_project, test_user):
    resp = admin_client.delete(
        f"/projects/{service_project['uuid']}/users/{test_user['uuid']}"
    )
    assert resp.status_code == HTTPStatus.NOT_FOUND


# ---------------------------------------------------------------------------
# Owner / project-admin functionality
# ---------------------------------------------------------------------------

def test_create_project_with_owner(app, admin_client, test_user):
    resp = admin_client.post("/projects", json={"name": "owned-svc", "owner_email": "testuser@example.com"})
    assert resp.status_code == HTTPStatus.CREATED
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        from lumen.models.entity_manager import EntityManager
        project = db.session.execute(select(Entity).filter_by(name="owned-svc", entity_type="project")).scalar_one()
        assert project.owner_entity_id == test_user["id"]
        assert db.session.execute(
            select(EntityManager).filter_by(user_entity_id=test_user["id"], project_entity_id=project.id)
        ).scalar_one_or_none() is not None


def test_create_project_owner_not_found_returns_404(admin_client):
    resp = admin_client.post("/projects", json={"name": "bad-owner", "owner_email": "nobody@example.com"})
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_owner_can_add_manager(owner_auth_client, owned_project, second_user):
    resp = owner_auth_client.post(
        f"/projects/{owned_project['uuid']}/users",
        json={"email": "second@example.com", "role": "manager"},
    )
    assert resp.status_code == HTTPStatus.CREATED
    assert resp.get_json()["role"] == "manager"


def test_owner_can_remove_manager(app, owner_auth_client, owned_project, second_user):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_manager import EntityManager
        db.session.add(EntityManager(
            user_entity_id=second_user["id"],
            project_entity_id=owned_project["id"],
        ))
        db.session.commit()
    resp = owner_auth_client.delete(
        f"/projects/{owned_project['uuid']}/users/{second_user['uuid']}"
    )
    assert resp.status_code == HTTPStatus.NO_CONTENT


def test_owner_cannot_remove_self(owner_auth_client, owned_project, test_user):
    resp = owner_auth_client.delete(
        f"/projects/{owned_project['uuid']}/users/{test_user['uuid']}"
    )
    assert resp.status_code == HTTPStatus.CONFLICT


def test_owner_can_toggle(app, owner_auth_client, owned_project):
    resp = owner_auth_client.post(f"/projects/{owned_project['uuid']}/toggle")
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json()["active"] is False


def test_non_owner_manager_cannot_toggle(managed_auth_client, managed_project):
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/toggle")
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_non_owner_manager_cannot_add_manager(managed_auth_client, managed_project, second_user):
    resp = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/users",
        json={"email": "second@example.com", "role": "manager"},
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_owner_can_search_users(owner_auth_client, owned_project):
    resp = owner_auth_client.get(f"/projects/{owned_project['uuid']}/users/search?q=test")
    assert resp.status_code == HTTPStatus.OK


def test_transfer_ownership(app, owner_auth_client, owned_project, test_user, second_user):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_manager import EntityManager
        db.session.add(EntityManager(
            user_entity_id=second_user["id"],
            project_entity_id=owned_project["id"],
        ))
        db.session.commit()
    resp = owner_auth_client.post(
        f"/projects/{owned_project['uuid']}/owner",
        json={"user_id": second_user["uuid"]},
    )
    assert resp.status_code == HTTPStatus.OK
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        from lumen.models.entity_manager import EntityManager
        assert db.session.get(Entity, owned_project["id"]).owner_entity_id == second_user["id"]
        # The previous owner stays on as a manager.
        assert db.session.execute(
            select(EntityManager).filter_by(user_entity_id=test_user["id"], project_entity_id=owned_project["id"])
        ).scalar_one_or_none() is not None


def test_transfer_to_non_manager_rejected(app, owner_auth_client, owned_project, test_user, second_user):
    """Ownership is a promotion, not an invitation: the target must be a manager."""
    resp = owner_auth_client.post(
        f"/projects/{owned_project['uuid']}/owner",
        json={"user_id": second_user["uuid"]},
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert "must already be a manager" in resp.get_json()["error"]
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        from lumen.models.entity_manager import EntityManager
        assert db.session.get(Entity, owned_project["id"]).owner_entity_id == test_user["id"]
        assert db.session.execute(
            select(EntityManager).filter_by(user_entity_id=second_user["id"], project_entity_id=owned_project["id"])
        ).scalar_one_or_none() is None


def test_transfer_requires_owner_or_admin(managed_auth_client, managed_project, second_user):
    resp = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/owner",
        json={"user_id": second_user["uuid"]},
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_transfer_unknown_user_returns_404(owner_auth_client, owned_project):
    resp = owner_auth_client.post(
        f"/projects/{owned_project['uuid']}/owner",
        json={"user_id": str(uuid.uuid4())},
    )
    assert resp.status_code == HTTPStatus.NOT_FOUND


@pytest.mark.parametrize("user_id", ["not-a-uuid", 12345])
def test_transfer_non_uuid_user_id_returns_404(owner_auth_client, owned_project, user_id):
    resp = owner_auth_client.post(f"/projects/{owned_project['uuid']}/owner", json={"user_id": user_id})
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_transfer_missing_user_id_returns_400(owner_auth_client, owned_project):
    resp = owner_auth_client.post(
        f"/projects/{owned_project['uuid']}/owner",
        json={},
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_transfer_to_current_owner_returns_409(owner_auth_client, owned_project, test_user):
    resp = owner_auth_client.post(
        f"/projects/{owned_project['uuid']}/owner",
        json={"user_id": test_user["uuid"]},
    )
    assert resp.status_code == HTTPStatus.CONFLICT


def test_admin_transfers_ownership_to_new_manager(app, admin_client, service_project, second_user):
    """An admin hands a project to someone new in two steps: add the user as a
    manager, then make them the owner."""
    resp = admin_client.post(
        f"/projects/{service_project['uuid']}/owner",
        json={"user_id": second_user["uuid"]},
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST  # not a manager yet

    admin_client.post(
        f"/projects/{service_project['uuid']}/users", json={"email": second_user["email"], "role": "manager"},
    )
    resp = admin_client.post(
        f"/projects/{service_project['uuid']}/owner",
        json={"user_id": second_user["uuid"]},
    )
    assert resp.status_code == HTTPStatus.OK
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        assert db.session.get(Entity, service_project["id"]).owner_entity_id == second_user["id"]


def test_plain_non_manager_forbidden_on_owner_routes(auth_client, service_project, second_user):
    """A user who is neither admin, owner, nor manager gets 403 on owner-level routes."""
    resp = auth_client.post(
        f"/projects/{service_project['uuid']}/owner",
        json={"user_id": second_user["uuid"]},
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN


# ---------------------------------------------------------------------------
# API key management
# ---------------------------------------------------------------------------

def test_create_key_forbidden_for_non_manager(auth_client, service_project):
    resp = auth_client.post(
        f"/projects/{service_project['uuid']}/keys",
        json={"name": "prod", "key": "sk_test0000000000000000000000000123"},
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_create_key_invalid_prefix_returns_400(managed_auth_client, managed_project):
    resp = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/keys",
        json={"name": "prod", "key": "bad-key-no-prefix"},
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_create_key_succeeds(app, managed_auth_client, managed_project):
    resp = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/keys",
        json={"name": "prod", "key": "sk_test00000000000000000key12345678"},
    )
    assert resp.status_code == HTTPStatus.CREATED
    data = resp.get_json()
    assert data["name"] == "prod"
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        key = db.session.execute(select(APIKey).filter_by(entity_id=managed_project["id"], name="prod")).scalar_one_or_none()
        assert key is not None
        assert key.revoked_at is None


@pytest.mark.parametrize("cap", [0, 7 * 86400])
def test_create_key_expires_at_from_cap(app, managed_auth_client, managed_project, restore_config, cap):
    app.config["KEY_TTL"] = cap
    resp = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/keys",
        json={"name": "ttl", "key": "sk_ttl000000000000000000key12345678"},
    )
    assert resp.status_code == HTTPStatus.CREATED
    with app.app_context():
        expires_at = key_by_public_id(resp.get_json()["id"]).expires_at
    if cap:
        assert abs(expires_at - (utcnow() + timedelta(seconds=cap))) < timedelta(minutes=1)
    else:
        assert expires_at is None


@pytest.mark.parametrize("cap, default, expected", [
    (0, 30 * 86400, 30 * 86400),
    (7 * 86400, 30 * 86400, 7 * 86400),   # lowered to max_ttl
])
def test_create_key_without_ttl_gets_default_ttl(app, managed_auth_client, managed_project, restore_config,
                                                 cap, default, expected):
    app.config["KEY_TTL"] = cap
    app.config["KEY_DEFAULT_TTL"] = default
    resp = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/keys",
        json={"name": "ttl", "key": "sk_ttl000000000000000000key_default"},
    )
    assert resp.status_code == HTTPStatus.CREATED
    with app.app_context():
        expires_at = key_by_public_id(resp.get_json()["id"]).expires_at
    assert abs(expires_at - (utcnow() + timedelta(seconds=expected))) < timedelta(minutes=1)


@pytest.mark.parametrize("cap, ttl, expected", [
    (30 * 86400, None, 30 * 86400),
    (30 * 86400, 86400, 86400),
    (30 * 86400, 30 * 86400, 30 * 86400),
    (0, None, 0),
    (0, 0, 0),
    (0, 90 * 86400, 90 * 86400),
])
def test_create_key_with_ttl(app, managed_auth_client, managed_project, restore_config, cap, ttl, expected):
    app.config["KEY_TTL"] = cap
    body = {"name": "ttl", "key": "sk_ttl000000000000000000key_chosen1"}
    if ttl is not None:
        body["ttl"] = ttl
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys", json=body)
    assert resp.status_code == HTTPStatus.CREATED
    with app.app_context():
        expires_at = key_by_public_id(resp.get_json()["id"]).expires_at
    if expected:
        assert abs(expires_at - (utcnow() + timedelta(seconds=expected))) < timedelta(minutes=1)
        assert resp.get_json()["expires_at"] == expires_at.strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        assert expires_at is None
        assert resp.get_json()["expires_at"] is None


@pytest.mark.parametrize("cap, ttl", [
    (30 * 86400, 30 * 86400 + 1),  # above the cap
    (30 * 86400, 0),               # never while the cap is above 0
    (0, 100 * 365 * 86400 + 1),    # above the 100-year bound
    (30 * 86400, -1),
    (30 * 86400, "86400"),
    (30 * 86400, True),
    (30 * 86400, 1.5),
])
def test_create_key_invalid_ttl_returns_400(app, managed_auth_client, managed_project, restore_config, cap, ttl):
    app.config["KEY_TTL"] = cap
    resp = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/keys",
        json={"name": "bad-ttl", "key": "sk_ttl000000000000000000key_badttl", "ttl": ttl},
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert "ttl" in resp.get_json()["error"]
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        assert db.session.execute(select(APIKey).filter_by(name="bad-ttl")).first() is None


def test_create_key_duplicate_returns_409(managed_auth_client, managed_project):
    managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/keys",
        json={"name": "key1", "key": "sk_dupe0000000000000000key123456789"},
    )
    resp = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/keys",
        json={"name": "key2", "key": "sk_dupe0000000000000000key123456789"},
    )
    assert resp.status_code == HTTPStatus.CONFLICT


def _project_key_count(app, sid):
    from lumen.extensions import db
    from lumen.models.api_key import APIKey
    with app.app_context():
        return db.session.scalar(select(func.count()).select_from(APIKey).filter_by(entity_id=sid))


def test_create_key_forbidden_for_non_member_admin_until_they_join(app, admin_client, service_project):
    """Admins get no exception: a non-member admin is refused, and can create a key once they join."""
    url = f"/projects/{service_project['uuid']}/keys"
    body = {"name": "admin-key", "key": "sk_admi000000000000000000nkey123456"}

    resp = admin_client.post(url, json=body)
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert resp.get_json() == {"error": "join the project to create a key in it"}
    assert _project_key_count(app, service_project["id"]) == 0

    joined = admin_client.post(f"/projects/{service_project['uuid']}/users",
                               json={"email": "admin@example.com", "role": "manager"})
    assert joined.status_code == HTTPStatus.CREATED
    assert admin_client.post(url, json=body).status_code == HTTPStatus.CREATED
    assert _project_key_count(app, service_project["id"]) == 1


def test_admin_joined_as_user_is_held_to_one_key(app, admin_client, service_project):
    """The 'user'-role one-key limit applies to an admin who joined as a user."""
    joined = admin_client.post(f"/projects/{service_project['uuid']}/users",
                               json={"email": "admin@example.com", "role": "user"})
    assert joined.status_code == HTTPStatus.CREATED
    url = f"/projects/{service_project['uuid']}/keys"
    first = admin_client.post(url, json={"name": "one", "key": "sk_adus000000000000000000erkey00001"})
    assert first.status_code == HTTPStatus.CREATED
    second = admin_client.post(url, json={"name": "two", "key": "sk_adus000000000000000000erkey00002"})
    assert second.status_code == HTTPStatus.CONFLICT
    assert second.get_json() == {"error": "Users can have only one API key"}
    assert _project_key_count(app, service_project["id"]) == 1


def test_create_key_records_manager_as_creator(app, managed_auth_client, managed_project, test_user):
    resp = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/keys",
        json={"name": "prod", "key": "sk_mgrc00000000000000000reator12345"},
    )
    assert resp.status_code == HTTPStatus.CREATED
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        key = db.session.execute(select(APIKey).filter_by(entity_id=managed_project["id"], name="prod")).scalar_one()
        assert key.created_by_entity_id == test_user["id"]


def test_create_key_records_member_admin(app, admin_client, service_project, admin_user):
    """A global admin who joined the project is recorded as the key's creator."""
    _add_manager(app, service_project["id"], admin_user["id"])
    resp = admin_client.post(
        f"/projects/{service_project['uuid']}/keys",
        json={"name": "ops", "key": "sk_admi00000000000000000ncreator123"},
    )
    assert resp.status_code == HTTPStatus.CREATED
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        key = db.session.execute(select(APIKey).filter_by(entity_id=service_project["id"], name="ops")).scalar_one()
        assert key.created_by_entity_id == admin_user["id"]


def test_created_by_null_for_keys_made_without_a_creator(app, service_project, make_api_key):
    """Keys seeded directly (standing in for legacy rows) keep a NULL creator."""
    make_api_key(service_project["id"], raw_key="sk_lega00000000000000000cykey123456", name="legacy")
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        key = db.session.execute(select(APIKey).filter_by(entity_id=service_project["id"], name="legacy")).scalar_one()
        assert key.created_by_entity_id is None


def _delete_entity_enforcing_fks(app, entity_id):
    """Delete an entity with SQLite FK enforcement on, so ON DELETE SET NULL runs.

    SQLite enables FKs per connection, and the PRAGMA is ignored inside an open
    transaction. Use a dedicated connection, check the PRAGMA took effect, and
    invalidate the connection afterwards so enforcement can never leak into the
    pooled connections later tests (and the autouse cleanup) reuse.
    """
    with app.app_context():
        from sqlalchemy import delete

        from lumen.extensions import db
        from lumen.models.audit_log import AuditLog
        from lumen.models.entity import Entity
        conn = db.engine.connect()
        try:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
            # The audit actor FK is ON DELETE RESTRICT (only erase-entity may remove a user
            # who acted), so drop the rows the setup wrote before the raw delete: children
            # first, because part_of is RESTRICT too.
            for rows in (AuditLog.part_of.is_not(None), AuditLog.part_of.is_(None)):
                conn.execute(delete(AuditLog).where(AuditLog.actor_entity_id == entity_id, rows))
            conn.execute(delete(Entity).where(Entity.id == entity_id))
            conn.commit()
        finally:
            conn.invalidate()
            conn.close()


def test_deleting_creator_keeps_key_with_null_creator(app, managed_auth_client, managed_project, test_user):
    resp = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/keys",
        json={"name": "orphan", "key": "sk_orph000000000000000000creator123"},
    )
    assert resp.status_code == HTTPStatus.CREATED
    _delete_entity_enforcing_fks(app, test_user["id"])
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        key = db.session.execute(select(APIKey).filter_by(entity_id=managed_project["id"], name="orphan")).scalar_one()
        assert key.created_by_entity_id is None


def test_detail_shows_key_creator_and_unknown_for_legacy(managed_auth_client, managed_project, make_api_key):
    """The detail page embeds the creator's display name per key, Unknown for NULL."""
    resp = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/keys",
        json={"name": "prod", "key": "sk_deta00000000000000000ilcreator12"},
    )
    assert resp.status_code == HTTPStatus.CREATED
    make_api_key(managed_project["id"], raw_key="sk_deta00000000000000000illegacy123", name="legacy")
    page = managed_auth_client.get(f"/projects/{managed_project['uuid']}")
    assert page.status_code == HTTPStatus.OK
    html = page.get_data(as_text=True)
    assert 'created_by: "Test User"' in html
    assert 'created_by: "Unknown"' in html


def test_detail_key_creator_falls_back_to_email(app, managed_auth_client, managed_project):
    """A creator with no display name is shown by email."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        from lumen.models.entity import Entity
        from lumen.services.crypto import hash_api_key
        silent = Entity(entity_type="user", email="silent@example.com", name="", active=True)
        db.session.add(silent)
        db.session.flush()
        db.session.add(APIKey(
            entity_id=managed_project["id"], name="silent-key",
            created_by_entity_id=silent.id, key_hash=hash_api_key("sk_emai000000000000000000lfallback1"),
            key_hint="sk_emai...1234",
        ))
        db.session.commit()
    page = managed_auth_client.get(f"/projects/{managed_project['uuid']}")
    assert page.status_code == HTTPStatus.OK
    assert 'created_by: "silent@example.com"' in page.get_data(as_text=True)


def test_detail_key_table_has_sortable_created_by_column(managed_auth_client, managed_project):
    """The Created By column exists and is a sortable text column."""
    page = managed_auth_client.get(f"/projects/{managed_project['uuid']}")
    assert page.status_code == HTTPStatus.OK
    html = page.get_data(as_text=True)
    assert '<th scope="col" class="sort-header" data-col="created_by">Created By' in html
    assert "'requests','tokens','cost','last_used'" in html  # created_by not numeric → asc first click


def test_revoke_key_forbidden_for_non_manager(app, auth_client, service_project, make_api_key):
    key_id, _ = make_api_key(service_project["id"], raw_key="sk_revk0000000000000000ey1234567890", name="k")
    resp = auth_client.post(f"/projects/{service_project['uuid']}/keys/{key_uuid(app, key_id)}/revoke")
    assert resp.status_code == HTTPStatus.FORBIDDEN


def _key_state(app, key_id):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        k = db.session.get(APIKey, key_id)
        assert k is not None
        return k.revoked_at, k.revoked_by_entity_id, k.requests, k.input_tokens, k.output_tokens, k.audio_seconds, k.cost


def test_revoke_key_sets_revoked_at(app, managed_auth_client, managed_project, test_user, make_created_key):
    key_id = make_created_key(managed_project["id"], test_user["id"], "sk_tore0000000000000000voke12345678")
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, key_id)}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    revoked_at, revoked_by, *counters = _key_state(app, key_id)
    assert abs(utcnow() - revoked_at) < timedelta(minutes=1)
    assert revoked_by == test_user["id"]
    assert counters == [9, 300, 120, 3, Decimal("2.250000")]


def test_manager_revoking_member_key_records_revoker(app, managed_auth_client, managed_project, test_user,
                                                     second_user, make_created_key):
    key_id = make_created_key(managed_project["id"], second_user["id"], "sk_memb0000000000000000erkey1234567")
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, key_id)}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    _, revoked_by, *_ = _key_state(app, key_id)
    assert revoked_by == test_user["id"]


def test_deleting_revoker_keeps_key_with_null_revoker(app, managed_auth_client, managed_project, test_user,
                                                      second_user, make_created_key):
    key_id = make_created_key(managed_project["id"], second_user["id"], "sk_orph00000000000000000revoker1234")
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, key_id)}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    _delete_entity_enforcing_fks(app, test_user["id"])
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        key = db.session.get(APIKey, key_id)
        assert key is not None and key.revoked_at is not None
        assert key.revoked_by_entity_id is None


def test_revoked_project_key_is_rejected(app, client, managed_auth_client, managed_project, test_user, make_created_key):
    raw = "sk_revo0000000000000000ked401key123"
    key_id = make_created_key(managed_project["id"], test_user["id"], raw)
    headers = {"Authorization": f"Bearer {raw}"}
    assert client.get("/v1/models", headers=headers).status_code == HTTPStatus.OK
    managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, key_id)}/revoke")
    assert client.get("/v1/models", headers=headers).status_code == HTTPStatus.UNAUTHORIZED


def test_revoke_revoked_key_is_noop(app, managed_auth_client, managed_project, test_user, make_created_key):
    key_id = make_created_key(managed_project["id"], test_user["id"], "sk_inac0000000000000000tive12345678",
                              revoked_at=datetime(2026, 9, 3, 8, 0))
    before = _key_state(app, key_id)
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, key_id)}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    assert _key_state(app, key_id) == before


def test_revoke_key_from_other_project_returns_404(app, managed_auth_client, managed_project, test_user,
                                                  make_created_key):
    with app.app_context():
        other_id = make_project("other-rev", initials="OR").id
    kid = make_created_key(other_id, test_user["id"], "sk_othe00000000000000000rrevoke1234")
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/revoke")
    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert _key_state(app, kid)[0] is None


def test_project_key_routes_refuse_integer_ids(app, managed_auth_client, managed_project, test_user, make_created_key):
    """Keys are addressed by uuid only: the integer id of a key the caller may manage 404s."""
    kid = make_created_key(managed_project["id"], test_user["id"], "sk_intk00000000000000000eyid1234567")
    base = f"/projects/{managed_project['uuid']}/keys/{kid}"
    assert managed_auth_client.post(f"{base}/revoke").status_code == HTTPStatus.NOT_FOUND
    assert managed_auth_client.post(f"{base}/rotate", json={"key": "sk_intk0000000000000000eyidnew12345"}).status_code \
        == HTTPStatus.NOT_FOUND
    assert managed_auth_client.post(f"{base}/ttl", json={"ttl": 86400}).status_code == HTTPStatus.NOT_FOUND
    assert managed_auth_client.delete(base).status_code == HTTPStatus.NOT_FOUND
    assert _key_state(app, kid)[0] is None


def test_project_page_shows_key_uuids_not_integer_ids(app, managed_auth_client, managed_project, test_user,
                                                      make_created_key):
    kid = make_created_key(managed_project["id"], test_user["id"], "sk_page00000000000000000uuid1234567")
    html = managed_auth_client.get(f"/projects/{managed_project['uuid']}").get_data(as_text=True)
    assert f'id: "{key_uuid(app, kid)}",' in html
    assert not re.search(r"\bid: \d+,", html)


def test_project_page_uses_revoke_wording(app, managed_auth_client, managed_project, make_api_key):
    key_id, _ = make_api_key(managed_project["id"], raw_key="sk_word00000000000000000ing12345678", name="k")
    managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, key_id)}/revoke")
    html = managed_auth_client.get(f"/projects/{managed_project['uuid']}").get_data(as_text=True)
    assert "Show revoked keys" in html
    assert 'revoke-key-btn' in html and '>Revoke</button>' in html
    assert ">revoked</span>" in html and 'data-bs-title="Revoked ${' in html
    assert "Show deleted keys" not in html
    assert "delete-key-btn" not in html and ">Delete</button>" not in html


def _key_row(app, client, project_id, key_id):
    html = client.get(f"/projects/{project_id}").get_data(as_text=True)
    row = re.search(r"\{\s*id: \"" + key_uuid(app, key_id) + r"\",.*?\}", html, re.S)
    assert row is not None
    return html, row.group(0)


def test_revoked_badge_names_manager_revoker(app, managed_auth_client, managed_project, second_user, make_created_key):
    key_id = make_created_key(managed_project["id"], second_user["id"], "sk_badg0000000000000000erevoker1234")
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, key_id)}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    html, row = _key_row(app, managed_auth_client, managed_project["uuid"], key_id)
    assert 'revoked_by: "Test User"' in row
    assert "${k.revoked_by ? ' by ' + escHtml(k.revoked_by) : ''}" in html


def test_revoked_badge_without_revoker_has_no_name(app, managed_auth_client, managed_project, second_user, make_created_key):
    key_id = make_created_key(managed_project["id"], second_user["id"], "sk_badg00000000000000000enobody1234",
                              revoked_at=datetime(2026, 9, 3, 8, 0))
    _, row = _key_row(app, managed_auth_client, managed_project["uuid"], key_id)
    assert "revoked_by: null" in row


def test_repeat_revoke_keeps_first_revoker(app, managed_auth_client, managed_project, test_user, second_user,
                                           make_created_key):
    key_id = make_created_key(managed_project["id"], test_user["id"], "sk_repe0000000000000000atrevoke1234",
                              revoked_at=datetime(2026, 9, 3, 8, 0), revoked_by=second_user["id"])
    before = _key_state(app, key_id)
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, key_id)}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    assert _key_state(app, key_id) == before
    assert before[:2] == (datetime(2026, 9, 3, 8, 0), second_user["id"])


def test_revoked_key_still_listed(app, managed_auth_client, managed_project, make_api_key):
    key_id, _ = make_api_key(managed_project["id"], raw_key="sk_list000000000000000000ed12345678", name="gone-key")
    managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, key_id)}/revoke")
    html = managed_auth_client.get(f"/projects/{managed_project['uuid']}").get_data(as_text=True)
    row = re.search(r"\{\s*id: \"" + key_uuid(app, key_id) + r"\",.*?\}", html, re.S)
    assert row is not None
    assert '"gone-key"' in row.group(0)
    assert re.search(r'revoked_at: "\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"', row.group(0))


@pytest.fixture
def make_created_key(app):
    """Factory: create a key on a project with a given creator and usage stats. Returns key id."""
    def _make(sid, creator_id, raw_key, revoked_at=None, revoked_by=None):
        with app.app_context():
            from lumen.extensions import db
            from lumen.models.api_key import APIKey
            from lumen.services.crypto import hash_api_key
            key = APIKey(
                entity_id=sid, created_by_entity_id=creator_id, name="rot-key",
                key_hash=hash_api_key(raw_key), key_hint=f"{raw_key[:7]}...{raw_key[-4:]}", revoked_at=revoked_at,
                revoked_by_entity_id=revoked_by, requests=9, input_tokens=300, output_tokens=120, audio_seconds=3,
                cost=Decimal("2.250000"), last_used_at=datetime(2026, 9, 2, 8, 0),
                created_at=datetime(2026, 8, 2, 7, 0),
            )
            db.session.add(key)
            db.session.commit()
            return key.id
    return _make


def _add_manager(app, sid, user_id):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_manager import EntityManager
        db.session.add(EntityManager(user_entity_id=user_id, project_entity_id=sid))
        db.session.commit()


def test_rotate_project_key_by_creator_keeps_stats(app, client, managed_auth_client, managed_project, test_user,
                                                   make_created_key, unlimited_pool):
    old, new = "sk_roto00000000000000000ld123456789", "sk_rotn00000000000000000ew123456789"
    kid = make_created_key(managed_project["id"], test_user["id"], old)
    fields = ("requests", "input_tokens", "output_tokens", "audio_seconds", "cost",
              "last_used_at", "name", "created_at", "created_by_entity_id", "entity_id", "revoked_at")

    def snapshot():
        with app.app_context():
            from lumen.extensions import db
            from lumen.models.api_key import APIKey
            k = db.session.get(APIKey, kid)
            return {f: getattr(k, f) for f in fields}, k.key_hint

    before, _ = snapshot()
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/rotate", json={"key": new})
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json() == {"id": key_uuid(app, kid), "name": "rot-key", "key": new}
    after, hint = snapshot()
    assert after == before
    assert hint == f"{new[:7]}...{new[-4:]}"

    anon = app.test_client()
    assert anon.get("/v1/usage", headers={"Authorization": f"Bearer {old}"}).status_code == HTTPStatus.UNAUTHORIZED
    usage = anon.get("/v1/usage", headers={"Authorization": f"Bearer {new}"})
    assert usage.status_code == HTTPStatus.OK
    assert usage.get_json()["requests"] == 9


def test_rotate_project_key_forbidden_for_other_manager(app, managed_auth_client, managed_project, second_user,
                                                        make_created_key):
    _add_manager(app, managed_project["id"], second_user["id"])
    kid = make_created_key(managed_project["id"], second_user["id"], "sk_othe00000000000000000rmgr1234567")
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/rotate",
                                    json={"key": "sk_othe00000000000000000rmgrnew1234"})
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_rotate_project_key_forbidden_for_owner(app, owner_auth_client, owned_project, second_user,
                                                make_created_key):
    _add_manager(app, owned_project["id"], second_user["id"])
    kid = make_created_key(owned_project["id"], second_user["id"], "sk_owne00000000000000000rrot1234567")
    resp = owner_auth_client.post(f"/projects/{owned_project['uuid']}/keys/{key_uuid(app, kid)}/rotate",
                                  json={"key": "sk_owne00000000000000000rrotnew1234"})
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_rotate_project_key_forbidden_for_legacy_null_creator(app, managed_auth_client, managed_project, make_created_key):
    kid = make_created_key(managed_project["id"], None, "sk_lega00000000000000000cyrot123456")
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/rotate",
                                    json={"key": "sk_lega00000000000000000cyrotnew123"})
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_rotate_project_key_forbidden_for_non_member_creator(app, auth_client, service_project, test_user,
                                                            make_created_key):
    """Creator but no longer a member (removal leaves keys valid): the access check, not the creator check, must refuse."""
    old = "sk_nonm00000000000000000grrot123456"
    kid = make_created_key(service_project["id"], test_user["id"], old)

    def hint():
        with app.app_context():
            from lumen.extensions import db
            from lumen.models.api_key import APIKey
            return db.session.get(APIKey, kid).key_hint

    before = hint()
    resp = auth_client.post(f"/projects/{service_project['uuid']}/keys/{key_uuid(app, kid)}/rotate",
                            json={"key": "sk_nonm00000000000000000grrotnew123"})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert hint() == before
    anon = app.test_client()
    assert anon.get("/v1/usage", headers={"Authorization": f"Bearer {old}"}).status_code == HTTPStatus.OK


def test_rotate_project_key_from_other_project_returns_404(app, managed_auth_client, managed_project, test_user,
                                                           make_created_key):
    with app.app_context():
        other_id = make_project("other-svc", initials="OS").id
    kid = make_created_key(other_id, test_user["id"], "sk_othe00000000000000000rproj123456")
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/rotate",
                                    json={"key": "sk_othe00000000000000000rprojnew123"})
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_rotate_project_key_inactive_returns_409(app, managed_auth_client, managed_project, test_user, make_created_key):
    kid = make_created_key(managed_project["id"], test_user["id"], "sk_inac00000000000000000tiverot1234",
                           revoked_at=datetime(2026, 9, 3, 8, 0))
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/rotate",
                                    json={"key": "sk_inac00000000000000000tiverotnew1"})
    assert resp.status_code == HTTPStatus.CONFLICT


def test_rotate_project_key_overdue_returns_409_and_revokes(app, managed_auth_client, managed_project, test_user,
                                                            make_created_key):
    kid = make_created_key(managed_project["id"], test_user["id"], "sk_over00000000000000000duerot12345")
    expires_at = utcnow() - timedelta(minutes=1)
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        db.session.get(APIKey, kid).expires_at = expires_at
        db.session.commit()
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/rotate",
                                    json={"key": "sk_over00000000000000000duerotnew12"})
    assert resp.status_code == HTTPStatus.CONFLICT
    with app.app_context():
        key = db.session.get(APIKey, kid)
        assert (key.revoked_at, key.revoked_by_entity_id) == (expires_at, None)


@pytest.mark.parametrize("payload", [
    {}, {"key": "bad-key-no-prefix"}, {"key": 123}, {"key": ["sk_inva00000000000000000lidrotnew12"]}, ["sk_inva00000000000000000lidrotnew12"],
])
def test_rotate_project_key_invalid_key_returns_400(app, managed_auth_client, managed_project, test_user,
                                                    make_created_key, payload):
    kid = make_created_key(managed_project["id"], test_user["id"], "sk_inva00000000000000000lidrot12345")
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/rotate", json=payload)
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_rotate_project_key_duplicate_returns_409(app, managed_auth_client, managed_project, test_user,
                                                  make_created_key):
    kid = make_created_key(managed_project["id"], test_user["id"], "sk_dupe000000000000000000rot1234567")
    make_created_key(managed_project["id"], test_user["id"], "sk_dupe00000000000000000taken123456")
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/rotate",
                                    json={"key": "sk_dupe00000000000000000taken123456"})
    assert resp.status_code == HTTPStatus.CONFLICT


def test_rotate_project_key_concurrent_duplicate_returns_409(app, managed_auth_client, managed_project, test_user,
                                                             make_created_key, monkeypatch):
    """A secret committed by another request after the duplicate check yields 409, not 500."""
    from lumen.blueprints.profile import routes as profile_routes
    from lumen.services.crypto import hash_api_key
    kid = make_created_key(managed_project["id"], test_user["id"], "sk_race00000000000000000original123")
    make_created_key(managed_project["id"], test_user["id"], "sk_race00000000000000000taken123456")
    # Skip the pre-check so the unique constraint on key_hash is what catches the duplicate.
    monkeypatch.setattr(profile_routes, "_new_key_fields",
                        lambda key, key_type="normal": ({"key_hash": hash_api_key(key), "key_hint": "sk_race...3456"}, None))

    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/rotate",
                                    json={"key": "sk_race00000000000000000taken123456"})
    assert resp.status_code == HTTPStatus.CONFLICT


def _key_rows_can_rotate(html):
    """Map key uuid -> can_rotate from the KEY_ROWS literal the project page renders."""
    return {kid: flag == "true"
            for kid, flag in re.findall(r"id: \"([0-9a-f-]{36})\",.*?can_rotate: (true|false),", html, re.S)}


def test_detail_rotate_only_on_own_active_keys(app, managed_auth_client, managed_project, test_user, second_user,
                                               make_created_key):
    _add_manager(app, managed_project["id"], second_user["id"])
    sid = managed_project["id"]
    own = make_created_key(sid, test_user["id"], "sk_ownr00000000000000000otui1234567")
    own_inactive = make_created_key(sid, test_user["id"], "sk_owni00000000000000000nactui12345",
                                    revoked_at=datetime(2026, 9, 3, 8, 0))
    other = make_created_key(sid, second_user["id"], "sk_othe00000000000000000rrotui12345")
    legacy = make_created_key(sid, None, "sk_lega00000000000000000cyrotui1234")

    html = managed_auth_client.get(f"/projects/{managed_project['uuid']}").get_data(as_text=True)
    assert _key_rows_can_rotate(html) == {key_uuid(app, own): True, key_uuid(app, own_inactive): True,
                                           key_uuid(app, other): False, key_uuid(app, legacy): False}
    # The JS only renders Rotate for active rows with can_rotate.
    assert "${rotate}<button" in html and "k.can_rotate" in html
    assert 'id="rotatedKeyModal"' in html
    assert "js/key-rotate.js" in html
    # Creator ids are not exposed to the page.
    assert "created_by_entity_id" not in html


def test_detail_admin_cannot_rotate_others_keys(app, admin_client, service_project, test_user, make_created_key):
    kid = make_created_key(service_project["id"], test_user["id"], "sk_admi00000000000000000nrotui12345")
    html = admin_client.get(f"/projects/{service_project['uuid']}").get_data(as_text=True)
    assert _key_rows_can_rotate(html) == {key_uuid(app, kid): False}


def test_rotate_project_key_requires_login(client, service_project):
    resp = client.post(f"/projects/{service_project['uuid']}/keys/{uuid.uuid4()}/rotate",
                       json={"key": "sk_nolo00000000000000000gin12345678"}, follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND


# ---------------------------------------------------------------------------
# Edit a project key's TTL
# ---------------------------------------------------------------------------

def _project_key_expiry(app, kid):
    from lumen.extensions import db
    from lumen.models.api_key import APIKey
    with app.app_context():
        key = db.session.get(APIKey, kid)
        return key.expires_at, key.revoked_at, key.revoked_by_entity_id


def _set_project_key_expiry(app, kid, expires_at):
    from lumen.extensions import db
    from lumen.models.api_key import APIKey
    with app.app_context():
        db.session.get(APIKey, kid).expires_at = expires_at
        db.session.commit()


@pytest.mark.parametrize("cap, ttl", [
    (30 * 86400, 7 * 86400),
    (30 * 86400, 30 * 86400),
    (0, 365 * 86400),
    (0, 0),  # no cap: never allowed
])
def test_edit_project_key_ttl_counts_from_now(app, managed_auth_client, managed_project, test_user,
                                              make_created_key, restore_config, cap, ttl):
    app.config["KEY_TTL"] = cap
    kid = make_created_key(managed_project["id"], test_user["id"], "sk_ttle00000000000000000dit1234567")
    _set_project_key_expiry(app, kid, utcnow() + timedelta(hours=1))
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/ttl", json={"ttl": ttl})
    assert resp.status_code == HTTPStatus.OK
    expires_at, revoked_at, _ = _project_key_expiry(app, kid)
    assert revoked_at is None
    if ttl:
        assert abs(expires_at - (utcnow() + timedelta(seconds=ttl))) < timedelta(minutes=1)
        assert resp.get_json() == {"id": key_uuid(app, kid), "name": "rot-key", "expires_at": expires_at.strftime("%Y-%m-%dT%H:%M:%SZ")}
    else:
        assert expires_at is None
        assert resp.get_json() == {"id": key_uuid(app, kid), "name": "rot-key", "expires_at": None}


@pytest.mark.parametrize("payload", [
    {"ttl": 30 * 86400 + 1},  # above the cap
    {"ttl": 0},               # never while the cap is above 0
    {"ttl": -1},
    {},
])
def test_edit_project_key_ttl_invalid_returns_400(app, managed_auth_client, managed_project, test_user,
                                                  make_created_key, restore_config, payload):
    app.config["KEY_TTL"] = 30 * 86400
    kid = make_created_key(managed_project["id"], test_user["id"], "sk_ttlb00000000000000000adt1234567")
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/ttl", json=payload)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert _project_key_expiry(app, kid)[0] is None


def test_edit_project_key_ttl_checks_cap_at_edit_time(app, managed_auth_client, managed_project, test_user,
                                                      make_created_key, restore_config):
    app.config["KEY_TTL"] = 0
    kid = make_created_key(managed_project["id"], test_user["id"], "sk_ttlc00000000000000000ap01234567")
    app.config["KEY_TTL"] = 7 * 86400
    url = f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/ttl"
    assert managed_auth_client.post(url, json={"ttl": 30 * 86400}).status_code == HTTPStatus.BAD_REQUEST
    assert managed_auth_client.post(url, json={"ttl": 0}).status_code == HTTPStatus.BAD_REQUEST
    assert _project_key_expiry(app, kid)[0] is None


def test_edit_project_key_ttl_concurrent_revoke_returns_409(app, managed_auth_client, managed_project, test_user,
                                                            make_created_key, monkeypatch):
    """A revoke that commits after the liveness check wins over the edit."""
    from lumen.blueprints.profile import routes as profile_routes
    from lumen.extensions import db
    from lumen.models.api_key import APIKey
    kid = make_created_key(managed_project["id"], test_user["id"], "sk_ttlk00000000000000000rc01234567")
    real_resolve = profile_routes.resolve_key_ttl

    def resolve_then_revoke(requested, key_type="normal"):
        db.session.execute(APIKey.__table__.update().where(APIKey.id == kid).values(revoked_at=utcnow()))
        return real_resolve(requested, key_type)

    monkeypatch.setattr(profile_routes, "resolve_key_ttl", resolve_then_revoke)
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/ttl", json={"ttl": 86400})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert _project_key_expiry(app, kid)[0] is None


def test_edit_project_key_ttl_overdue_returns_409_and_revokes(app, managed_auth_client, managed_project, test_user,
                                                              make_created_key):
    kid = make_created_key(managed_project["id"], test_user["id"], "sk_ttlo00000000000000000ver1234567")
    expires_at = utcnow() - timedelta(minutes=1)
    _set_project_key_expiry(app, kid, expires_at)
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/ttl", json={"ttl": 86400})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert _project_key_expiry(app, kid) == (expires_at, expires_at, None)


def test_edit_project_key_ttl_revoked_returns_409(app, managed_auth_client, managed_project, test_user,
                                                  make_created_key):
    kid = make_created_key(managed_project["id"], test_user["id"], "sk_ttlr00000000000000000evk1234567",
                           revoked_at=datetime(2026, 9, 3, 8, 0))
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/ttl", json={"ttl": 86400})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert _project_key_expiry(app, kid)[0] is None


def test_edit_project_key_ttl_forbidden_for_other_manager(app, managed_auth_client, managed_project, second_user,
                                                          make_created_key):
    _add_manager(app, managed_project["id"], second_user["id"])
    kid = make_created_key(managed_project["id"], second_user["id"], "sk_ttlm00000000000000000gr01234567")
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/ttl", json={"ttl": 86400})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert _project_key_expiry(app, kid)[0] is None


def test_edit_project_key_ttl_forbidden_for_owner(app, owner_auth_client, owned_project, second_user,
                                                  make_created_key):
    _add_manager(app, owned_project["id"], second_user["id"])
    kid = make_created_key(owned_project["id"], second_user["id"], "sk_ttlw00000000000000000nr01234567")
    resp = owner_auth_client.post(f"/projects/{owned_project['uuid']}/keys/{key_uuid(app, kid)}/ttl", json={"ttl": 86400})
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_edit_project_key_ttl_forbidden_for_legacy_null_creator(app, managed_auth_client, managed_project,
                                                                make_created_key):
    kid = make_created_key(managed_project["id"], None, "sk_ttll00000000000000000eg01234567")
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/ttl", json={"ttl": 86400})
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_edit_project_key_ttl_forbidden_for_non_member_creator(app, auth_client, service_project, test_user,
                                                              make_created_key):
    """Creator but no longer a member (removal leaves keys valid): the access check, not the creator check, must refuse."""
    kid = make_created_key(service_project["id"], test_user["id"], "sk_ttln00000000000000000on01234567")
    resp = auth_client.post(f"/projects/{service_project['uuid']}/keys/{key_uuid(app, kid)}/ttl", json={"ttl": 86400})
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert _project_key_expiry(app, kid) == (None, None, None)


def test_edit_project_key_ttl_from_other_project_returns_404(app, managed_auth_client, managed_project, test_user,
                                                             make_created_key):
    with app.app_context():
        other_id = make_project("other-ttl", initials="OT").id
    kid = make_created_key(other_id, test_user["id"], "sk_ttlx00000000000000000pr01234567")
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/ttl", json={"ttl": 86400})
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_edit_project_key_ttl_requires_login(client, service_project):
    resp = client.post(f"/projects/{service_project['uuid']}/keys/{uuid.uuid4()}/ttl", json={"ttl": 86400}, follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND


# ---------------------------------------------------------------------------
# Acknowledgement consent
# ---------------------------------------------------------------------------

def test_consent_forbidden_for_non_manager(auth_client, service_project, test_model, make_ack_access):
    make_ack_access(service_project["id"], test_model["id"])
    resp = auth_client.post(
        f"/projects/{service_project['uuid']}/consent/{test_model['model_name']}"
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_consent_non_ack_model_returns_400(app, managed_auth_client, managed_project, test_model):
    resp = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/consent/{test_model['model_name']}"
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_consent_blocked_model_matches_not_found(
    app, managed_auth_client, managed_project, test_model, test_user
):
    from tests.conftest import set_model_owner

    with app.app_context():
        set_model_owner(test_model["id"], test_user["id"])

    blocked = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/consent/{test_model['model_name']}"
    )
    unknown = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/consent/nonexistent-model-xyz"
    )
    assert blocked.status_code == unknown.status_code == HTTPStatus.NOT_FOUND
    assert blocked.data == unknown.data


def test_consent_ack_model_succeeds(app, managed_auth_client, managed_project, test_model, make_ack_access):
    make_ack_access(managed_project["id"], test_model["id"])
    resp = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/consent/{test_model['model_name']}"
    )
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json()["ok"] is True
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_model_consent import EntityModelConsent
        consent = db.session.execute(
            select(EntityModelConsent).filter_by(entity_id=managed_project["id"], model_config_id=test_model["id"])
        ).scalar_one_or_none()
        assert consent is not None


def test_consent_idempotent(app, managed_auth_client, managed_project, test_model, make_ack_access):
    """Consenting twice doesn't create duplicate rows."""
    make_ack_access(managed_project["id"], test_model["id"])
    managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/consent/{test_model['model_name']}"
    )
    resp = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/consent/{test_model['model_name']}"
    )
    assert resp.status_code == HTTPStatus.OK
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_model_consent import EntityModelConsent
        count = db.session.scalar(
            select(func.count()).select_from(EntityModelConsent).filter_by(
                entity_id=managed_project["id"], model_config_id=test_model["id"]
            )
        )
        assert count == 1


# ---------------------------------------------------------------------------
# Project API key end-to-end: create via route then authenticate against /v1/
# ---------------------------------------------------------------------------

def test_project_key_created_via_route_can_authenticate(
    client, managed_auth_client, managed_project, test_model, test_model_endpoint, unlimited_pool
):
    """Key created through POST /projects/<sid>/keys works for /v1/ auth."""
    # Create key via the projects route
    resp = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/keys",
        json={"name": "e2e-key", "key": "sk_e2et000000000000000est1234567890"},
    )
    assert resp.status_code == HTTPStatus.CREATED
    token = resp.get_json()["key"]

    # Use the key to list models
    resp = client.get("/v1/models", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json()["object"] == "list"


def test_project_key_lists_accessible_model(
    client, managed_auth_client, managed_project, test_model, test_model_endpoint, unlimited_pool
):
    """Project key sees models it has access to."""
    resp = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/keys",
        json={"name": "model-key", "key": "sk_mode0000000000000000lkey12345678"},
    )
    token = resp.get_json()["key"]

    resp = client.get("/v1/models", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == HTTPStatus.OK
    ids = [m["id"] for m in resp.get_json()["data"]]
    assert test_model["model_name"] in ids


def test_project_key_blocked_after_revoke(
    client, managed_auth_client, managed_project, test_model_endpoint, unlimited_pool
):
    """Key revoked via POST /projects/<sid>/keys/<kid>/revoke returns 401."""
    # Create key
    resp = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/keys",
        json={"name": "rev-key", "key": "sk_revo000000000000000kekey12345678"},
    )
    assert resp.status_code == HTTPStatus.CREATED
    data = resp.get_json()
    token, kid = data["key"], data["id"]

    # Confirm it works
    resp = client.get("/v1/models", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == HTTPStatus.OK

    # Revoke the key
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{kid}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT

    # Now it should be rejected
    resp = client.get("/v1/models", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == HTTPStatus.UNAUTHORIZED


def test_project_key_no_pool_returns_403(
    client, managed_auth_client, managed_project, test_model, test_model_endpoint
):
    """Project key with no coin pool is denied on chat completions (no EntityLimit → 403)."""
    # No pool granted — service entity has no EntityLimit

    resp = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/keys",
        json={"name": "nopool-key", "key": "sk_nopo000000000000000olkey12345678"},
    )
    token = resp.get_json()["key"]

    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": test_model["model_name"], "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_project_without_owner_rejected_by_db(app, owned_project):
    """ck_entities_project_owner: a project can never lose its owner."""
    import pytest as _pytest
    from sqlalchemy.exc import IntegrityError

    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        db.session.get(Entity, owned_project["id"]).owner_entity_id = None
        with _pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()


def test_project_transfer_to_manager_with_lower_row_id(
    app, owner_auth_client, admin_client, owned_project, test_user, second_user
):
    owner_auth_client.post(
        f"/projects/{owned_project['uuid']}/users", json={"email": second_user["email"], "role": "manager"},
    )
    # second_user has the higher row id; transfer up to second_user, then back down to test_user.
    assert test_user["id"] < second_user["id"]
    r1 = owner_auth_client.post(f"/projects/{owned_project['uuid']}/owner", json={"user_id": second_user["uuid"]})
    assert r1.status_code == HTTPStatus.OK

    r2 = admin_client.post(f"/projects/{owned_project['uuid']}/owner", json={"user_id": test_user["uuid"]})
    assert r2.status_code == HTTPStatus.OK
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        assert db.session.get(Entity, owned_project["id"]).owner_entity_id == test_user["id"]


def test_transfer_by_stale_owner_conflicts(app, owner_auth_client, owned_project, test_user, second_user):
    """Authorized as owner, but ownership moved before the update: the
    caller's request must not hand on the new owner's project."""
    from unittest.mock import patch

    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        from lumen.models.entity_manager import EntityManager
        db.session.add(EntityManager(user_entity_id=second_user["id"], project_entity_id=owned_project["id"]))
        third = Entity(entity_type="user", email="third@example.com", name="Third", initials="TH", active=True)
        db.session.add(third)
        db.session.flush()
        db.session.add(EntityManager(user_entity_id=third.id, project_entity_id=owned_project["id"]))
        # A concurrent transfer already made second_user the owner.
        db.session.get(Entity, owned_project["id"]).owner_entity_id = second_user["id"]
        db.session.commit()
        third_uuid = str(third.uuid)

    # The authorization check ran before that transfer committed.
    with patch("lumen.blueprints.projects.routes.is_project_owner", return_value=True):
        resp = owner_auth_client.post(f"/projects/{owned_project['uuid']}/owner", json={"user_id": third_uuid})
    assert resp.status_code == HTTPStatus.CONFLICT
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        assert db.session.get(Entity, owned_project["id"]).owner_entity_id == second_user["id"]


# ---------------------------------------------------------------------------
# Member roles: owner / manager / user permission matrix
# ---------------------------------------------------------------------------

def _login_as(client, entity_id):
    with client.session_transaction() as sess:
        sess["entity_uuid"] = entity_uuid(client.application, entity_id)
        sess.pop("admin_mode", None)
    return client


def _add_member(app, project_id, user_id, role):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_manager import EntityManager
        db.session.add(EntityManager(user_entity_id=user_id, project_entity_id=project_id, role=role))
        db.session.commit()


def _member_role(app, project_id, user_id):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_manager import EntityManager
        return db.session.scalar(
            select(EntityManager.role).filter_by(user_entity_id=user_id, project_entity_id=project_id)
        )


@pytest.fixture
def user_project(app, service_project, test_user):
    """service_project with test_user as a plain member (role 'user')."""
    _add_member(app, service_project["id"], test_user["id"], "user")
    return service_project


@pytest.fixture
def user_auth_client(auth_client, user_project):
    """auth_client with test_user holding the 'user' role in user_project."""
    return auth_client


def test_manager_can_add_and_remove_users(app, managed_auth_client, managed_project, second_user):
    resp = managed_auth_client.post(
        f"/projects/{managed_project['uuid']}/users", json={"email": second_user["email"]},
    )
    assert resp.status_code == HTTPStatus.CREATED
    assert resp.get_json()["role"] == "user"
    assert _member_role(app, managed_project["id"], second_user["id"]) == "user"

    resp = managed_auth_client.delete(f"/projects/{managed_project['uuid']}/users/{second_user['uuid']}")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    assert _member_role(app, managed_project["id"], second_user["id"]) is None


def test_manager_can_search_users(managed_auth_client, managed_project):
    resp = managed_auth_client.get(f"/projects/{managed_project['uuid']}/users/search?q=second")
    assert resp.status_code == HTTPStatus.OK


def test_manager_cannot_remove_manager(app, managed_auth_client, managed_project, second_user):
    _add_member(app, managed_project["id"], second_user["id"], "manager")
    resp = managed_auth_client.delete(f"/projects/{managed_project['uuid']}/users/{second_user['uuid']}")
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert _member_role(app, managed_project["id"], second_user["id"]) == "manager"


def test_add_member_invalid_role_returns_400(owner_auth_client, owned_project, second_user):
    resp = owner_auth_client.post(
        f"/projects/{owned_project['uuid']}/users", json={"email": second_user["email"], "role": "owner"},
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_admin_can_add_manager(app, admin_client, service_project, second_user):
    resp = admin_client.post(
        f"/projects/{service_project['uuid']}/users", json={"email": second_user["email"], "role": "manager"},
    )
    assert resp.status_code == HTTPStatus.CREATED
    assert _member_role(app, service_project["id"], second_user["id"]) == "manager"


def test_user_cannot_add_or_remove_members(app, user_auth_client, user_project, second_user):
    resp = user_auth_client.post(
        f"/projects/{user_project['uuid']}/users", json={"email": second_user["email"]},
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert _member_role(app, user_project["id"], second_user["id"]) is None

    _add_member(app, user_project["id"], second_user["id"], "user")
    resp = user_auth_client.delete(f"/projects/{user_project['uuid']}/users/{second_user['uuid']}")
    assert resp.status_code == HTTPStatus.FORBIDDEN

    resp = user_auth_client.get(f"/projects/{user_project['uuid']}/users/search?q=second")
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_owner_can_promote_and_demote(app, owner_auth_client, owned_project, second_user):
    _add_member(app, owned_project["id"], second_user["id"], "user")
    url = f"/projects/{owned_project['uuid']}/users/{second_user['uuid']}"

    resp = owner_auth_client.patch(url, json={"role": "manager"})
    assert resp.status_code == HTTPStatus.OK
    assert _member_role(app, owned_project["id"], second_user["id"]) == "manager"

    resp = owner_auth_client.patch(url, json={"role": "user"})
    assert resp.status_code == HTTPStatus.OK
    assert _member_role(app, owned_project["id"], second_user["id"]) == "user"


def test_admin_can_promote(app, admin_client, service_project, second_user):
    _add_member(app, service_project["id"], second_user["id"], "user")
    resp = admin_client.patch(
        f"/projects/{service_project['uuid']}/users/{second_user['uuid']}", json={"role": "manager"},
    )
    assert resp.status_code == HTTPStatus.OK
    assert _member_role(app, service_project["id"], second_user["id"]) == "manager"


def test_manager_cannot_promote_or_demote(app, managed_auth_client, managed_project, second_user, test_user):
    _add_member(app, managed_project["id"], second_user["id"], "user")
    resp = managed_auth_client.patch(
        f"/projects/{managed_project['uuid']}/users/{second_user['uuid']}", json={"role": "manager"},
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert _member_role(app, managed_project["id"], second_user["id"]) == "user"

    resp = managed_auth_client.patch(
        f"/projects/{managed_project['uuid']}/users/{test_user['uuid']}", json={"role": "user"},
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert _member_role(app, managed_project["id"], test_user["id"]) == "manager"


def test_user_cannot_promote_self(app, user_auth_client, user_project, test_user):
    resp = user_auth_client.patch(
        f"/projects/{user_project['uuid']}/users/{test_user['uuid']}", json={"role": "manager"},
    )
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert _member_role(app, user_project["id"], test_user["id"]) == "user"


def test_update_member_invalid_role_and_unknown_member(owner_auth_client, owned_project, second_user):
    url = f"/projects/{owned_project['uuid']}/users/{second_user['uuid']}"
    resp = owner_auth_client.patch(url, json={"role": "admin"})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    resp = owner_auth_client.patch(url, json={"role": "user"})
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_demoting_owner_returns_409(app, admin_client, owned_project, test_user):
    resp = admin_client.patch(
        f"/projects/{owned_project['uuid']}/users/{test_user['uuid']}", json={"role": "user"},
    )
    assert resp.status_code == HTTPStatus.CONFLICT
    assert _member_role(app, owned_project["id"], test_user["id"]) == "manager"


def test_removing_owner_returns_409_for_admin_and_manager(app, admin_client, managed_project, second_user):
    owner_url = f"/projects/{managed_project['uuid']}/users/{managed_project['owner_uuid']}"
    resp = admin_client.delete(owner_url)
    assert resp.status_code == HTTPStatus.CONFLICT

    _add_member(app, managed_project["id"], second_user["id"], "manager")
    _login_as(admin_client, second_user["id"])
    resp = admin_client.delete(owner_url)
    assert resp.status_code == HTTPStatus.CONFLICT


def test_transfer_ownership_to_user_rejected(app, owner_auth_client, owned_project, test_user, second_user):
    _add_member(app, owned_project["id"], second_user["id"], "user")
    resp = owner_auth_client.post(
        f"/projects/{owned_project['uuid']}/owner", json={"user_id": second_user["uuid"]},
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert "must already be a manager" in resp.get_json()["error"]
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        assert db.session.get(Entity, owned_project["id"]).owner_entity_id == test_user["id"]


def test_user_can_have_only_one_active_key(app, user_auth_client, user_project):
    url = f"/projects/{user_project['uuid']}/keys"
    first = user_auth_client.post(url, json={"name": "one", "key": "sk_user0000000000000000key_one_1234"})
    assert first.status_code == HTTPStatus.CREATED

    second = user_auth_client.post(url, json={"name": "two", "key": "sk_user0000000000000000key_two_1234"})
    assert second.status_code == HTTPStatus.CONFLICT
    assert second.get_json()["error"] == "Users can have only one API key"

    resp = user_auth_client.post(f"{url}/{first.get_json()['id']}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    with app.app_context():
        assert key_by_public_id(first.get_json()["id"]).revoked_at is not None

    third = user_auth_client.post(url, json={"name": "three", "key": "sk_user00000000000000key_three_1234"})
    assert third.status_code == HTTPStatus.CREATED


def test_user_key_limit_ignores_inactive_and_other_members_keys(app, user_auth_client, user_project, test_user):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        db.session.add_all([
            APIKey(entity_id=user_project["id"], created_by_entity_id=test_user["id"],
                   name="old", key_hash="a" * 64, revoked_at=datetime(2026, 9, 3, 8, 0)),
            APIKey(entity_id=user_project["id"], created_by_entity_id=user_project["owner_id"],
                   name="owner", key_hash="b" * 64),
        ])
        db.session.commit()
    resp = user_auth_client.post(
        f"/projects/{user_project['uuid']}/keys", json={"name": "mine", "key": "sk_user000000000000000key_mine_1234"},
    )
    assert resp.status_code == HTTPStatus.CREATED


def test_user_key_limit_ignores_key_revoked_by_expirer(app, user_auth_client, user_project):
    url = f"/projects/{user_project['uuid']}/keys"
    first = user_auth_client.post(url, json={"name": "one", "key": "sk_user0000000000000000expd_one_1234"})
    assert first.status_code == HTTPStatus.CREATED
    with app.app_context():
        from lumen.extensions import db
        from lumen.services.key_expiry import expire_keys
        key_by_public_id(first.get_json()["id"]).expires_at = utcnow() - timedelta(minutes=1)
        db.session.commit()
        # Overdue but not yet expired by the job: it still counts.
        assert user_auth_client.post(
            url, json={"name": "two", "key": "sk_user0000000000000000expd_two_1234"},
        ).status_code == HTTPStatus.CONFLICT
        assert expire_keys() == 1

    third = user_auth_client.post(url, json={"name": "three", "key": "sk_user000000000000000expd_three_1234"})
    assert third.status_code == HTTPStatus.CREATED


def test_manager_can_create_many_keys(managed_auth_client, managed_project):
    url = f"/projects/{managed_project['uuid']}/keys"
    resp = managed_auth_client.post(url, json={"key": "sk_mgrk00000000000000000ey_one_1234"})
    assert resp.status_code == HTTPStatus.CREATED
    resp = managed_auth_client.post(url, json={"key": "sk_mgrk00000000000000000ey_two_1234"})
    assert resp.status_code == HTTPStatus.CREATED


def test_user_revoking_another_members_key_returns_404(app, user_auth_client, user_project, make_api_key):
    kid, _ = make_api_key(user_project["id"], raw_key="sk_owne00000000000000000rkey_abcdef", name="owner-key")
    resp = user_auth_client.post(f"/projects/{user_project['uuid']}/keys/{key_uuid(app, kid)}/revoke")
    assert resp.status_code == HTTPStatus.NOT_FOUND
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        assert db.session.get(APIKey, kid) is not None


def test_manager_can_revoke_any_key(app, managed_auth_client, managed_project, make_api_key):
    kid, _ = make_api_key(managed_project["id"], raw_key="sk_owne00000000000000000rkey_abcdef", name="owner-key")
    resp = managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT


def test_old_delete_key_url_returns_405(app, managed_auth_client, managed_project, make_api_key):
    kid, _ = make_api_key(managed_project["id"], raw_key="sk_oldd0000000000000000elete_abcdef", name="old-url-key")
    resp = managed_auth_client.delete(f"/projects/{managed_project['uuid']}/keys/{key_uuid(app, kid)}")
    assert resp.status_code == HTTPStatus.METHOD_NOT_ALLOWED
    assert _key_state(app, kid)[0] is None


def test_old_delete_key_url_requires_login(client):
    resp = client.delete(f"/projects/{uuid.uuid4()}/keys/{uuid.uuid4()}", follow_redirects=False)
    assert resp.status_code == HTTPStatus.FOUND


def _keys_on_page(client, project_id):
    return client.get(f"/projects/{project_id}").get_data(as_text=True)


def test_user_detail_shows_only_own_keys(app, user_auth_client, user_project, make_api_key):
    make_api_key(user_project["id"], raw_key="sk_othe0000000000000000000rkey_zq9x", name="someone-elses-key")
    user_auth_client.post(
        f"/projects/{user_project['uuid']}/keys", json={"name": "my-own-key", "key": "sk_mine00000000000000000000key_m7w3"},
    )
    page = _keys_on_page(user_auth_client, user_project["uuid"])
    assert "my-own-key" in page
    assert "sk_mine...m7w3" in page
    assert "someone-elses-key" not in page
    assert "zq9x" not in page


def test_manager_and_owner_detail_show_all_keys(app, client, user_project, test_user, second_user, make_api_key):
    make_api_key(user_project["id"], raw_key="sk_othe0000000000000000000rkey_zq9x", name="someone-elses-key")
    _login_as(client, test_user["id"])
    client.post(f"/projects/{user_project['uuid']}/keys", json={"name": "my-own-key", "key": "sk_mine00000000000000000000key_m7w3"})

    _add_member(app, user_project["id"], second_user["id"], "manager")
    for viewer in (second_user["id"], user_project["owner_id"]):
        page = _keys_on_page(_login_as(client, viewer), user_project["uuid"])
        assert "my-own-key" in page
        assert "someone-elses-key" in page


def test_user_can_view_project_but_not_acknowledge_models(
    app, user_auth_client, user_project, test_model, make_ack_access,
):
    resp = user_auth_client.get(f"/projects/{user_project['uuid']}")
    assert resp.status_code == HTTPStatus.OK
    make_ack_access(user_project["id"], test_model["id"])
    resp = user_auth_client.post(f"/projects/{user_project['uuid']}/consent/{test_model['model_name']}")
    assert resp.status_code == HTTPStatus.FORBIDDEN
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_model_consent import EntityModelConsent
        assert db.session.execute(
            select(EntityModelConsent).filter_by(entity_id=user_project["id"])
        ).scalar_one_or_none() is None


@pytest.mark.parametrize("caller", ["manager", "owner", "admin"])
def test_manager_owner_and_admin_can_acknowledge_models(
    app, client, user_project, second_user, admin_user, test_model, make_ack_access, caller,
):
    _add_member(app, user_project["id"], second_user["id"], "manager")
    caller_id = {"manager": second_user["id"], "owner": user_project["owner_id"], "admin": admin_user["id"]}[caller]
    _login_as(client, caller_id)
    if caller == "admin":
        with client.session_transaction() as sess:
            sess["admin_mode"] = True
    make_ack_access(user_project["id"], test_model["id"])
    resp = client.post(f"/projects/{user_project['uuid']}/consent/{test_model['model_name']}")
    assert resp.status_code == HTTPStatus.OK


def test_user_cannot_edit_or_toggle_project(user_auth_client, user_project):
    resp = user_auth_client.post(f"/projects/{user_project['uuid']}/toggle")
    assert resp.status_code == HTTPStatus.FORBIDDEN
    resp = user_auth_client.patch(f"/projects/{user_project['uuid']}", json={"name": "renamed"})
    assert resp.status_code == HTTPStatus.FORBIDDEN


@pytest.mark.parametrize("role", ["", None, 0, "owner"])
def test_add_member_explicit_invalid_role_returns_400(app, admin_client, service_project, second_user, role):
    resp = admin_client.post(
        f"/projects/{service_project['uuid']}/users", json={"email": second_user["email"], "role": role},
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert _member_role(app, service_project["id"], second_user["id"]) is None


def test_demoting_manager_with_several_active_keys_returns_409(app, owner_auth_client, owned_project, second_user):
    _add_member(app, owned_project["id"], second_user["id"], "manager")
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        db.session.add_all([
            APIKey(entity_id=owned_project["id"], created_by_entity_id=second_user["id"],
                   name=f"k{i}", key_hash=str(i) * 64)
            for i in (1, 2)
        ])
        db.session.commit()
    url = f"/projects/{owned_project['uuid']}/users/{second_user['uuid']}"
    resp = owner_auth_client.patch(url, json={"role": "user"})
    assert resp.status_code == HTTPStatus.CONFLICT
    assert "2 active API keys" in resp.get_json()["error"]
    assert "revoke the extra keys first" in resp.get_json()["error"]
    assert _member_role(app, owned_project["id"], second_user["id"]) == "manager"


def test_demoting_manager_with_one_active_key_succeeds(app, owner_auth_client, owned_project, second_user):
    _add_member(app, owned_project["id"], second_user["id"], "manager")
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        db.session.add_all([
            APIKey(entity_id=owned_project["id"], created_by_entity_id=second_user["id"],
                   name="live", key_hash="1" * 64),
            APIKey(entity_id=owned_project["id"], created_by_entity_id=second_user["id"],
                   name="old", key_hash="2" * 64, revoked_at=datetime(2026, 9, 3, 8, 0)),
        ])
        db.session.commit()
    resp = owner_auth_client.patch(
        f"/projects/{owned_project['uuid']}/users/{second_user['uuid']}", json={"role": "user"},
    )
    assert resp.status_code == HTTPStatus.OK
    assert _member_role(app, owned_project["id"], second_user["id"]) == "user"


def test_create_key_refused_when_membership_removed_before_lock(app, user_auth_client, user_project, test_user):
    """A removal that commits before the membership lock is taken must not mint a key.

    The listener deletes the caller's membership row just before the route's
    locked SELECT on entity_managers runs, as a concurrent removal would.
    """
    from sqlalchemy import delete, event
    from sqlalchemy.orm import Session

    from lumen.models.entity_manager import EntityManager

    removed = []

    def remove_before_lock(state):
        stmt = state.statement
        if (not removed and state.is_select and stmt._for_update_arg is not None
                and EntityManager.__table__ in stmt.get_final_froms()):
            removed.append(True)
            state.session.connection().execute(delete(EntityManager.__table__).where(
                EntityManager.user_entity_id == test_user["id"],
                EntityManager.project_entity_id == user_project["id"],
            ))

    event.listen(Session, "do_orm_execute", remove_before_lock)
    try:
        resp = user_auth_client.post(
            f"/projects/{user_project['uuid']}/keys", json={"name": "late", "key": "sk_remo00000000000000000vedkey_1234"},
        )
    finally:
        event.remove(Session, "do_orm_execute", remove_before_lock)

    assert removed, "the route never took the membership lock"
    assert resp.status_code == HTTPStatus.FORBIDDEN
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        assert db.session.scalar(
            select(func.count(APIKey.id)).where(APIKey.entity_id == user_project["id"])
        ) == 0


def test_user_sees_only_managers_owner_and_self(app, client, user_project, test_user, second_user, admin_user):
    """U1 (test_user) and U2 are users; second_user is a manager. U1 sees the
    owner, the manager and themselves but never U2; everyone else sees U2."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        hidden = Entity(entity_type="user", email="hidden-u2@example.com", name="Hidden Member U2",
                        initials="HU", active=True)
        db.session.add(hidden)
        db.session.commit()
        hidden_id = hidden.id
        owner = db.session.get(Entity, user_project["owner_id"])
        owner_name, owner_email = owner.name, owner.email
    _add_member(app, user_project["id"], hidden_id, "user")
    _add_member(app, user_project["id"], second_user["id"], "manager")
    url = f"/projects/{user_project['uuid']}"

    page = _login_as(client, test_user["id"]).get(url).get_data(as_text=True)
    assert "testuser@example.com" in page
    assert owner_name in page and owner_email in page
    assert second_user["name"] in page and second_user["email"] in page
    assert "Hidden Member U2" not in page
    assert "hidden-u2@example.com" not in page

    for viewer in (second_user["id"], user_project["owner_id"], admin_user["id"]):
        _login_as(client, viewer)
        if viewer == admin_user["id"]:
            with client.session_transaction() as sess:
                sess["admin_mode"] = True
        page = client.get(url).get_data(as_text=True)
        assert "Hidden Member U2" in page
        assert "hidden-u2@example.com" in page


# ---------------------------------------------------------------------------
# Members tab: each role sees only the actions it may take
# ---------------------------------------------------------------------------

def _members_page(client, project_id):
    from bs4 import BeautifulSoup
    return BeautifulSoup(client.get(f"/projects/{project_id}").data, "html.parser")


def _action_labels(soup):
    return {b.get("aria-label") for b in soup.select("#pane-members tbody button") if not b.has_attr("disabled")}


@pytest.fixture
def mixed_members(app, service_project, second_user):
    """service_project with second_user as manager and a third user as plain user."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        third = Entity(entity_type="user", email="third@example.com", name="Third User",
                       initials="TU", active=True)
        db.session.add(third)
        db.session.commit()
        third_id = third.id
    _add_member(app, service_project["id"], second_user["id"], "manager")
    _add_member(app, service_project["id"], third_id, "user")
    return service_project


def test_members_tab_owner_sees_all_actions(client, mixed_members):
    soup = _members_page(_login_as(client, mixed_members["owner_id"]), mixed_members["uuid"])
    assert soup.find(id="tab-members").get_text(strip=True) == "Members"
    assert soup.find("button", attrs={"data-bs-target": "#addMemberModal"}).get_text(strip=True) == "+ Add User"
    assert soup.find(id="changeOwnerModal") is None
    assert [o["value"] for o in soup.select("#add-member-role option")] == ["user", "manager"]
    assert _action_labels(soup) == {
        "Make Second User owner", "Demote Second User to user", "Remove Second User",
        "Promote Third User to manager", "Remove Third User",
    }
    owner_remove = soup.find("button", attrs={"aria-label": "Cannot remove yourself as owner"})
    assert owner_remove.has_attr("disabled")
    assert soup.find(id=owner_remove["aria-describedby"]).get_text(strip=True) == "Make another manager owner first"


def test_members_tab_admin_sees_owner_actions(admin_client, mixed_members):
    soup = _members_page(admin_client, mixed_members["uuid"])
    assert [o["value"] for o in soup.select("#add-member-role option")] == ["user", "manager"]
    assert soup.find(id="changeOwnerModal") is None
    labels = _action_labels(soup)
    assert "Demote Second User to user" in labels
    assert {lbl for lbl in labels if lbl.startswith("Make ")} == {"Make Second User owner"}


def test_members_tab_manager_can_only_add_and_remove_users(client, mixed_members, second_user):
    soup = _members_page(_login_as(client, second_user["id"]), mixed_members["uuid"])
    assert soup.find("button", attrs={"data-bs-target": "#addMemberModal"})
    assert soup.find(id="changeOwnerModal") is None
    assert soup.find(id="editProjectModal") is None
    assert [o["value"] for o in soup.select("#add-member-role option")] == ["user"]
    assert _action_labels(soup) == {"Remove Third User"}


def test_members_tab_user_sees_no_member_actions(app, client, mixed_members):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        third_id = db.session.scalar(select(Entity.id).filter_by(email="third@example.com"))
    soup = _members_page(_login_as(client, third_id), mixed_members["uuid"])
    assert soup.find("button", attrs={"data-bs-target": "#addMemberModal"}) is None
    assert soup.find(id="addMemberModal") is None
    assert soup.find(id="add-member-role") is None
    assert soup.select("#pane-members tbody button") == []
    assert soup.find(id="changeOwnerModal") is None
    roles = [td.get_text(strip=True) for td in soup.select("#pane-members tbody tr td:nth-of-type(3)")]
    assert sorted(roles) == ["Manager", "Owner", "User"]


def test_new_key_button_disabled_once_user_has_a_key(user_auth_client, user_project):
    def new_key_button():
        soup = _members_page(user_auth_client, user_project["uuid"])
        return soup, soup.find("button", string=lambda t: t and "New API Key" in t)

    soup, btn = new_key_button()
    assert not btn.has_attr("disabled")
    assert soup.find(id="key-limit-note") is None

    resp = user_auth_client.post(f"/projects/{user_project['uuid']}/keys", json={"name": "k", "key": "sk_only00000000000000000000key_0001"})
    soup, btn = new_key_button()
    assert btn.has_attr("disabled")
    assert "only one active key; revoke it to create a new one" in soup.find(id=btn["aria-describedby"]).get_text()

    user_auth_client.post(f"/projects/{user_project['uuid']}/keys/{resp.get_json()['id']}/revoke")
    _, btn = new_key_button()
    assert not btn.has_attr("disabled")


def test_new_key_button_stays_enabled_for_managers(app, managed_auth_client, managed_project):
    managed_auth_client.post(f"/projects/{managed_project['uuid']}/keys", json={"name": "k", "key": "sk_mgrk000000000000000000000ey_0001"})
    soup = _members_page(managed_auth_client, managed_project["uuid"])
    assert not soup.find("button", string=lambda t: t and "New API Key" in t).has_attr("disabled")


def _member_names(soup):
    return [td.get_text(strip=True) for td in soup.select("#pane-members tbody tr td:nth-of-type(1)")]


def test_members_listed_owner_then_managers_then_users(app, client):
    """Role order wins over name order; names sort A-Z within each role."""
    from lumen.extensions import db
    from lumen.models.entity import Entity
    with app.app_context():
        ids = {}
        for name in ("Zed Owner", "Yan Manager", "Bob Manager", "Amy User", "Carl User"):
            e = Entity(entity_type="user", email=f"{name.split()[0].lower()}@example.com", name=name,
                       initials="XX", active=True)
            db.session.add(e)
            db.session.flush()
            ids[name] = e.id
        db.session.commit()
        yan_uuid = str(db.session.get(Entity, ids["Yan Manager"]).uuid)
        project = make_project("ordered", owner_id=ids["Zed Owner"])
        sid, sid_uuid = project.id, str(project.uuid)
    for name, role in (("Yan Manager", "manager"), ("Bob Manager", "manager"),
                       ("Carl User", "user"), ("Amy User", "user")):
        _add_member(app, sid, ids[name], role)

    _login_as(client, ids["Zed Owner"])
    assert _member_names(_members_page(client, sid_uuid)) == [
        "Zed Owner", "Bob Manager", "Yan Manager", "Amy User", "Carl User",
    ]

    assert client.post(f"/projects/{sid_uuid}/owner", json={"user_id": yan_uuid}).status_code == HTTPStatus.OK
    assert _member_names(_members_page(client, sid_uuid)) == [
        "Yan Manager", "Bob Manager", "Zed Owner", "Amy User", "Carl User",
    ]


def test_make_owner_only_on_manager_rows_for_owner_and_admin(app, client, admin_client, mixed_members, second_user):
    def make_owner_labels(soup):
        return {b["aria-label"] for b in soup.select("#pane-members tbody button") if b.get_text(strip=True) == "Make Owner"}

    expected = {"Make Second User owner"}
    assert make_owner_labels(_members_page(admin_client, mixed_members["uuid"])) == expected
    assert make_owner_labels(_members_page(_login_as(client, mixed_members["owner_id"]), mixed_members["uuid"])) == expected
    assert make_owner_labels(_members_page(_login_as(client, second_user["id"]), mixed_members["uuid"])) == set()
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        third_id = db.session.scalar(select(Entity.id).filter_by(email="third@example.com"))
    assert make_owner_labels(_members_page(_login_as(client, third_id), mixed_members["uuid"])) == set()


def test_user_key_table_hides_created_by(app, client, user_project, test_user, second_user):
    _login_as(client, test_user["id"])
    client.post(f"/projects/{user_project['uuid']}/keys", json={"name": "mine", "key": "sk_mine00000000000000000000key_h1d3"})
    soup = _members_page(client, user_project["uuid"])
    headers = [th.get_text(" ", strip=True) for th in soup.select("#key-table thead th")]
    assert not any(h.startswith("Created By") for h in headers)
    search = soup.find(id="key-search")
    assert "creator" not in search["placeholder"] and "creator" not in search["aria-label"]
    assert "Test User" not in soup.find("script", string=lambda t: t and "KEY_ROWS" in t).string

    _add_member(app, user_project["id"], second_user["id"], "manager")
    soup = _members_page(_login_as(client, second_user["id"]), user_project["uuid"])
    headers = [th.get_text(" ", strip=True) for th in soup.select("#key-table thead th")]
    assert any(h.startswith("Created By") for h in headers)
    assert "creator" in soup.find(id="key-search")["placeholder"]


def test_user_models_tab_has_no_ack_button(client, user_project, test_user, second_user, app):
    _add_member(app, user_project["id"], second_user["id"], "manager")
    page = _login_as(client, test_user["id"]).get(f"/projects/{user_project['uuid']}").get_data(as_text=True)
    assert "ack-btn" not in page
    assert "Needs consent: ask a project manager" in page
    assert 'id="ackModal"' not in page

    page = _login_as(client, second_user["id"]).get(f"/projects/{user_project['uuid']}").get_data(as_text=True)
    assert "ack-btn" in page
    assert 'id="ackModal"' in page


def test_user_sees_self_owner_and_managers_only(app, client, mixed_members, second_user):
    """Plain users do not see the other users; the Members stat matches the rows shown."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        other = Entity(entity_type="user", email="other@example.com", name="Other User",
                       initials="OU", active=True)
        db.session.add(other)
        db.session.commit()
        other_id = other.id
        third_id = db.session.scalar(select(Entity.id).filter_by(email="third@example.com"))
    _add_member(app, mixed_members["id"], other_id, "user")

    soup = _members_page(_login_as(client, third_id), mixed_members["uuid"])
    assert _member_names(soup) == ["Owner of test-svc", "Second User", "Third User"]
    stat = soup.find("div", string="Members").find_next_sibling("div").get_text(strip=True)
    assert int(stat) == len(_member_names(soup))

    soup = _members_page(_login_as(client, second_user["id"]), mixed_members["uuid"])
    assert _member_names(soup) == ["Owner of test-svc", "Second User", "Other User", "Third User"]
    assert soup.find("div", string="Members").find_next_sibling("div").get_text(strip=True) == "4"


def _owner_row(soup):
    return next(tr for tr in soup.select("#pane-members tbody tr")
                if tr.select("td")[2].get_text(strip=True) == "Owner")


def test_owner_row_remove_cell_per_role(client, admin_client, mixed_members, second_user):
    sid = mixed_members["uuid"]
    # admin_client and client are the same test client, so check the admin view first.
    for login, label in (
        (lambda: admin_client, "Cannot remove owner Owner of test-svc"),
        (lambda: _login_as(client, mixed_members["owner_id"]), "Cannot remove yourself as owner"),
    ):
        viewer = login()
        page = viewer.get(f"/projects/{sid}").get_data(as_text=True)
        assert "Transfer ownership first" not in page
        soup = _members_page(viewer, sid)
        btn = _owner_row(soup).find("button")
        assert btn.has_attr("disabled") and btn["aria-label"] == label
        assert soup.find(id=btn["aria-describedby"]).get_text(strip=True) == "Make another manager owner first"

    manager = _login_as(client, second_user["id"])
    page = manager.get(f"/projects/{sid}").get_data(as_text=True)
    assert "Transfer ownership first" not in page
    assert "Make another manager owner first" not in page
    soup = _members_page(manager, sid)
    assert _owner_row(soup).find("button") is None


# ---------------------------------------------------------------------------
# Admins must join a project to create keys; other admin key actions unchanged
# ---------------------------------------------------------------------------

def test_non_member_admin_can_revoke_project_key(app, admin_client, service_project, test_user, admin_user,
                                                 make_created_key):
    kid = make_created_key(service_project["id"], test_user["id"], "sk_adrv00000000000000000oke1234567")
    resp = admin_client.post(f"/projects/{service_project['uuid']}/keys/{key_uuid(app, kid)}/revoke")
    assert resp.status_code == HTTPStatus.NO_CONTENT
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.api_key import APIKey
        key = db.session.get(APIKey, kid)
        assert key.revoked_at is not None
        assert key.revoked_by_entity_id == admin_user["id"]


@pytest.mark.parametrize("member", [False, True], ids=["non-member", "member"])
def test_admin_cannot_rotate_or_edit_ttl_of_others_key(app, admin_client, service_project, test_user, admin_user,
                                                       make_created_key, member):
    """Rotation and the TTL edit stay creator-only, whether or not the admin joined."""
    if member:
        _add_manager(app, service_project["id"], admin_user["id"])
    kid = make_created_key(service_project["id"], test_user["id"], "sk_adrt00000000000000000ttl1234567")
    base = f"/projects/{service_project['uuid']}/keys/{key_uuid(app, kid)}"
    assert admin_client.post(f"{base}/rotate", json={"key": "sk_adrt00000000000000000ttlnew12345"}).status_code \
        == HTTPStatus.FORBIDDEN
    assert admin_client.post(f"{base}/ttl", json={"ttl": 86400}).status_code == HTTPStatus.FORBIDDEN


def _new_key_button(soup):
    return soup.find("button", string=lambda t: t and "New API Key" in t)


def test_detail_non_member_admin_sees_join_note_instead_of_key_form(admin_client, service_project):
    soup = _members_page(admin_client, service_project["uuid"])
    assert _new_key_button(soup) is None
    assert soup.find(id="apiKeyModal") is None
    assert soup.find(id="save-key-btn") is None
    assert soup.find(id="key-limit-note") is None
    assert "Join this project to create a key" in soup.find(id="key-join-note").get_text()
    # The rest of the keys tab is still there, so the admin can revoke keys.
    assert soup.find(id="key-table") is not None


def test_detail_member_admin_sees_key_form(app, admin_client, service_project, admin_user):
    _add_manager(app, service_project["id"], admin_user["id"])
    soup = _members_page(admin_client, service_project["uuid"])
    btn = _new_key_button(soup)
    assert btn is not None and not btn.has_attr("disabled")
    assert soup.find(id="apiKeyModal") is not None
    assert soup.find(id="key-join-note") is None


def test_detail_members_see_key_form_without_join_note(managed_auth_client, managed_project):
    soup = _members_page(managed_auth_client, managed_project["uuid"])
    assert _new_key_button(soup) is not None
    assert soup.find(id="apiKeyModal") is not None
    assert soup.find(id="key-join-note") is None


def test_detail_admin_joined_as_user_sees_key_limit(app, admin_client, service_project, test_user, admin_user,
                                                    make_created_key):
    """Only the admin's own active key counts toward their 'user'-role limit."""
    _add_member(app, service_project["id"], admin_user["id"], "user")
    make_created_key(service_project["id"], test_user["id"], "sk_adlm00000000000000000ther1234567")
    assert not _new_key_button(_members_page(admin_client, service_project["uuid"])).has_attr("disabled")

    admin_client.post(f"/projects/{service_project['uuid']}/keys",
                      json={"name": "mine", "key": "sk_adlm00000000000000000mine1234567"})
    soup = _members_page(admin_client, service_project["uuid"])
    assert _new_key_button(soup).has_attr("disabled")
    assert soup.find(id="key-limit-note") is not None
