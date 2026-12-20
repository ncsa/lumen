"""Tests for chat routes (conversations, stream validation, access control)."""
import json
import uuid
from datetime import datetime, timedelta, timezone
from http import HTTPStatus

import pytest


@pytest.fixture(autouse=True)
def _fresh_chat_rate_limit(app):
    """Give each test the full /chat/stream budget, and leave it clean.

    The limiter's in-memory storage outlives a test, and every test's user is
    entity 1, so without a reset these tests share one bucket with whatever
    chat requests ran before them and fail with 429 depending on test order.
    """
    from lumen.extensions import limiter
    limiter.reset()
    yield
    limiter.reset()


def _grant_unlimited_pool(app, entity_id):
    from lumen.extensions import db
    from lumen.models.entity_limit import EntityLimit
    db.session.add(EntityLimit(
        entity_id=entity_id, max_coins=-2, refresh_coins=0, starting_coins=0,
    ))
    db.session.commit()


def test_list_conversations_empty(auth_client):
    resp = auth_client.get("/chat/conversations")
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json()["conversations"] == []


def test_list_conversations_with_data(app, auth_client, test_user):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.conversation import Conversation
        conv = Conversation(entity_id=test_user["id"], title="Test Chat", model="test-model")
        db.session.add(conv)
        db.session.commit()

    resp = auth_client.get("/chat/conversations")
    data = resp.get_json()
    assert resp.status_code == HTTPStatus.OK
    assert len(data["conversations"]) == 1
    assert data["conversations"][0]["title"] == "Test Chat"
    assert data["conversations"][0]["model"] == "test-model"


# Sidebar previews. The scenarios below take (app, client, entity_id) so the
# PostgreSQL integration tests can run them unchanged against a real database.

SIDEBAR_T0 = datetime(2026, 1, 1, 12, 0, 0)


def _seed_conversation(app, entity_id, updated_at, messages):
    """A conversation with ``messages`` as (content, created_at), inserted in order."""
    from lumen.extensions import db
    from lumen.models.conversation import Conversation
    from lumen.models.message import Message
    with app.app_context():
        conv = Conversation(entity_id=entity_id, title="Sidebar", model="test-model",
                            updated_at=updated_at)
        db.session.add(conv)
        db.session.flush()
        for content, created_at in messages:
            db.session.add(Message(conversation_id=conv.id, role="user",
                                   content=content, created_at=created_at))
            db.session.flush()
        db.session.commit()
        return str(conv.uuid)


def _seed_conversations(app, entity_id, n):
    """``n`` empty conversations, one second apart from SIDEBAR_T0, in one commit."""
    from lumen.extensions import db
    from lumen.models.conversation import Conversation
    with app.app_context():
        convs = [Conversation(entity_id=entity_id, title="Sidebar", model="test-model",
                              updated_at=SIDEBAR_T0 + timedelta(seconds=i))
                 for i in range(n)]
        db.session.add_all(convs)
        db.session.commit()
        return [str(c.uuid) for c in convs]


def _previews(client, query=""):
    resp = client.get(f"/chat/conversations{query}")
    assert resp.status_code == HTTPStatus.OK
    data = resp.get_json()
    return {c["id"]: c["last_message_preview"] for c in data["conversations"]}, data["has_more"]


def sidebar_newest_message(app, client, entity_id):
    t = [SIDEBAR_T0 + timedelta(minutes=i) for i in range(4)]
    a = _seed_conversation(app, entity_id, t[3], [("a0", t[0]), ("a2", t[2]), ("a1", t[1])])
    b = _seed_conversation(app, entity_id, t[3], [("b0", t[0]), ("b3", t[3]), ("b1", t[1])])
    previews, _ = _previews(client)
    assert previews == {a: "a2", b: "b3"}


def sidebar_truncates_to_60_characters(app, client, entity_id):
    content = "naïve café ✓ " * 10
    conv = _seed_conversation(app, entity_id, SIDEBAR_T0, [(content, SIDEBAR_T0)])
    previews, _ = _previews(client)
    assert previews[conv] == content[:60]
    assert len(previews[conv]) == 60


def sidebar_empty_conversation(app, client, entity_id):
    conv = _seed_conversation(app, entity_id, SIDEBAR_T0, [])
    previews, _ = _previews(client)
    assert previews == {conv: ""}


def sidebar_created_at_tie_takes_highest_id(app, client, entity_id):
    conv = _seed_conversation(app, entity_id, SIDEBAR_T0, [
        ("lower id", SIDEBAR_T0), ("higher id", SIDEBAR_T0), ("older", SIDEBAR_T0 - timedelta(minutes=1)),
    ])
    previews, _ = _previews(client)
    assert previews == {conv: "higher id"}


def sidebar_ignores_conversations_outside_the_page(app, client, entity_id):
    t = [SIDEBAR_T0 + timedelta(minutes=i) for i in range(4)]
    old = _seed_conversation(app, entity_id, t[1], [("old newest", t[3]), ("old older", t[0])])
    new = _seed_conversation(app, entity_id, t[2], [("new newest", t[2]), ("new older", t[0])])

    previews, has_more = _previews(client, "?limit=1")
    assert previews == {new: "new newest"}
    assert has_more is True

    previews, has_more = _previews(client, f"?limit=1&before={new}")
    assert previews == {old: "old newest"}
    assert has_more is False


def conversation_list_caps_limit_at_200(app, client, entity_id):
    ids = _seed_conversations(app, entity_id, 205)
    newest_first = ids[::-1]

    for limit in (200, 1000):
        previews, has_more = _previews(client, f"?limit={limit}")
        assert list(previews) == newest_first[:200]
        assert has_more is True

    previews, has_more = _previews(client, f"?limit=200&before={newest_first[199]}")
    assert list(previews) == newest_first[200:]
    assert has_more is False


def test_sidebar_preview_is_the_newest_message(app, auth_client, test_user):
    sidebar_newest_message(app, auth_client, test_user["id"])


def test_sidebar_preview_truncates_multibyte_to_60_characters(app, auth_client, test_user):
    sidebar_truncates_to_60_characters(app, auth_client, test_user["id"])


def test_sidebar_preview_of_empty_conversation_is_blank(app, auth_client, test_user):
    sidebar_empty_conversation(app, auth_client, test_user["id"])


def test_sidebar_preview_tie_on_created_at_takes_highest_id(app, auth_client, test_user):
    sidebar_created_at_tie_takes_highest_id(app, auth_client, test_user["id"])


def test_sidebar_preview_ignores_conversations_outside_the_page(app, auth_client, test_user):
    sidebar_ignores_conversations_outside_the_page(app, auth_client, test_user["id"])


def test_conversation_list_caps_limit_at_200(app, auth_client, test_user):
    conversation_list_caps_limit_at_200(app, auth_client, test_user["id"])


