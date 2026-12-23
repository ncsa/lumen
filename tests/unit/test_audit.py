"""record_audit, the ref helpers and format_changes in lumen/services/audit.py, and the audit_logs model."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from flask import g
from sqlalchemy.exc import IntegrityError

from lumen.extensions import db
from lumen.models.api_key import APIKey
from lumen.models.audit_log import AuditLog
from lumen.models.entity import Entity
from lumen.models.group import Group
from lumen.models.model_config import ModelConfig
from lumen.services.audit import (
    ERASED_USER_TOKEN,
    MAX_VALUE_LENGTH,
    SECRET_PATHS,
    format_changes,
    group_ref,
    project_ref,
    record_audit,
    user_ref,
)
from lumen.services.config_watcher import SENSITIVE_KEYS
from tests.conftest import assert_audit_free_of, audit_rows, make_project


def _user(name="Audrey Auditor", email="audrey.auditor@example.com"):
    user = Entity(entity_type="user", email=email, name=name, initials="AA", active=True)
    db.session.add(user)
    db.session.commit()
    return user


# --------------------------------------------------------------------------- #
# record_audit                                                                 #
# --------------------------------------------------------------------------- #

def test_actor_defaults_to_the_session_user(app):
    with app.app_context():
        user = _user()
        with app.test_request_context("/"):
            g.entity = user
            record_audit("user", "did a thing")
        db.session.commit()
        assert audit_rows() == [("user", user.id, None, None, "did a thing")]


def test_actor_is_none_in_a_request_without_a_user(app):
    with app.app_context():
        with app.test_request_context("/"):
            g.entity = None
            record_audit("config", "anonymous")
        db.session.commit()
        assert audit_rows() == [("config", None, None, None, "anonymous")]


def test_actor_is_none_outside_a_request(app):
    with app.app_context():
        record_audit("model", "system change")
        db.session.commit()
        assert audit_rows() == [("model", None, None, None, "system change")]


def test_explicit_actor_wins_over_the_session_user(app):
    with app.app_context():
        session_user = _user()
        other = _user("Other Person", "other.person@example.com")
        with app.test_request_context("/"):
            g.entity = session_user
            record_audit("key", "made by other", actor=other)
        db.session.commit()
        assert audit_rows() == [("key", other.id, None, None, "made by other")]


def test_record_audit_never_commits_and_a_rollback_writes_nothing(app):
    with app.app_context():
        record_audit("user", "rolled back")
        db.session.rollback()
        assert audit_rows() == []


def test_target_is_derived_for_each_kind(app):
    with app.app_context():
        user = _user()
        project = make_project("Ledger Lab")
        group = Group(name="Auditors", active=True)
        model = ModelConfig(model_name="audit-model", input_cost_per_million=1, output_cost_per_million=1)
        key = APIKey(entity_id=user.id, name="k", key_hash="0" * 64)
        db.session.add_all([group, model, key])
        db.session.commit()
        for target in (user, project, group, key, model, ("config", "rate_limiting.chat")):
            record_audit("config", "x", target=target)
        db.session.commit()
        assert [(row[2], row[3]) for row in audit_rows()] == [
            ("user", str(user.uuid)),
            ("project", str(project.uuid)),
            ("group", str(group.uuid)),
            ("key", str(key.uuid)),
            ("model", "audit-model"),
            ("config", "rate_limiting.chat"),
        ]


@pytest.mark.parametrize("target", ["a string", ("model", "m1"), 42])
def test_an_unknown_target_is_refused(app, target):
    with app.app_context(), pytest.raises(TypeError, match="not an audit target"):
        record_audit("config", "x", target=target)


def test_created_at_is_naive_utc(app):
    with app.app_context():
        record_audit("user", "timed")
        db.session.commit()
        row = db.session.execute(db.select(AuditLog)).scalar_one()
        assert row.created_at is not None
        assert row.created_at.tzinfo is None


@pytest.mark.parametrize("fields", [{"category": "nonsense"}, {"category": "user", "target_type": "nonsense"}])
def test_unknown_category_or_target_type_is_refused(app, fields):
    with app.app_context():
        db.session.add(AuditLog(message="bad", **fields))
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()


# --------------------------------------------------------------------------- #
# Refs and the no-personal-data helper                                         #
# --------------------------------------------------------------------------- #

def test_refs(app):
    with app.app_context():
        user = _user()
        group = Group(name="Auditors", active=True)
        db.session.add(group)
        db.session.commit()
        project = make_project("Ledger Lab")
        assert user_ref(user) == f"[user:{user.uuid}]"
        assert group_ref(group) == f"[group:{group.uuid}]"
        assert project_ref(project) == f"[project:{project.uuid}]"
        assert ERASED_USER_TOKEN == "[user:erased]"


def test_user_ref_keeps_name_and_email_out_of_rows(app):
    with app.app_context():
        user = _user()
        record_audit("group", f"added {user_ref(user)}", actor=user, target=user)
        db.session.commit()
        assert_audit_free_of(user, "s3cret-value")


@pytest.mark.parametrize("leak", ["Audrey Auditor joined", "audrey.auditor@example.com joined", "key s3cret-value"])
def test_free_of_helper_catches_a_name_an_email_or_a_secret(app, leak):
    """The shared assertion later sub-issues rely on actually fails on a leak."""
    with app.app_context():
        user = _user()
        # Planted directly: record_audit itself would replace the email with "(email)".
        db.session.add(AuditLog(category="user", message=leak, actor_entity_id=user.id))
        db.session.commit()
        with pytest.raises(AssertionError, match="audit row holds"):
            assert_audit_free_of(user, "s3cret-value")


# --------------------------------------------------------------------------- #
# format_changes                                                               #
# --------------------------------------------------------------------------- #

def test_format_changes_lists_only_changed_fields():
    assert format_changes({"name": ("staff", "staff-2"), "active": (True, True), "max": (100, 200)}) \
        == "name: staff → staff-2; max: 100 → 200"


def test_format_changes_is_empty_when_nothing_changed():
    assert format_changes({}) == ""
    assert format_changes({"name": ("a", "a"), "active": (False, False)}) == ""


def test_format_changes_renders_values(app):
    with app.app_context():
        user = _user()
        project = make_project("Ledger Lab")
        group = Group(name="Auditors", active=True)
        db.session.add(group)
        db.session.commit()
        assert format_changes({
            "owner": (None, user),
            "project": (project, None),
            "group": (None, group),
            "active": (True, False),
            "expires_at": (datetime(2027, 1, 1, 12, 30), None),
            "day": (None, date(2026, 12, 14)),
            "groups": ([], ["a", "b"]),
            "coins": (Decimal("12.5"), 50),
        }) == (
            f"owner: — → {user_ref(user)}; project: {project_ref(project)} → —; group: — → {group_ref(group)}; "
            "active: on → off; expires_at: 2027-01-01T12:30:00Z → —; day: — → 2026-12-14; "
            "groups: — → a, b; coins: 12.5 → 50"
        )
        assert user.name not in format_changes({"owner": (None, user)})


@pytest.mark.parametrize("field", [
    "api_key", "models.m1.endpoints.api_key", "client_secret", "oauth2.client_secret",
    "app.secret_key", "app.database.url", "api.monitoring.token", "rate_limiting.storage_url",
])
def test_format_changes_masks_secrets(field):
    text = format_changes({field: ("old-s3cret", "new-s3cret")})
    assert text == f"{field}: (changed)"
    assert format_changes({field: ("same-s3cret", "same-s3cret")}) == ""


def test_secret_paths_cover_every_masked_config_path():
    assert {".".join(path) for path in SENSITIVE_KEYS} <= SECRET_PATHS


def test_format_changes_bounds_each_rendered_side():
    text = format_changes({"note": ("x" * 500, "short")})
    old = text.removeprefix("note: ").split(" → ")[0]
    assert len(old) == MAX_VALUE_LENGTH
    assert old.endswith("…")
    assert text.endswith(" → short")


def test_format_changes_bounds_a_rendered_collection_as_a_whole():
    """Two 130-character items render to more than 200 characters: the joined side is cut."""
    text = format_changes({"aliases": ([], ["a" * 130, "b" * 130])})
    new = text.split(" → ")[1]
    assert len(new) == MAX_VALUE_LENGTH and new.endswith("…")


def test_format_changes_never_cuts_through_a_token(app):
    """A token cut in half could not be scrubbed by erasure: the cut stops before it."""
    with app.app_context():
        users = [_user(f"User {i}", f"user{i}@example.com") for i in range(6)]
        new = format_changes({"members": (None, users)}).split(" → ")[1]
        assert len(new) <= MAX_VALUE_LENGTH and new.endswith("…")
        body = new.removesuffix("…")
        assert body.count("[") == body.count("]")
        for token in body.split(", "):
            if token:
                assert token in {user_ref(u) for u in users}


def test_format_changes_converts_aware_datetimes_to_utc():
    plus3 = timezone(timedelta(hours=3))
    assert format_changes({"expires_at": (None, datetime(2027, 1, 1, 3, 0, tzinfo=plus3))}) \
        == "expires_at: — → 2027-01-01T00:00:00Z"


def test_format_changes_sorts_sets():
    assert format_changes({"tags": (set(), {"b", "a", "c"})}) == "tags: — → a, b, c"


@pytest.mark.parametrize("value", [
    {"endpoints": [{"api_key": "nested-s3cret"}]},
    [{"url": "http://a", "api_key": "nested-s3cret"}],
    [{"oauth2": {"client_secret": "nested-s3cret"}}],
])
def test_format_changes_refuses_mappings_so_nested_secrets_cannot_leak(value):
    """Secrets are recognised by field name only, so values must be flat dotted fields."""
    with pytest.raises(TypeError, match="flat values"):
        format_changes({"models": ([], value)})
    with pytest.raises(TypeError, match="flat values"):
        format_changes({"models": (value, value)})


def test_format_changes_masks_flattened_nested_secrets():
    assert format_changes({
        "models.m1.endpoints.http://a.api_key": ("old-s3cret", "new-s3cret"),
        "oauth2.client_secret": (None, "new-s3cret"),
    }) == "models.m1.endpoints.http://a.api_key: (changed); oauth2.client_secret: (changed)"
