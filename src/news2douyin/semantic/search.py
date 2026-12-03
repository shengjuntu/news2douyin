"""Exact, bounded-memory semantic retrieval over the shared action index."""
from collections import OrderedDict
from concurrent.futures import Future
from contextlib import closing
from datetime import date, datetime, timedelta
from heapq import merge
from itertools import islice
import json
import os
from time import monotonic
from threading import BoundedSemaphore, Lock

import numpy as np
from sqlalchemy import func
from sqlmodel import Session, select

from ..desk.places import countries
from ..digest.calendar import BEIJING
from ..event_embeddings.documents import profile as embedding_profile
from ..event_embeddings.runtime import vector_client
from ..intake.official_models import OfficialEvent
from ..llm.client.embedding import EmbeddingError
from .daily_models import SemanticMapBasis, SemanticMapDay
from .layout import LAYOUT_VERSION, _point, project_vectors
from .models import ActionVector, SemanticDayChange
from .query_cues import action_cue, fighting_context
from .vectors import active_profile, source_coverage


MAX_RESULTS = 500
BATCH = 256
MIN_SCORE = 0.50


class SearchBusy(RuntimeError):
    pass


class SearchUnavailable(EmbeddingError):
    pass


def _date(value):
    try:
        day = date.fromisoformat(value)
    except (ValueError, TypeError):
        raise ValueError('请选择有效的北京时间日期') from None
    if value != day.isoformat() or not date(1979, 1, 1) <= day <= datetime.now(BEIJING).date():
        raise ValueError('检索日期必须在 1979 年至今天之间')
    return day


def _unit(values):
    vec = np.asarray(values, dtype=np.float32)
    norm = np.linalg.norm(vec)
    if vec.ndim != 1 or not vec.size or not np.isfinite(norm) or norm == 0:
        raise SearchUnavailable('向量内容无效，请检查模型或重新生成向量')
    return vec / norm


