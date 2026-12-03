from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier

import pytest
from sqlmodel import Session
from news2douyin.storage.models import ArticleVersion
from news2douyin.world_radar.index import index_rows, remove_rows
from news2douyin.world_radar.relations import evidence_options, for_progress, get_relation, propose, review
from test_world_story_index import card
from test_world_radar_developments import radar_db
from test_postgres_integration import postgres_url


def seed(s):
    index_rows(s, [card('earlier', day='2026-11-01'), card('later', day='2026-11-03')])
    for key, rev, provider in [('wire', 1, 'wire'), ('wire', 2, 'wire'), ('other', 1, 'wire')]:
        s.add(ArticleVersion(article_key=key, revision=rev, content_hash='hash',
              payload_json=json.dumps(dict(title='Verified source', url='https://example.com/' + key,
                                           provider=provider, content='The closure reduced throughput.'))))
    s.commit()


def candidate(s, **kw):
    fields = dict(from_key='earlier', to_key='later', kind='causes', mechanism='Restricted capacity')
    return propose(s, **dict(fields, **kw))


def confirm(s, key, **kw):
    fields = dict(decision='confirm', article_key='wire', revision=1, quote='reduced throughput')
    return review(s, key, **dict(fields, **kw))


def test_evidence_pinning_and_idempotent_transitions(radar_db):
    seed(radar_db)
    item = candidate(radar_db)
    assert item['state'] == 'candidate' and not item['stale']
    rid = item['id']
    assert evidence_options(radar_db, rid) == [
        dict(article_key='wire', revision=1, title='Verified source', path='/articles/wire?revision=1')]
    for fields in [dict(quote='misquotation'), dict(revision=2), dict(article_key='other')]:
        with pytest.raises(ValueError):
            confirm(radar_db, rid, **fields)
    confirmed = confirm(radar_db, rid)
    assert confirmed['state'] == 'confirmed' and confirmed['content_hash'] == 'hash'
    assert confirm(radar_db, rid)['reviewed_at'] == confirmed['reviewed_at']
    assert candidate(radar_db)['state'] == 'confirmed'
    assert review(radar_db, rid, decision='revoke')['state'] == 'revoked'
    assert review(radar_db, rid, decision='revoke')['quote'] == 'reduced throughput'
    with pytest.raises(ValueError):
        confirm(radar_db, rid)


def test_related_alias_self_reverse_stale_and_removed(radar_db):
    seed(radar_db)
    index_rows(radar_db, [dict(card('gdelt:1', local=''), action_signature='same'),
                          dict(card('gdelt:2', local=''), action_signature='same')])
    with pytest.raises(ValueError):
        candidate(radar_db, from_key='gdelt:1', to_key='gdelt:2')
    with pytest.raises(ValueError):
        candidate(radar_db, from_key='later', to_key='earlier')
    alias_claim = candidate(radar_db, to_key='gdelt:1')
    assert alias_claim['id'] in [row['id'] for row in for_progress(radar_db, 'gdelt:2')]
    first = candidate(radar_db)
    index_rows(radar_db, [dict(card('later', day='2026-11-03'), title='Materially changed title')])
    assert get_relation(radar_db, first['id'])['stale']
    with pytest.raises(ValueError):
        confirm(radar_db, first['id'])
    second = candidate(radar_db)
    assert second['id'] != first['id']
    remove_rows(radar_db, ['later'])
    assert all(row['stale'] for row in for_progress(radar_db, 'later'))
    assert review(radar_db, first['id'], decision='reject')['state'] == 'rejected'


def test_concurrent_proposals_and_different_decisions(radar_db):
    seed(radar_db)
    engine = radar_db.get_bind()
    gate = Barrier(2)
    def submit():
        with Session(engine) as s:
            gate.wait(timeout=8)
            rid = candidate(s)['id']
            s.commit()
            return rid
    with ThreadPoolExecutor(2) as pool:
        ids = list(pool.map(lambda _: submit(), range(2)))
    assert ids[0] == ids[1]
    gate = Barrier(2)
    def decide(decision):
        with Session(engine) as s:
            gate.wait(timeout=8)
            try:
                result = confirm(s, ids[0], decision=decision)
                s.commit()
                return result['state']
            except ValueError:
                return 'conflict'
    with ThreadPoolExecutor(2) as pool:
        states = list(pool.map(decide, ['confirm', 'reject']))
    assert states.count('conflict') == 1
    assert len(for_progress(radar_db, 'earlier')) == 1


def test_import_keeps_original_lead_separate_from_confirmed_citation(radar_db):
    seed(radar_db)
    args = dict(origin='causal_tree', origin_ref='case/node', origin_url='https://archive.example/lead',
                origin_quote='A news preview')
    item = candidate(radar_db, **args)
    assert item['state'] == 'candidate' and item['origin_quote'] and not item['quote']
    checked = confirm(radar_db, item['id'])
    assert checked['origin_url'] == args['origin_url'] and checked['source_url'] == 'https://example.com/wire'
    assert checked['origin_quote'] == args['origin_quote'] and checked['quote'] == 'reduced throughput'
    with pytest.raises(ValueError):
        candidate(radar_db, **dict(args, origin='manual'))


def test_options_exclude_unusable_body_wrong_url_and_missing_version(radar_db):
    seed(radar_db)
    a = card('earlier', day='2026-11-01')
    a['sources'] += [dict(title=key, path='/articles/' + key + '?revision=1', url='https://example.com/' + key)
                     for key in ('snippet', 'badurl', 'missing')]
    index_rows(radar_db, [a])
    for key, url, extra in [('snippet','https://example.com/snippet', dict(requires_original_text=True)),
                            ('badurl','https://example.com/wrong', {})]:
        radar_db.add(ArticleVersion(article_key=key, revision=1, content_hash='hash2',
                     payload_json=json.dumps(dict(title='Source', url=url, content='reduced throughput', **extra))))
    radar_db.flush()
    rid = candidate(radar_db)['id']
    assert [row['article_key'] for row in evidence_options(radar_db, rid)] == ['wire']
    for key in ('snippet', 'badurl', 'missing'):
        with pytest.raises(ValueError):
            confirm(radar_db, rid, article_key=key)
