"""Pin the coin-pool cap enforced by _parse_coin_pool_edit.

The admin pool editors reject any coin value whose magnitude reaches
_COIN_MAX_MAGNITUDE. Both sides of that boundary are pinned here so a
change to the cap fails the suite.
"""

from decimal import Decimal

import pytest

from lumen.blueprints.admin.routes import _COIN_MAX_MAGNITUDE, _ClearPool, _parse_coin_pool_edit
from lumen.models.entity_balance import EntityBalance
from lumen.models.entity_limit import EntityLimit
from lumen.models.group_limit import GroupLimit

_CAP_ERROR = "coin values must be less than 1,000,000"


def test_cap_matches_coin_column_precision():
    # Every coin column in GroupLimit, EntityLimit and EntityBalance must hold
    # any value below _COIN_MAX_MAGNITUDE (precision - scale == 6 integer digits).
    coin_columns = [
        GroupLimit.__table__.c.max_coins,
        GroupLimit.__table__.c.refresh_coins,
        EntityLimit.__table__.c.max_coins,
        EntityLimit.__table__.c.refresh_coins,
        EntityLimit.__table__.c.starting_coins,
        EntityBalance.__table__.c.coins_left,
    ]
    for col in coin_columns:
        integer_digits = col.type.precision - col.type.scale
        assert _COIN_MAX_MAGNITUDE == Decimal(10) ** integer_digits


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"max_coins": "999999"}, (Decimal("999999"), None)),
        # Largest value Numeric(12, 6) can hold.
        ({"max_coins": "999999.999999"}, (Decimal("999999.999999"), None)),
        ({"refresh_coins": "999999"}, (None, Decimal("999999"))),
        # -2 (unlimited) bypasses the cap.
        ({"max_coins": -2}, (Decimal(-2), None)),
        ({"max_coins": ""}, _ClearPool),
        ({"max_coins": None}, _ClearPool),
    ],
)
def test_values_below_cap_are_accepted(data, expected):
    assert _parse_coin_pool_edit(data) == (expected, None)


@pytest.mark.parametrize(
    "data",
    [
        {"max_coins": "1000000"},
        {"refresh_coins": "1000000"},
        {"max_coins": 10, "refresh_coins": "1000000"},
    ],
)
def test_values_at_cap_are_rejected(data):
    assert _parse_coin_pool_edit(data) == (None, _CAP_ERROR)


@pytest.mark.parametrize(
    ("data", "expected_error"),
    [
        ({"max_coins": "NaN"}, "max_coins must be a number"),
        ({"max_coins": "sNaN"}, "max_coins must be a number"),
        ({"max_coins": "Infinity"}, "max_coins must be a number"),
        ({"max_coins": "-Infinity"}, "max_coins must be a number"),
        ({"refresh_coins": "NaN"}, "refresh_coins must be a number"),
        ({"refresh_coins": "Infinity"}, "refresh_coins must be a number"),
        ({"max_coins": "abc"}, "max_coins must be a number"),
        ({"max_coins": "-1"}, "max_coins must be -2 (unlimited) or >= 0"),
        ({"refresh_coins": "-1"}, "refresh_coins must be >= 0"),
    ],
)
def test_invalid_and_non_finite_values_are_rejected(data, expected_error):
    assert _parse_coin_pool_edit(data) == (None, expected_error)
