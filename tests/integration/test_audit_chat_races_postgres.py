"""Concurrent chat-history requests on PostgreSQL record each real change once (#862).

Each test runs two real requests of one user on threads, so each has its own
session and connection. A barrier holds both just before their first write, after
each has loaded what it is about to change; the second writer then waits on the
first one's row locks and runs against the rows as the first one left them.
"""
import threading
import time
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
        return barrier

    yield install
    for engine, hold in listeners:
        event.remove(engine, "before_cursor_execute", hold)


def _run_together(requests, barrier=None):
    """Run each zero-argument callable on its own thread; returns their results in order.

    A request that raises aborts ``barrier`` (so the other one is not left waiting
    on it) and its exception is re-raised here with its own traceback.
    """
    results = [None] * len(requests)
    errors = []

    def run(i):
        try:
            results[i] = requests[i]()
        except BaseException as exc:
            errors.append(exc)
            if barrier is not None:
                barrier.abort()

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(requests))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads), "a request never finished"
    if errors:
        raise errors[0]
    return results


def _chat_rows(app, user_uuid):
    with app.app_context():
        return db.session.execute(
            select(AuditLog.key, AuditLog.old_value, AuditLog.new_value, AuditLog.note)
            .where(AuditLog.target == "user", AuditLog.target_ref == user_uuid).order_by(AuditLog.id)
        ).all()


def _conversation_count(app, user_id):
    with app.app_context():
        return db.session.execute(
            select(func.count()).select_from(Conversation).where(Conversation.entity_id == user_id)
        ).scalar_one()


def test_two_concurrent_deletes_of_one_conversation_record_one_row(pg_app, wait_before):
    """Both requests have found the conversation before either deletes it; only the one that did records it."""
    user_id, user_uuid, (cid, _) = _user_with_conversations(pg_app, 2)
    barrier = wait_before("DELETE FROM MESSAGES")
    clients = [_client_as(pg_app, user_id) for _ in range(2)]

    responses = _run_together([lambda c=c: c.delete(f"/chat/conversations/{cid}") for c in clients], barrier)

    assert sorted(r.status_code for r in responses) == [HTTPStatus.OK, HTTPStatus.NOT_FOUND]
    assert _conversation_count(pg_app, user_id) == 1
    assert _chat_rows(pg_app, user_uuid) == [("conversation", None, "(deleted)", None)]


def test_two_concurrent_clear_alls_record_the_conversations_once(pg_app, wait_before):
    """Of two purges that start together, one deletes all 3 and records it; the other deletes nothing."""
    user_id, user_uuid, _ = _user_with_conversations(pg_app, 3)
    barrier = wait_before("DELETE FROM MESSAGES")
    clients = [_client_as(pg_app, user_id) for _ in range(2)]

    responses = _run_together([lambda c=c: c.delete("/profile/conversations") for c in clients], barrier)

    assert [r.status_code for r in responses] == [HTTPStatus.OK, HTTPStatus.OK]
    assert sorted(r.get_json()["deleted"] for r in responses) == [0, 3]
    assert _conversation_count(pg_app, user_id) == 0
    assert _chat_rows(pg_app, user_uuid) == [("conversations", "3", "0", None)]


def test_two_concurrent_store_off_toggles_record_one_change(pg_app, wait_before):
    """Both requests reach the guarded UPDATE with storing on; only the one that turned it off records it."""
    user_id, user_uuid, _ = _user_with_conversations(pg_app, 3)
    barrier = wait_before("UPDATE ENTITIES SET STORE_CONVERSATIONS")
    clients = [_client_as(pg_app, user_id) for _ in range(2)]

    responses = _run_together([
        lambda c=c: c.post("/profile/settings/store-conversations", json={"enabled": False}) for c in clients
    ], barrier)

    assert [r.status_code for r in responses] == [HTTPStatus.OK, HTTPStatus.OK]
    assert sorted(r.get_json()["deleted"] for r in responses) == [0, 3]
    assert _conversation_count(pg_app, user_id) == 0
    assert _chat_rows(pg_app, user_uuid) == [("store_conversations", "on", "off", "3 conversations deleted")]
    with pg_app.app_context():
        assert db.session.get(Entity, user_id).store_conversations is False


def test_a_delete_racing_a_clear_all_takes_the_locks_in_the_same_order(pg_app):
    """A single delete and a clear-all of the same user never deadlock.

    The clear-all deletes the user's messages first and then the conversations.
    The single delete starts only after the clear-all has locked the messages, and
    the clear-all goes on to the conversations only once the single delete has sent
    its first DELETE. Deleting the conversation first (its messages then go by
    ON DELETE CASCADE) takes the locks in the opposite order: each request then
    waits on a row the other holds, and PostgreSQL aborts one with a deadlock.
    """
    user_id, user_uuid, convs = _user_with_conversations(pg_app, 3)
    cid = convs[0]
    purge_locked_messages = threading.Event()
    delete_started = threading.Event()

    def order(conn, cursor, statement, parameters, context, executemany):
        sql = statement.lstrip().upper()
        role = threading.current_thread().name
        if role == "delete" and sql.startswith("DELETE FROM") and not delete_started.is_set():
            assert purge_locked_messages.wait(30), "the clear-all never deleted the messages"
            delete_started.set()
        elif role == "purge" and sql.startswith("DELETE FROM CONVERSATIONS"):
            assert delete_started.wait(30), "the single delete never started"
            time.sleep(0.5)  # let the single delete's first DELETE reach its row lock

    def mark(conn, cursor, statement, parameters, context, executemany):
        if threading.current_thread().name == "purge" and statement.lstrip().upper().startswith("DELETE FROM MESSAGES"):
            purge_locked_messages.set()

    with pg_app.app_context():
        engine = db.engine
    event.listen(engine, "before_cursor_execute", order)
    event.listen(engine, "after_cursor_execute", mark)
    deleter, purger = _client_as(pg_app, user_id), _client_as(pg_app, user_id)
    results, errors = {}, []

    def run(name, call):
        try:
            results[name] = call()
        except BaseException as exc:
            errors.append(exc)
            purge_locked_messages.set()
            delete_started.set()

    threads = [
        threading.Thread(target=run, name="delete", args=("delete", lambda: deleter.delete(f"/chat/conversations/{cid}"))),
        threading.Thread(target=run, name="purge", args=("purge", lambda: purger.delete("/profile/conversations"))),
    ]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
    finally:
        event.remove(engine, "before_cursor_execute", order)
        event.remove(engine, "after_cursor_execute", mark)
    assert not any(thread.is_alive() for thread in threads), "a request never finished"
    if errors:
        raise errors[0]

    # The clear-all locked the messages first, so the single delete waits for it,
    # then finds the conversation gone and writes nothing.
    assert results["purge"].status_code == HTTPStatus.OK
    assert results["purge"].get_json() == {"deleted": 3}
    assert results["delete"].status_code == HTTPStatus.NOT_FOUND
    assert _conversation_count(pg_app, user_id) == 0
    with pg_app.app_context():
        assert db.session.execute(
            select(func.count()).select_from(Message).join(Conversation, isouter=True)
            .where(Conversation.id.is_(None))
        ).scalar_one() == 0
    assert _chat_rows(pg_app, user_uuid) == [("conversations", "3", "0", None)]
