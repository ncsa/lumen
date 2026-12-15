"""Record an entity's acknowledgement of a model (EntityModelConsent).

Shared by the web routes (profile/projects) and POST /v1/models/<id>/acknowledge,
so concurrent acknowledgements behave the same everywhere: each missing timestamp
is set by exactly one transaction, and only that transaction reports it.
"""

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from lumen.extensions import db
from lumen.models.entity_model_consent import EntityModelConsent
from lumen.timeutils import utcnow


def fill_consent(entity_id, config):
    """Set the consent timestamps ``config`` requires that are still missing. Does not commit.

    Returns ``(row, changes)``: the consent row as stored now (None when the model
    requires nothing and the entity never consented), and ``{field: (None, set_at)}``
    for each timestamp this call set, ready for format_changes. A timestamp a
    concurrent request set first is left alone and not reported, so a repeat or a
    lost race reports nothing.
    """
    fields = [f for f, needed in (("consented_at", config.needs_ack), ("early_access_at", config.early_access))
              if needed]
    match = (EntityModelConsent.entity_id == entity_id, EntityModelConsent.model_config_id == config.id)
    exists = db.session.scalar(select(EntityModelConsent.id).where(*match)) is not None
    now = utcnow()
    changes = {}
    if fields and not exists:
        # Race-safe first insert (savepoint + IntegrityError): a concurrent first
        # acknowledgement that commits first makes this insert fail; its row may still
        # lack a timestamp, which the conditional updates below fill in.
        row = EntityModelConsent(entity_id=entity_id, model_config_id=config.id)
        for field in fields:
            setattr(row, field, now)
        try:
            with db.session.begin_nested():
                db.session.add(row)
            changes = {f: (None, now) for f in fields}
        except IntegrityError:
            # A concurrent first acknowledgement won; the updates below fill in what it left.
            pass
    if not changes:
        for field in fields:
            column = getattr(EntityModelConsent, field)
            # Only a still-missing timestamp is written: of two concurrent calls, the
            # second matches no row and reports nothing.
            if db.session.execute(update(EntityModelConsent).where(*match, column.is_(None))
                                  .values({field: now})).rowcount:
                changes[field] = (None, now)
    row = db.session.execute(
        select(EntityModelConsent).where(*match).execution_options(populate_existing=True)
    ).scalar_one_or_none()
    return row, changes
