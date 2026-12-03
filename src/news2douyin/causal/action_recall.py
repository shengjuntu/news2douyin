"""Search daily action embeddings with transient hypotheses and dated publisher evidence."""
from collections import defaultdict
from contextlib import closing

import numpy as np
from sqlalchemy import or_, tuple_
from sqlmodel import Session, select

from ..dedup.normalize import canonicalize_url
from ..selection.source_models import SourcePreview
from ..semantic.models import ActionVector
from ..storage.articles import identity_key
from ..storage.utils import loads
from ..world_radar.models import WorldProgress, WorldStorySource
from ..world_radar.relations import archived_originals, _parse_path
from .chronology import excerpt_time, interval
from .vector_recall import BATCH_SIZE, _merge_neighbors, date_envelope


def _read_sources(session, rows, terms, floor, ceiling):
    from .retrieval import MAX_BODY, _publication, _quote, _source

    originals = archived_originals(session, {(url, path) for _, _, url, path in rows})
    loose = {identity_key({'url': url}) for _, _, url, path in rows
             if (url, path) not in originals and not _parse_path(path)[1]}
    previews = {p.key: p for p in session.exec(select(SourcePreview).where(
        SourcePreview.key.in_(loose), SourcePreview.origin == 'source_page'))} if loose else {}
    for key, progress_key, url, path in rows:
        archived = originals.get((url, path))
        if archived:
            article_key, rev, doc, body = archived
            source = _source(url, doc.get('title'), _quote(body[:MAX_BODY], terms), doc.get('published_at'), 'local_article')
            if source:
                source.update(article_key=article_key, revision=rev)
                if 'modified_at' in doc:
                    source['modified_at'] = _publication(doc['modified_at'])
        elif not _parse_path(path)[1] and (p := previews.get(identity_key({'url': url}))) and (
                canonicalize_url(p.source_url) == canonicalize_url(url)):
            source = _source(url, p.title, _quote(p.excerpt, terms), p.published_at, 'publisher_preview')
        else:
            continue
        if not source or source['kind'] == 'local_headline':
            continue
        stamps = (interval(source['published_at']), interval(excerpt_time(source)))
        if all(stamp and floor <= stamp[0] < ceiling and stamp[1] <= ceiling for stamp in stamps):
            yield key, dict(source, progress_key=progress_key)


def _materials(session, keys, profile, fingerprints, terms, floor, ceiling, checkpoint):
    from .retrieval import MAX_EVIDENCE, _candidate, _tree_eligible

    cards = {key: loads(card, {}) for key, card in session.exec(select(
        ActionVector.action_id, WorldProgress.card_json).join(WorldProgress, WorldProgress.key == ActionVector.progress_key)
        .where(ActionVector.state == 'ready', ActionVector.profile == profile,
               tuple_(ActionVector.action_id, ActionVector.input_hash).in_([(key, fingerprints[key]) for key in keys]),
               WorldProgress.action_id == ActionVector.action_id))}
    if not cards:
        return {}
    reports = defaultdict(dict)
    # Different member events in the same deduplicated action can have distinct
    # publisher sources. Stream pointers and keep only distinct verified sources.
    statement = (select(WorldProgress.action_id, WorldProgress.key, WorldStorySource.url, WorldStorySource.path)
                 .join(WorldStorySource, WorldStorySource.progress_key == WorldProgress.key)
                 .where(WorldProgress.action_id.in_(cards))
                 .order_by(WorldProgress.action_id, WorldProgress.key, WorldStorySource.ordinal,
                           WorldStorySource.reference_id).execution_options(yield_per=32))
    with closing(session.exec(statement)) as cursor:
        for page in cursor.partitions(32):
            if checkpoint:
                checkpoint()
            page = [row for row in page if len(reports[row[0]]) < MAX_EVIDENCE]
            for key, source in _read_sources(session, page, terms, floor, ceiling):
                if len(reports[key]) < MAX_EVIDENCE:
                    reports[key].setdefault(canonicalize_url(source['url']), source)
            if all(len(reports[key]) >= MAX_EVIDENCE for key in cards):
                break
    found = {}
    for key, sources in reports.items():
        card = cards[key]
        reviewed = card.get('status') == 'reviewed' and card.get('source_kind') == 'local'
        item = _candidate('action:' + key, card['title'], sources.values(), ceiling.isoformat(),
                          occurred_at=card.get('occurred_on', '') if reviewed else '')
        if eligible := _tree_eligible(item, floor, ceiling):
            found[key] = eligible
    return found


