"""Editable institutional scope and bounded time summaries for a person focus."""
from collections import defaultdict, deque
from datetime import date, datetime, timedelta

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_
from sqlmodel import select

from ..digest.calendar import BEIJING
from ..storage.articles import lock_news
from ..storage.models import EventState
from ..tasks.control import TaskConflict
from . import focus_filter, focus_jobs, intent, service
from .focus_lifecycle import require_active
from .focus_read import entry_day
from .models import DeskMeta, RadarEntry, WatchEvent


class Record(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class Office(Record):
    id: str = Field(min_length=1, max_length=50)
    title: str = Field(min_length=1, max_length=80)
    institution: str = Field(min_length=1, max_length=80)
    parent: str = Field(default='', max_length=50)
    relationship: str = Field(default='行政关联', min_length=1, max_length=40)


class Tenure(Record):
    office: str
    name: str = Field(min_length=1, max_length=160)
    aliases: list[str] = Field(default_factory=list, max_length=8)
    start: date
    end: date | None = None


class Story(Record):
    title: str = Field(min_length=1, max_length=80)
    terms: list[str] = Field(min_length=1, max_length=12)


class Milestone(Record):
    title: str = Field(min_length=1, max_length=100)
    day: date
    occurred: bool = False


class Profile(Record):
    name: str = Field(min_length=1, max_length=80)
    root: str
    depth: int = Field(default=3, ge=0, le=3)
    offices: list[Office] = Field(min_length=1, max_length=32)
    tenures: list[Tenure] = Field(default_factory=list, max_length=24)
    stories: list[Story] = Field(default_factory=list, max_length=8)
    milestones: list[Milestone] = Field(default_factory=list, max_length=40)


def us_template():
    offices = [
        ('president', '总统', '白宫', '', '焦点职位'),
        ('vice', '副总统', '白宫', 'president', '行政关联'),
        ('state', '国务卿', '国务院', 'president', '行政领导'),
        ('treasury', '财政部长', '财政部', 'president', '行政领导'),
        ('commerce', '商务部长', '商务部', 'president', '行政领导'),
        ('defense', '国防部长', '国防部', 'president', '行政领导'),
        ('trade', '贸易代表', '美国贸易代表办公室', 'president', '行政关联'),
        ('governor', '州长', '州政府（可按州拆分）', 'president', '联邦州政策协调'),
    ]
    return Profile(name='美国总统', root='president', offices=[
        Office(id=key, title=title, institution=agency, parent=parent, relationship=relation)
        for key, title, agency, parent, relation in offices
    ], stories=[Story(title='关税与贸易政策', terms=['关税', '贸易协定', 'tariff', 'tariffs', 'trade agreement'])])


def distances(profile):
    offices = {office.id: office for office in profile.offices}
    if len(offices) != len(profile.offices) or profile.root not in offices or offices[profile.root].parent:
        raise ValueError('职位 ID 须唯一，根职位须存在且无上级')
    children = defaultdict(list)
    for office in profile.offices:
        if office.id != profile.root:
            if office.parent not in offices:
                raise ValueError('职位的关联对象不存在')
            children[office.parent].append(office.id)
    depth = {profile.root: 0}
    pending = deque(depth)
    while pending:
        parent = pending.popleft()
        for child in children[parent]:
            depth[child] = depth[parent] + 1
            pending.append(child)
    if len(depth) != len(offices):
        raise ValueError('职位必须连接到根职位，且不能成环')
    return depth


def key_for(watch):
    return 'person_focus/' + watch


def load_profile(session, key):
    row = session.get(DeskMeta, key_for(key))
    return Profile.model_validate_json(row.value) if row else None


def save_profile(session, key, version, profile):
    lock_news(session, 'watch:' + key)
    watch = require_active(session, key)
    if watch.kind != '人物':
        raise ValueError('组织模板用于人物焦点')
    if watch.version != version:
        raise TaskConflict('焦点已更新，请刷新后重试')
    depth = distances(profile)
    terms = list(dict.fromkeys(term.strip() for story in profile.stories for term in story.terms))
    if len(terms) > 48 or any(len(term) < 2 or len(term) > 160 for term in terms):
        raise ValueError('故事线关键词合计最多 48 个，每个须为 2–160 字')
    if profile.tenures and not terms:
        raise ValueError('启用外围任职人需要至少一条故事线')
    saved = focus_filter.editor(session, key)['spec']
    saved['entities'] = [node for node in saved['entities'] if not node.get('office_scope')]
    active_names = {intent._canonical(node['name']) for node in saved['entities']}
    if not any(node['type'] == 'person' and node['core'] for node in saved['entities']):
        raise ValueError('请先在过滤图中设置核心人物')
    titles = {office.id: office.title for office in profile.offices}
    grouped = defaultdict(list)
    for tenure in profile.tenures:
        if tenure.office not in depth or tenure.end and tenure.end < tenure.start:
            raise ValueError('任职记录的职位或日期无效')
        if 0 < depth[tenure.office] <= profile.depth and intent._canonical(tenure.name) not in active_names:
            grouped[intent._canonical(tenure.name)].append(tenure)
    for assignments in grouped.values():
        first = assignments[0]
        aliases = list(dict.fromkeys(value for item in assignments for value in [item.name, *item.aliases]
                                    if value and value != first.name))
        saved['entities'].append(dict(name=first.name, aliases=aliases, type='person', core=False,
            office_scope=[dict(title=titles[item.office], start=item.start.isoformat(),
                               end=item.end.isoformat() if item.end else '') for item in assignments],
            office_terms=terms))
    desc = saved['description'] or watch.question or watch.scope
    previous = session.get(focus_jobs.FocusDefinition, key)
    method = previous.method if previous else 'edited'
    focus_jobs._write_definition(session, saved, desc, method, key=key, expected=version, prospective=True)
    session.merge(DeskMeta(key=key_for(key), value=profile.model_dump_json()))
    session.commit()
    return {'version': version + 1, 'expanded': len(grouped)}


# A week can examine at most 980 ranked records. Counts still cover the full
# date window. Applying the display cap after grouping avoids wasting seats.
SAMPLE_PER_DAY = 140
HIGHLIGHTS_PER_DAY = 5


def timeline(session, key, anchor, period, basis, story, profile, *, dimension='time', watch=None):
    from .person_progress_groups import group_progress

    day = date.fromisoformat(anchor) if anchor else datetime.now(BEIJING).date()
    if not date(1900, 1, 1) <= day <= date(9998, 12, 31):
        raise ValueError('日期须在 1900 至 9998 年之间')
    start = day if period == 'day' else day - timedelta(days=day.weekday())
    end = start + timedelta(days=1 if period == 'day' else 7)
    stamp = entry_day(session, basis)
    query = service.focus_entry_query(session, key).where(stamp >= start.isoformat(), stamp < end.isoformat())
    stories = profile.stories if profile else []
    selected = stories[story - 1] if 0 < story <= len(stories) else None
    if selected and dimension != 'people':
        query = query.where(or_(*(RadarEntry.title.icontains(term.strip(), autoescape=True) for term in selected.terms)))
    query = query.outerjoin(EventState, EventState.event_key == RadarEntry.key)
    cols = (stamp.label('day'), RadarEntry.key, RadarEntry.title, WatchEvent.relevance,
            WatchEvent.reason, RadarEntry.seen, EventState.merged_into.label('canonical_key'))
    ranking = query.with_only_columns(*cols, func.row_number().over(partition_by=stamp, order_by=(
        WatchEvent.relevance.desc(), RadarEntry.priority.desc(), RadarEntry.seen.desc(), RadarEntry.key)).label('rank'),
        func.count().over(partition_by=stamp).label('total')).subquery()
    rows = [dict(row) for row in session.execute(select(ranking).where(ranking.c.rank <= SAMPLE_PER_DAY)
                                                .order_by(ranking.c.day.desc(), ranking.c.rank)).mappings()]
    groups = {}
    for row in rows:
        group = groups.setdefault(row['day'], dict(day=row['day'], total=row['total'], sampled=0, items=[]))
        group['sampled'] += 1
    progress = group_progress(rows)
    if dimension == 'time':
        for row in progress:
            items = groups[row['day']]['items']
            if len(items) < HIGHLIGHTS_PER_DAY:
                items.append(row)
    topics, people = [], {}
    if dimension == 'stories':
        from .person_story_groups import story_groups
        topics = story_groups(progress)
    elif dimension == 'people' and rows:
        from .person_contacts import focus_contacts
        people = focus_contacts(session, watch, start.isoformat(), (end - timedelta(days=1)).isoformat(),
                                basis, rows, progress=progress)
    milestones = sorted((m for m in profile.milestones if start <= m.day < end), key=lambda m: m.day) if profile else []
    return dict(anchor=day, start=start, end=end - timedelta(days=1), groups=list(groups.values()),
                stories=topics, people=people, sampled=len(rows), total=sum(group['total'] for group in groups.values()),
                milestones=milestones, previous=start - timedelta(days=1), next=end)
