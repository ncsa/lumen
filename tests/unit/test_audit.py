"""The helpers in lumen/services/audit.py and the audit_logs model.

record_audit, record_changes, audit_action, record_config_change, text_change,
the value rendering and masking, and redact_emails.
"""
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
import yaml
from flask import g
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError

from lumen.extensions import db
from lumen.models.api_key import APIKey
from lumen.models.audit_log import AuditLog
from lumen.models.entity import Entity
from lumen.models.group import Group
from lumen.models.model_config import ModelConfig
from lumen.services.audit import _UNSET as UNSET
from lumen.services.audit import (
    CONTAINER_ACTIONS,
    EMAIL_KEYS_PATH,
    ERASED_USER_TOKEN,
    MAX_VALUE_LENGTH,
    SECRET_PATHS,
    audit_action,
    config_changes,
    endpoint_label,
    group_ref,
    has_url_secret,
    project_ref,
    record_audit,
    record_changes,
    record_config_change,
    redact_emails,
    strip_url_secrets,
    text_change,
    user_ref,
)
from lumen.services.config_watcher import SENSITIVE_KEYS
from tests.conftest import (
    assert_audit_free_of,
    assert_no_childless_parents,
    audit_rows,
    audit_tree,
    make_project,
)

SECRET = "oauth-secret-Z3K8"
KEY_A = "sk-endpoint-secret-A7Q2"
KEY_B = "sk-endpoint-secret-B9X4"


def _user(name="Audrey Auditor", email="audrey.auditor@example.com"):
    user = Entity(entity_type="user", email=email, name=name, initials="AA", active=True)
    db.session.add(user)
    db.session.commit()
    return user


def _group(name="Auditors"):
    group = Group(name=name, active=True)
    db.session.add(group)
    db.session.commit()
    return group


def _model(name="m1", input_cost=1, url="http://a/v1", api_key=KEY_A, **extra):
    return {"name": name, "input_cost_per_million": input_cost, "output_cost_per_million": 2,
            "endpoints": [{"url": url, "api_key": api_key}], **extra}


@pytest.fixture
def statements(app):
    """Every SQL statement run on the engine while the test runs, upper-cased."""
    seen = []

    def listen(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement.upper())

    with app.app_context():
        engine = db.engine
    event.listen(engine, "before_cursor_execute", listen)
    yield seen
    event.remove(engine, "before_cursor_execute", listen)


def _no_update_or_delete(statements):
    assert [s for s in statements if s.startswith("INSERT INTO AUDIT_LOGS")], "the listener saw no audit insert"
    assert not [s for s in statements if s.startswith(("UPDATE AUDIT_LOGS", "DELETE FROM AUDIT_LOGS"))]


# --------------------------------------------------------------------------- #
# record_audit                                                                 #
# --------------------------------------------------------------------------- #

def test_record_audit_adds_one_row_and_returns_it(app):
    with app.app_context():
        user = _user()
        row = record_audit(user, "active", True, False, note="admin", actor=user)
        assert row in db.session.new
        db.session.commit()
        assert audit_rows() == [(user.id, "user", str(user.uuid), "active", "on", "off", "admin")]
        assert row.part_of is None


def test_actor_defaults_to_the_session_user(app):
    with app.app_context():
        user = _user()
        with app.test_request_context("/"):
            g.entity = user
            record_audit(user, "signup")
        db.session.commit()
        assert audit_rows()[0][0] == user.id


def test_actor_is_none_in_a_request_without_a_user_and_outside_a_request(app):
    with app.app_context():
        with app.test_request_context("/"):
            g.entity = None
            record_audit("config", "config save")
        record_audit("model", "created")
        db.session.commit()
        assert [r[0] for r in audit_rows()] == [None, None]


def test_explicit_actor_wins_over_the_session_user(app):
    with app.app_context():
        session_user = _user()
        other = _user("Other Person", "other.person@example.com")
        with app.test_request_context("/"):
            g.entity = session_user
            record_audit("key", "created", actor=other)
        db.session.commit()
        assert audit_rows()[0][0] == other.id


def test_record_audit_never_commits_and_a_rollback_writes_nothing(app):
    with app.app_context():
        record_audit("user", "erased")
        db.session.rollback()
        assert audit_rows() == []


def test_target_is_derived_for_each_kind(app):
    with app.app_context():
        user = _user()
        project = make_project("Ledger Lab")
        group = _group()
        model = ModelConfig(model_name="audit-model", input_cost_per_million=1, output_cost_per_million=1)
        key = APIKey(entity_id=user.id, name="k", key_hash="0" * 64)
        db.session.add_all([model, key])
        db.session.commit()
        for target in (user, project, group, key, model, ("config", "rate_limiting"), ("model", "gone"), "config"):
            record_audit(target, "x")
        db.session.commit()
        assert [(row[1], row[2]) for row in audit_rows()] == [
            ("user", str(user.uuid)),
            ("project", str(project.uuid)),
            ("group", str(group.uuid)),
            ("key", str(key.uuid)),
            ("model", "audit-model"),
            ("config", "rate_limiting"),
            ("model", "gone"),
            ("config", None),
        ]


@pytest.mark.parametrize("target", ["a string", ("chat", "m1"), 42, None])
def test_an_unknown_target_is_refused(app, target):
    with app.app_context(), pytest.raises(TypeError, match="not an audit target"):
        record_audit(target, "x")


def test_created_at_is_naive_utc_and_can_be_given(app):
    with app.app_context():
        record_audit("user", "erased")
        record_audit("user", "erased", created_at=datetime(2027, 1, 1))
        db.session.commit()
        first, second = db.session.execute(select(AuditLog).order_by(AuditLog.id)).scalars()
        assert first.created_at.tzinfo is None
        assert second.created_at == datetime(2027, 1, 1)


