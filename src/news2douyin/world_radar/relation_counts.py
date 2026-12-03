"""Count stored review records for one page of progress, including earlier decisions."""
from sqlalchemy import func, union
from sqlmodel import select

from .models import WorldProgress
from .relation_models import WorldProgressRelation


def attach_counts(session, cards):
    if not cards:
        return
    page = select(WorldProgress.key, WorldProgress.action_id).where(
        WorldProgress.key.in_([row['key'] for row in cards])
    ).cte('page')
    # The source key survives reclassification. The action identifier also picks up
    # records registered under an equivalent GDELT code. Count each relation once.
    matches = union(*(
        select(page.c.key, WorldProgressRelation.id).join_from(page, WorldProgressRelation, field == ident)
        for field, ident in (
            (WorldProgressRelation.from_key, page.c.key), (WorldProgressRelation.to_key, page.c.key),
            (WorldProgressRelation.from_action, page.c.action_id), (WorldProgressRelation.to_action, page.c.action_id)
        )
    )).subquery()
    counts = dict(session.exec(select(matches.c.key, func.count()).group_by(matches.c.key)).all())
    for row in cards:
        row['relation_count'] = counts.get(row['key'], 0)
