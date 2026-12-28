"""Two real group writes at once record each change once (#862).

SQLite serialises whole transactions, so the race between two requests that have
both read the group only happens on PostgreSQL: there the second one's UPDATE (or
its group row lock) waits on the first one and then sees the row as the first one
left it.
"""
import threading
import uuid
from http import HTTPStatus

import pytest
from flask import request
from sqlalchemy import insert, select

from lumen.blueprints.groups import routes as groups_routes
from lumen.extensions import db
from lumen.models.audit_log import AuditLog
from lumen.models.entity import Entity
from lumen.models.group import Group
from lumen.models.group_member import GroupMember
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


def _owned_group(app):
    """A group and its owner; returns ``(owner id, group id, group uuid string)``."""
    with app.app_context():
        owner = Entity(entity_type="user", email=f"{uuid.uuid4().hex[:10]}@example.invalid", name="Owner",
                       initials="OW", active=True)
        group = Group(name=f"group-{uuid.uuid4().hex[:10]}", active=True)
        db.session.add_all([owner, group])
        db.session.flush()
        db.session.add(GroupMember(group_id=group.id, entity_id=owner.id, is_owner=True))
        db.session.commit()
        return owner.id, group.id, str(group.uuid)


def _client_as(app, user_id):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["entity_uuid"] = entity_uuid(app, user_id)
    return client


def _run_together(barrier, *calls):
    """Run each call in its own thread and return their results, in order.

    A call that raises aborts the barrier, so the other one stops waiting at once,
    and the first error is raised here instead of being lost in its thread.
    """
    results = [None] * len(calls)
    errors = []

    def run(i):
        try:
            results[i] = calls[i]()
        except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread below
            errors.append(exc)
            barrier.abort()

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(calls))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads), "a request never finished"
    if errors:
        raise errors[0]
    return results


def _wait_after_authorization(monkeypatch, barrier):
    """Hold each request after its authorization check, once the group is loaded."""
    real_check = groups_routes._require_group_admin

    def check_then_wait(*args):
        real_check(*args)
        barrier.wait()

    monkeypatch.setattr(groups_routes, "_require_group_admin", check_then_wait)


def _member(app, group_id):
    """A user member of the group; returns ``(user id, user uuid string)``."""
    with app.app_context():
        user = Entity(entity_type="user", email=f"{uuid.uuid4().hex[:10]}@example.invalid", name="Member",
                      initials="ME", active=True)
        db.session.add(user)
        db.session.flush()
        db.session.add(GroupMember(group_id=group_id, entity_id=user.id))
        db.session.commit()
        return user.id, str(user.uuid)


def _rows(app, target, ref):
    with app.app_context():
        return [tuple(r) for r in db.session.execute(
            select(AuditLog.id, AuditLog.key, AuditLog.old_value, AuditLog.new_value, AuditLog.part_of)
            .where(AuditLog.target == target, AuditLog.target_ref == ref)
            .order_by(AuditLog.id)
        ).all()]


def test_two_concurrent_toggles_record_opposite_transitions(pg_app, monkeypatch):
    """Both requests have loaded the group (active) before either writes.

    The barrier sits in the authorization check, which runs after the group was
    loaded and before the flip, so both requests reach their write having read
    "on". A flip computed from that read would make both write "off" and record
    "on → off" twice; the flip done in SQL makes the second one write "on".
    """
    owner_id, group_id, group_uuid = _owned_group(pg_app)
    barrier = threading.Barrier(2, timeout=30)
    _wait_after_authorization(monkeypatch, barrier)
    clients = [_client_as(pg_app, owner_id) for _ in range(2)]
    responses = _run_together(barrier, *(lambda c=c: c.post(f"/groups/{group_uuid}/toggle") for c in clients))

    assert sorted(r.status_code for r in responses) == [HTTPStatus.OK, HTTPStatus.OK]
    assert sorted(r.get_json()["active"] for r in responses) == [False, True]
    with pg_app.app_context():
        changes = db.session.execute(
            select(AuditLog.key, AuditLog.old_value, AuditLog.new_value, AuditLog.part_of)
            .where(AuditLog.target == "group", AuditLog.target_ref == group_uuid)
            .order_by(AuditLog.id)
        ).all()
        assert [tuple(c) for c in changes] == [("active", "on", "off", None), ("active", "off", "on", None)]
        assert db.session.get(Group, group_id).active is True