def test_an_unknown_target_is_refused_by_the_database(app):
    with app.app_context():
        db.session.add(AuditLog(target="nonsense", key="x"))
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()


def test_a_child_row_is_refused_as_a_parent(app):
    """Actions nest one level only: erasure deletes children then parents, so a grandchild would be left behind."""
    with app.app_context():
        user = _user()
        signup = record_audit(user, "signup", actor=user)
        child = record_audit(("config", "app"), "app.name", "A", "B", part_of=signup)
        with pytest.raises(ValueError, match="one level only"):
            record_audit(("config", "app"), "app.x", 1, 2, part_of=child)
        with pytest.raises(ValueError, match="one level only"):
            record_changes(("config", "app"), {"app.x": (1, 2)}, parent=child)
        with pytest.raises(ValueError, match="one level only"):
            record_changes(("config", "app"), {}, parent=child)
        db.session.commit()
        assert [parent[3] for parent, _ in audit_tree()] == ["signup"]
        assert_no_childless_parents()


def test_a_child_takes_its_parents_actor_and_time(app):
    with app.app_context():
        user = _user()
        other = _user("Other Person", "other.person@example.com")
        parent = record_audit(user, "signup", actor=user)
        child = record_audit(user, "group", None, "x", actor=other, part_of=parent)
        db.session.commit()
        assert child.part_of == parent.id
        assert (child.actor_entity_id, child.created_at) == (user.id, parent.created_at)
        assert_no_childless_parents()


# --------------------------------------------------------------------------- #
# Values                                                                       #
# --------------------------------------------------------------------------- #

def test_values_render_as_short_text(app):
    with app.app_context():
        user = _user()
        project = make_project("Ledger Lab")
        group = _group()
        record_changes(user, {
            "owner": (None, user),
            "project": (project, None),
            "group": (None, group),
            "active": (True, False),
            "expires_at": (datetime(2027, 1, 1, 12, 30), None),
            "day": (None, date(2026, 12, 14)),
            "groups": ([], ["a", "b"]),
            "tags": (set(), {"b", "a", "c"}),
            "coins": (Decimal("12.5"), 50),
            "items": (["x", None], ["x"]),
        })
        db.session.commit()
        assert [r[3:6] for r in audit_rows()[1:]] == [
            ("owner", None, user_ref(user)),
            ("project", project_ref(project), None),
            ("group", None, group_ref(group)),
            ("active", "on", "off"),
            ("expires_at", "2027-01-01T12:30:00Z", None),
            ("day", None, "2026-12-14"),
            ("groups", "—", "a, b"),
            ("tags", "—", "a, b, c"),
            ("coins", "12.5", "50"),
            ("items", "x, —", "x"),
        ]
        assert_audit_free_of(user)


def test_aware_datetimes_are_converted_to_utc(app):
    plus3 = timezone(timedelta(hours=3))
    with app.app_context():
        record_audit("key", "expires_at", None, datetime(2027, 1, 1, 3, 0, tzinfo=plus3))
        db.session.commit()
        assert audit_rows()[0][5] == "2027-01-01T00:00:00Z"


@pytest.mark.parametrize("key", [
    "api_key", "endpoints[http://a].api_key", "client_secret", "oauth2.client_secret",
    "app.secret_key", "app.database.url", "api.monitoring.token", "rate_limiting.storage_url",
])
def test_secrets_are_masked(app, key):
    with app.app_context():
        record_changes("config", {key: ("old-" + SECRET, "new-" + SECRET)})
        record_changes("config", {key: (None, SECRET)})
        record_changes("config", {key: (SECRET, "")})
        record_changes("config", {key: (SECRET, SECRET)})
        db.session.commit()
        assert [r[4:6] for r in audit_rows()] == [(None, "(changed)"), (None, "(set)"), (None, "(cleared)")]
        assert_audit_free_of(SECRET)


def test_secret_paths_cover_every_masked_config_path():
    assert {".".join(path) for path in SENSITIVE_KEYS} <= SECRET_PATHS


@pytest.mark.parametrize("old, new, pair", [
    ("a", "b", (None, "(changed)")),
    (None, "b", (None, "(set)")),
    ("", "b", (None, "(set)")),
    ("a", None, (None, "(cleared)")),
    ("a", "", (None, "(cleared)")),
    ("a", "a", (None, None)),
    ("", None, (None, None)),
])
def test_text_change_maps_free_text_to_a_marker(old, new, pair):
    assert text_change(old, new) == pair


def test_free_text_never_reaches_a_row(app):
    with app.app_context():
        group = _group()
        record_changes(group, {"name": text_change("Audrey's group", "s3cret group"),
                               "description": text_change("same", "same")})
        db.session.commit()
        assert audit_rows() == [(None, "group", str(group.uuid), "name", None, "(changed)", None)]
        assert_audit_free_of("audrey", "s3cret")


def test_every_column_is_cut_to_200_characters(app):
    with app.app_context():
        record_audit("config", "k" * 500, "o" * 500, "n" * 500, note="x" * 500)
        db.session.commit()
        for value in audit_rows()[0][3:]:
            assert len(value) == MAX_VALUE_LENGTH and value.endswith("…")


def test_a_collection_is_cut_as_a_whole(app):
    with app.app_context():
        record_audit("model", "aliases", [], ["a" * 130, "b" * 130])
        db.session.commit()
        new = audit_rows()[0][5]
        assert len(new) == MAX_VALUE_LENGTH and new.endswith("…")


