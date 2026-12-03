from datetime import datetime, timedelta

import pytest
from sqlmodel import select

from news2douyin.digest.calendar import BEIJING
from news2douyin.semantic.explore import action_detail, trace
from news2douyin.semantic.models import ActionVector
from news2douyin.selection.source_models import SourcePreview
from news2douyin.storage.articles import identity_key
from news2douyin.storage.models import ArticleVersion
from news2douyin.storage.utils import dumps
from news2douyin.world_radar.index import index_rows
from test_postgres_integration import postgres_url
from test_world_radar_developments import radar_db
from test_world_story_index import card


def test_read_versioned_sources_across_all_action_members(radar_db):
    rows = [dict(card('gdelt:'+key, raw=key, local=''), action_signature='one-action')
            for key in ('one', 'two', 'stale')]
    # Repeated pointer in a second member must not duplicate a page.
    rows[1]['sources'].append(rows[0]['sources'][0])
    index_rows(radar_db, rows)
    for key in ('one','two','stale'):
        url = 'https://example.com/'+key
        doc = dict(title='Wire', content='prefix Pinned evidence – exact '+key, url=url)
        radar_db.add(ArticleVersion(article_key=key, revision=2 if key == 'stale' else 1,
                     content_hash='x', payload_json=dumps(doc)))
        if key == 'stale':
            radar_db.add(SourcePreview(key=identity_key({'url':url}), title='Wire', excerpt='live, different',
                                       source_url=url))
    radar_db.commit()
    key = radar_db.exec(select(ActionVector.action_id)).one()
    a = action_detail(radar_db, key, limit=1)
    b = action_detail(radar_db, key, offset=1, limit=3)
    assert a['next_offset'] == 1 and b['next_offset'] is None
    sources = {s['url'].split('/')[-1]: s for s in a['sources'] + b['sources']}
    assert len(a['sources'] + b['sources']) == len(sources) == 3
    assert sources['one']['kind'] == 'archived'
    assert sources['two']['excerpt'] == 'Pinned evidence – exact two'
    assert sources['two']['path'] == '/articles/two?revision=1'
    assert sources['stale']['kind'] == 'index' and sources['stale']['revision'] == 0
    with pytest.raises(KeyError):
        action_detail(radar_db, 'never-seen')


def test_publisher_preview_requires_matching_article_and_title(radar_db):
    rows = [card('x', raw='one'), card('y', raw='two')]
    for row in rows:
        ref = row['sources'][0]
        ref['path'] = ref['url']
        radar_db.add(SourcePreview(key=identity_key({'url':ref['url']}), source_url=ref['url'],
                                   title='Wire' if row['key']=='x' else 'Different article',
                                   excerpt='Some exact words.'))
    index_rows(radar_db, rows)
    radar_db.commit()
    ids = dict(radar_db.exec(select(ActionVector.progress_key, ActionVector.action_id)).all())
    assert action_detail(radar_db,ids['x'])['sources'][0]['kind'] == 'publisher'
    assert action_detail(radar_db,ids['y'])['sources'][0]['kind'] == 'index'


def test_anchor_trace_requires_grounded_links_and_keeps_unknown_dates_out_of_chronology(radar_db):
    # All actions were collected on one day. Occurrence dates differ.
    day = datetime.now(BEIJING).date() - timedelta(days=1)
    first = (day - timedelta(days=1)).isoformat()
    close = card('close', day=first, local='escondida', raw='close')
    close.update(title='Escondida mine closure')
    reopen = card('plan', day=day.isoformat(), local='escondida', raw='plan')
    next_site = card('local-copper', day=day.isoformat(), local='other-country', raw='copper')
    unsure = card('negotiations', day='', local='escondida', raw='talks')
    related = card('same-site', day=day.isoformat(), local='dispatch', raw='site')
    related.update(title='Escondida mine talks')
    no_source = card('not-backed', day=first, local='escondida', raw='bad')
    no_source['sources'] = []
    for item in [close, reopen, next_site, unsure, related, no_source]:
        item['observed_at'] = day.isoformat()+'T04:00:00Z'
    index_rows(radar_db, [close, reopen, next_site, unsure, related, no_source])
    radar_db.commit()
    ids = dict(radar_db.exec(select(ActionVector.progress_key, ActionVector.action_id)).all())
    class Nearest:
        def find(self, **kwargs):
            assert kwargs['anchor_id'] == ids['close']
            return dict(items=[dict(action_id=ids['local-copper'], score=.99),
                               dict(action_id=ids['same-site'], score=.86)], scanned=6, coverage={},
                        map_revision=3, projection='published')
    result = trace(radar_db.get_bind(), Nearest(), anchor_id=ids['close'],
                   start_day=first, end_day=day.isoformat(), map_day=day.isoformat())
    assert (result['map_revision'], result['projection']) == (3, 'published')
    kinds = {item['progress_key']:item['match_kind'] for item in result['items']}
    assert kinds == {'plan':'same_story', 'same-site':'possible'}
    assert [row['progress_key'] for row in result['undated']] == ['negotiations']
    assert all(item['sources'] and item['date'] for item in result['items'])
    assert result['anchor']['first_day'] == day.isoformat() and result['anchor']['occurred_on'] == first