def test_two_concurrent_deletes_record_one_deleted_action(pg_app, monkeypatch):
    """Both requests have loaded the group (active) before either writes.

    Only the delete whose UPDATE deactivated the group records the "deleted" action;
    the other finds it inactive already and records nothing.
    """
    owner_id, group_id, group_uuid = _owned_group(pg_app)
    barrier = threading.Barrier(2, timeout=30)
    _wait_after_authorization(monkeypatch, barrier)
    clients = [_client_as(pg_app, owner_id) for _ in range(2)]
    responses = _run_together(barrier, *(lambda c=c: c.delete(f"/groups/{group_uuid}") for c in clients))

    assert [r.status_code for r in responses] == [HTTPStatus.NO_CONTENT, HTTPStatus.NO_CONTENT]
    rows = _rows(pg_app, "group", group_uuid)
    parent = rows[0]
    assert parent[1:] == ("deleted", None, None, None)
    assert sorted(r[1:] for r in rows[1:]) == [
        ("active", "on", None, parent[0]),
        ("owner", f"[user:{entity_uuid(pg_app, owner_id)}]", None, parent[0]),
    ]
    with pg_app.app_context():
        assert db.session.get(Group, group_id).active is False


def test_two_concurrent_transfers_to_one_member_record_one_owner_change(pg_app, monkeypatch):
    """Both transfers have passed the owner check before either writes.

    The group row lock makes the second one read the owner the first one set, so it
    gets the "already the owner" 409 instead of recording the same transfer again.
    """
    owner_id, group_id, group_uuid = _owned_group(pg_app)
    member_id, member_uuid = _member(pg_app, group_id)
    barrier = threading.Barrier(2, timeout=30)
    _wait_after_authorization(monkeypatch, barrier)
    clients = [_client_as(pg_app, owner_id) for _ in range(2)]
    responses = _run_together(barrier, *(
        lambda c=c: c.post(f"/groups/{group_uuid}/owner", json={"entity_id": member_uuid}) for c in clients))

    assert sorted(r.status_code for r in responses) == [HTTPStatus.OK, HTTPStatus.CONFLICT]
    assert [r[1:] for r in _rows(pg_app, "group", group_uuid)] == [
        ("owner", f"[user:{entity_uuid(pg_app, owner_id)}]", f"[user:{member_uuid}]", None)]
    with pg_app.app_context():
        owners = db.session.execute(
            select(GroupMember.entity_id).where(GroupMember.group_id == group_id, GroupMember.is_owner.is_(True))
        ).scalars().all()
        assert owners == [member_id]


def test_two_concurrent_removals_of_one_member_record_one_removal(pg_app, monkeypatch):
    """Both removals have passed the owner check before either deletes.

    The second one reads the memberships after the first one committed, finds the
    member gone and answers 404, instead of failing on the row the first one deleted.
    """
    owner_id, group_id, group_uuid = _owned_group(pg_app)
    member_id, member_uuid = _member(pg_app, group_id)
    barrier = threading.Barrier(2, timeout=30)
    _wait_after_authorization(monkeypatch, barrier)
    clients = [_client_as(pg_app, owner_id) for _ in range(2)]
    responses = _run_together(barrier, *(
        lambda c=c: c.delete(f"/groups/{group_uuid}/members/{member_uuid}") for c in clients))

    assert sorted(r.status_code for r in responses) == [HTTPStatus.NO_CONTENT, HTTPStatus.NOT_FOUND]
    assert [r[1:] for r in _rows(pg_app, "user", member_uuid)] == [
        ("group", f"[group:{group_uuid}]", None, None)]
    with pg_app.app_context():
        assert db.session.execute(
            select(GroupMember).filter_by(group_id=group_id, entity_id=member_id)
        ).scalar_one_or_none() is None


def test_rename_to_a_name_taken_after_the_check_is_a_conflict(pg_app, monkeypatch):
    """Another group takes the name after the duplicate check, before the save commits.

    The unique constraint on the name fires at the commit: the save answers 409 and
    leaves the group and the audit log as they were.
    """
    owner_id, group_id, group_uuid = _owned_group(pg_app)
    with pg_app.app_context():
        old_name = db.session.get(Group, group_id).name
    taken = f"taken-{uuid.uuid4().hex[:10]}"
    real_edit = groups_routes.apply_group_coin_pool_edit

    def take_name_then_edit(*args, **kwargs):
        with db.engine.begin() as conn:
            conn.execute(insert(Group).values(name=taken, active=True, auto_join=False, uuid=uuid.uuid4()))
        return real_edit(*args, **kwargs)

    monkeypatch.setattr(groups_routes, "apply_group_coin_pool_edit", take_name_then_edit)
    resp = _client_as(pg_app, owner_id).patch(f"/groups/{group_uuid}", json={"name": taken})

    assert resp.status_code == HTTPStatus.CONFLICT
    assert _rows(pg_app, "group", group_uuid) == []
    with pg_app.app_context():
        assert db.session.get(Group, group_id).name == old_name


