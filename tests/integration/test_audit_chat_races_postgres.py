"""Concurrent chat-history requests on PostgreSQL record each real change once (#862).

Each test runs two real requests of one user on threads, so each has its own
session and connection. A barrier holds both just before their first write, after
each has loaded what it is about to change; the second writer then waits on the
first one's row locks and runs against the rows as the first one left them.
"""
import threading
import uuid
from http import HTTPStatus

import pytest
from sqlalchemy import event, func, select

from lumen.extensions import db
from lumen.models.audit_log import AuditLog
from lumen.models.conversation import Conversation
from lumen.models.entity import Entity
from lumen.models.message import Message
from tests.conftest import entity_uuid

from .conftest import pg_app as make_pg_app

pytestmark = pytest.mark.postgres


@pytest.fixture(scope="module")
def pg_app(pg_migrated_isolated):
    with make_pg_app(pg_migrated_isolated[0]) as application:
        application.config["TESTING"] = True
        application.config["WTF_CSRF_ENABLED"] = False
        with application.app_context():
            assert db.engine.dialect.name == "postgresql", "the test app is not on PostgreSQL"
        yield application


def _user_with_conversations(app, n):
    """A user with ``n`` conversations of one message each; returns ``(id, uuid string, conversation uuids)``."""
    with app.app_context():
        user = Entity(entity_type="user", email=f"{uuid.uuid4().hex[:10]}@example.invalid", name="User",
                      initials="US", active=True)
        db.session.add(user)
        db.session.flush()
        convs = []
        for _ in range(n):
            conv = Conversation(entity_id=user.id, title="Chat", model="test-model")
            db.session.add(conv)
            db.session.flush()
            db.session.add(Message(conversation_id=conv.id, role="user", content="hello"))
            convs.append(str(conv.uuid))
        db.session.commit()
        return user.id, str(user.uuid), convs


def _client_as(app, user_id):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["entity_uuid"] = entity_uuid(app, user_id)
    return client


@pytest.fixture
def wait_before(pg_app):
    """Hold both requests at their first SQL statement that starts with the given prefix.

    Returns a function taking that prefix (for example ``"DELETE FROM conversations"``).
    Everything a request ran before it, including loading the rows it is about to
    change, has already happened when both are released.
    """
    listeners = []

    def install(prefix):
        barrier = threading.Barrier(2, timeout=30)
        waited = set()

        def hold(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith(prefix) and threading.get_ident() not in waited:
                waited.add(threading.get_ident())
                barrier.wait()

        with pg_app.app_context():
            engine = db.engine
        event.listen(engine, "before_cursor_execute", hold)
        listeners.append((engine, hold))

    yield install
    for engine, hold in listeners:
        event.remove(engine, "before_cursor_execute", hold)


def _run_together(requests):
    """Run each zero-argument callable on its own thread; returns their results in order."""
    results = [None] * len(requests)

    def run(i):
        results[i] = requests[i]()

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(requests))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads), "a request never finished"
    return results


def _chat_messages(app, user_uuid):
    with app.app_context():
        return db.session.execute(
            select(AuditLog.message).where(AuditLog.category == "chat", AuditLog.target_type == "user",
                                           AuditLog.target_ref == user_uuid).order_by(AuditLog.id)
        ).scalars().all()


def _conversation_count(app, user_id):
    with app.app_context():
        return db.session.execute(
            select(func.count()).select_from(Conversation).where(Conversation.entity_id == user_id)
        ).scalar_one()


def test_two_concurrent_deletes_of_one_conversation_record_one_row(pg_app, wait_before):
    """Both requests have found the conversation before either deletes it; only the one that did records it."""
    user_id, user_uuid, (cid, _) = _user_with_conversations(pg_app, 2)
    wait_before("DELETE FROM CONVERSATIONS")
    clients = [_client_as(pg_app, user_id) for _ in range(2)]

    responses = _run_together([lambda c=c: c.delete(f"/chat/conversations/{cid}") for c in clients])

    assert sorted(r.status_code for r in responses) == [HTTPStatus.OK, HTTPStatus.NOT_FOUND]
    assert _conversation_count(pg_app, user_id) == 1
    assert _chat_messages(pg_app, user_uuid) == ["deleted a conversation"]


def test_two_concurrent_clear_alls_record_the_conversations_once(pg_app, wait_before):
    """Of two purges that start together, one deletes all 3 and records it; the other deletes nothing."""
    user_id, user_uuid, _ = _user_with_conversations(pg_app, 3)
    wait_before("DELETE FROM MESSAGES")
    clients = [_client_as(pg_app, user_id) for _ in range(2)]

    responses = _run_together([lambda c=c: c.delete("/profile/conversations") for c in clients])

    assert [r.status_code for r in responses] == [HTTPStatus.OK, HTTPStatus.OK]
    assert sorted(r.get_json()["deleted"] for r in responses) == [0, 3]
    assert _conversation_count(pg_app, user_id) == 0
    assert _chat_messages(pg_app, user_uuid) == ["deleted all conversations (3)"]


def test_two_concurrent_store_off_toggles_record_one_change(pg_app, wait_before):
    """Both requests have loaded the user (storing on) before either writes; only the one that turned it off records it."""
    user_id, user_uuid, _ = _user_with_conversations(pg_app, 3)
    wait_before("UPDATE ENTITIES SET STORE_CONVERSATIONS")
    clients = [_client_as(pg_app, user_id) for _ in range(2)]

    responses = _run_together([
        lambda c=c: c.post("/profile/settings/store-conversations", json={"enabled": False}) for c in clients
    ])

    assert [r.status_code for r in responses] == [HTTPStatus.OK, HTTPStatus.OK]
    assert sorted(r.get_json()["deleted"] for r in responses) == [0, 3]
    assert _conversation_count(pg_app, user_id) == 0
    assert _chat_messages(pg_app, user_uuid) == ["store_conversations: on → off (3 deleted)"]
    with pg_app.app_context():
        assert db.session.get(Entity, user_id).store_conversations is False
