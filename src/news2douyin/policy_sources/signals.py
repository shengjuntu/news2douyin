"""Policy change journal. A change in a list is evidence to check, never a legal conclusion."""

import csv
from dataclasses import dataclass
from hashlib import sha256
from io import StringIO
import json
import re

from sqlmodel import Session, select

from ..flow.service import publish_many
from . import official, service
from .models import PolicyInitialNotice, PolicySignal, PolicySnapshot, PolicySourceRun
from .registry import CSL_URL, CSL_PAGE, MONITORS

ACTIONS = {
    'initial': '首次目录',
    'notice': '收录公告',
    'revision': '原文修订',
    'added': '清单新增',
    'removed': '清单移除',
    'changed': '字段变化',
}
TOPICS = {
    'tariff': '关税',
    'control': '出口管制',
    'remedy': '贸易救济',
    'access': '准入与检疫',
    'screening': '主体清单',
    'other': '其他公告',
}
# The complete bytes are kept in the private archive. Do not duplicate personal identifiers in the feed.
DISPLAY = {
    'name',
    'type',
    'programs',
    'license_requirement',
    'license_policy',
    'start_date',
    'end_date',
    'federal_register_notice',
    'title',
}
META = {'source_list_url', 'source_information_url'}
REQUIRED = {
    'source',
    '_id',
    'name',
    'type',
    'programs',
    'start_date',
    'end_date',
    'federal_register_notice',
    'license_requirement',
    'license_policy',
    'addresses',
}


def classify(source, title, body):
    if source == 'tariff_cn':
        return 'tariff'
    for text in (title, body[:1800]):
        for pattern, category in (
            ('反倾销|反补贴|保障措施|anti.?dumping|countervailing', 'remedy'),
            ('关税|税率|税则|tariff|import dut(?:y|ies)', 'tariff'),
            (
                '两用物项|出口管制|出口管控|出口许可|管控名单|export (?:control|administration|privilege)|'
                'denial|entity list|end.user control|unverified list',
                'control',
            ),
            ('检疫|检验|准入|检疫性|卫生要求', 'access'),
        ):
            if re.search(pattern, text, re.I):
                return category
    return 'other'


def is_initial_notice(session, version):
    signal = session.get(PolicySignal, service.ident('notice-signal', version))
    return signal is not None and signal.action == 'initial'


def record_notice(session, doc, row, previous, *, archived=False):
    key = service.ident('notice-signal', row.key)
    existing = session.get(PolicySignal, key)
    if existing:
        return existing.action == 'initial'
    initial = session.get(PolicyInitialNotice, doc.key)
    action = 'revision' if previous else 'initial' if initial or archived else 'notice'
    if initial:
        session.delete(initial)
    details = dict(
        number=row.notice_number,
        issued=row.issued_on,
        revision=row.revision,
        excerpt=' '.join(row.body.split())[:400],
    )
    session.add(
        PolicySignal(
            key=key,
            source=doc.source_key,
            action=action,
            topic=classify(doc.source_key, row.title, row.body),
            title=row.title,
            observed_at=row.fetched_at,
            published=row.published_at,
            effective=row.effective_on,
            url=row.url,
            current_ref=row.key,
            previous_ref=previous.key if previous else '',
            details=json.dumps(details, ensure_ascii=False),
        )
    )
    return action == 'initial'


@dataclass
class State:
    rows: dict
    lists: set
    columns: set


def parse_csv(data):
    try:
        reader = csv.DictReader(StringIO(data.decode('utf-8-sig'), newline=''), strict=True)
        names = reader.fieldnames or []
        if not REQUIRED.issubset(names) or len(set(names)) != len(names) or len(names) > 100:
            raise ValueError('CSL 表头异常，未替换基线')
        rows, lists = {}, set()
        for record in reader:
            if None in record or None in record.values() or any('\x00' in v for v in record.values()):
                raise ValueError('CSL 行不完整，未替换基线')
            src, uid = record['source'].strip(), record['_id'].strip()
            if (
                not src
                or not uid
                or not record['name'].strip()
                or len(uid) > 256
                or len(src) > 500
                or (src, uid) in rows
            ):
                raise ValueError('CSL 复合标识重复或条目缺失，未替换基线')
            lists.add(src)
            rows[src, uid] = {
                k: ' '.join(v.split())
                for k, v in record.items()
                if k not in META and k not in ('source', '_id') and v.strip()
            }
    except (UnicodeError, csv.Error) as exc:
        raise ValueError('CSL 文件损坏，未替换基线') from exc
    if not rows:
        raise ValueError('CSL 文件为空，未替换基线')
    return State(rows, lists, set(names) - META)


