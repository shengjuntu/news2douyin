"""Directed, evidence-reviewed claims between two indexed developments."""
from collections import defaultdict
from hashlib import sha256
from urllib.parse import unquote, urlsplit

from sqlalchemy import func, or_, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import select

from ..dedup.normalize import canonicalize_url
from ..research.materials import original_body
from ..selection.source_content import source_url
from ..storage.articles import identity_key, lock_news
from ..storage.models import ArticleIdentity, ArticleVersion, utc_now_iso
from ..storage.utils import dumps, loads
from .events import _article_path
from .models import WorldProgress as Progress, WorldStorySource as Source
from .relation_models import WorldProgressRelation as Relation


def _digest(value):
    return sha256(dumps(value).encode()).hexdigest()


def _snapshot(row):
    card = loads(row.card_json, {})
    # An added report or new observation time does not change the proposition
    # the reviewer evaluated. Changed meaning (including geography) does.
    semantic = _digest([row.action_id, *[card.get(k) or '' for k in
                       ('title', 'occurred_on', 'place', 'country', 'stage')]])
    return semantic, card.get('title', ''), card.get('occurred_on') or ''


def _endpoints(session, keys, *, lock=False):
    stmt = select(Progress).where(Progress.key.in_(set(keys))).order_by(Progress.key)
    if lock:
        stmt = stmt.with_for_update(read=True)
    return {row.key: row for row in session.exec(stmt.execution_options(populate_existing=True))}


def _item(row, endpoints):
    item = row.model_dump(exclude={'from_semantic', 'to_semantic'})
    item['stale'] = any(key not in endpoints or _snapshot(endpoints[key])[0] != expected
                        for key, expected in [(row.from_key, row.from_semantic), (row.to_key, row.to_semantic)])
    item['article_path'] = _article_path(row.article_key, row.revision)
    return item


def _relation(session, relation_id, *, lock=False):
    stmt = select(Relation).where(Relation.id == relation_id).execution_options(populate_existing=True)
    row = session.exec(stmt.with_for_update() if lock else stmt).first()
    if row is None:
        raise KeyError('未找到这条关系')
    return row


def get_relation(session, relation_id):
    row = _relation(session, relation_id)
    return _item(row, _endpoints(session, (row.from_key, row.to_key)))


def for_progress(session, progress_key, *, limit=50, offset=0):
    if not 1 <= limit <= 100 or offset < 0:
        raise ValueError('关系分页超出范围')
    endpoint = session.get(Progress, progress_key)
    match = [Relation.from_key == progress_key, Relation.to_key == progress_key]
    if endpoint:
        match.extend([Relation.from_action == endpoint.action_id, Relation.to_action == endpoint.action_id])
    rows = session.exec(select(Relation).where(or_(*match)).order_by(
        Relation.updated_at.desc(), Relation.id).offset(offset).limit(limit)).all()
    if not rows:
        return []
    points = _endpoints(session, [key for r in rows for key in (r.from_key, r.to_key)])
    return [_item(row, points) for row in rows]


def propose(session, *, from_key, to_key, kind, mechanism, alternative='', origin='manual', origin_ref='',
            origin_url='', origin_quote=''):
    mechanism, alternative = mechanism.strip(), alternative.strip()
    if kind not in ('causes', 'amplifies', 'mitigates', 'followup'):
        raise ValueError('请选择因果、加剧、缓解或后续关联')
    if not mechanism or len(mechanism) > 2000 or len(alternative) > 2000:
        raise ValueError('请填写机制，机制与其他解释各最多 2000 字')
    if origin not in ('manual', 'causal_tree') or len(origin_ref) > 400:
        raise ValueError('关系来源无效')
    if origin == 'manual' and (origin_url or origin_quote or origin_ref):
        raise ValueError('人工提出的关系不能指定调查来源')
    if ((origin_url and (not source_url(origin_url) or chr(92) in origin_url)) or
            (origin_quote and not origin_url) or len(origin_quote) > 4000):
        raise ValueError('调查节点的出处或摘录无效')
    if session.get_bind().dialect.name == 'sqlite':
        # Acquire the single writer before reading the progress snapshots.
        lock_news(session, 'world-relations')
    points = _endpoints(session, [from_key, to_key], lock=True)
    if from_key not in points or to_key not in points:
        raise KeyError('进展未进入索引，或已经撤回')
    left, right = points[from_key], points[to_key]
    if left.action_id == right.action_id:
        raise ValueError('关系两端必须是不同的进展')
    a, at, ad = _snapshot(left)
    b, bt, bd = _snapshot(right)
    if ad and bd and ad > bd:
        raise ValueError('前因的发生日期晚于结果，请核对方向')
    relation_id = 'wr_' + _digest([a, b, kind, mechanism, alternative, origin, origin_ref, origin_url, origin_quote])
    claim = Relation(id=relation_id, from_key=from_key, to_key=to_key, from_action=left.action_id,
                     to_action=right.action_id, from_semantic=a, to_semantic=b,
                     from_title=at, to_title=bt, from_day=ad, to_day=bd,
                     kind=kind, mechanism=mechanism, alternative=alternative,
                     origin=origin, origin_ref=origin_ref, origin_url=origin_url, origin_quote=origin_quote)
    insert = pg_insert if session.get_bind().dialect.name == 'postgresql' else sqlite_insert
    session.execute(insert(Relation).values(**claim.model_dump()).on_conflict_do_nothing(index_elements=['id']))
    return get_relation(session, relation_id)


def _references(session, row):
    return (select(Source.path, Source.url, Source.title)
            .join(Progress, Source.progress_key == Progress.key)
            .where(Progress.action_id.in_([row.from_action, row.to_action])))


