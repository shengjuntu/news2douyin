"""Read compact local projections. No network, model invocation or source mutation."""
from datetime import datetime, timedelta, timezone
import json
from urllib.parse import quote, urlsplit

from sqlalchemy import inspect, select
from ..digest.models import DailyDigestIssue as Issue
from ..desk.focus_lifecycle import visible_watch
from ..desk.focus_models import FocusLead
from ..desk.models import Watch, WatchEvent, RadarEntry
from ..desk.service import current_membership
from ..world_radar.models import WorldProgress as P, WorldStorySource as S
from .wiki_core import R
from .wiki_goals import ZONE

LABELS={'digest':'每日精选','world':'世界态势','radar':'事件雷达','focus':'焦点线索','watch':'焦点事件','wiki':'Wiki 版本'}


def safe_url(value):
    if not isinstance(value,str) or not value or len(value)>2048 or any(ord(c)<33 or c=='\\' for c in value):
        return ''
    try:
        u=urlsplit(value)
        if u.scheme in ('http','https') and u.hostname and u.username is None and (u.port is None or u.port):
            return value
    except ValueError:
        pass
    return ''


def text(value,size=320):
    return ' '.join((value if isinstance(value,str) else '').replace('\0','').split())[:size]


def unpack(value,default):
    try:
        result=json.loads(value)
        if isinstance(result,type(default)):
            return result
    except (ValueError,TypeError):
        pass
    return default


def same_day(stamp,day):
    try:
        ts=datetime.fromisoformat(stamp.replace('Z','+00:00'))
        if ts.tzinfo is None:
            ts=ts.replace(tzinfo=timezone.utc)
        return ts.astimezone(ZONE).date()==day
    except (TypeError,AttributeError,ValueError,OverflowError):
        return False


def window(col,day):
    # Source strings may use UTC, offsets or fractional seconds. Coarse indexed
    # bounds first, exact Shanghai dates in Python even for SQLite legacy rows.
    return (col>=(day-timedelta(days=2)).isoformat(),col<(day+timedelta(days=2)).isoformat())


def stream(conn,stmt):
    with conn.execute(stmt.execution_options(yield_per=400)) as result:
        yield from result.mappings()


def channels(conn):
    available=set(inspect(conn).get_table_names())
    specs={'digest':(Issue,),'world':(P,S),'radar':(RadarEntry,),'focus':(FocusLead,Watch),
           'watch':(WatchEvent,Watch,RadarEntry),'wiki':()}
    return [k for k,models in specs.items() if all(m.__tablename__ in available for m in models)]


def _source(kind,key,title,excerpt='',url='',href='',**fields):
    link=safe_url(url)
    return dict(kind=kind,source=text(key,420),title=text(title),excerpt=text(excerpt,800),
                url=link,href=href or link,**fields)


def _path(prefix,key):
    return prefix+quote(key,safe='') if key and key not in ('.','..') else ''


def _digest(conn,day):
    from ..digest.service import PUBLISHED
    raw=conn.scalar(select(Issue.items_json).where(Issue.day==day.isoformat(),Issue.status.in_(PUBLISHED)))
    for card in unpack(raw,[]):
        if not isinstance(card,dict):
            continue
        key=card.get('key') or card.get('source_key')
        url=safe_url(card.get('source_url'))
        href='/radar?day='+day.isoformat()
        if url or card.get('title'):
            yield _source('digest',key,card.get('title'),card.get('excerpt'),url,href,
                          ref=text(card.get('source_key')))
        samples=card.get('sources')
        for item in samples if isinstance(samples,list) else ():
            if not isinstance(item,dict):
                continue
            link=safe_url(item.get('url'))
            if link and link!=url:
                yield _source('digest',key,item.get('title'),item.get('excerpt'),link,href,
                              ref=text(item.get('key')))


def _world(conn,day,key=None):
    stmt=(select(P.key,P.story_id,P.card_json,S.reference_id,S.url,S.title,S.excerpt)
          .select_from(P).outerjoin(S,S.progress_key==P.key).where(P.day==day.isoformat()))
    if key is not None:
        stmt=stmt.where(P.key==key)
    for r in stream(conn,stmt):
        card=unpack(r.card_json,{})
        yield _source('world',r.key,r.title or card.get('title'),r.excerpt,r.url,
                      _path('/radar/world/stories/',r.story_id),ref=r.reference_id or '')


