"""Synchronise action documents in the same transaction as the progress index."""
from collections import defaultdict
from datetime import datetime, timezone
from hashlib import sha256
from time import time

from sqlalchemy import func
from sqlmodel import select

from ..digest.calendar import BEIJING
from ..events.service import timestamp
from ..intake.official_models import OfficialEvent
from ..storage.models import Event, EventMoment, utc_now_iso
from ..storage.utils import loads
from ..world_radar.models import WorldProgress as Progress, WorldStorySource as Source
from ..event_embeddings.queue import _insert
from .models import ActionVector, SemanticDayChange, SemanticOfficialReceipt


def bump_days(session, days):
    for day in sorted(set(days)):
        insert = _insert(session, SemanticDayChange).values(day=day, revision=1)
        session.execute(insert.on_conflict_do_update(index_elements=['day'], set_={
            'revision': SemanticDayChange.revision + 1}))


def _day(value):
    stamp = timestamp(value)
    return stamp.astimezone(BEIJING).date().isoformat() if stamp else ''


def remember_official_revision(session, event_id, previous, incoming):
    # OfficialEvent.ingested_at belongs to the *current* version. Preserve an
    # older local date before that field can be overwritten, even if the story
    # index hasn't encountered this event yet. Most events need no extra row.
    old_day, new_day = _day(previous), _day(incoming)
    if not old_day or not new_day or old_day == new_day:
        return
    insert = _insert(session, SemanticOfficialReceipt).values(event_id=event_id, first_day=min(old_day, new_day))
    session.execute(insert.on_conflict_do_update(index_elements=['event_id'],
        set_={'first_day': insert.excluded.first_day},
        where=insert.excluded.first_day < SemanticOfficialReceipt.first_day))


def official_first_days(session, dates):
    known = dict(session.exec(select(SemanticOfficialReceipt.event_id, SemanticOfficialReceipt.first_day)
                              .where(SemanticOfficialReceipt.event_id.in_(dates))).all()) if dates else {}
    return {key: min(filter(None, (_day(stamp), known.get(key))), default='') for key, stamp in dates.items()}


def _first_days(session, rows):
    keys = [r.key for r in rows]
    events = [r.event_key for r in rows if r.event_key]
    moments = dict(session.exec(select(EventMoment.moment_key, EventMoment.created_at)
                                .where(EventMoment.moment_key.in_(keys))).all())
    parents = dict(session.exec(select(Event.event_key, Event.first_seen_at)
                                .where(Event.event_key.in_(events))).all())
    official_ids = [k[6:] for k in keys if k.startswith('gdelt:')]
    official = dict(session.exec(select(OfficialEvent.event_id, OfficialEvent.ingested_at)
                                 .where(OfficialEvent.event_id.in_(official_ids))).all())
    official = official_first_days(session, official)
    placeholders = {}
    for r in rows:
        if r.key.startswith('gdelt:'):
            placeholders[r.key] = 'unreadable:official:' + r.key[6:]
        elif r.key == 'local:' + r.event_key:
            placeholders[r.key] = 'unreadable:local:' + r.event_key
    missing = dict(session.exec(select(ActionVector.action_id, ActionVector.first_day)
                   .where(ActionVector.action_id.in_(list(placeholders.values())))).all()) if placeholders else {}
    days = defaultdict(list)
    for r in rows:
        if first_missing := missing.get(placeholders.get(r.key)):
            days[r.action_id].append(first_missing)
        day = _day(moments.get(r.key)) or (official.get(r.key[6:]) if r.key.startswith('gdelt:') else '')
        day = day or _day(parents.get(r.event_key)) or _day(r.observed_at)
        if day:
            days[r.action_id].append(day)
    return days


def _representatives(session, ids):
    chosen = (select(func.min(Progress.key).label('key')).where(Progress.action_id.in_(ids))
              .group_by(Progress.action_id)).subquery()
    return session.exec(select(Progress).join(chosen, Progress.key == chosen.c.key)).all()


