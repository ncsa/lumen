"""Audit rows written for a user's chat-history actions (#862).

Each row has category ``chat``, the user as actor and as target, and never holds a
conversation's title or text: only that conversations were deleted, and how many.
A no-op and a rejected request write nothing.
"""
import uuid
from http import HTTPStatus

import pytest
from sqlalchemy import func, select

from lumen.commands import erase_entity_cmd
from lumen.extensions import db, limiter
from lumen.models.conversation import Conversation
from lumen.models.entity import Entity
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


def _row(user, message):
    return ("chat", user["id"], "user", user["uuid"], message)


# ---------------------------------------------------------------------------
# Deleting one conversation
# ---------------------------------------------------------------------------

def test_delete_writes_one_row_without_the_title_or_text(app, auth_client, test_user):
    cid, _ = _conversations(app, test_user["id"], 2)
    resp = auth_client.delete(f"/chat/conversations/{cid}")
    assert resp.status_code == HTTPStatus.OK
    assert _count(app, test_user["id"]) == 1
    assert _rows(app) == [_row(test_user, "deleted a conversation")]


def test_rejected_deletes_write_nothing(app, client, auth_client, test_user, second_user):
    (theirs,) = _conversations(app, second_user["id"])
    assert auth_client.delete(f"/chat/conversations/{theirs}").status_code == HTTPStatus.NOT_FOUND
    assert auth_client.delete(f"/chat/conversations/{uuid.uuid4()}").status_code == HTTPStatus.NOT_FOUND
    with client.session_transaction() as sess:
        sess.clear()
    assert client.delete(f"/chat/conversations/{theirs}").status_code != HTTPStatus.OK
    assert _count(app, second_user["id"]) == 1
    assert _rows(app) == []


def test_a_second_delete_of_the_same_conversation_writes_nothing(app, auth_client, test_user):
    (cid,) = _conversations(app, test_user["id"])
    assert auth_client.delete(f"/chat/conversations/{cid}").status_code == HTTPStatus.OK
    assert auth_client.delete(f"/chat/conversations/{cid}").status_code == HTTPStatus.NOT_FOUND
    assert _rows(app) == [_row(test_user, "deleted a conversation")]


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
    assert _rows(app) == [_row(test_user, "deleted all conversations (3)")]


def test_clear_all_with_nothing_to_delete_writes_nothing(app, auth_client):
    resp = auth_client.delete("/profile/conversations")
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json() == {"deleted": 0}
    assert _rows(app) == []


def test_clear_all_when_logged_out_writes_nothing(app, client, test_user):
    _conversations(app, test_user["id"], 2)
    assert client.delete("/profile/conversations").status_code != HTTPStatus.OK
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
    assert _rows(app) == [_row(test_user, "store_conversations: on → off (3 deleted)")]


def test_turning_storing_on_writes_one_row(app, auth_client, test_user):
    _store(app, test_user["id"], False)
    resp = _set_store(auth_client, True)
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json() == {"store_conversations": True, "deleted": 0}
    with app.app_context():
        assert db.session.get(Entity, test_user["id"]).store_conversations is True
    assert _rows(app) == [_row(test_user, "store_conversations: off → on")]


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
    assert _set_store(client, False).status_code != HTTPStatus.OK
    assert _count(app, test_user["id"]) == 2
    assert _rows(app) == []


# ---------------------------------------------------------------------------
# Erasure
# ---------------------------------------------------------------------------

def test_erasing_a_user_removes_all_their_chat_rows(app, client, test_user, second_user):
    """Every chat row targets the user, so erasure deletes it and only the erasure row is left."""
    with client.session_transaction() as sess:
        sess["entity_uuid"] = second_user["uuid"]
    cid, _ = _conversations(app, second_user["id"], 2)
    assert client.delete(f"/chat/conversations/{cid}").status_code == HTTPStatus.OK
    assert client.delete("/profile/conversations").status_code == HTTPStatus.OK
    _conversations(app, second_user["id"], 1)
    assert _set_store(client, False).status_code == HTTPStatus.OK
    assert _set_store(client, True).status_code == HTTPStatus.OK
    assert _rows(app) == [
        _row(second_user, "deleted a conversation"),
        _row(second_user, "deleted all conversations (1)"),
        _row(second_user, "store_conversations: on → off (1 deleted)"),
        _row(second_user, "store_conversations: off → on"),
    ]
    with app.app_context():
        erased = db.session.get(Entity, second_user["id"])
        traces = (erased.name, erased.email, second_user["uuid"])

    result = app.test_cli_runner().invoke(erase_entity_cmd, [second_user["uuid"], "--yes"])

    assert result.exit_code == 0, result.output
    with app.app_context():
        assert_audit_free_of(*traces)
        assert audit_rows() == [("user", None, "user", None, "a user was erased")]