def test_sidebar_preview_query_is_bounded_to_the_page(app, auth_client, test_user):
    """The preview query filters its aggregate by the page and never loads full rows."""
    from sqlalchemy import event

    from lumen.extensions import db
    conv = _seed_conversation(app, test_user["id"], SIDEBAR_T0, [("hello", SIDEBAR_T0)])
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    with app.app_context():
        engine = db.engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        previews, _ = _previews(auth_client)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert previews == {conv: "hello"}
    message_sql = [s for s in statements if "FROM messages" in s]
    assert len(message_sql) == 1
    select_list = message_sql[0].split("FROM messages")[0]
    assert "messages.thinking" not in select_list
    assert "messages.role" not in select_list
    # Filtered by the page both inside the GROUP BY subquery, before the
    # aggregate, and on the outer select, so neither side scans all messages.
    inner, outer = message_sql[0].split("GROUP BY")
    assert " IN " in inner.split("FROM messages")[-1]
    assert " IN " in outer


def test_get_conversation_messages_not_found(auth_client):
    resp = auth_client.get(f"/chat/conversations/{uuid.uuid4()}/messages")
    assert resp.status_code == HTTPStatus.NOT_FOUND


def _own_conversation(app, entity_id, title="Mine"):
    """A conversation with one message; returns (integer id, uuid string)."""
    from lumen.extensions import db
    from lumen.models.conversation import Conversation
    from lumen.models.message import Message
    with app.app_context():
        conv = Conversation(entity_id=entity_id, title=title, model="test-model")
        db.session.add(conv)
        db.session.flush()
        db.session.add(Message(conversation_id=conv.id, role="user", content="hello"))
        db.session.commit()
        return conv.id, str(conv.uuid)


def _conversation_exists(app, conv_id):
    from lumen.extensions import db
    from lumen.models.conversation import Conversation
    with app.app_context():
        return db.session.get(Conversation, conv_id) is not None


def test_conversation_routes_refuse_integer_ids(app, auth_client, test_user):
    """Conversations are addressed by uuid only: the integer id of the caller's own one 404s."""
    conv_id, _ = _own_conversation(app, test_user["id"])
    assert auth_client.get(f"/chat/conversations/{conv_id}/messages").status_code == HTTPStatus.NOT_FOUND
    assert auth_client.delete(f"/chat/conversations/{conv_id}").status_code == HTTPStatus.NOT_FOUND
    assert _conversation_exists(app, conv_id)


def test_conversation_of_another_user_is_not_found(app, auth_client, admin_user):
    conv_id, conv_uuid = _own_conversation(app, admin_user["id"], title="Not yours")
    assert auth_client.get(f"/chat/conversations/{conv_uuid}/messages").status_code == HTTPStatus.NOT_FOUND
    assert auth_client.delete(f"/chat/conversations/{conv_uuid}").status_code == HTTPStatus.NOT_FOUND
    assert _conversation_exists(app, conv_id)


def test_sidebar_lists_uuids_not_integer_ids(app, auth_client, test_user):
    conv_id, conv_uuid = _own_conversation(app, test_user["id"])
    data = auth_client.get("/chat/conversations").get_json()
    assert [c["id"] for c in data["conversations"]] == [conv_uuid]
    assert conv_id not in [c["id"] for c in data["conversations"]]


def test_sidebar_before_anchor_ignores_integer_ids(app, auth_client, test_user):
    """An integer ``before`` is not an anchor any more: it is ignored, so the first page comes back."""
    conv_id, conv_uuid = _own_conversation(app, test_user["id"])
    data = auth_client.get(f"/chat/conversations?before={conv_id}").get_json()
    assert [c["id"] for c in data["conversations"]] == [conv_uuid]


def test_get_conversation_messages(app, auth_client, test_user):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.conversation import Conversation
        from lumen.models.message import Message
        conv = Conversation(entity_id=test_user["id"], title="Test", model="test-model")
        db.session.add(conv)
        db.session.flush()
        db.session.add(Message(conversation_id=conv.id, role="user", content="hello"))
        db.session.add(Message(
            conversation_id=conv.id, role="assistant", content="hi",
            input_tokens=5, output_tokens=3,
        ))
        db.session.commit()
        conv_uuid = conv.uuid

    resp = auth_client.get(f"/chat/conversations/{conv_uuid}/messages")
    assert resp.status_code == HTTPStatus.OK
    data = resp.get_json()
    assert len(data["messages"]) == 2
    assert data["messages"][0]["role"] == "user"
    assert "meta" in data["messages"][1]


def test_delete_conversation_not_found(auth_client):
    resp = auth_client.delete(f"/chat/conversations/{uuid.uuid4()}")
    assert resp.status_code == HTTPStatus.NOT_FOUND


def test_delete_conversation(app, auth_client, test_user):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.conversation import Conversation
        from lumen.models.message import Message
        conv = Conversation(entity_id=test_user["id"], title="Gone", model="test-model")
        db.session.add(conv)
        db.session.flush()
        db.session.add(Message(conversation_id=conv.id, role="user", content="hello"))
        db.session.commit()
        conv_id, conv_uuid = conv.id, conv.uuid

    resp = auth_client.delete(f"/chat/conversations/{conv_uuid}")
    assert resp.status_code == HTTPStatus.OK
    assert resp.get_json()["ok"] is True

    with app.app_context():
        from lumen.extensions import db
        from lumen.models.conversation import Conversation
        assert db.session.get(Conversation, conv_id) is None


def test_chat_stream_no_body(auth_client):
    resp = auth_client.post("/chat/stream", content_type="application/json", data="")
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_chat_stream_missing_model_and_messages(auth_client):
    resp = auth_client.post("/chat/stream", json={})
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_chat_stream_missing_model(auth_client):
    resp = auth_client.post("/chat/stream", json={"messages": [{"role": "user", "content": "hi"}]})
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_chat_stream_model_but_no_messages(auth_client, test_model):
    """model provided but messages list omitted → 400."""
    resp = auth_client.post("/chat/stream", json={"model": test_model["model_name"]})
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_chat_stream_unknown_model(auth_client):
    resp = auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}],
        "model": "no-such-model",
    })
    assert resp.status_code == HTTPStatus.BAD_REQUEST


# ── Access control ────────────────────────────────────────────────────────────

