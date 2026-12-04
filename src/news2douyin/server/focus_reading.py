"""Event-list reading state scoped to a browser, independent of editorial decisions."""
from hashlib import sha256
import re
from secrets import token_urlsafe

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import and_, delete, or_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import select

from ..desk import service as desk
from ..desk.models import FocusReadMark, RadarEntry, WatchEvent
from ..storage.queries import count_keys
from .research import same_origin

COOKIE = 'n2d_reading'
PAGE_SIZE = 30


def browser_token(request):
    token = request.cookies.get(COOKIE, '')
    return token if re.fullmatch(r'[\w-]{43}', token, re.ASCII) else ''


def fresh_token():
    return token_urlsafe(32)


def reader_key(token):
    return sha256(token.encode('ascii')).hexdigest()


def reading_page(s, watch, reader, *, offset, order, branch, day, date_basis, unread, resume):
    base = desk.focus_entry_query(s, watch, branch=branch, day=day, date_basis=date_basis)
    marks = select(FocusReadMark.event).where(FocusReadMark.reader == reader, FocusReadMark.watch == watch)
    query = base.where(~RadarEntry.key.in_(marks)) if unread else base
    total = count_keys(s, query, RadarEntry.key, name='desk.focus_entries.count')
    target = None
    missing = False
    if resume:
        # The anchor can itself be read in unread-only mode. Its ordering tuple
        # locates the next unread item, even across page boundaries or new arrivals.
        item = s.execute(base.where(RadarEntry.key == resume).with_only_columns(
            RadarEntry.seen, WatchEvent.relevance)).one_or_none()
        if item is None:
            missing = True
        else:
            seen, relevance = item
            before = or_(RadarEntry.seen > seen, and_(RadarEntry.seen == seen, RadarEntry.key < resume))
            if order == 'relevance':
                before = or_(WatchEvent.relevance > relevance, and_(WatchEvent.relevance == relevance, before))
            rank = count_keys(s, query.where(before), RadarEntry.key, name='desk.focus_entries.resume')
            position = min(rank, max(0, total - 1))
            offset = position // PAGE_SIZE * PAGE_SIZE
            target = position - offset
    if offset >= total:
        offset = max(0, (total - 1) // PAGE_SIZE * PAGE_SIZE)
    rows = desk.focus_entry_rows(s, query, offset, PAGE_SIZE, order)
    keys = [entry.key for entry, _ in rows]
    read = set(s.exec(marks.where(FocusReadMark.event.in_(keys)))) if keys and not unread else set()
    anchor = keys[target] if target is not None and target < len(keys) else ''
    if resume in keys:
        anchor = resume
    return dict(total=total, items=rows, offset=offset, read=read, anchor=anchor, missing=missing)


class ReadChange(BaseModel):
    event: str = Field(min_length=1, max_length=256)
    read: bool


def register(app, db):
    @app.post('/api/focus/{key}/reading', dependencies=[Depends(same_origin)])
    def mark(key: str, change: ReadChange, request: Request, s=Depends(db)):
        token = browser_token(request)
        if not token:
            raise HTTPException(409, '请允许本站 Cookie，然后重新打开焦点页。')
        from ..desk.focus_lifecycle import require_active
        try:
            require_active(s, key)
        except KeyError as exc:
            raise HTTPException(404, '焦点不存在或已移入回收站。') from exc
        reader = reader_key(token)
        membership = desk.focus_entry_query(s, key).where(RadarEntry.key == change.event)
        if not s.execute(membership.with_only_columns(RadarEntry.key)).first():
            raise HTTPException(404, '这条事件已不在焦点中。')
        values = dict(reader=reader, watch=key, event=change.event)
        if change.read:
            insert = pg_insert if s.get_bind().dialect.name == 'postgresql' else sqlite_insert
            s.execute(insert(FocusReadMark).values(**values).on_conflict_do_nothing())
        else:
            s.execute(delete(FocusReadMark).filter_by(**values))
        s.commit()
        return dict(event=change.event, read=change.read)