def nearest(engine, profile, queries, terms, floor, ceiling, excluded, checkpoint=None):
    """Stream one vector per in-window action. Only verified reports can consume result slots."""
    best = [[] for _ in queries]
    start, stop = date_envelope(floor, ceiling)
    # An observation day may narrow an undated search. Only the publisher's
    # original timestamp (checked in _materials) can make its evidence eligible.
    day = ((ActionVector.occurred_on >= start) & (ActionVector.occurred_on < stop))
    undated = ((ActionVector.occurred_on == '') & (ActionVector.first_day >= start) & (ActionVector.first_day < stop))
    ignores = [ref[7:] for ref in excluded if ref.startswith('action:')]
    # A broad event may contain a sequence of different reviewed actions.
    # Exclude its umbrella card, while allowing concrete earlier developments.
    skipped_progress = set(excluded) | {'local:' + key for key in excluded}
    statement = (select(ActionVector.action_id, ActionVector.embedding, ActionVector.occurred_on,
                        ActionVector.input_hash)
                 .join(WorldProgress, WorldProgress.key == ActionVector.progress_key)
                 .where(ActionVector.profile == profile, ActionVector.state == 'ready', or_(day, undated),
                        ActionVector.action_id == WorldProgress.action_id,
                        ActionVector.action_id.not_in(ignores))
                 .execution_options(yield_per=BATCH_SIZE, n2d_query_name='causal.tree.action_vectors'))
    if skipped_progress:
        visited_actions = select(WorldProgress.action_id).where(WorldProgress.key.in_(skipped_progress)).correlate(None)
        statement = statement.where(ActionVector.action_id.not_in(visited_actions))
    matrix = np.asarray(queries, dtype=np.float32)
    dimensions = matrix.shape[1]
    scanned, cached, selected_vectors = 0, {}, {}
    with Session(engine) as session, closing(session.exec(statement)) as cursor:
        for batch in cursor.partitions(BATCH_SIZE):
            if checkpoint:
                checkpoint()
            scanned += len(batch)
            values, fingerprints = {}, {}
            for key, raw, occurred, fingerprint in batch:
                if occurred:
                    stamp = interval(occurred)
                    if not stamp or not (floor <= stamp[0] < ceiling and stamp[1] <= ceiling):
                        continue
                if len(raw) == 4 * dimensions:
                    values[key] = np.frombuffer(raw, dtype='<f4')
                    fingerprints[key] = fingerprint
            if not values:
                continue
            keys = list(values)
            scores = np.einsum('ij,kj->ki', np.stack(list(values.values())), matrix)
            neighbors = [[(-float(score), key) for key, score in zip(keys, group)
                          if np.isfinite(score) and score > 0] for group in scores]

            def verify(db, possible):
                found = _materials(db, possible, profile, fingerprints, terms, floor, ceiling, checkpoint)
                cached.update(found)
                return found.keys()

            _merge_neighbors(best, neighbors, verify, session, checkpoint)
            keep = {key for group in best for _, key in group}
            cached = {key: cached[key] for key in keep}
            selected_vectors = {key: values[key] if key in values else selected_vectors[key] for key in keep}
    hits = [[('action:' + key, -negative) for negative, key in group] for group in best]
    return (hits, {v['ref']: v for v in cached.values()},
            {'action:' + k: v.tolist() for k, v in selected_vectors.items()}, scanned)