def compare(old, fresh):
    if old.columns != fresh.columns or old.lists - fresh.lists:
        raise ValueError('CSL 缺少分表或字段结构变化，保留原基线，请核查官方文件')
    changes = []
    for key in sorted(old.rows.keys() | fresh.rows.keys()):
        before, after = old.rows.get(key, {}), fresh.rows.get(key, {})
        if before == after:
            continue
        action = 'added' if not before else 'removed' if not after else 'changed'
        fields = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))

        def summary(r):
            return {k: r[k][:400] for k in sorted(DISPLAY & r.keys()) if k in fields or k == 'name'}

        changes.append((key, action, dict(fields=fields, before=summary(before), after=summary(after))))
        if len(changes) > max(50, len(old.rows) * 0.08):
            raise ValueError('CSL 单次变化异常，保留原基线，请人工核对完整性及标识规则')
    return changes


def latest(session):
    return session.exec(select(PolicySnapshot).order_by(PolicySnapshot.revision.desc()).limit(1)).first()


@dataclass
class Update:
    base: int
    sha256: str
    size_bytes: int
    row_count: int
    list_count: int
    changes: list


def prepare(engine, root, data):
    """No network or CSV parsing inside the writer transaction."""
    with Session(engine) as s:
        previous = latest(s)
    digest = sha256(data).hexdigest()
    if previous and previous.sha256 == digest:
        service.save_artifact(root, data)
        return Update(previous.revision, digest, len(data), previous.row_count, previous.list_count, [])
    fresh = parse_csv(data)
    if (
        len(fresh.rows) < 10000
        or len(fresh.lists) < 8
        or not any(x.startswith('Entity List (EL)') for x in fresh.lists)
    ):
        raise ValueError('CSL 数据规模或分表异常，未更新基线')
    changes = []
    if previous:
        raw = service._verified_bytes(
            service._artifact_path(root, previous.sha256),
            dict(sha256=previous.sha256, size_bytes=previous.size_bytes),
        )
        changes = compare(parse_csv(raw), fresh)
    if not previous or changes:
        service.save_artifact(root, data)
    return Update(
        previous.revision if previous else 0, digest, len(data), len(fresh.rows), len(fresh.lists), changes
    )


def collect(engine, root):
    _, _, data = official.download(CSL_URL, timeout=55, validate=MONITORS['csl'].checked)
    return prepare(engine, root, data)


def commit(session, report, now):
    head = latest(session)
    if (head.revision if head else 0) != report.base:
        raise ValueError('CSL 基线已改变，请重新检查')
    stamp = service.at(now)
    state = session.get(PolicySourceRun, 'csl') or PolicySourceRun(source_key='csl')
    state.checked_at = state.last_success = stamp
    state.error, state.found = '', report.row_count
    session.add(state)
    if head and not report.changes:
        return
    revision = report.base + 1
    counts = [sum(a == kind for _, a, _ in report.changes) for kind in ('added', 'removed', 'changed')]
    session.add(
        PolicySnapshot(
            revision=revision,
            sha256=report.sha256,
            size_bytes=report.size_bytes,
            row_count=report.row_count,
            list_count=report.list_count,
            fetched_at=stamp,
            additions=counts[0],
            removals=counts[1],
            modifications=counts[2],
        )
    )
    observations = []
    for (source, uid), action, details in report.changes:
        key = service.ident('csl', revision, source, uid)
        name = (details['after'] or details['before'])['name']
        session.add(
            PolicySignal(
                key=key,
                source='csl',
                action=action,
                topic='screening',
                title=name,
                list_name=source,
                record_id=uid,
                observed_at=stamp,
                url=CSL_PAGE,
                current_ref=str(revision),
                previous_ref=str(report.base),
                details=json.dumps(details, ensure_ascii=False),
            )
        )
        observations.append(
            dict(
                kind='screening_change',
                source='csl',
                publisher='US ITA',
                subject_id=service.ident('csl-subject', source, uid),
                version=key,
                evidence_ref=key,
                observed_at=stamp,
                title=ACTIONS[action] + ' · ' + name,
                url=CSL_PAGE,
                attributes=dict(
                    action=action,
                    list_name=source,
                    fields=details['fields'],
                    snapshot=revision,
                    previous=report.base,
                ),
            )
        )
    publish_many(session, observations)