def test_chat_stream_owned_model_403(app, auth_client, test_user, test_model):
    """A model owned by another user is blocked for the non-owner."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        from tests.conftest import set_model_owner
        _grant_unlimited_pool(app, test_user["id"])
        owner = Entity(entity_type="user", email="owner@example.com", name="Owner", active=True)
        db.session.add(owner)
        db.session.commit()
        set_model_owner(test_model["id"], owner.id)

    resp = auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}],
        "model": test_model["model_name"],
    })
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_chat_stream_ack_no_consent_403(app, auth_client, test_user, test_model):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_config import ModelConfig
        _grant_unlimited_pool(app, test_user["id"])
        db.session.get(ModelConfig, test_model["id"]).needs_ack = True
        db.session.commit()

    resp = auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}],
        "model": test_model["model_name"],
    })
    assert resp.status_code == HTTPStatus.FORBIDDEN


def test_chat_stream_ack_with_consent_passes_access(
    app, auth_client, test_user, test_model, test_model_endpoint,
):
    """needs_ack + consent clears the access gate (stream starts, fails at LLM level).

    Asserted as OK rather than "not FORBIDDEN": the failure this test guards
    against is the access gate refusing a consented user, but "not 403" is also
    satisfied by a 500 from a view that crashed after the gate, which would
    certify the opposite of what the name claims.
    """
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity_model_consent import EntityModelConsent
        from lumen.models.model_config import ModelConfig
        _grant_unlimited_pool(app, test_user["id"])
        db.session.get(ModelConfig, test_model["id"]).needs_ack = True
        db.session.add(EntityModelConsent(
            entity_id=test_user["id"],
            model_config_id=test_model["id"],
            consented_at=datetime.now(timezone.utc).replace(tzinfo=None),
        ))
        db.session.commit()

    resp = auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}],
        "model": test_model["model_name"],
    })
    assert resp.status_code == HTTPStatus.OK
    resp.close()


def test_chat_stream_holds_no_connection_at_yields(app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch):
    """The streaming generator must not hold a DB connection while suspended at
    a yield. If the client disconnects while an event is in flight, the
    generator is never closed, teardown never runs, and any connection checked
    out at that point stays checked out until the process restarts."""
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        from lumen.extensions import db
        pool = db.engine.pool

    def fake_stream(messages, model, entity_id=None, source="chat", effective=None, model_config_id=None, resolved=None):
        # The real send_message_stream runs context-free between yields; its
        # DB phases each push their own short-lived app context.
        yield "Hello", None, None
        yield None, None, {
            "reply": "Hello",
            "model": "test-model",
            "input_tokens": 1,
            "output_tokens": 1,
            "thinking": None,
            "thinking_tokens": None,
            "cost": 0.0,
            "duration": 0.1,
            "time_to_first_token": 0.05,
            "output_speed": 10.0,
        }

    from lumen.blueprints.chat import routes as chat_routes
    monkeypatch.setattr(chat_routes, "send_message_stream", fake_stream)

    resp = auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}],
        "model": test_model["model_name"],
    })
    assert resp.status_code == HTTPStatus.OK
    # Laziness is required: a buffered response would already have run teardown
    # and hidden any leak.
    assert resp.is_streamed

    saw_final = False
    try:
        for raw in resp.response:
            if b'"done": true' in raw:
                saw_final = True
                # The generator is suspended at its final yield right now.
                assert pool.checkedout() == 0, (
                    "DB connection checked out while the final SSE event is in "
                    "flight — a client disconnect here leaks it permanently"
                )
        assert saw_final
    finally:
        resp.close()


def test_chat_stream_error_path_holds_no_connection(app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch):
    """Same invariant for the except-path yield: after rollback, the generator
    must hold no connection while the error event is in flight."""
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        from lumen.extensions import db
        pool = db.engine.pool

    def fake_stream(messages, model, entity_id=None, source="chat", effective=None, model_config_id=None, resolved=None):
        yield "Hello", None, None
        # Missing "reply" key → KeyError inside the billing block, after the
        # conversation SELECT/flush has checked out a connection.
        yield None, None, {
            "model": "test-model",
            "input_tokens": 1,
            "output_tokens": 1,
        }

    from lumen.blueprints.chat import routes as chat_routes
    monkeypatch.setattr(chat_routes, "send_message_stream", fake_stream)

    resp = auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}],
        "model": test_model["model_name"],
    })
    assert resp.status_code == HTTPStatus.OK
    assert resp.is_streamed

    saw_error = False
    try:
        for raw in resp.response:
            if b'"error"' in raw:
                saw_error = True
                # The generator is suspended at the except-path yield right now.
                assert pool.checkedout() == 0, (
                    "DB connection checked out while the error event is in flight"
                )
        assert saw_error
    finally:
        resp.close()


def test_chat_stream_skips_persistence_when_storing_disabled(app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch):
    """With store_conversations off, a stream persists nothing and the final
    event carries no conversation_id — even if the client sends one."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        _grant_unlimited_pool(app, test_user["id"])
        db.session.get(Entity, test_user["id"]).store_conversations = False
        db.session.commit()

    def fake_stream(messages, model, entity_id=None, source="chat", effective=None, model_config_id=None, resolved=None):
        yield "Hello", None, None
        yield None, None, {
            "reply": "Hello",
            "model": "test-model",
            "input_tokens": 1,
            "output_tokens": 1,
            "thinking": None,
            "thinking_tokens": None,
            "cost": 0.0,
            "duration": 0.1,
            "time_to_first_token": 0.05,
            "output_speed": 10.0,
        }

    from lumen.blueprints.chat import routes as chat_routes
    monkeypatch.setattr(chat_routes, "send_message_stream", fake_stream)

    resp = auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}],
        "model": test_model["model_name"],
        "conversation_id": str(uuid.uuid4()),
    })
    assert resp.status_code == HTTPStatus.OK

    body = resp.get_data(as_text=True)
    assert '"done": true' in body
    assert "conversation_id" not in body

    with app.app_context():
        from sqlalchemy import func, select

        from lumen.extensions import db
        from lumen.models.conversation import Conversation
        from lumen.models.message import Message
        assert db.session.scalar(select(func.count(Conversation.id))) == 0
        assert db.session.scalar(select(func.count(Message.id))) == 0


def _fake_stream(messages, model, entity_id=None, source="chat", effective=None, model_config_id=None, resolved=None):
    yield "Hello", None, None
    yield None, None, {
        "reply": "Hello",
        "model": "test-model",
        "input_tokens": 1,
        "output_tokens": 1,
        "thinking": None,
        "thinking_tokens": None,
        "cost": 0.0,
        "duration": 0.1,
        "time_to_first_token": 0.05,
        "output_speed": 10.0,
    }


def _conversation_counter(app, entity_id):
    with app.app_context():
        from sqlalchemy import select

        from lumen.extensions import db
        from lumen.models.entity_stat import EntityStat
        return db.session.scalar(
            select(EntityStat.conversations).filter_by(entity_id=entity_id)
        ) or 0


def test_chat_stream_counts_conversation_when_storing(app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch):
    """A new stored conversation bumps the persistent counter; continuing it does not."""
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])

    from lumen.blueprints.chat import routes as chat_routes
    monkeypatch.setattr(chat_routes, "send_message_stream", _fake_stream)

    resp = auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}],
        "model": test_model["model_name"],
    })
    body = resp.get_data(as_text=True)
    assert '"done": true' in body
    assert _conversation_counter(app, test_user["id"]) == 1

    import json as _json
    conv_id = _json.loads(body.strip().splitlines()[-1].removeprefix("data: "))["conversation_id"]
    assert str(uuid.UUID(conv_id)) == conv_id  # the stream result names the conversation by uuid

    resp = auth_client.post("/chat/stream", json={
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "Hello"},
            {"role": "user", "content": "more"},
        ],
        "model": test_model["model_name"],
        "conversation_id": conv_id,
    })
    assert '"done": true' in resp.get_data(as_text=True)
    assert _conversation_counter(app, test_user["id"]) == 1


def _stream_result(body):
    """The final SSE event of a /chat/stream response."""
    return json.loads(body.strip().splitlines()[-1].removeprefix("data: "))