def test_a_cut_never_splits_a_token(app):
    """A token cut in half could not be scrubbed by erasure: the cut stops before it."""
    with app.app_context():
        users = [_user(f"User {i}", f"user{i}@example.com") for i in range(6)]
        record_audit("group", "members", None, users)
        db.session.commit()
        new = audit_rows()[0][5]
        assert len(new) <= MAX_VALUE_LENGTH and new.endswith("…")
        body = new.removesuffix("…")
        assert body.count("[") == body.count("]")
        assert all(token in {user_ref(u) for u in users} for token in body.split(", ") if token)


@pytest.mark.parametrize("value", [
    {"endpoints": [{"api_key": "nested-s3cret"}]},
    [{"url": "http://a", "api_key": "nested-s3cret"}],
])
def test_a_mapping_is_refused_so_nested_secrets_cannot_leak(app, value):
    with app.app_context(), pytest.raises(TypeError, match="must be flat"):
        record_audit("model", "models", None, value)


def test_emails_are_redacted_in_every_column(app):
    with app.app_context():
        db.session.add(ModelConfig(model_name="ann@example.com", input_cost_per_million=1,
                                   output_cost_per_million=1))
        db.session.flush()
        config = db.session.execute(select(ModelConfig)).scalar_one()
        record_audit(config, "ann@example.com", "bob@example.com", "to cid@example.com", note="by dee@example.com")
        record_audit(("config", "eve@example.com"), "x")
        db.session.commit()
        assert audit_rows() == [
            (None, "model", None, "(email)", "(email)", "to (email)", "by (email)"),
            (None, "config", None, "x", None, None, None),
        ]
        assert_audit_free_of("@example.com")


@pytest.mark.parametrize("text, redacted", [
    ("mail a@b.com, or c.d@e-f.org.", "mail (email), or (email)."),
    ("http://u:pw@db.example.com/x", "http://u:(email)/x"),
    ("http://ann@host.example/v1", "http://(email)/v1"),
    ("@example.org and a@b and a@.com and a@b.", "@example.org and a@b and a@.com and a@b."),
    ("a@b.c@d.e", "(email)@d.e"),
    ("[user:0b7e] and no address", "[user:0b7e] and no address"),
])
def test_redact_emails(text, redacted):
    assert redact_emails(text) == redacted


URL_SECRET = "demo-secret-Q4W7"


@pytest.mark.parametrize("url, clean", [
    (f"https://example.com/v1?api_key={URL_SECRET}", "https://example.com/v1"),
    (f"https://example.com/v1#{URL_SECRET}", "https://example.com/v1"),
    (f"https://user:{URL_SECRET}@example.com/v1", "https://example.com/v1"),
    (f"https://[::1]/v1?api_key={URL_SECRET}", "https://[::1]/v1"),
    (f"https://example.com/v1;param?api_key={URL_SECRET}", "https://example.com/v1;param"),
    (f"https://example.com/(v1),x'y?api_key={URL_SECRET}", "https://example.com/(v1),x'y"),
    (f"https://user:{URL_SECRET}/x@example.com/v1", "https://example.com/v1"),  # ambiguous: cut at the last @
])
def test_a_url_with_credentials_never_reaches_a_row(app, url, clean):
    """User info, a query or a fragment can carry a credential: kept out of keys, values, ids and notes."""
    with app.app_context():
        record_changes(("model", "m1"), {"endpoint": (None, url)})
        record_changes(("model", "m1"), {"endpoint": (url, url + "x")})
        record_audit(("model", url), f"endpoints[{url}].weight", 1, 2, note=f"via {url}")
        db.session.commit()
        rows = audit_rows()
        if endpoint_label(url) is None:  # "endpoint" is a URL setting: an unparsable one is cut short
            assert [r[4:6] for r in rows[:2]] == [(None, "example.com/v1"), ("example.com/v1", "example.com/v1x")]
        else:
            assert [r[4:6] for r in rows[:2]] == [(None, "(set)"), (None, "(changed)")]
        # A query or fragment runs to the next whitespace, so what follows it in the key goes too.
        assert rows[2][2] is None and rows[2][3].startswith(f"endpoints[{clean}")
        assert rows[2][4:] == ("1", "2", f"via {clean}")
        assert_audit_free_of(URL_SECRET)


def test_a_plain_url_is_shown(app):
    with app.app_context():
        record_changes(("model", "m1"), {"endpoint": ("https://a.example/v1", "https://b.example/v1")})
        db.session.commit()
        assert audit_rows()[0][4:6] == ("https://a.example/v1", "https://b.example/v1")


@pytest.mark.parametrize("base", ["https://example.com/v1", "https://[::1]/v1", "https://example.com/v1;param"])
def test_config_endpoint_urls_with_credentials_are_keyed_without_them(app, base):
    """Rotating the key of an endpoint whose URL carries one, and changing that URL, leaks neither."""
    url, moved = f"{base}?api_key={URL_SECRET}", f"{base}/next?api_key={URL_SECRET}x"
    old = {"models": [_model("m1", url=url, api_key=KEY_A)]}
    rotated = {"models": [_model("m1", url=url, api_key=KEY_B)]}
    changed = {"models": [_model("m1", url=moved, api_key=KEY_B)]}
    _config_rows(app, old, rotated)
    _config_rows(app, rotated, changed)
    plain = {"models": [{**_model("m1"), "url": base}]}
    _config_rows(app, plain, {"models": [{**_model("m1"), "url": url}]})
    with app.app_context():
        assert sorted(r[3:6] for r in audit_rows() if r[3] != "config save") == sorted([
            (f"endpoints[{base}].api_key", None, "(changed)"),  # the rotation
            (f"endpoints[{base}].api_key", None, "(cleared)"),  # the URL change, from here on
            (f"endpoints[{base}].url", None, "(cleared)"),
            (f"endpoints[{base}/next].api_key", None, "(set)"),
            (f"endpoints[{base}/next].url", None, "(set)"),
            ("url", None, "(changed)"),
        ])
        assert_audit_free_of(URL_SECRET, KEY_A, KEY_B)


