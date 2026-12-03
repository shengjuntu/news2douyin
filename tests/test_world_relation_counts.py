from news2douyin.world_radar.index import index_rows
from news2douyin.world_radar.relation_counts import attach_counts
from news2douyin.world_radar.relations import propose, review
from test_postgres_integration import postgres_url
from test_world_radar_developments import radar_db
from test_world_story_index import card


def test_timeline_counts_aliases_and_retains_decision_history(radar_db):
    inputs = [dict(card('gdelt:1', local=''), action_signature='one-action'),
              dict(card('gdelt:2', local=''), action_signature='one-action'),
              card('later'), card('unrelated')]
    index_rows(radar_db, inputs)
    link = propose(radar_db, from_key='gdelt:1', to_key='later', kind='amplifies', mechanism='运输延迟')
    review(radar_db, link['id'], decision='reject')
    items = [dict(key=r['key']) for r in inputs]
    attach_counts(radar_db, items)
    assert [row['relation_count'] for row in items] == [1, 1, 1, 0]