def _message_count(app, conv_uuid):
    from sqlalchemy import func, select

    from lumen.extensions import db
    from lumen.models.conversation import Conversation
    from lumen.models.message import Message
    with app.app_context():
        return db.session.scalar(
            select(func.count(Message.id)).join(Conversation, Conversation.id == Message.conversation_id)
            .where(Conversation.uuid == uuid.UUID(conv_uuid))
        )


def test_chat_stream_continues_conversation_by_uuid(app, auth_client, test_user, test_model, test_model_endpoint,
                                                    monkeypatch):
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
    from lumen.blueprints.chat import routes as chat_routes
    monkeypatch.setattr(chat_routes, "send_message_stream", _fake_stream)

    first = _stream_result(auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}], "model": test_model["model_name"],
    }).get_data(as_text=True))
    conv_uuid = first["conversation_id"]
    assert _message_count(app, conv_uuid) == 2

    second = _stream_result(auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "Hello"},
                     {"role": "user", "content": "more"}],
        "model": test_model["model_name"], "conversation_id": conv_uuid,
    }).get_data(as_text=True))
    assert second["conversation_id"] == conv_uuid
    assert _message_count(app, conv_uuid) == 4


@pytest.mark.parametrize("bad", [1, "1", "not-a-uuid", ["x"]])
def test_chat_stream_rejects_non_uuid_conversation_id(app, auth_client, test_user, test_model, bad):
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
    resp = auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}], "model": test_model["model_name"], "conversation_id": bad,
    })
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.get_json() == {"error": "Invalid conversation_id"}


def test_chat_stream_never_appends_to_another_users_conversation(app, auth_client, test_user, admin_user, test_model,
                                                                 test_model_endpoint, monkeypatch):
    _, theirs = _own_conversation(app, admin_user["id"], title="Not yours")
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
    from lumen.blueprints.chat import routes as chat_routes
    monkeypatch.setattr(chat_routes, "send_message_stream", _fake_stream)

    result = _stream_result(auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}], "model": test_model["model_name"], "conversation_id": theirs,
    }).get_data(as_text=True))
    assert result["conversation_id"] != theirs
    assert _message_count(app, theirs) == 1
    assert _message_count(app, result["conversation_id"]) == 2


def test_chat_stream_counts_conversation_when_storing_disabled(app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch):
    """With storage off, the first exchange bumps the counter; follow-ups don't."""
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        _grant_unlimited_pool(app, test_user["id"])
        db.session.get(Entity, test_user["id"]).store_conversations = False
        db.session.commit()

    from lumen.blueprints.chat import routes as chat_routes
    monkeypatch.setattr(chat_routes, "send_message_stream", _fake_stream)

    resp = auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}],
        "model": test_model["model_name"],
    })
    assert '"done": true' in resp.get_data(as_text=True)
    assert _conversation_counter(app, test_user["id"]) == 1

    resp = auth_client.post("/chat/stream", json={
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "Hello"},
            {"role": "user", "content": "more"},
        ],
        "model": test_model["model_name"],
    })
    assert '"done": true' in resp.get_data(as_text=True)
    assert _conversation_counter(app, test_user["id"]) == 1

    with app.app_context():
        from sqlalchemy import func, select

        from lumen.extensions import db
        from lumen.models.conversation import Conversation
        assert db.session.scalar(select(func.count(Conversation.id))) == 0


def test_chat_stream_no_healthy_endpoint_is_503_before_streaming(app, auth_client, test_user, test_model, monkeypatch):
    """No healthy endpoint: a plain 503 JSON error, as on /v1, before any stream
    starts — counted, never admitted, never handed to the generator."""
    from lumen.blueprints.chat import routes as chat_routes
    from lumen.extensions import db
    from lumen.models.model_endpoint import ModelEndpoint
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        db.session.add(ModelEndpoint(model_config_id=test_model["id"], url="http://localhost:9999/v1",
                                     api_key="k", healthy=False))
        db.session.commit()
    state = _recording_live_state(monkeypatch, chat_routes)

    def _never(*args, **kwargs):
        raise AssertionError("send_message_stream called without a healthy endpoint")

    monkeypatch.setattr(chat_routes, "send_message_stream", _never)
    recorded = []
    monkeypatch.setattr(
        "lumen.blueprints.metrics.middleware.observe_rejection",
        lambda reason, source, model="": recorded.append((reason, source, model)),
    )

    resp = _post_stream(auth_client, test_model)
    assert resp.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert resp.get_json() == {"error": f"No healthy endpoints for model '{test_model['model_name']}'"}
    assert state.admits == 0
    assert recorded == [("no_healthy_endpoint", "chat", test_model["model_name"])]


def test_chat_stream_expired_model_rejected(app, auth_client, test_user, test_model):
    """A model past its end_date is treated like an unknown model on /chat/stream."""
    from datetime import timedelta
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_config import ModelConfig
        from lumen.timeutils import utcnow
        db.session.get(ModelConfig, test_model["id"]).end_date = utcnow() - timedelta(days=1)
        db.session.commit()
    resp = auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}],
        "model": test_model["model_name"],
    })
    assert resp.status_code == HTTPStatus.BAD_REQUEST


def test_chat_page_excludes_expired_model(app, auth_client, test_user, test_model, test_model_endpoint):
    from datetime import timedelta
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_config import ModelConfig
        from lumen.timeutils import utcnow
        db.session.get(ModelConfig, test_model["id"]).end_date = utcnow() - timedelta(days=1)
        db.session.commit()
    resp = auth_client.get("/chat")
    assert resp.status_code == HTTPStatus.OK
    assert test_model["model_name"].encode() not in resp.data


def _mark_embedding(app, model_id):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_config import ModelConfig
        db.session.get(ModelConfig, model_id).output_modalities = ["embedding"]
        db.session.commit()


@pytest.mark.parametrize("kind", ["embedding", "decision"])
def test_chat_page_excludes_embedding_model(app, auth_client, test_user, test_model, test_model_endpoint, kind):
    """An embedding or decision model cannot chat, so the picker leaves it out; a chat model stays."""
    from lumen.extensions import db
    from lumen.models.model_config import ModelConfig
    from lumen.models.model_endpoint import ModelEndpoint
    _grant_unlimited_pool(app, test_user["id"])
    with app.app_context():
        embed = ModelConfig(model_name="embed-model", input_cost_per_million=0.1, output_cost_per_million=0,
                            input_modalities=["text"], output_modalities=[kind])
        db.session.add(embed)
        db.session.flush()
        db.session.add(ModelEndpoint(model_config_id=embed.id, url="http://localhost:9999/v1",
                                     api_key="k", model_name="dummy", healthy=True))
        db.session.commit()

    resp = auth_client.get("/chat")
    assert resp.status_code == HTTPStatus.OK
    assert b'value="test-model"' in resp.data
    assert b"embed-model" not in resp.data


def test_chat_stream_rejects_embedding_model(app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch):
    """A chat request naming an embedding model is a clear 400 before any upstream call."""
    _grant_unlimited_pool(app, test_user["id"])
    _mark_embedding(app, test_model["id"])

    def _no_upstream(*a, **kw):
        raise AssertionError("an embedding model must not reach the upstream")
    monkeypatch.setattr("lumen.blueprints.chat.routes.send_message_stream", _no_upstream)

    resp = auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}],
        "model": test_model["model_name"],
    })
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    error = resp.get_json()["error"]
    assert "embedding model" in error
    assert "/v1/embeddings" in error