def _events(conn,day,focus,key=None):
    stmt=select(RadarEntry.key,RadarEntry.title,RadarEntry.seen,RadarEntry.sources)
    if focus:
        stmt=(stmt.add_columns(Watch.key.label('watch'),Watch.name,WatchEvent.first_seen)
              .select_from(RadarEntry).join(WatchEvent,WatchEvent.event==RadarEntry.key)
              .join(Watch,Watch.key==WatchEvent.watch)
              .where(Watch.enabled.is_(True),visible_watch(),WatchEvent.choice!='exclude',
                     current_membership(),*window(WatchEvent.first_seen,day)))
    else:
        stmt=stmt.where(*window(RadarEntry.seen,day))
    if key is not None:
        stmt=stmt.where(RadarEntry.key==key)
    for r in stream(conn,stmt):
        if not same_day(r.first_seen if focus else r.seen,day):
            continue
        meta=dict(watch=r.watch,name=text(r.name,100)) if focus else {}
        href=_path('/focus/',r.watch) if focus else _path('/events/',r.key)
        rows=[s for s in unpack(r.sources,[]) if isinstance(s,dict)]
        for src in rows or [{}]:
            yield _source('watch' if focus else 'radar',r.key,src.get('title') or r.title,
                          src.get('excerpt',''),src.get('url'),href,
                          article=text(src.get('key')),original=text(src.get('duplicate_of')),
                          version=text(str(src.get('version_id') or '')),**meta)


def _leads(conn,day,key=None):
    stmt=(select(FocusLead.key,FocusLead.watch,Watch.name,FocusLead.observed_at,FocusLead.title,
                 FocusLead.excerpt,FocusLead.url,FocusLead.provider,FocusLead.candidate)
          .select_from(FocusLead).join(Watch,Watch.key==FocusLead.watch)
          .where(Watch.enabled.is_(True),visible_watch(),FocusLead.scope_version==Watch.version,
                 FocusLead.decision!='exclude',*window(FocusLead.observed_at,day)))
    if key is not None:
        stmt=stmt.where(FocusLead.key==key)
    for r in stream(conn,stmt):
        if same_day(r.observed_at,day):
            yield _source('focus',r.key,r.title,r.excerpt,r.url,_path('/focus/',r.watch),
                          watch=r.watch,name=text(r.name,100),provider=text(r.provider,80),candidate=text(r.candidate))


def _wiki(core,conn,day,stats):
    snapshot=core.research_index.read(connection=conn)
    stats['pending_pages']=snapshot.info['waiting']
    stats['skipped_pages']=snapshot.info['skipped']
    stmt=select(R.c.id,R.c.path,R.c.job,R.c.created,R.c.actor).where(*window(R.c.created,day))
    for r in stream(conn,stmt):
        if not same_day(r.created,day):
            continue
        doc=snapshot.docs.get(r.path)
        if not doc or doc.version!=r.id or r.actor=='批次撤回':
            stats['superseded']+=1
            continue
        # A bibliography with several URLs is not evidence that these stories
        # are all copies of one another. Keep a separate Wiki identity.
        link=doc.sources[0].get('url') if len(doc.sources)==1 else ''
        yield _source('wiki',r.path,doc.page.title,doc.page.body[:800],link,
                      '/wiki/version/'+str(r.id),revision=r.id,job=r.job),doc.page.body


def observations(core,conn,day,stats):
    routes=channels(conn)
    stats['channels']=routes
    for name in routes:
        if name=='wiki':
            yield from _wiki(core,conn,day,stats)
            continue
        if name=='digest':
            rows=_digest(conn,day)
        elif name=='world':
            rows=_world(conn,day)
        elif name=='focus':
            rows=_leads(conn,day)
        else:
            rows=_events(conn,day,name=='watch')
        for src in rows:
            yield src,src['excerpt']


def present(conn,day,src):
    kind,key=src['kind'],src['source']
    if kind=='digest':
        rows=_digest(conn,day)
    elif kind=='world':
        rows=_world(conn,day,key)
    elif kind=='focus':
        rows=_leads(conn,day,key)
    else:
        rows=_events(conn,day,kind=='watch',key)
    try:
        return any(row==src for row in rows)
    finally:
        rows.close()