@pytest.mark.parametrize("url", [f"https://[::1/v1?api_key={URL_SECRET}", f"https://example.com:99999/v1?k={URL_SECRET}",
                                 f"https://u:{URL_SECRET}/x@example.com/v1", "example.com/v1"])
def test_an_endpoint_url_that_does_not_parse_cleanly_is_keyed_by_position(app, url):
    old = {"models": [_model("m1", url=url, api_key=KEY_A)]}
    _config_rows(app, old, {"models": [_model("m1", url=url, api_key=KEY_B)]})
    with app.app_context():
        assert [r[3:6] for r in audit_rows()] == [("endpoints[0].api_key", None, "(changed)")]
        assert_audit_free_of(URL_SECRET, KEY_A, KEY_B)


@pytest.mark.parametrize("url, cut", [
    (f"//host.example/v1?api_key={URL_SECRET}", "//host.example/v1?"),
    (f"https://example.com/test path?api_key={URL_SECRET}", "https://example.com/test path?"),
    (f"https://example.com/test path#{URL_SECRET}", "https://example.com/test path#"),
    (f"//user:{URL_SECRET}@host.example/v1", None),
    (f"//user:{URL_SECRET}=@localhost/v1", None),
    (f"//user:{URL_SECRET}@localhost/v1?k=@x", None),
    (f"https://[::1/v1;x={URL_SECRET}", "https://[::1/v1;x="),
])
def test_an_endpoint_url_that_does_not_parse_cleanly_is_cut_short(app, url, cut):
    """Validation accepts URLs urlsplit cannot place a credential in: cut at the first ``?``, ``=`` or ``#``.

    Such an endpoint is keyed by position, so going to and from a plain URL is one
    endpoint removed and one added; each URL edit is checked in every column.
    """
    plain = {"models": [_model("m1", url="https://example.com/v1")]}
    secret = {"models": [_model("m1", url=url)]}
    rotated = {"models": [_model("m1", url=url.replace(URL_SECRET, URL_SECRET + "x"))]}
    _config_rows(app, plain, secret)
    _config_rows(app, secret, rotated)
    _config_rows(app, rotated, plain)
    with app.app_context():
        urls = [r[4:6] for r in audit_rows() if r[3] == "endpoints[0].url"]
        if cut is None:  # an email address, or user info holding a ? = or #: opaque
            assert urls == [(None, "(set)"), (None, "(changed)"), (None, "(cleared)")]
        else:
            assert urls == [(None, cut), (None, "(changed)"), (cut, None)]
        assert {r[3] for r in audit_rows()} >= {"endpoints[https://example.com/v1].url"}
        assert_audit_free_of(URL_SECRET)


def test_a_model_url_that_does_not_parse_cleanly_is_cut_short(app):
    with app.app_context():
        record_changes(("model", "m1"), {"url": (None, f"//h/v1?api_key={URL_SECRET}")})
        record_changes(("model", "m1"), {"url": (f"//h/v1?api_key={URL_SECRET}", "")})
        record_changes(("model", "m1"), {"url": (f"//u:{URL_SECRET}@h/v1", "https://h/v1")})
        record_changes(("model", "m1"), {"url": ("https://h/v1", f"//u:{URL_SECRET}=@h/v1")})
        record_changes(("model", "m1"), {"url": (f"//u:{URL_SECRET}=@h/v1", None)})
        db.session.commit()
        assert [r[4:6] for r in audit_rows()] == [(None, "//h/v1?"), ("//h/v1?", None), ("h/v1", "https://h/v1"),
                                                  (None, "(changed)"), (None, "(cleared)")]
        assert_audit_free_of(URL_SECRET)


@pytest.mark.parametrize("path", ["app.llmhub_url", "app.github_url", "oauth2.server_metadata_url"])
def test_a_url_setting_that_does_not_parse_cleanly_is_cut_short(app, path):
    """Any setting whose name ends in ``url`` is cut like an endpoint URL, in both directions."""
    section, name = path.split(".")
    plain, secret = "https://example.com/v1", f"//host.example/v1?api_key={URL_SECRET}"
    configs = [{section: {name: url}} for url in (plain, secret, secret + "x", plain)]
    for old, new in zip(configs, configs[1:]):
        _config_rows(app, old, new, models=False)
    with app.app_context():
        assert [r[1:6] for r in audit_rows() if r[3] == path] == [
            ("config", section, path, plain, "//host.example/v1?"),
            ("config", section, path, None, "(changed)"),
            ("config", section, path, "//host.example/v1?", plain),
        ]
        assert_audit_free_of(URL_SECRET)


@pytest.mark.parametrize("path", ["app.database.url", "rate_limiting.storage_url"])
def test_a_secret_url_setting_stays_masked(app, path):
    *parents, name = path.split(".")
    old, new = {name: "https://example.com/v1"}, {name: f"//host.example/v1?api_key={URL_SECRET}"}
    for parent in reversed(parents):
        old, new = {parent: old}, {parent: new}
    _config_rows(app, old, new, models=False)
    with app.app_context():
        assert [r[3:6] for r in audit_rows() if r[3] == path] == [(path, None, "(changed)")]
        assert_audit_free_of(URL_SECRET, "example.com")