def test_chat_stream_rejects_decision_model(app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch):
    """A chat request naming a decision model is a clear 400 before any upstream call."""
    from lumen.extensions import db
    from lumen.models.model_config import ModelConfig
    _grant_unlimited_pool(app, test_user["id"])
    with app.app_context():
        db.session.get(ModelConfig, test_model["id"]).output_modalities = ["decision"]
        db.session.commit()

    def _no_upstream(*a, **kw):
        raise AssertionError("a decision model must not reach the upstream")
    monkeypatch.setattr("lumen.blueprints.chat.routes.send_message_stream", _no_upstream)

    resp = auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}],
        "model": test_model["model_name"],
    })
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    error = resp.get_json()["error"]
    assert "decision model" in error
    assert "/v1/systemone" in error


@pytest.mark.parametrize("own", [True, False])
def test_chat_stream_embedding_type_only_disclosed_to_a_user_with_access(
    app, auth_client, test_user, test_model, test_model_endpoint, own,
):
    """The access check runs first: the owner of a private embedding model gets
    the embedding 400, anyone else the same generic 403 as for any private model."""
    from lumen.extensions import db
    from lumen.models.entity import Entity
    from tests.conftest import set_model_owner
    _grant_unlimited_pool(app, test_user["id"])
    _mark_embedding(app, test_model["id"])
    with app.app_context():
        if own:
            owner_id = test_user["id"]
        else:
            owner = Entity(entity_type="user", email="owner@example.com", name="Owner", active=True)
            db.session.add(owner)
            db.session.commit()
            owner_id = owner.id
        set_model_owner(test_model["id"], owner_id)

    resp = auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}],
        "model": test_model["model_name"],
    })
    error = resp.get_json()["error"]
    if own:
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert "embedding model" in error
    else:
        assert resp.status_code == HTTPStatus.FORBIDDEN
        assert error == "No access to this model"
        assert "embedding" not in error


def test_chat_page_tolerates_a_scalar_output_modalities(app, auth_client, test_user, test_model, test_model_endpoint):
    """A truthy scalar stored by an older config is not the marker and breaks nothing."""
    _grant_unlimited_pool(app, test_user["id"])
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_config import ModelConfig
        db.session.get(ModelConfig, test_model["id"]).output_modalities = 1
        db.session.commit()
    resp = auth_client.get("/chat")
    assert resp.status_code == HTTPStatus.OK
    assert b'value="test-model"' in resp.data


def test_chat_page_excludes_needs_ack_model_without_coin_pool(
    app, auth_client, test_model, test_model_endpoint,
):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_config import ModelConfig

        db.session.get(ModelConfig, test_model["id"]).needs_ack = True
        db.session.commit()

    resp = auth_client.get("/chat")
    assert resp.status_code == HTTPStatus.OK
    assert test_model["model_name"].encode() not in resp.data


def test_chat_page_shows_needs_ack_model_with_coin_pool(
    app, auth_client, test_user, test_model, test_model_endpoint,
):
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.model_config import ModelConfig

        _grant_unlimited_pool(app, test_user["id"])
        db.session.get(ModelConfig, test_model["id"]).needs_ack = True
        db.session.commit()

    resp = auth_client.get("/chat")
    assert resp.status_code == HTTPStatus.OK
    assert test_model["model_name"].encode() in resp.data


def test_chat_notice_links_to_desktop_clients_header(auth_client):
    """The quick-chat notice links to the "Desktop chat clients" section of the
    Connect guide (/help/connect#desktop-chat-clients), not the connect page."""
    resp = auth_client.get("/chat")
    assert resp.status_code == HTTPStatus.OK
    assert b"/help/connect#desktop-chat-clients" in resp.data


def test_chat_stream_disconnect_is_not_reported_as_empty_response(
    app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch,
):
    """A departed client is not an empty model response.

    send_message_stream stops without emitting its final result tuple when the
    disconnect flag is set, which leaves `result is None` — the same state as a
    genuinely empty response. Reporting the two identically is wrong in the log
    and, on a half-open connection where the socket is still live, delivers
    "Empty response from model" to a client that just received partial output.
    """
    import threading

    disconnected = threading.Event()
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])

    def fake_stream(messages, model, entity_id=None, source="chat", effective=None, model_config_id=None, resolved=None):
        yield "Hello", None, None
        disconnected.set()  # client vanishes mid-stream
        yield " world", None, None

    from lumen.blueprints.chat import routes as chat_routes
    monkeypatch.setattr(chat_routes, "send_message_stream", fake_stream)
    monkeypatch.setattr(chat_routes, "client_disconnect_event", lambda: disconnected)

    resp = auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}],
        "model": test_model["model_name"],
    })
    assert resp.status_code == HTTPStatus.OK
    body = b"".join(resp.response)
    resp.close()
    assert b"Empty response from model" not in body, (
        "a client disconnect was reported to the client as an empty model response"
    )


# ---------------------------------------------------------------------------
# Request timing columns
#
# The chat path is the only one where the LLM call lives in llm.py rather than
# in the view, so the marks have to travel view -> send_message_stream ->
# context-free generator. The real send_message_stream runs here (only the
# openai client is faked) so that journey is actually exercised.
# ---------------------------------------------------------------------------

_MAX_PLAUSIBLE_SPAN = 60 * 60  # seconds; a test request takes milliseconds
_QUEUE_WAIT = 0.05             # seconds of admission wait to stamp T0 behind
_SEND_BLOCKED = 0.25           # seconds the responder reports blocked in send


def _bridge_environ():
    """The environ keys ``asgi.py`` publishes; the test client bypasses it.

    ``lumen.queue_wait`` is left out on purpose — the real before_request hook
    derives it from the arrival mark.
    """
    import time
    from datetime import datetime, timezone

    from lumen.services.wsgi_disconnect import SendBlocked
    return {
        "lumen.t0_monotonic": time.monotonic() - _QUEUE_WAIT,
        "lumen.started_at": datetime.now(timezone.utc),
        "lumen.send_blocked": SendBlocked(),
    }


class _Chunk:
    """One upstream streaming chunk: a reasoning delta, a content delta, or usage."""

    def __init__(self, content=None, reasoning=None, usage=None):
        self.usage = usage
        delta = type("Delta", (), {
            "content": content, "reasoning_content": reasoning, "reasoning": None,
        })()
        self.choices = [type("Choice", (), {"delta": delta})()] if (content or reasoning) else []


class _Usage:
    prompt_tokens = 10
    completion_tokens = 5
    completion_tokens_details = None


def _fake_openai(chunks):
    from unittest.mock import MagicMock
    client = MagicMock()
    client.chat.completions.create.return_value = iter(chunks)
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    return MagicMock(return_value=client)


def _allow_model(app, test_user, test_model):
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])


def _only_log(app):
    with app.app_context():
        from sqlalchemy import select

        from lumen.extensions import db
        from lumen.models.request_log import RequestLog
        return db.session.execute(select(RequestLog)).scalar_one()