class SemanticSearch:
    """Per-app service. Sessions belong to one request; query vectors may be reused between dates."""

    def __init__(self, engine, client_factory=None):
        self.engine = engine
        self._client = client_factory or vector_client
        self._cache = OrderedDict()
        self._cache_lock = Lock()
        self._ranked = OrderedDict()
        self._scans = {}
        self._rank_lock = Lock()
        self._slots = BoundedSemaphore(2)

    def _encode(self, profile, query):
        # Serializing cache fills avoids a burst of duplicate calls when navigating dates.
        with self._cache_lock:
            client = self._client()
            # A blank requested model may require GET /models; a known query/config/profile
            # cache hit needs no network, including while the endpoint is temporarily offline.
            key = (profile, query, client.base_url, client.model, client.dimensions,
                   os.getenv('NEWS2DOUYIN_EVENT_EMBEDDING_MODEL_REVISION', ''))
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
            client.resolve_model()
            if embedding_profile(client) != profile:
                raise SearchUnavailable('当前模型与行动索引版本不同，请等待后台更新')
            vector = _unit(client.get_embedding(query)[0])
            self._cache[key] = vector
            if len(self._cache) > 128:
                self._cache.popitem(last=False)
            return vector

    def _rank(self, key, compute):
        # Keep only bounded ID/score prefixes. Identical concurrent requests share the scan.
        with self._rank_lock:
            entry = self._ranked.get(key)
            if entry and monotonic() - entry[0] < 120:
                self._ranked.move_to_end(key)
                return entry[1]
            existing = self._scans.get(key)
            if existing is None:
                self._scans[key] = promise = Future()
        if existing is not None:
            return existing.result()
        try:
            value = compute()
        except BaseException as exc:
            with self._rank_lock:
                del self._scans[key]
                promise.set_exception(exc)
            raise
        with self._rank_lock:
            self._ranked[key] = monotonic(), value
            self._ranked.move_to_end(key)
            if len(self._ranked) > 32:
                self._ranked.popitem(last=False)
            del self._scans[key]
            promise.set_result(value)
        return value

    def find(self, *, start_day, end_day, map_day=None, query='', anchor_id='', country='',
             limit=20, offset=0):
        start, end = _date(start_day), _date(end_day)
        map_day = map_day or end_day
        _date(map_day)
        query, country = query.strip(), country.strip().lower()
        if not start <= end <= start + timedelta(days=6):
            raise ValueError('请选择连续 1 至 7 个首次收录日')
        if not 1 <= limit <= 100 or not 0 <= offset < MAX_RESULTS:
            raise ValueError('检索分页范围无效')
        if bool(query) == bool(anchor_id) or len(query) > 1000 or len(anchor_id) > 256:
            raise ValueError('请提供一个具体进展，或 1 至 1000 字的检索描述')
        if country and country not in countries():
            raise ValueError('发生地筛选使用两位国家代码')
        if not self._slots.acquire(blocking=False):
            raise SearchBusy('其他语义检索正在运行，请稍后重试')
        try:
            with Session(self.engine) as session:
                profile = active_profile(session)
                if not profile:
                    raise SearchUnavailable('行动向量索引尚未就绪')
            # Network work intentionally happens after the above transaction has closed.
            vector = self._encode(profile, query) if query else None
            with Session(self.engine) as session:
                if self.engine.dialect.name == 'postgresql':
                    session.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
                else:
                    session.connection().exec_driver_sql('BEGIN')
                if active_profile(session) != profile:
                    raise SearchUnavailable('行动向量索引已更新，请重试')
                anchor_hash = None
                if anchor_id:
                    anchor = session.get(ActionVector, anchor_id)
                    if anchor is None:
                        raise KeyError('找不到选中的进展')
                    if anchor.profile != profile or anchor.state != 'ready' or len(anchor.embedding) % 4:
                        raise SearchUnavailable('所选进展的当前版本向量尚未就绪')
                    vector = _unit(np.frombuffer(anchor.embedding, dtype='<f4'))
                    anchor_hash = (anchor.input_hash, anchor.changed_at)
                # Input-day counters advance in the same transaction as edits, deletes and
                # successful encoding. A root may sit outside this window, so include its hash.
                versions = sorted(session.exec(select(SemanticDayChange.day, SemanticDayChange.revision)
                                               .where(SemanticDayChange.day.between(start_day, end_day))))
                scope = (profile, query, anchor_id, anchor_hash, start_day, end_day, country, tuple(versions))
                return _results(session, profile, vector, query, anchor_id, start_day, end_day,
                                map_day, country, limit, offset, self._rank, scope)
        finally:
            self._slots.release()


def _neighbors(session, where, vector, take):
    """Retain only a sorted prefix. Ties use the action id for deterministic pagination."""
    stmt = (select(ActionVector.action_id, ActionVector.embedding).where(*where)
            .execution_options(yield_per=BATCH))
    head = []
    scanned = usable = matched = 0
    with closing(session.execute(stmt)) as rows:
        for batch in rows.partitions(BATCH):
            scanned += len(batch)
            candidates = [(key, np.frombuffer(blob, dtype='<f4')) for key, blob in batch
                          if blob and len(blob) == vector.size * 4]
            if not candidates:
                continue
            matrix = np.stack([v for _, v in candidates])
            norms = np.linalg.norm(matrix, axis=1)
            valid = np.isfinite(norms) & (norms > 0)
            scores = np.divide(np.einsum('ij,j->i', matrix, vector), norms,
                               out=np.full(len(norms), -np.inf, dtype='f'), where=valid)
            usable += int(valid.sum())
            winners = np.flatnonzero(valid & (scores >= MIN_SCORE))
            matched += len(winners)
            local = sorted((-min(1., float(scores[i])), candidates[i][0]) for i in winners)
            head = list(islice(merge(head, local), take))
    return head, scanned, usable, matched


def _coverage(session, where, profile):
    coverage = dict.fromkeys(('ready', 'running', 'pending', 'failed', 'missing', 'total'), 0)
    counts = session.exec(select(ActionVector.state, ActionVector.profile, func.count())
                          .where(*where).group_by(ActionVector.state, ActionVector.profile))
    for state, stored_profile, count in counts:
        if state == 'ready' and stored_profile != profile:
            state = 'pending'
        coverage[state] = coverage.get(state, 0) + count
        coverage['total'] += count
    return coverage