@pytest.mark.parametrize("url", [
    f"https://example.com/v1\n?api_key={URL_SECRET}",
    f"https://example.com/v1\t?api_key={URL_SECRET}",
    f"http://user:{URL_SECRET} @example.com/v1",
])
def test_an_endpoint_url_with_whitespace_is_cut_short(app, url):
    """urlsplit drops tabs and newlines and the scan stops at whitespace: such a URL never parses."""
    assert endpoint_label(url) is None
    plain = {"models": [_model("m1", url="https://example.com/v1")]}
    secret = {"models": [_model("m1", url=url)]}
    _config_rows(app, plain, secret)
    _config_rows(app, secret, plain)
    with app.app_context():
        assert [r for r in audit_rows() if r[3] == "endpoints[0].url"]
        assert_audit_free_of(URL_SECRET)


@pytest.mark.parametrize("text, clean", [
    (f"-https://host/v1?api_key={URL_SECRET}", "-https://host/v1"),
    (f"1.https://host/v1?token={URL_SECRET}", "1.https://host/v1"),
    (f"://foo,https://host/v1?api_key={URL_SECRET}", "://foo,https://host/v1"),
])
def test_a_url_after_digits_or_a_bare_separator_is_still_found(text, clean):
    assert has_url_secret(text)
    assert strip_url_secrets(text) == clean


def test_the_url_scan_is_linear():
    texts = ["a" * (1 << 20), "a" * (1 << 20) + "://", ("a" * 50 + "://") * 20000, ":" * (1 << 20)]
    start = time.perf_counter()
    for text in texts:
        assert not has_url_secret(text)
        assert strip_url_secrets(text) == text
    assert time.perf_counter() - start < 2


def test_the_email_scan_is_linear():
    """Long text without an address, or with many separators, scans in linear time."""
    texts = ["a" * (1 << 20), "a" * (1 << 20) + "@", ("a" * 50 + "@") * 20000, "@" * (1 << 20)]
    start = time.perf_counter()
    for text in texts:
        assert redact_emails(text) == text
    assert time.perf_counter() - start < 2  # a backtracking regex takes minutes here


# --------------------------------------------------------------------------- #
# record_changes                                                               #
# --------------------------------------------------------------------------- #

def test_record_changes_writes_nothing_when_nothing_changed(app):
    with app.app_context():
        assert record_changes("config", {}) == []
        assert record_changes("config", {"a": (1, 1), "b": (None, None)}, action="updated") == []
        db.session.commit()
        assert audit_rows() == []


def test_record_changes_writes_one_plain_row_for_a_single_change(app):
    with app.app_context():
        group = _group()
        (row,) = record_changes(group, {"active": (True, False), "max_coins": (100, 100)}, note="admin")
        db.session.commit()
        assert audit_tree() == [((None, "group", str(group.uuid), "active", "on", "off", "admin"), [])]
        assert row.part_of is None


def test_record_changes_writes_a_parent_and_children_for_several(app, statements):
    with app.app_context():
        user = _user()
        group = _group()
        rows = record_changes(group, {"max_coins": (100, 200), "refill": (1, 2), "active": (True, True)},
                              action="updated", note="pool", actor=user)
        db.session.commit()
        ref = str(group.uuid)
        assert audit_tree() == [((user.id, "group", ref, "updated", None, None, "pool"), [
            (user.id, "group", ref, "max_coins", "100", "200", None),
            (user.id, "group", ref, "refill", "1", "2", None),
        ])]
        assert len({row.created_at for row in rows}) == 1
        assert_no_childless_parents()
    _no_update_or_delete(statements)


def test_record_changes_names_the_parent_updated_without_an_action(app):
    with app.app_context():
        record_changes(("model", "m1"), {"a": (1, 2), "b": (3, 4)})
        db.session.commit()
        assert [parent[3] for parent, _ in audit_tree()] == ["updated"]
        assert "updated" in CONTAINER_ACTIONS


def test_record_changes_with_a_single_change_and_an_action_still_has_a_parent(app):
    with app.app_context():
        record_changes(("model", "m1"), {"a": (1, 2)}, action="consent")
        db.session.commit()
        ((parent, children),) = audit_tree()
        assert parent[3] == "consent" and [c[3] for c in children] == ["a"]


def test_record_changes_adds_children_to_an_existing_parent(app):
    with app.app_context():
        user = _user()
        group, lab = _group(), _group("Lab")
        signup = record_audit(user, "signup", actor=user)
        rows = record_changes(user, [("group", (None, group)), ("group", (None, lab)), ("group", (lab, lab))],
                              note="auto-join", parent=signup)
        db.session.commit()
        ref = str(user.uuid)
        assert audit_tree() == [((user.id, "user", ref, "signup", None, None, None), [
            (user.id, "user", ref, "group", None, group_ref(group), "auto-join"),
            (user.id, "user", ref, "group", None, group_ref(lab), "auto-join"),
        ])]
        assert len(rows) == 2


# --------------------------------------------------------------------------- #
# audit_action                                                                 #
# --------------------------------------------------------------------------- #

def test_an_empty_action_writes_nothing(app, statements):
    with app.app_context():
        with audit_action("config", "config.yaml reload", note="reload") as parent:
            record_changes("config", {"a": (1, 1)}, parent=parent)
        db.session.commit()
        assert audit_rows() == []
    assert not [s for s in statements if "AUDIT_LOGS" in s.split(" WHERE ")[0] and not s.startswith("SELECT")]


def test_a_single_change_is_written_plain_with_the_actions_note(app, statements):
    with app.app_context():
        with audit_action("config", "config.yaml reload", note="reload") as parent:
            record_audit(("model", "m1"), "input_cost_per_million", 0.054335, 0.056721, part_of=parent)
        with audit_action("config", "config.yaml sync", note="startup") as parent:
            record_audit(("model", "m2"), "disabled", False, True, note="own", part_of=parent)
        db.session.commit()
        assert audit_tree() == [
            ((None, "model", "m1", "input_cost_per_million", "0.054335", "0.056721", "reload"), []),
            ((None, "model", "m2", "disabled", "off", "on", "own"), []),
        ]
    _no_update_or_delete(statements)