def test_chat_stream_records_timing_columns(
    app, auth_client, test_user, test_model, test_model_endpoint,
):
    """A reasoning delta ahead of the content splits ttft from ttft_visible.

    send_blocked is mutated after the first event is out: a float captured in
    the view would still read 0.0 there, since nothing had been sent yet.
    """
    from unittest.mock import patch
    _allow_model(app, test_user, test_model)
    chunks = [_Chunk(reasoning="thinking"), _Chunk(content="hi"), _Chunk(usage=_Usage())]

    environ = _bridge_environ()
    with patch("lumen.services.llm.openai.OpenAI", _fake_openai(chunks)):
        resp = auth_client.post(
            "/chat/stream",
            json={"messages": [{"role": "user", "content": "hi"}],
                  "model": test_model["model_name"]},
            environ_base=environ,
        )
        assert resp.status_code == HTTPStatus.OK
        assert resp.is_streamed
        events = iter(resp.response)
        try:
            next(events)  # one event out; the generator is suspended mid-stream
            environ["lumen.send_blocked"].seconds = _SEND_BLOCKED
            for _ in events:
                pass
        finally:
            resp.close()

    log = _only_log(app)
    assert log.started_at is not None
    assert _QUEUE_WAIT <= log.queue_wait < _MAX_PLAUSIBLE_SPAN
    assert 0 <= log.preflight < _MAX_PLAUSIBLE_SPAN
    # The thinking phase sits between the two marks.
    assert 0 < log.ttft < log.ttft_visible < _MAX_PLAUSIBLE_SPAN
    assert log.send_blocked == _SEND_BLOCKED
    assert log.outcome == "ok"
    assert log.aborted is False


def test_chat_stream_without_the_bridge_records_nulls(
    app, auth_client, test_user, test_model, test_model_endpoint,
):
    """Absent marks are NULL — "not measured", not "measured as zero"."""
    from unittest.mock import patch
    _allow_model(app, test_user, test_model)
    chunks = [_Chunk(content="hi"), _Chunk(usage=_Usage())]

    with patch("lumen.services.llm.openai.OpenAI", _fake_openai(chunks)):
        resp = auth_client.post(
            "/chat/stream",
            json={"messages": [{"role": "user", "content": "hi"}],
                  "model": test_model["model_name"]},
        )
        assert resp.status_code == HTTPStatus.OK
        b"".join(resp.response)
        resp.close()

    log = _only_log(app)
    assert log.started_at is None
    assert log.queue_wait is None
    assert log.preflight is None
    assert log.send_blocked is None
    assert log.ttft is not None
    assert log.ttft_visible is not None
    assert log.outcome == "ok"


class _SetOnCheck:
    """A disconnect flag that flips on the Nth ``is_set()`` call.

    The chunk loop in ``send_message_stream`` polls the flag before yielding and
    ``generate()`` polls it after receiving, so a real client can vanish in
    between. Counting the calls is the only way to land a disconnect in that
    one-statement window deterministically.
    """

    def __init__(self, flip_after):
        self._flip_after = flip_after
        self.calls = 0

    def is_set(self):
        self.calls += 1
        return self.calls > self._flip_after


def test_chat_stream_saves_the_conversation_when_the_client_leaves_during_billing(
    app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch,
):
    """A disconnect inside the billing window must not throw away the reply.

    ``send_message_stream`` bills the stream — coins subtracted, request_logs
    written with outcome "ok" and aborted false — between the last upstream
    chunk and the final result tuple it yields. A client that leaves in that
    window has already paid for the reply, so the conversation must still be
    written. Breaking out of the loop there instead loses the reply with nothing
    in request_logs to say it happened.
    """
    import threading
    from unittest.mock import patch

    _allow_model(app, test_user, test_model)
    disconnected = threading.Event()

    def chunks():
        yield _Chunk(content="hi")
        yield _Chunk(usage=_Usage())
        # Runs when the chunk loop asks for the next chunk: after the flag check
        # on the usage chunk above, and before the billing block. Exactly the
        # window this test is about.
        disconnected.set()

    from lumen.blueprints.chat import routes as chat_routes
    from lumen.services import llm as llm_service
    monkeypatch.setattr(chat_routes, "client_disconnect_event", lambda: disconnected)
    monkeypatch.setattr(llm_service, "client_disconnect_event", lambda: disconnected)

    with patch("lumen.services.llm.openai.OpenAI", _fake_openai(chunks())):
        resp = auth_client.post("/chat/stream", json={
            "messages": [{"role": "user", "content": "hi"}],
            "model": test_model["model_name"],
        })
        assert resp.status_code == HTTPStatus.OK
        b"".join(resp.response)
        resp.close()

    log = _only_log(app)
    assert log.outcome == "ok", "a stream that completed and billed was logged as something else"
    assert log.aborted is False

    with app.app_context():
        from sqlalchemy import select

        from lumen.extensions import db
        from lumen.models.message import Message
        stored = db.session.execute(select(Message).order_by(Message.id)).scalars().all()
    assert [m.role for m in stored] == ["user", "assistant"], (
        "the reply was billed but the conversation was not saved"
    )
    assert stored[1].content == "hi"


def test_chat_stream_bills_the_abort_without_waiting_for_the_stream_to_be_collected(
    app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch,
):
    """``generate()`` closes the LLM stream itself rather than leaving it to GC.

    When ``generate()``'s own disconnect check wins the race, the
    ``send_message_stream`` generator is left suspended at a yield, and the
    ``except GeneratorExit`` handler that bills an abandoned stream only runs
    once that generator object is destroyed. Under refcounting that is usually
    immediate — but anything still referencing the frame (a traceback, a log
    record carrying exc_info, a profiler) postpones the abort indefinitely, and
    an exception raised during collection is swallowed. Here the reference is
    the test's own, standing in for all of them.
    """
    from unittest.mock import patch

    _allow_model(app, test_user, test_model)
    # Call 1 is the chunk loop's check on the content chunk (still connected);
    # call 2 is generate()'s check on the tuple it just received.
    disconnected = _SetOnCheck(flip_after=1)

    from lumen.blueprints.chat import routes as chat_routes
    from lumen.services import llm as llm_service
    monkeypatch.setattr(chat_routes, "client_disconnect_event", lambda: disconnected)
    monkeypatch.setattr(llm_service, "client_disconnect_event", lambda: disconnected)

    held = []
    real_send = chat_routes.send_message_stream

    def capturing(*args, **kwargs):
        stream = real_send(*args, **kwargs)
        held.append(stream)
        return stream

    monkeypatch.setattr(chat_routes, "send_message_stream", capturing)

    chunks = [_Chunk(content="hi"), _Chunk(content=" there"), _Chunk(usage=_Usage())]
    try:
        with patch("lumen.services.llm.openai.OpenAI", _fake_openai(chunks)):
            resp = auth_client.post("/chat/stream", json={
                "messages": [{"role": "user", "content": "hi"}],
                "model": test_model["model_name"],
            })
            assert resp.status_code == HTTPStatus.OK
            b"".join(resp.response)
            resp.close()

        assert disconnected.calls >= 2, "the disconnect never landed in the intended window"
        with app.app_context():
            from sqlalchemy import select

            from lumen.extensions import db
            from lumen.models.request_log import RequestLog
            logs = db.session.execute(select(RequestLog)).scalars().all()
        assert len(logs) == 1, (
            "the abandoned stream was not billed; the abort waited on the "
            "generator being collected"
        )
        assert logs[0].aborted is True
        assert logs[0].outcome == "disconnect"
    finally:
        for stream in held:
            stream.close()