def _parse_path(path):
    parsed = urlsplit(path)
    if parsed.netloc or parsed.scheme or not parsed.path.startswith('/articles/'):
        return '', 0
    key = unquote(parsed.path[len('/articles/'):])
    revision = parsed.query.removeprefix('revision=')
    if not parsed.query:
        return key, 0
    if revision != parsed.query and revision.isascii() and revision.isdigit() and len(revision) <= 10:
        return key, int(revision)
    return '', 0


def evidence_options(session, relation_id):
    row = _relation(session, relation_id)
    refs = session.exec(_references(session, row).distinct().order_by(Source.path, Source.url, Source.title)
                        .limit(64)).all()
    versions = archived_originals(session, [(url, path) for path, url, _ in refs])
    return list({(key, rev): dict(article_key=key, revision=rev, title=doc.get('title') or key,
                                  path=_article_path(key, rev))
                 for key, rev, doc, _ in versions.values()}.values())


def archived_originals(session, refs):
    """Resolve report pointers to their permitted full-text versions."""
    paths = [(url, path, *_parse_path(path)) for url, path in refs]
    loose = {identity_key(dict(url=url)) for url, _, key, _ in paths if not key}
    identities = dict(session.exec(select(ArticleIdentity.identity_key, ArticleIdentity.article_key)
                                   .where(ArticleIdentity.identity_key.in_(loose))).all()) if loose else {}
    resolved = [(url, path, key or identities.get(identity_key(dict(url=url))), rev)
                for url, path, key, rev in paths]
    loose_keys = {key for _, _, key, rev in resolved if key and not rev}
    latest = dict(session.exec(select(ArticleVersion.article_key, func.max(ArticleVersion.revision))
                               .where(ArticleVersion.article_key.in_(loose_keys))
                               .group_by(ArticleVersion.article_key)).all()) if loose_keys else {}
    links = defaultdict(list)
    for url, path, key, revision in resolved:
        if key and (rev := revision or latest.get(key)):
            links[(key, rev)].append((url, path))
    if not links:
        return {}
    result = {}
    versions = session.exec(select(ArticleVersion).where(tuple_(
        ArticleVersion.article_key, ArticleVersion.revision).in_(list(links)))
        .order_by(ArticleVersion.article_key, ArticleVersion.revision.desc()))
    for version in versions:
        doc, body, url = _original(version)
        key, rev = version.article_key, version.revision
        if body and url:
            for ref in links[(key, rev)]:
                if canonicalize_url(ref[0]) == canonicalize_url(url):
                    result[ref] = key, rev, doc, body
    return result


def _original(version):
    doc = loads(version.payload_json, {})
    url = source_url(doc.get('url')) if isinstance(doc, dict) else ''
    return doc, original_body(doc), url if chr(92) not in url else ''


def _citation(session, row, article_key, revision, quote):
    if not article_key or type(revision) is not int or revision < 1 or not quote or len(quote) > 4000:
        raise ValueError('请选择原文版本，并提供最多 4000 字的连续原文')
    version = session.exec(select(ArticleVersion).where(ArticleVersion.article_key == article_key,
                                                       ArticleVersion.revision == revision)).first()
    if not version:
        raise ValueError('所选报道版本不存在')
    doc, body, url = _original(version)
    if not url or not body or quote not in body:
        raise ValueError('引文必须是该归档版本正文中的连续原文')
    canonical = canonicalize_url(url)
    document_id = sha256(canonical.encode()).hexdigest()
    pinned = _article_path(article_key, revision)
    no_version = _article_path(article_key)
    # A URL-only link may resolve to an archived version of the same document.
    # A link that pins a revision authorizes only that revision.
    refs = session.exec(_references(session, row).where(Source.document_id == document_id)).all()
    pinned_link = any(path in (pinned, no_version) for path, _, _ in refs)
    if not pinned_link:
        identity = session.get(ArticleIdentity, identity_key(dict(url=url)))
        pinned_link = (identity and identity.article_key == article_key and
                       any(path == ref_url for path, ref_url, _ in refs))
    if not pinned_link:
        raise ValueError('所选原文版本未关联到这两项进展')
    return dict(article_key=article_key, revision=revision, quote=quote, content_hash=version.content_hash,
                source_title=doc.get('title') or '', source_url=url)


def review(session, relation_id, *, decision, article_key='', revision=0, quote=''):
    if decision not in ('confirm', 'reject', 'revoke'):
        raise ValueError('未知核对操作')
    if session.get_bind().dialect.name == 'sqlite':
        lock_news(session, 'world-relations')
    row = _relation(session, relation_id, lock=True)
    points = _endpoints(session, [row.from_key, row.to_key], lock=True)
    quote = quote.strip()
    target = {'confirm': 'confirmed', 'reject': 'rejected', 'revoke': 'revoked'}[decision]
    data = _item(row, points)
    if row.state == target:
        if decision == 'confirm' and (row.article_key, row.revision, row.quote) != (article_key, revision, quote):
            raise ValueError('已使用另一条原文核对该关系，请刷新查看')
        return data
    if (decision == 'revoke' and row.state != 'confirmed') or (decision != 'revoke' and row.state != 'candidate'):
        raise ValueError('关系状态已改变，请刷新后再操作')
    now = utc_now_iso()
    if decision == 'confirm':
        if data['stale']:
            raise ValueError('进展已发生变更，请按当前进展重新提出关系')
        for key, value in _citation(session, row, article_key, revision, quote).items():
            setattr(row, key, value)
    if decision == 'revoke':
        row.revoked_at = now
    else:
        row.reviewed_at = now
    row.state, row.updated_at = target, now
    session.add(row)
    session.flush()
    return _item(row, points)