def test_nothing_is_in_the_session_while_the_block_runs(app):
    with app.app_context():
        with audit_action("config", "config save") as parent:
            assert record_audit(("config", "app"), "app.name", "A", "B", part_of=parent) is None
            assert record_changes("config", {"x": (1, 2), "y": (3, 4)}, parent=parent) == []
            assert not db.session.new
        assert len(db.session.new) == 3  # the parent was flushed; its three children wait for the commit


def test_several_changes_are_written_under_their_parent(app, statements):
    with app.app_context():
        admin = _user()
        with app.test_request_context("/"):
            g.entity = admin
            with audit_action("config", "config save") as parent:
                record_audit(("config", "rate_limiting"), "rate_limiting.chat", "60/minute", "120/minute",
                             part_of=parent)
                record_changes(("model", "m1"), {"input_cost_per_million": (1, 2)}, parent=parent)
        db.session.commit()
        assert audit_tree() == [((admin.id, "config", None, "config save", None, None, None), [
            (admin.id, "config", "rate_limiting", "rate_limiting.chat", "60/minute", "120/minute", None),
            (admin.id, "model", "m1", "input_cost_per_million", "1", "2", None),
        ])]
        assert len({row.created_at for row in db.session.scalars(select(AuditLog))}) == 1
        assert_no_childless_parents()
    _no_update_or_delete(statements)


def test_a_raising_block_writes_nothing_and_the_exception_propagates(app, statements):
    with app.app_context():
        with pytest.raises(RuntimeError, match="sync failed"):
            with audit_action("config", "config.yaml sync", note="startup") as parent:
                record_changes(("model", "m1"), {"a": (1, 2), "b": (3, 4)}, parent=parent)
                raise RuntimeError("sync failed")
        assert not db.session.new
        db.session.commit()
        assert audit_rows() == []
    assert not [s for s in statements if "AUDIT_LOGS" in s.split(" WHERE ")[0] and not s.startswith("SELECT")]


# --------------------------------------------------------------------------- #
# config_changes / record_config_change                                        #
# --------------------------------------------------------------------------- #

def test_config_changes_lists_changed_leaves_as_dotted_paths():
    old = {"version": 3, "app": {"name": "A", "debug": False}, "rate_limiting": {"chat": "60/minute"}}
    new = {"version": 3, "app": {"name": "B", "debug": False}, "rate_limiting": {"chat": "120/minute"},
           "chat": {"remove": "hide"}}
    assert config_changes(old, new) == {
        "app.name": ("A", "B"),
        "rate_limiting.chat": ("60/minute", "120/minute"),
        "chat.remove": (UNSET, "hide"),
    }
    assert config_changes(new, old)["chat.remove"] == ("hide", UNSET)
    assert config_changes(old, old) == {}
    assert config_changes(None, {}) == {}


def test_config_changes_keys_models_by_name_and_other_lists_by_position():
    old = {"models": [_model("m1"), _model("m2")], "x": [{"a": 1}, {"a": 2}], "y": [[1], [2]]}
    new = {"models": [_model("m2"), _model("m1", input_cost=5)], "x": [{"a": 1}, {"a": 3}], "y": [[1], [3]]}
    assert config_changes(old, new) == {
        "models[m1].input_cost_per_million": (1, 5), "x[1].a": (2, 3), "y[1]": ([2], [3]),
    }


def _config_rows(app, old, new, models=True):
    with app.app_context():
        with audit_action("config", "config save") as parent:
            count = record_config_change(old, new, parent, models=models)
        db.session.commit()
        assert_no_childless_parents()
        return count, audit_tree()


def test_a_model_price_is_a_model_row_only_with_models(app):
    old = {"version": 3, "models": [_model("m1", input_cost=0.054335)]}
    new = {"version": 3, "models": [_model("m1", input_cost=0.056721)]}
    assert _config_rows(app, old, new, models=False) == (0, [])
    assert _config_rows(app, old, new) == (1, [
        ((None, "model", "m1", "input_cost_per_million", "0.054335", "0.056721", None), []),
    ])


def test_config_paths_are_config_rows_by_section_and_model_changes_model_rows(app):
    old = {"rate_limiting": {"chat": "60/minute"}, "oauth2": {"client_secret": "old-" + SECRET},
           "models": [_model("m1"), _model("gone")]}
    new = {"rate_limiting": {"chat": "120/minute"}, "oauth2": {"client_secret": SECRET},
           "models": [_model("m1", api_key=KEY_B), _model("fresh")]}
    count, tree = _config_rows(app, old, new)
    assert count == 5
    ((parent, children),) = tree
    assert parent[1:4] == ("config", None, "config save")
    assert sorted(children, key=str) == sorted([
        (None, "config", "rate_limiting", "rate_limiting.chat", "60/minute", "120/minute", None),
        (None, "config", "oauth2", "oauth2.client_secret", None, "(changed)", None),
        (None, "model", "m1", "endpoints[http://a/v1].api_key", None, "(changed)", None),
        (None, "model", "fresh", "created", None, None, None),
        (None, "model", "gone", "deleted", None, None, None),
    ], key=str)
    with app.app_context():
        assert_audit_free_of(SECRET, KEY_A, KEY_B)


def test_the_models_section_is_skipped_without_models(app):
    old = {"rate_limiting": {"chat": "60/minute"}, "models": [_model("m1")]}
    new = {"rate_limiting": {"chat": "120/minute"}, "models": []}
    count, tree = _config_rows(app, old, new, models=False)
    assert (count, [p[3] for p, _ in tree]) == (1, ["rate_limiting.chat"])