# ---------------------------------------------------------------------------
# Live state (in-flight accounting)
#
# admit() belongs in the view, after every rejection path; release() in the
# generator's finally, which runs context-free — no db.session, no current_app.
# Every exit path must leave the in-flight count at zero.
# ---------------------------------------------------------------------------

class _RecordingLiveState:
    """Wraps a real LocalLiveState and counts the two call sites.

    Wrapping rather than subclassing keeps this tied to the seam's public
    interface (admit/release/snapshot) and nothing else.
    """

    def __init__(self, inner):
        self._inner = inner
        self.admits = 0
        self.releases = 0

    def admit(self, model_key, entity_id):
        self.admits += 1
        return self._inner.admit(model_key, entity_id)

    def release(self, ticket):
        self.releases += 1
        self._inner.release(ticket)

    @property
    def inflight(self):
        return sum(m.inflight for m in self._inner.snapshot().values())


def _recording_live_state(monkeypatch, *modules):
    """Give the named route modules a fresh, counted live state for one test."""
    from lumen.services.live_state import LocalLiveState
    state = _RecordingLiveState(LocalLiveState())
    for module in modules:
        monkeypatch.setattr(module, "get_live_state", lambda state=state: state)
    return state


_FINAL_RESULT = {
    "reply": "Hello",
    "model": "test-model",
    "input_tokens": 1,
    "output_tokens": 1,
    "thinking": None,
    "thinking_tokens": None,
    "cost": 0.0,
    "duration": 0.1,
    "time_to_first_token": 0.05,
    "output_speed": 10.0,
}


def _post_stream(auth_client, test_model):
    return auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}],
        "model": test_model["model_name"],
    })


def test_chat_stream_admits_once_and_releases_once(
    app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch,
):
    """One admit in the view, one release in the generator, zero left over —
    and the request counts as live until it completes, not until the first
    token."""
    from lumen.blueprints.chat import routes as chat_routes
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
    state = _recording_live_state(monkeypatch, chat_routes)

    def fake_stream(messages, model, entity_id=None, source="chat", effective=None, model_config_id=None, resolved=None):
        yield "Hello", None, None
        yield None, None, dict(_FINAL_RESULT)

    monkeypatch.setattr(chat_routes, "send_message_stream", fake_stream)

    resp = _post_stream(auth_client, test_model)
    assert resp.status_code == HTTPStatus.OK
    assert resp.is_streamed
    events = iter(resp.response)
    try:
        next(events)  # suspended mid-stream: still in flight
        assert state.admits == 1
        assert state.inflight == 1
        for _ in events:
            pass
    finally:
        resp.close()

    assert state.releases == 1
    assert state.inflight == 0


def test_chat_stream_releases_when_the_generator_raises(
    app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch,
):
    """A KeyError inside the billing block still leaves the count at zero."""
    from lumen.blueprints.chat import routes as chat_routes
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
    state = _recording_live_state(monkeypatch, chat_routes)

    def fake_stream(messages, model, entity_id=None, source="chat", effective=None, model_config_id=None, resolved=None):
        yield "Hello", None, None
        yield None, None, {"model": "test-model"}  # no "reply" → KeyError

    monkeypatch.setattr(chat_routes, "send_message_stream", fake_stream)

    resp = _post_stream(auth_client, test_model)
    body = b"".join(resp.response)
    resp.close()
    assert b'"error"' in body
    assert state.admits == 1
    assert state.releases == 1
    assert state.inflight == 0


def test_chat_stream_releases_when_upstream_fails(
    app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch,
):
    """An upstream failure raised out of send_message_stream releases too."""
    from lumen.blueprints.chat import routes as chat_routes
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
    state = _recording_live_state(monkeypatch, chat_routes)

    def fake_stream(messages, model, entity_id=None, source="chat", effective=None, model_config_id=None, resolved=None):
        raise RuntimeError("upstream is down")
        yield  # pragma: no cover - makes this a generator function

    monkeypatch.setattr(chat_routes, "send_message_stream", fake_stream)

    resp = _post_stream(auth_client, test_model)
    b"".join(resp.response)
    resp.close()
    assert state.admits == 1
    assert state.inflight == 0


def test_chat_stream_releases_on_client_disconnect(
    app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch,
):
    """The client vanishes mid-stream: the generator returns early and the
    ticket goes with it."""
    import threading

    from lumen.blueprints.chat import routes as chat_routes
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
    state = _recording_live_state(monkeypatch, chat_routes)
    disconnected = threading.Event()

    def fake_stream(messages, model, entity_id=None, source="chat", effective=None, model_config_id=None, resolved=None):
        yield "Hello", None, None
        disconnected.set()
        yield " world", None, None

    monkeypatch.setattr(chat_routes, "send_message_stream", fake_stream)
    monkeypatch.setattr(chat_routes, "client_disconnect_event", lambda: disconnected)

    resp = _post_stream(auth_client, test_model)
    b"".join(resp.response)
    resp.close()
    assert state.admits == 1
    assert state.releases == 1
    assert state.inflight == 0


def test_chat_stream_releases_when_the_body_is_abandoned(
    app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch,
):
    """Closing the response mid-stream (GeneratorExit) releases the ticket."""
    from lumen.blueprints.chat import routes as chat_routes
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
    state = _recording_live_state(monkeypatch, chat_routes)

    def fake_stream(messages, model, entity_id=None, source="chat", effective=None, model_config_id=None, resolved=None):
        yield "Hello", None, None
        yield " world", None, None
        yield None, None, dict(_FINAL_RESULT)

    monkeypatch.setattr(chat_routes, "send_message_stream", fake_stream)

    resp = _post_stream(auth_client, test_model)
    events = iter(resp.response)
    next(events)
    assert state.inflight == 1
    resp.close()  # client goes away with events still pending
    assert state.releases == 1
    assert state.inflight == 0


def test_rejected_chat_stream_is_never_admitted(
    app, auth_client, test_user, test_model, monkeypatch,
):
    """A blocked model is refused before admit, so it never counts as live."""
    from lumen.blueprints.chat import routes as chat_routes
    with app.app_context():
        from lumen.extensions import db
        from lumen.models.entity import Entity
        from tests.conftest import set_model_owner
        _grant_unlimited_pool(app, test_user["id"])
        owner = Entity(entity_type="user", email="rejected-owner@example.com", name="Owner", active=True)
        db.session.add(owner)
        db.session.commit()
        set_model_owner(test_model["id"], owner.id)
    state = _recording_live_state(monkeypatch, chat_routes)

    resp = _post_stream(auth_client, test_model)
    assert resp.status_code == HTTPStatus.FORBIDDEN
    assert state.admits == 0
    assert state.inflight == 0


