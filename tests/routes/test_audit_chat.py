"""Audit rows written for a user's chat-history actions (#862).

Each row has the user as actor and as target (``user / <uuid>``), and never holds a
conversation's title or text: only that conversations were deleted, and how many.
A no-op and a rejected request write nothing.
"""
import uuid
from http import HTTPStatus
from urllib.parse import urlsplit

import pytest
from sqlalchemy import func, select

from lumen.blueprints.chat import routes as chat_routes
from lumen.commands import erase_entity_cmd
from lumen.extensions import db, limiter
from lumen.models.conversation import Conversation
from lumen.models.entity import Entity
from lumen.models.entity_limit import EntityLimit
from lumen.models.message import Message
from tests.conftest import assert_audit_free_of, audit_rows

TITLE = "chat-title-secret-QW7R"
TEXT = "chat-text-secret-PL3M"


@pytest.fixture(autouse=True)
def _fresh_limits(app):
    """The chat limiter keeps in-memory buckets across tests; start each test clean."""
    with app.app_context():
        limiter.reset()
    yield
    with app.app_context():
        limiter.reset()


def _rows(app):
    """Every audit row, after checking that none holds a user's name or email or a chat's text."""
    with app.app_context():
        users = db.session.execute(select(Entity).where(Entity.entity_type == "user")).scalars().all()
        assert_audit_free_of(*users, TITLE, TEXT)
        return audit_rows()


def _conversations(app, entity_id, n=1):
    """``n`` conversations with one message each; returns their uuids."""
    with app.app_context():
        uuids = []
        for _ in range(n):
            conv = Conversation(entity_id=entity_id, title=TITLE, model="test-model")
            db.session.add(conv)
            db.session.flush()
            db.session.add(Message(conversation_id=conv.id, role="user", content=TEXT))
            uuids.append(str(conv.uuid))
        db.session.commit()
        return uuids


def _assert_sent_to_login(resp):
    """A logged-out request is redirected to the landing page before it touches anything."""
    assert resp.status_code == HTTPStatus.FOUND
    assert urlsplit(resp.headers["Location"]).path == "/"


def _count(app, entity_id):
    with app.app_context():
        return db.session.execute(
            select(func.count()).select_from(Conversation).where(Conversation.entity_id == entity_id)
        ).scalar_one()


def _store(app, entity_id, value):
    with app.app_context():
        db.session.get(Entity, entity_id).store_conversations = value
        db.session.commit()


@pytest.fixture
def second_user(app):
    with app.app_context():
        e = Entity(entity_type="user", email="bertha.second@example.com", name="Bertha Second",
                   initials="BS", active=True)
        db.session.add(e)
        db.session.commit()
        return {"id": e.id, "uuid": str(e.uuid)}


def _row(user, key, old=None, new=None, note=None):
    """A chat row as audit_rows gives it: the user as actor and as target."""
    return (user["id"], "user", user["uuid"], key, old, new, note)


DELETED = ("conversation", None, "(deleted)")


# ---------------------------------------------------------------------------
# Deleting one conversation
# ---------------------------------------------------------------------------

def test_delete_writes_one_row_without_the_title_or_text(app, auth_client, test_user):
    cid, _ = _conversations(app, test_user["id"], 2)
    resp = auth_client.delete(f"/chat/conversations/{cid}")
    assert resp.status_code == HTTPStatus.OK
    assert _count(app, test_user["id"]) == 1
    with app.app_context():
        # Its messages go too, also on SQLite, where no foreign key cascades them.
        assert db.session.execute(select(func.count()).select_from(Message)).scalar_one() == 1
    assert _rows(app) == [_row(test_user, *DELETED)]


def test_rejected_deletes_write_nothing(app, client, auth_client, test_user, second_user):
    (theirs,) = _conversations(app, second_user["id"])
    resp = auth_client.delete(f"/chat/conversations/{theirs}")
    assert resp.status_code == HTTPStatus.NOT_FOUND
    resp = auth_client.delete(f"/chat/conversations/{uuid.uuid4()}")
    assert resp.status_code == HTTPStatus.NOT_FOUND
    with client.session_transaction() as sess:
        sess.clear()
    resp = client.delete(f"/chat/conversations/{theirs}")
    _assert_sent_to_login(resp)
    assert _count(app, second_user["id"]) == 1
    assert _rows(app) == []


def test_a_second_delete_of_the_same_conversation_writes_nothing(app, auth_client, test_user):
    (cid,) = _conversations(app, test_user["id"])
    resp = auth_client.delete(f"/chat/conversations/{cid}")
    assert resp.status_code == HTTPStatus.OK
    resp = auth_client.delete(f"/chat/conversations/{cid}")
    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert _rows(app) == [_row(test_user, *DELETED)]


# ---------------------------------------------------------------------------
# Clearing all conversations
# ---------------------------------------------------------------------------

def test_clear_all_writes_one_row_with_the_count(app, auth_client, test_user, second_user):
    _conversations(app, test_user["id"], 3)
    _conversations(app, second_user["id"])
    resp = auth_client.delete("/profile/conversations")
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json() == {"deleted": 3}
    assert _count(app, second_user["id"]) == 1
    assert _rows(app) == [_row(test_user, "conversations", "3", "0")]


def test_clear_all_with_nothing_to_delete_writes_nothing(app, auth_client):
    resp = auth_client.delete("/profile/conversations")
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json() == {"deleted": 0}
    assert _rows(app) == []


def test_clear_all_when_logged_out_writes_nothing(app, client, test_user):
    _conversations(app, test_user["id"], 2)
    resp = client.delete("/profile/conversations")
    _assert_sent_to_login(resp)
    assert _count(app, test_user["id"]) == 2
    assert _rows(app) == []