@pytest.mark.parametrize("secret", [{"value": "private-" + SECRET}, ["private-" + SECRET], "private-" + SECRET])
def test_a_secret_of_any_shape_is_opaque(app, secret):
    with_secret = {"models": [_model(api_key=secret)], "oauth2": {"client_secret": secret}}
    plain = {"models": [_model(api_key="other")], "oauth2": {"client_secret": "other"}}
    _config_rows(app, plain, with_secret)
    _config_rows(app, with_secret, plain)
    with app.app_context():
        assert_audit_free_of("private-" + SECRET, "value")
        assert {r[5] for r in audit_rows() if r[3] != "config save"} == {"(changed)"}


def test_otel_headers_are_a_single_masked_change(app):
    old = {"api": {"opentelemetry": {"headers": {"Authorization": KEY_A}}}}
    new = {"api": {"opentelemetry": {"headers": {"Authorization": KEY_B, "X-Tenant": SECRET}}}}
    assert _config_rows(app, old, new) == (1, [
        ((None, "config", "api", "api.opentelemetry.headers", None, "(changed)", None), []),
    ])
    with app.app_context():
        assert_audit_free_of(KEY_A, KEY_B, SECRET)


def test_null_absent_and_empty_are_different_values(app):
    _config_rows(app, {"app": {"name": "L"}}, {"app": {"name": "L", "config_editor": None}})
    _config_rows(app, {"app": {"x": [], "n": 1}}, {"app": {"n": 1}})
    _config_rows(app, {"app": {"x": {}}}, {"app": {"x": None}})
    with app.app_context():
        assert [r[3:6] for r in audit_rows()] == [
            ("app.config_editor", None, "null"),
            ("app.x", "[]", None),
            ("app.x", "{}", "null"),
        ]


def test_record_config_change_writes_nothing_when_equal(app):
    data = {"version": 3, "app": {"name": "Same"}, "models": [_model()]}
    assert _config_rows(app, data, yaml.safe_load(yaml.dump(data))) == (0, [])


def test_identities_and_email_keys_are_opaque(app):
    old = {"admins": ["ann@example.com"], "app": {"name": "A", "dev_user": "bob@example.com"}}
    new = {"ann@example.com": {"theme": "uic"}, "admins": ["cid@example.com"],
           "app": {"name": "B", "dev_user": {"email": "dee@example.com"}}}
    _, ((_, children),) = _config_rows(app, old, new)
    assert sorted(c[3:6] for c in children) == sorted([
        (EMAIL_KEYS_PATH, None, "(set)"),
        ("admins", None, "(changed)"),
        ("app.name", "A", "B"),
        ("app.dev_user", None, "(changed)"),
    ])
    with app.app_context():
        assert_audit_free_of("@example.com")


def test_a_model_list_keyed_by_position_is_still_model_rows(app):
    """Models without unique names are keyed by position, like any other list."""
    old = {"models": [{"name": "same", "x": 1}, {"name": "same", "x": 2}]}
    new = {"models": [{"name": "same", "x": 1}, {"name": "same", "x": 3}]}
    _, tree = _config_rows(app, old, new)
    assert tree == [((None, "model", "1", "x", "2", "3", None), [])]


@pytest.mark.parametrize("empty", [[], None])
def test_a_first_or_last_model_is_one_plain_model_row(app, empty):
    """``models: []`` (or null) gaining its first model, or losing its last, is only the model's row."""
    one = {"rate_limiting": {"chat": "60/minute"}, "models": [_model("m1")]}
    none = {"rate_limiting": {"chat": "60/minute"}, "models": empty}
    assert _config_rows(app, none, one) == (1, [((None, "model", "m1", "created", None, None, None), [])])
    with app.app_context():
        db.session.execute(db.delete(AuditLog))
        db.session.commit()
    assert _config_rows(app, one, none) == (1, [((None, "model", "m1", "deleted", None, None, None), [])])


def test_a_first_endpoint_is_only_its_own_rows(app):
    old = {"models": [{**_model("m1"), "endpoints": []}]}
    _config_rows(app, old, {"models": [_model("m1", api_key=KEY_A)]})
    with app.app_context():
        assert sorted(r[3] for r in audit_rows()) == ["config save", "endpoints[http://a/v1].api_key",
                                                      "endpoints[http://a/v1].url"]
        assert_audit_free_of(KEY_A)


def test_an_emptied_section_that_is_removed_is_still_a_change(app):
    """Only an empty value that gains or loses items is folded away; ``[]`` → absent is a change of its own."""
    _, tree = _config_rows(app, {"app": {"x": []}}, {"app": {}})
    assert tree == [((None, "config", "app", "app.x", "[]", None, None), [])]


def test_a_models_section_that_is_not_a_list_is_a_config_row(app):
    _, tree = _config_rows(app, {"models": None}, {"models": "x"})
    assert tree == [((None, "config", "models", "models", "null", "x", None), [])]


# --------------------------------------------------------------------------- #
# Refs and the shared test helpers                                             #
# --------------------------------------------------------------------------- #

def test_refs(app):
    with app.app_context():
        user = _user()
        group = _group()
        project = make_project("Ledger Lab")
        assert user_ref(user) == f"[user:{user.uuid}]"
        assert group_ref(group) == f"[group:{group.uuid}]"
        assert project_ref(project) == f"[project:{project.uuid}]"
        assert ERASED_USER_TOKEN == "[user:erased]"