def test_unknown_model_is_never_admitted(app, auth_client, test_user, monkeypatch):
    from lumen.blueprints.chat import routes as chat_routes
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
    state = _recording_live_state(monkeypatch, chat_routes)

    resp = auth_client.post("/chat/stream", json={
        "messages": [{"role": "user", "content": "hi"}],
        "model": "no-such-model",
    })
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert state.admits == 0
    assert state.inflight == 0


def test_releasing_a_finished_stream_twice_leaves_the_count_intact(
    app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch,
):
    """close() after the generator has already run its finally must not
    decrement anything else."""
    from lumen.blueprints.chat import routes as chat_routes
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
    state = _recording_live_state(monkeypatch, chat_routes)
    bystander = state.admit(test_model["model_name"], 4242)

    def fake_stream(messages, model, entity_id=None, source="chat", effective=None, model_config_id=None, resolved=None):
        yield "Hello", None, None
        yield None, None, dict(_FINAL_RESULT)

    monkeypatch.setattr(chat_routes, "send_message_stream", fake_stream)

    resp = _post_stream(auth_client, test_model)
    assert resp.status_code == HTTPStatus.OK
    b"".join(resp.response)
    resp.close()          # first release ran at StopIteration
    resp.close()          # and again — harmless
    assert state.inflight == 1, "the double release took another request's ticket"

    state.release(bystander)
    state.release(bystander)
    assert state.inflight == 0


def test_chat_stream_unreachable_endpoint_logs_one_short_warning(
    app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch, caplog,
):
    """A connect failure upstream is one WARNING line naming the endpoint and
    the root cause, with no traceback, and the user sees a "not reachable"
    message instead of the generic error."""
    import logging

    import httpx2
    import openai

    from lumen.blueprints.chat import routes as chat_routes
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
    state = _recording_live_state(monkeypatch, chat_routes)
    dns_failure = "[Errno -2] Name or service not known"

    def fake_stream(messages, model, entity_id=None, source="chat", effective=None, model_config_id=None, resolved=None):
        request = httpx2.Request("POST", resolved.url)
        try:
            raise httpx2.ConnectError(dns_failure)
        except httpx2.ConnectError as exc:
            raise openai.APIConnectionError(request=request) from exc
        yield  # pragma: no cover - makes this a generator function

    monkeypatch.setattr(chat_routes, "send_message_stream", fake_stream)

    with caplog.at_level(logging.DEBUG, logger=chat_routes.logger.name):
        resp = _post_stream(auth_client, test_model)
        body = b"".join(resp.response).decode()
        resp.close()

    route_records = [r for r in caplog.records if r.name == chat_routes.logger.name]
    warnings = [r for r in route_records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "endpoint unreachable" in message
    assert f"endpoint={test_model_endpoint['id']} http://localhost:9999/v1" in message
    assert dns_failure in message
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING and r.exc_info]
    # The full chain is still there for anyone running at DEBUG.
    assert any(r.levelno == logging.DEBUG and r.exc_info for r in route_records)

    assert "The model's endpoint is not reachable right now. Please try again later." in body
    assert "An error occurred" not in body
    assert state.admits == 1
    assert state.releases == 1
    assert state.inflight == 0


def test_chat_stream_other_upstream_errors_still_log_a_traceback(
    app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch, caplog,
):
    """Anything that is not a connection failure keeps the ERROR traceback and
    the generic message."""
    import logging

    from lumen.blueprints.chat import routes as chat_routes
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])

    def fake_stream(messages, model, entity_id=None, source="chat", effective=None, model_config_id=None, resolved=None):
        raise RuntimeError("something else broke")
        yield  # pragma: no cover - makes this a generator function

    monkeypatch.setattr(chat_routes, "send_message_stream", fake_stream)

    with caplog.at_level(logging.WARNING, logger=chat_routes.logger.name):
        resp = _post_stream(auth_client, test_model)
        body = b"".join(resp.response).decode()
        resp.close()

    errors = [r for r in caplog.records if r.name == chat_routes.logger.name and r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "chat_stream error" in errors[0].getMessage()
    assert errors[0].exc_info and errors[0].exc_info[0] is RuntimeError
    assert "An error occurred. Please try again." in body
    assert "not reachable" not in body


def test_chat_stream_unreachable_endpoint_never_logs_the_api_key(
    app, auth_client, test_user, test_model, test_model_endpoint, monkeypatch, caplog,
):
    """An API key the HTTP stack refuses to send (trailing space) fails as
    ``Illegal header value b'Bearer <key>'`` wrapped in APIConnectionError.
    Neither the WARNING nor anything at DEBUG may carry the key, and the
    endpoint URL is logged without its credentials and query values."""
    import logging
    import socket

    import openai

    from lumen.blueprints.chat import routes as chat_routes
    from lumen.extensions import db
    from lumen.models.model_endpoint import ModelEndpoint

    sentinel = "SENTINEL-api-key-7f3a"
    with app.app_context():
        _grant_unlimited_pool(app, test_user["id"])
        ep = db.session.get(ModelEndpoint, test_model_endpoint["id"])
        ep.url = f"http://user:{sentinel}@localhost:9999/v1?api-key={sentinel}"
        ep.api_key = f"{sentinel} "
        db.session.commit()
    state = _recording_live_state(monkeypatch, chat_routes)

    def fake_stream(messages, model, entity_id=None, source="chat", effective=None, model_config_id=None, resolved=None):
        # The real SDK against a listener that never answers: the request is
        # refused while its headers are built, before anything is sent.
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            with openai.OpenAI(base_url=f"http://127.0.0.1:{port}/v1", api_key=resolved.api_key, max_retries=0) as client:
                client.chat.completions.create(model="m", messages=[{"role": "user", "content": "hi"}])
        yield  # pragma: no cover - makes this a generator function

    monkeypatch.setattr(chat_routes, "send_message_stream", fake_stream)

    # Lumen's own loggers and the openai SDK's, at DEBUG. Third-party
    # transport trace loggers (httpcore2.*) and SQLAlchemy's echo are not
    # Lumen's to word and stay at their configured levels.
    with caplog.at_level(logging.DEBUG, logger="lumen"), caplog.at_level(logging.DEBUG, logger="openai"):
        caplog.clear()  # drop the setup UPDATE that SQLAlchemy's echo logged above
        resp = _post_stream(auth_client, test_model)
        body = b"".join(resp.response).decode()
        resp.close()

    formatter = logging.Formatter("%(name)s %(levelname)s %(message)s")
    formatted = [formatter.format(r) for r in caplog.records]
    assert any(r.name == chat_routes.logger.name and r.levelno == logging.DEBUG for r in caplog.records)
    assert not [line for line in formatted if sentinel in line]

    warnings = [r for r in caplog.records if r.name == chat_routes.logger.name and r.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "endpoint unreachable" in message
    assert f"endpoint={test_model_endpoint['id']} http://localhost:9999/v1?api-key=***" in message
    assert "invalid request header" in message
    assert not [r for r in caplog.records if r.name == chat_routes.logger.name and r.exc_info]

    assert "The model's endpoint is not reachable right now. Please try again later." in body
    assert sentinel not in body
    assert state.admits == 1
    assert state.releases == 1
    assert state.inflight == 0