def refresh_actions(session, ids, seen_keys=()):
    """Reconcile under the caller's semantic-action-inputs write lock."""
    ids = sorted(set(ids))
    if not ids:
        return
    reps = _representatives(session, ids)
    by_action = {r.action_id: r for r in reps}
    sampled = session.exec(select(Progress).where(Progress.key.in_(seen_keys))).all() if seen_keys else []
    first = _first_days(session, reps + sampled)
    refs = defaultdict(list)
    keys = [r.key for r in reps]
    for key, quote in session.exec(select(Source.progress_key, Source.excerpt)
                                  .where(Source.progress_key.in_(keys), Source.ordinal < 2)
                                  .order_by(Source.progress_key, Source.ordinal)):
        if quote:
            refs[key].append(quote)
    # The representative title alone may describe several GDELT codes in one
    # article. Include the source's coded participants and action when present.
    official = {r.event_id: r for r in session.exec(select(OfficialEvent).where(
        OfficialEvent.event_id.in_([key[6:] for key in keys if key.startswith('gdelt:')])))}
    existing = {r.action_id: r for r in session.exec(select(ActionVector)
                .where(ActionVector.action_id.in_(ids)).order_by(ActionVector.action_id).with_for_update())}
    touched = set()
    for action in ids:
        old = existing.get(action)
        p = by_action.get(action)
        if not p:
            if old:
                touched.add(old.first_day)
                session.delete(old)
            continue
        data = loads(p.card_json, {})
        title = data.get('title') or ''
        coded = official.get(p.key[6:]) if p.key.startswith('gdelt:') else None
        lines = [title, data.get('stage'), data.get('place'), p.country]
        if data.get('action_context'):
            lines.append(data['action_context'])
        elif coded:
            lines.extend([coded.actor1_name, coded.actor2_name, coded.event_code])
        lines.extend(refs[p.key])
        document = '\n'.join(dict.fromkeys(str(s).strip() for s in lines if s and str(s).strip())) if title.strip() else ''
        fingerprint = sha256(document.encode()).hexdigest()
        known_days = first[action] + ([old.first_day] if old else [])
        day = min(known_days) if known_days else datetime.now(timezone.utc).astimezone(BEIJING).date().isoformat()
        fields = dict(progress_key=p.key, story_id=p.story_id, title=title, country=p.country,
                      category=data.get('category') or 'other', first_day=day,
                      occurred_on=data.get('occurred_on') or '', input_hash=fingerprint)
        if old and all(getattr(old, k) == value for k, value in fields.items()):
            continue
        row = old or ActionVector(action_id=action, first_day=day)
        touched.update([row.first_day, day])
        if row.input_hash != fingerprint:
            row.document, row.lease, row.profile, row.embedding = document, '', '', b''
            row.state = 'pending' if document else 'missing'
            row.attempts, row.available_at, row.error = 0, time() if document else 0, ''
        for k, value in fields.items():
            setattr(row, k, value)
        row.changed_at = utc_now_iso()
        session.add(row)
    bump_days(session, touched)


def record_missing(session, stream, source_days, missing_keys):
    """Each unresolved source row counts once until it produces a readable action."""
    if not source_days:
        return
    prefix = 'unreadable:' + stream + ':'
    ids = {prefix + k: k for k in source_days}
    existing = {r.action_id: r for r in session.exec(select(ActionVector).where(ActionVector.action_id.in_(ids)))}
    changed = set()
    for ident, key in ids.items():
        row = existing.get(ident)
        if key not in missing_keys:
            if row:
                changed.add(row.first_day)
                session.delete(row)
            continue
        day = _day(source_days[key])
        if day and (not row or row.first_day > day):
            changed.add(day)
            if row:
                changed.add(row.first_day)
                row.first_day = day
                row.changed_at = utc_now_iso()
            else:
                session.add(ActionVector(action_id=ident, first_day=day, state='missing', changed_at=utc_now_iso()))
    bump_days(session, changed)
