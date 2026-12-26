"""The one-statement pool resolution and the narrowed consent read."""
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event

from lumen.extensions import db
from lumen.models.entity import Entity
from lumen.models.entity_balance import EntityBalance
from lumen.models.entity_limit import EntityLimit
from lumen.models.group import Group
from lumen.models.group_limit import GroupLimit
from lumen.models.group_member import GroupMember
from lumen.models.model_config import ModelConfig
from lumen.services.llm import (
    PoolBalance,
    PoolLimit,
    _load_pool_state,
    bulk_model_access_info,
    get_pool_limit,
)
from lumen.timeutils import utcnow

# ---------------------------------------------------------------------------
# bulk_model_access_info reads consent rows only for models that need them
# ---------------------------------------------------------------------------


def _consent_queries(app, fn):
    statements = []

    def _record(conn, cursor, statement, parameters, context, executemany):
        if "entity_model_consents" in statement:
            statements.append(tuple(parameters))

    engine = db.engine
    event.listen(engine, "before_cursor_execute", _record)
    try:
        fn()
    finally:
        event.remove(engine, "before_cursor_execute", _record)
    return statements


def _models(*flags):
    ids = []
    for i, f in enumerate(flags):
        mc = ModelConfig(model_name=f"m{i}", input_cost_per_million=1, output_cost_per_million=1, **f)
        db.session.add(mc)
        db.session.flush()
        ids.append(mc.id)
    db.session.commit()
    return ids


def test_bulk_access_info_skips_consent_query_without_ack_models(app, test_user):
    with app.app_context():
        ids = _models({}, {})
        queries = _consent_queries(app, lambda: bulk_model_access_info(test_user["id"], ids))
    assert queries == []


def test_bulk_access_info_reads_consent_only_for_ack_models(app, test_user):
    with app.app_context():
        plain, ack, plain2 = _models({}, {"needs_ack": True}, {})
        result = {}
        queries = _consent_queries(
            app, lambda: result.update(statuses=bulk_model_access_info(test_user["id"], [plain, ack, plain2])[0]),
        )
    assert queries == [(test_user["id"], ack)]
    assert result["statuses"] == {plain: "allowed", ack: "needs_ack", plain2: "allowed"}


# ---------------------------------------------------------------------------
# _load_pool_state precedence: own limit > active group limits > defaults
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("own", "groups", "default_max", "balance", "expected_pool"),
    [
        # Own limit wins over everything (including unlimited groups/defaults).
        (40, [(-2, True)], -2, 12.5, PoolLimit(40.0, 4.0, 8.0)),
        (-2, [(30, True)], 25, 0, PoolLimit(-2.0, 4.0, 8.0)),
        (0, [(-2, True)], -2, None, None),
        # No own limit: best active group wins; inactive groups are ignored.
        (None, [(-2, True), (30, True)], 25, 12.5, PoolLimit(-2, 0, 0)),
        (None, [(0, True), (30, True), (70, True)], 25, None, PoolLimit(70.0, 3.0, 4.0)),
        (None, [(-2, False), (20, True)], 25, None, PoolLimit(20.0, 2.0, 3.0)),
        # Zero-max group falls back to defaults.
        (None, [(0, True)], 25, None, PoolLimit(25.0, 5.0, 15.0)),
        (None, [(0, True)], 0, None, None),
        # No own or group limit: defaults apply.
        (None, [], 25, 12.5, PoolLimit(25.0, 5.0, 15.0)),
        (None, [], -2, None, PoolLimit(-2.0, 5.0, 15.0)),
        (None, [], 0, 0, None),
    ],
    ids=[
        "own-positive",
        "own-unlimited",
        "own-zero-blocks",
        "group-unlimited-wins",
        "group-highest-max-wins",
        "inactive-group-ignored",
        "zero-group-falls-back-to-default",
        "zero-group-zero-default-none",
        "default-positive",
        "default-unlimited",
        "default-zero-none",
    ],
)
def test_pool_state_precedence_and_balance(app, monkeypatch, own, groups, default_max, balance, expected_pool):
    monkeypatch.setitem(app.config, "TOKEN_DEFAULTS", {"max": default_max, "refresh": 5, "starting": 15})
    last_refill = utcnow() - timedelta(minutes=10)
    with app.app_context():
        entity = Entity(entity_type="user", email="pool@example.com", name="Pool", active=True)
        db.session.add(entity)
        db.session.flush()
        if own is not None:
            db.session.add(EntityLimit(entity_id=entity.id, max_coins=own, refresh_coins=4, starting_coins=8))
        for i, (max_coins, active) in enumerate(groups):
            group = Group(name=f"g{i}", active=active)
            db.session.add(group)
            db.session.flush()
            db.session.add(GroupMember(entity_id=entity.id, group_id=group.id))
            db.session.add(GroupLimit(group_id=group.id, max_coins=max_coins, refresh_coins=i + 1, starting_coins=i + 2))
        if balance is not None:
            db.session.add(EntityBalance(entity_id=entity.id, coins_left=Decimal(str(balance)),
                                         last_refill_at=last_refill))
        db.session.commit()

        pool, bal = _load_pool_state(entity.id)
        assert pool == expected_pool
        assert get_pool_limit(entity.id) == expected_pool
        assert bal == (None if balance is None else PoolBalance(balance, last_refill))


def test_pool_state_for_unknown_entity_falls_back_to_defaults(app, monkeypatch):
    monkeypatch.setitem(app.config, "TOKEN_DEFAULTS", {"max": 25, "refresh": 5, "starting": 15})
    with app.app_context():
        assert _load_pool_state(999999) == (PoolLimit(25.0, 5.0, 15.0), None)