# ---------------------------------------------------------------------------
# Storing conversations on / off
# ---------------------------------------------------------------------------

def _set_store(client, enabled):
    return client.post("/profile/settings/store-conversations", json={"enabled": enabled})


def test_turning_storing_off_writes_one_row_with_the_purge_count(app, auth_client, test_user):
    _conversations(app, test_user["id"], 3)
    resp = _set_store(auth_client, False)
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json() == {"store_conversations": False, "deleted": 3}
    assert _count(app, test_user["id"]) == 0
    assert _rows(app) == [_row(test_user, "store_conversations", "on", "off", "3 conversations deleted")]


def test_turning_storing_on_writes_one_row(app, auth_client, test_user):
    _store(app, test_user["id"], False)
    resp = _set_store(auth_client, True)
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json() == {"store_conversations": True, "deleted": 0}
    with app.app_context():
        assert db.session.get(Entity, test_user["id"]).store_conversations is True
    assert _rows(app) == [_row(test_user, "store_conversations", "off", "on")]


@pytest.mark.parametrize("value", [True, False])
def test_a_noop_toggle_writes_nothing(app, auth_client, test_user, value):
    _store(app, test_user["id"], value)
    resp = _set_store(auth_client, value)
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json() == {"store_conversations": value, "deleted": 0}
    assert _rows(app) == []


@pytest.mark.parametrize("payload", [{}, {"enabled": "false"}, {"enabled": 0}, {"enabled": None}])
def test_rejected_toggles_write_nothing(app, auth_client, test_user, payload):
    _conversations(app, test_user["id"], 2)
    resp = auth_client.post("/profile/settings/store-conversations", json=payload)
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert _count(app, test_user["id"]) == 2
    assert _rows(app) == []


def test_toggle_when_logged_out_writes_nothing(app, client, test_user):
    _conversations(app, test_user["id"], 2)
    resp = _set_store(client, False)
    _assert_sent_to_login(resp)
    assert _count(app, test_user["id"]) == 2
    assert _rows(app) == []


def _fake_stream(messages, model, **kwargs):
    """A model reply of one chunk, then the final tuple, as send_message_stream yields them."""
    yield "Hello", None, None
    yield None, None, {
        "reply": "Hello", "model": "test-model", "input_tokens": 1, "output_tokens": 1, "thinking": None,
        "thinking_tokens": None, "cost": 0.0, "duration": 0.1, "time_to_first_token": 0.05, "output_speed": 10.0,
    }


def test_a_repeat_disable_that_purges_a_late_saved_chat_records_the_purge(
    app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch,
):
    """A chat stream started while storing was on saves its conversation after storing was turned off.

    The flag does not change on the second disable, but its purge deletes that
    conversation, so it writes one row for the deletion and nothing about the flag.
    """
    with app.app_context():
        db.session.add(EntityLimit(entity_id=test_user["id"], max_coins=-2, refresh_coins=0, starting_coins=0))
        db.session.commit()
    monkeypatch.setattr(chat_routes, "send_message_stream", _fake_stream)

    stream = auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": TEXT}], "model": test_model["model_name"],
    })
    assert stream.status_code == HTTPStatus.OK
    assert stream.is_streamed
    try:
        body = iter(stream.response)
        first = next(body)
        assert b'"chunk"' in first
        # The stream is paused after its first chunk while storing is turned off.
        resp = _set_store(auth_client, False)
        assert resp.status_code == HTTPStatus.OK
        assert resp.get_json() == {"store_conversations": False, "deleted": 0}
        rest = b"".join(body)
        assert b'"conversation_id"' in rest
    finally:
        stream.close()
    assert _count(app, test_user["id"]) == 1

    resp = _set_store(auth_client, False)

    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json() == {"store_conversations": False, "deleted": 1}
    assert _count(app, test_user["id"]) == 0
    assert _rows(app) == [
        _row(test_user, "store_conversations", "on", "off"),
        _row(test_user, "conversations", "1", "0"),
    ]


# ---------------------------------------------------------------------------
# Erasure
# ---------------------------------------------------------------------------

def test_erasing_a_user_removes_all_their_chat_rows(app, client, test_user, second_user):
    """Every chat row targets the user, so erasure deletes it and only the erasure row is left."""
    with client.session_transaction() as sess:
        sess["entity_uuid"] = second_user["uuid"]
    cid, _ = _conversations(app, second_user["id"], 2)
    resp = client.delete(f"/chat/conversations/{cid}")
    assert resp.status_code == HTTPStatus.OK
    resp = client.delete("/profile/conversations")
    assert resp.status_code == HTTPStatus.OK
    _conversations(app, second_user["id"], 1)
    resp = _set_store(client, False)
    assert resp.status_code == HTTPStatus.OK
    resp = _set_store(client, True)
    assert resp.status_code == HTTPStatus.OK
    assert _rows(app) == [
        _row(second_user, *DELETED),
        _row(second_user, "conversations", "1", "0"),
        _row(second_user, "store_conversations", "on", "off", "1 conversation deleted"),
        _row(second_user, "store_conversations", "off", "on"),
    ]
    with app.app_context():
        erased = db.session.get(Entity, second_user["id"])
        traces = (erased.name, erased.email, second_user["uuid"])

    result = app.test_cli_runner().invoke(erase_entity_cmd, [second_user["uuid"], "--yes"])

    assert result.exit_code == 0, result.output
    with app.app_context():
        assert_audit_free_of(*traces)
        assert audit_rows() == [(None, "user", None, "erased", None, None, None)]