def _owner_ids(app, group_id):
    with app.app_context():
        return db.session.execute(
            select(GroupMember.entity_id).where(GroupMember.group_id == group_id, GroupMember.is_owner.is_(True))
        ).scalars().all()


def _member_ids(app, group_id):
    with app.app_context():
        return sorted(db.session.execute(
            select(GroupMember.entity_id).where(GroupMember.group_id == group_id)
        ).scalars().all())


def test_two_concurrent_transfers_to_different_members_refuse_the_stale_owner(pg_app, monkeypatch):
    """Owner A sends A → B and A → C at once; both pass the owner check before either writes.

    Once the first transfer committed, A no longer owns the group, so the second one,
    which waited on the group lock, gets a 403 and records and changes nothing.
    """
    owner_id, group_id, group_uuid = _owned_group(pg_app)
    members = dict(_member(pg_app, group_id) for _ in range(2))
    barrier = threading.Barrier(2, timeout=30)
    _wait_after_authorization(monkeypatch, barrier)
    clients = [_client_as(pg_app, owner_id) for _ in range(2)]
    targets = list(members.values())
    responses = _run_together(barrier, *(
        lambda c=c, t=t: c.post(f"/groups/{group_uuid}/owner", json={"entity_id": t})
        for c, t in zip(clients, targets)))

    assert sorted(r.status_code for r in responses) == [HTTPStatus.OK, HTTPStatus.FORBIDDEN]
    winner = next(t for r, t in zip(responses, targets) if r.status_code == HTTPStatus.OK)
    assert [r[1:] for r in _rows(pg_app, "group", group_uuid)] == [
        ("owner", f"[user:{entity_uuid(pg_app, owner_id)}]", f"[user:{winner}]", None)]
    winner_id = next(i for i, u in members.items() if u == winner)
    assert _owner_ids(pg_app, group_id) == [winner_id]
    assert _member_ids(pg_app, group_id) == sorted([owner_id, *members])


def test_removal_queued_behind_a_transfer_refuses_the_stale_owner(pg_app, monkeypatch):
    """Owner A transfers the group to B while removing C; both pass the owner check first.

    The removal waits on the group lock the transfer holds. When it gets the lock, A
    is no longer the owner: it gets a 403, C stays a member and nothing is recorded
    about C.
    """
    owner_id, group_id, group_uuid = _owned_group(pg_app)
    new_owner_id, new_owner_uuid = _member(pg_app, group_id)
    kept_id, kept_uuid = _member(pg_app, group_id)
    barrier = threading.Barrier(2, timeout=30)
    _wait_after_authorization(monkeypatch, barrier)
    transfer_locked = threading.Event()
    real_lock = groups_routes._lock_group

    def lock_in_order(gid):
        # The removal asks for the lock only once the transfer holds it, so it
        # always queues behind the transfer.
        if request.path.endswith("/owner"):
            group = real_lock(gid)
            transfer_locked.set()
            return group
        assert transfer_locked.wait(timeout=30), "the transfer never took the group lock"
        return real_lock(gid)

    monkeypatch.setattr(groups_routes, "_lock_group", lock_in_order)
    transfer_client, removal_client = _client_as(pg_app, owner_id), _client_as(pg_app, owner_id)
    transfer, removal = _run_together(
        barrier,
        lambda: transfer_client.post(f"/groups/{group_uuid}/owner", json={"entity_id": new_owner_uuid}),
        lambda: removal_client.delete(f"/groups/{group_uuid}/members/{kept_uuid}"),
    )

    assert (transfer.status_code, removal.status_code) == (HTTPStatus.OK, HTTPStatus.FORBIDDEN)
    assert [r[1:] for r in _rows(pg_app, "group", group_uuid)] == [
        ("owner", f"[user:{entity_uuid(pg_app, owner_id)}]", f"[user:{new_owner_uuid}]", None)]
    assert _rows(pg_app, "user", kept_uuid) == []
    assert _owner_ids(pg_app, group_id) == [new_owner_id]
    assert _member_ids(pg_app, group_id) == sorted([owner_id, new_owner_id, kept_id])
