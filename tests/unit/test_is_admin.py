"""Truth table for is_admin: effective admin needs eligibility AND admin mode."""

from types import SimpleNamespace

import pytest
from flask import session

from lumen.decorators import is_admin

_UNSET = object()


@pytest.mark.parametrize(
    ("eligible", "admin_mode", "expected"),
    [
        (True, True, True),
        (True, False, False),
        (True, _UNSET, False),
        (False, True, False),
        (False, False, False),
    ],
    ids=[
        "eligible-on",
        "eligible-off",
        "eligible-missing",
        "not-eligible-on",
        "not-eligible-off",
    ],
)
def test_is_admin_truth_table(app, eligible, admin_mode, expected):
    admin_email = app.config["YAML_DATA"]["admins"][0]
    email = admin_email if eligible else "user@example.com"
    assert (email in app.config["YAML_DATA"]["admins"]) is eligible
    with app.test_request_context("/"):
        if admin_mode is not _UNSET:
            session["admin_mode"] = admin_mode
        assert is_admin(SimpleNamespace(email=email)) is expected


def test_is_admin_none_entity_with_admin_mode(app):
    with app.test_request_context("/"):
        session["admin_mode"] = True
        assert is_admin(None) is False