def _projection(session, day, profile):
    record = session.get(SemanticMapDay, day)
    if not record or not record.revision:
        return 0, 'unpublished', None
    if record.profile != profile or record.layout_version != LAYOUT_VERSION:
        return record.revision, 'incompatible', None
    if not record.stable_basis:
        return record.revision, 'provisional', None
    fit = session.get(SemanticMapBasis, (profile, LAYOUT_VERSION))
    if fit is None:
        return record.revision, 'incompatible', None
    return record.revision, 'published', json.loads(fit.basis_json)


def _rank_cues(session, head, wanted):
    if wanted is None or not head:
        return [(rank, key, 'semantic', '') for rank, key in head]
    keys = [key for _, key in head]
    texts = dict((key, (progress, text)) for key, progress, text in session.exec(
        select(ActionVector.action_id, ActionVector.progress_key, ActionVector.document)
        .where(ActionVector.action_id.in_(keys))))
    ids = [progress[6:] for progress, _ in texts.values() if progress.startswith('gdelt:')]
    coded = {o.event_id: o for o in session.exec(select(OfficialEvent).where(OfficialEvent.event_id.in_(ids)))}
    scored = []
    for rank, key in head:
        progress, text = texts[key]
        priority, kind, note = action_cue(wanted, coded.get(progress[6:]) if progress.startswith('gdelt:') else None, text)
        scored.append((-priority, rank, key, kind, note))
    return [entry[1:] for entry in sorted(scored)]


def _results(session, profile, vector, query, anchor, start, end, map_day, country, limit, offset, rank, scope):
    where = [ActionVector.first_day.between(start, end)]
    if country:
        where.append(ActionVector.country == country)
    if anchor:
        where.append(ActionVector.action_id != anchor)
    def scan():
        covered = _coverage(session, where, profile)
        eligible = [*where, ActionVector.state == 'ready', ActionVector.profile == profile]
        head, scanned, usable, matched = _neighbors(session, eligible, vector, MAX_RESULTS)
        return head, scanned, usable, matched, covered

    head, scanned, usable, matched, covered = rank(scope, scan)
    page = _rank_cues(session, head, fighting_context(query))[offset:min(MAX_RESULTS, offset+limit)]
    keys = [key for _, key, _, _ in page]
    rows = {row.action_id:row for row in session.exec(select(ActionVector).where(ActionVector.action_id.in_(keys)))}
    revision, projection, basis = _projection(session, map_day, profile)
    first = (date.fromisoformat(map_day) - timedelta(days=6)).isoformat()
    items, visible, vectors = [], [], []
    for negative_score, key, kind, note in page:
        row = rows[key]
        point = _point(dict(action_id=key, title=row.title, day=row.first_day, progress_key=row.progress_key,
                            story_id=row.story_id, country=row.country, occurred_on=row.occurred_on,
                            category=row.category), map_day)
        point.update(score=round(-negative_score, 6), match_kind=kind, match_note=note, x=None, y=None)
        items.append(point)
        if projection in ('published', 'provisional') and first <= row.first_day <= map_day:
            visible.append(point)
            vectors.append(np.frombuffer(row.embedding, dtype='<f4'))
    if visible:
        for point, xy in zip(visible, project_vectors(np.stack(vectors), profile, basis)):
            point.update(xy)
    return dict(items=items, mode='anchor' if anchor else 'query', query=query, anchor_id=anchor,
                country=country, start_day=start, end_day=end, map_day=map_day, map_revision=revision,
                projection=projection, coverage=covered, source_coverage=source_coverage(session),
                scanned=scanned, usable=usable, matched=matched, min_score=MIN_SCORE,
                offset=offset, limit=limit, result_cap=MAX_RESULTS,
                has_more=offset+len(items) < min(MAX_RESULTS, matched))
