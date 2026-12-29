"""The org-wide user-growth endpoints on real PostgreSQL (#897).

``/api/usage/users/new`` and ``/api/usage/users/cumulative`` return ``[]`` on
SQLite before their query, so only PostgreSQL shows that an admin in admin mode
still gets the counts and that everyone else is refused before the query runs.

The seeded users are created in 2001, long before anything else in this
module's private database, so their monthly buckets hold only them.
"""
from datetime import datetime
from http import HTTPStatus

import pytest
from sqlalchemy import func, select

from lumen.extensions import db
from lumen.models.entity import Entity
from tests.conftest import entity_uuid

from .conftest import pg_app as make_pg_app

pytestmark = pytest.mark.postgres

JSON = {"Accept": "application/json"}
PATHS = ["/api/usage/users/new", "/api/usage/users/cumulative"]
# Sign-ups per month in 2001: two in January, none in February, three in March.
SEED = [datetime(2001, 1, 3, 12), datetime(2001, 1, 28, 23, 59),
        datetime(2001, 3, 1), datetime(2001, 3, 15, 6), datetime(2001, 3, 31, 23)]


@pytest.fixture(scope="module")
def pg_app(pg_migrated_isolated):
    with make_pg_app(pg_migrated_isolated[0]) as application:
        application.config["TESTING"] = True
        application.config["WTF_CSRF_ENABLED"] = False
        with application.app_context():
            assert db.engine.dialect.name == "postgresql", "the test app is not on PostgreSQL"
            for i, created in enumerate(SEED):
                db.session.add(Entity(entity_type="user", email=f"growth{i}@example.com", name=f"Growth {i}",
                                      initials="GR", active=True, created_at=created))
            for email in ("admin@example.com", "plain@example.com"):
                db.session.add(Entity(entity_type="user", email=email, name=email, initials="US", active=True))
            db.session.commit()
        yield application


def _client(app, email, admin_mode=False):
    with app.app_context():
        eid = db.session.execute(select(Entity.id).where(Entity.email == email)).scalar_one()
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["entity_uuid"] = entity_uuid(app, eid)
        sess["admin_mode"] = admin_mode
    return client


def _by_day(rows):
    return {row["period"][:10]: row["count"] for row in rows}


def test_admin_gets_new_users_per_month(pg_app):
    resp = _client(pg_app, "admin@example.com", admin_mode=True).get("/api/usage/users/new?period=all", headers=JSON)
    assert resp.status_code == HTTPStatus.OK
    by_day = _by_day(resp.get_json())
    assert {day: n for day, n in by_day.items() if day.startswith("2001")} == {"2001-01-01": 2, "2001-03-01": 3}


def test_admin_gets_cumulative_users_per_month(pg_app):
    resp = _client(pg_app, "admin@example.com", admin_mode=True).get(
        "/api/usage/users/cumulative?period=all", headers=JSON)
    assert resp.status_code == HTTPStatus.OK
    by_day = _by_day(resp.get_json())
    assert {day: n for day, n in by_day.items() if day.startswith("2001")} == {"2001-01-01": 2, "2001-03-01": 5}
    with pg_app.app_context():
        total = db.session.execute(select(func.count()).where(Entity.entity_type == "user")).scalar_one()
    assert list(by_day.values())[-1] == total


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("email, admin_mode", [("plain@example.com", False), ("plain@example.com", True),
                                               ("admin@example.com", False)])
def test_user_growth_is_forbidden_unless_admin_mode(pg_app, path, email, admin_mode):
    resp = _client(pg_app, email, admin_mode=admin_mode).get(f"{path}?period=all", headers=JSON)
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert resp.get_json() == {"error": "Forbidden"}