@pytest.mark.parametrize("leak", ["Audrey Auditor", "audrey.auditor@example.com", "s3cret-value"])
@pytest.mark.parametrize("column", ["key", "old_value", "new_value", "note", "target_ref"])
def test_free_of_helper_catches_a_name_an_email_or_a_secret_in_any_column(app, leak, column):
    """The shared assertion later sub-issues rely on actually fails on a leak."""
    with app.app_context():
        user = _user()
        db.session.add(AuditLog(target="user", **{column: f"x {leak} y"}))
        db.session.commit()
        with pytest.raises(AssertionError, match="audit row holds"):
            assert_audit_free_of(user, "s3cret-value")


@pytest.mark.parametrize("rows, message", [
    ([{"key": "config.yaml reload"}], "container without children"),
    ([{"key": "signup"}, {"key": "group", "part_of": 1}, {"key": "x", "part_of": 2}], "child of a child"),
    ([{"key": "signup"}, {"key": "group", "part_of": 1, "actor": True}], "actor or time"),
])
def test_no_childless_parents_helper_catches_malformed_actions(app, rows, message):
    with app.app_context():
        user = _user()
        when = datetime(2027, 1, 1)
        for fields in rows:
            actor = user.id if fields.pop("actor", False) else None
            db.session.add(AuditLog(target="config", created_at=when, actor_entity_id=actor, **fields))
            db.session.flush()
        db.session.commit()
        with pytest.raises(AssertionError, match=message):
            assert_no_childless_parents()


@pytest.mark.parametrize("old, new", [(UNSET, ""), ("", UNSET), (None, ""), ("", None)])
def test_blank_to_blank_is_no_change(app, old, new):
    """An endpoint added with ``api_key: ""``, or ``oauth2.client_secret: ""`` removed, records nothing."""
    with app.app_context():
        assert record_changes(("config", "oauth2"), {"oauth2.client_secret": (old, new)}) == []
        assert record_changes(("config", "app"), {"app.name": (old, new)}) == []
    _, tree = _config_rows(app, {"models": [_model("m1")]},
                           {"models": [{**_model("m1"), "endpoints": [{"url": "http://a/v1", "api_key": ""}]}]})
    assert [p[3] for p, _ in tree] == ["endpoints[http://a/v1].api_key"]


def test_a_bool_against_a_number_or_nan_against_nan(app):
    """True == 1 in Python, yet on → 1 is a change; an unchanged .nan is none."""
    assert config_changes({"x": True}, {"x": 1}) == {"x": (True, 1)}
    assert config_changes({"x": 0}, {"x": False}) == {"x": (0, False)}
    assert config_changes({"x": float("nan")}, {"x": float("nan")}) == {}
    with app.app_context():
        assert len(record_changes(("config", "app"), {"app.x": (True, 1)})) == 1


def test_a_model_name_with_a_bracket_is_one_model(app):
    old = {"models": [_model("m]1", input_cost=1)]}
    new = {"models": [_model("m]1", input_cost=2)]}
    _, tree = _config_rows(app, old, new)
    assert [p[1:4] for p, _ in tree] == [("model", "m]1", "input_cost_per_million")]


def test_an_unparsed_url_with_nothing_left_is_masked(app):
    with app.app_context():
        record_changes(("model", "m1"), {"url": (None, f"//u:{URL_SECRET}@")})
        record_changes(("model", "m1"), {"url": (f"//u:{URL_SECRET}@", None)})
        db.session.commit()
        assert [r[4:6] for r in audit_rows()] == [(None, "(set)"), (None, "(cleared)")]
        assert_audit_free_of(URL_SECRET)


def test_an_empty_config_section_has_no_id(app):
    with app.app_context():
        record_audit(("config", ""), "x", 1, 2)
        db.session.commit()
        assert audit_rows()[0][2] is None


def test_a_long_endpoint_key_is_cut_at_the_limit_not_at_its_bracket(app):
    key = "endpoints[https://example.com/" + "p" * 300 + "].api_key"
    with app.app_context():
        record_audit(("model", "m1"), key, 1, 2)
        db.session.commit()
        stored = audit_rows()[0][3]
    assert stored.startswith("endpoints[https://example.com/ppp") and stored.endswith("…")
    assert len(stored) == MAX_VALUE_LENGTH


@pytest.mark.parametrize("path", ["models[m1].description", "models[m1].notice", "models[m1].ack_message",
                                  "app.announcement", "app.graylist_default_notice", "defaults.models.ack_message"])
def test_free_text_config_fields_are_masked(app, path):
    """Typed text could hold a name, an email or a secret: config saves and reloads show it only as changed."""
    def config(text):
        if path.startswith("models["):
            return {"models": [{**_model("m1"), path.rsplit(".", 1)[1]: text}]}
        out = text
        for part in reversed(path.split(".")):
            out = {part: out}
        return out
    # Neither text holds an email or a URL, so only the free-text rule can keep them out.
    _, tree = _config_rows(app, config("Ask Jane Roe first"), config("Please ring twice"))
    assert [(p[4], p[5]) for p, _ in tree] == [(None, "(changed)")]
    with app.app_context():
        assert_audit_free_of("Jane Roe", "ring twice")


def test_the_ghost_is_rendered_as_the_erased_token(app):
    """A model the ghost owns, reassigned: the shared ghost's uuid is never written."""
    with app.app_context():
        ghost = Entity(entity_type="ghost", email=None, name="Erased user", initials="", active=False)
        db.session.add(ghost)
        db.session.commit()
        assert user_ref(ghost) == ERASED_USER_TOKEN
        record_audit(("model", "m1"), "owner", ghost, None)
        db.session.commit()
        assert audit_rows()[0][4] == ERASED_USER_TOKEN
        assert_audit_free_of(str(ghost.uuid))
