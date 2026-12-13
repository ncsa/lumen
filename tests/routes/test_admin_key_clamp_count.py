"""GET /admin/api/config/key-clamp-count: keys a lowered api.keys maximum would shorten."""
from datetime import timedelta
from http import HTTPStatus

import pytest

from lumen.extensions import db
from lumen.models.api_key import KEY_TYPE_ADMIN, KEY_TYPE_MONITORING, KEY_TYPE_NORMAL, APIKey
from lumen.services import key_expiry
from lumen.timeutils import utcnow

URL = "/admin/api/config/key-clamp-count"
DAY = 86400


@pytest.fixture
def keys(app, admin_user):
    """Per type: a Never key, a 60-day key, a 3-day key and a revoked Never key."""
    now = utcnow()
    with app.app_context():
        for key_type in (KEY_TYPE_NORMAL, KEY_TYPE_ADMIN, KEY_TYPE_MONITORING):
            for name, expires_at, revoked_at in [
                ("never", None, None),
                ("60d", now + timedelta(days=60), None),
                ("3d", now + timedelta(days=3), None),
                ("revoked", None, now),
            ]:
                key_name = f"{key_type}-{name}"
                db.session.add(APIKey(entity_id=admin_user["id"], name=key_name, key_hash=key_name.ljust(64, "0"),
                                      key_type=key_type, expires_at=expires_at, revoked_at=revoked_at))
        db.session.commit()


def test_counts_each_given_setting(admin_client, keys):
    resp = admin_client.get(URL, query_string={"max_ttl": "30d", "max_admin_ttl": "1d", "max_monitor_ttl": "8w"})
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json() == {"max_ttl": 2, "max_admin_ttl": 3, "max_monitor_ttl": 2}


def test_counts_only_the_settings_asked_for(admin_client, keys):
    resp = admin_client.get(URL, query_string={"max_monitor_ttl": "1d"})
    assert resp.get_json() == {"max_monitor_ttl": 3}
    assert admin_client.get(URL).get_json() == {}


@pytest.mark.parametrize("args, expected", [
    ({"max_ttl": "0"}, {"max_ttl": 0}),
    ({"max_ttl": ""}, {"max_ttl": 0}),                   # blank = unset = no limit
    ({"max_monitor_ttl": " "}, {"max_monitor_ttl": 0}),
    ({"max_admin_ttl": ""}, {"max_admin_ttl": 2}),       # blank = unset = 7d: Never and 60d
    ({"max_admin_ttl": "0"}, {"max_admin_ttl": 0}),
])
def test_zero_and_blank(admin_client, keys, args, expected):
    assert admin_client.get(URL, query_string=args).get_json() == expected


def test_matches_what_the_clamp_shortens(app, admin_client, keys, restore_config):
    counts = admin_client.get(URL, query_string={"max_ttl": "30d", "max_admin_ttl": "1d"}).get_json()
    app.config.update(KEY_TTL=30 * DAY, KEY_MAX_ADMIN_TTL=DAY, KEY_MAX_MONITOR_TTL=0)
    with app.app_context():
        assert key_expiry.clamp_key_expiry() == {KEY_TYPE_NORMAL: counts["max_ttl"],
                                                 KEY_TYPE_ADMIN: counts["max_admin_ttl"]}


@pytest.mark.parametrize("value", ["abc", "30", "-1d", "1m", "999999999w"])
def test_invalid_value_is_400(admin_client, value):
    resp = admin_client.get(URL, query_string={"max_admin_ttl": value})
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert "api.keys.max_admin_ttl" in resp.get_json()["error"]


def test_requires_admin(auth_client):
    resp = auth_client.get(URL, query_string={"max_ttl": "30d"}, headers={"Accept": "application/json"})
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_forbidden_when_editor_disabled(app, admin_client, restore_config):
    app.config["CONFIG_EDITOR"] = False
    resp = admin_client.get(URL, query_string={"max_ttl": "30d"})
    assert resp.status_code == HTTPStatus.FORBIDDEN
