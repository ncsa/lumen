"""Daily rows: the local day and the latest-of-day upsert into `daily_stats`."""

from datetime import date, datetime, timezone
from datetime import time as dtime
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from monitor.db import utcnow
from monitor.models import DailyStat


def local_day(now: datetime, tz: ZoneInfo) -> date:
    """The local date in `tz` of the naive UTC time `now`."""
    if now.tzinfo is not None:
        raise ValueError("local_day expects a naive UTC datetime")
    return now.replace(tzinfo=timezone.utc).astimezone(tz).date()


def local_midnight(day: date, tz) -> datetime:
    """Local midnight starting `day`, as naive UTC."""
    return datetime.combine(day, dtime(0), tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)


def get_daily(session: Session, day: date, model: str, source: str) -> DailyStat | None:
    stmt = select(DailyStat).where(DailyStat.day == day, DailyStat.model == model, DailyStat.source == source)
    return session.execute(stmt).scalar_one_or_none()


def daily_rows(session: Session, day: date, sources: tuple[str, ...]) -> dict[tuple[str, str], DailyStat]:
    """`day`'s rows of `sources` by `(model, source)`, in one query; pass it to `upsert_daily(rows=...)`."""
    stmt = select(DailyStat).where(DailyStat.day == day, DailyStat.source.in_(sources))
    return {(row.model, row.source): row for row in session.execute(stmt).scalars().all()}


def upsert_daily(session: Session, day: date, model: str, source: str, *, rows: dict[tuple[str, str], DailyStat] | None = None,
                 **values) -> DailyStat:
    """Set `values` on the `(day, model, source)` row, creating it if needed.

    `rows` is `daily_rows()` for the same `day` and a set of sources that includes
    `source`: the row is looked up there instead of in the database, and a new row
    is added to it. Columns not in `values` keep what other collectors wrote. The
    caller commits.
    """
    row = get_daily(session, day, model, source) if rows is None else rows.get((model, source))
    if row is None:
        row = DailyStat(day=day, model=model, source=source)
        session.add(row)
        if rows is not None:
            rows[model, source] = row
    for key, value in values.items():
        setattr(row, key, value)
    row.last_updated = utcnow()
    return row
