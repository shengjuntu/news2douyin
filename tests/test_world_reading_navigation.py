from fastapi.testclient import TestClient
from sqlmodel import Session

from news2douyin.server.app import create_app
from news2douyin.world_radar.models import WorldBriefEdition
from news2douyin.storage.utils import dumps


def test_reading_paths_and_legacy_layer(tmp_path):
    app = create_app(db_url='sqlite:///' + str(tmp_path / 'world.db'), storage_root=str(tmp_path))
    with Session(app.state.engine) as session:
        session.add(WorldBriefEdition(day='2023-07-03', revision=1,
            started_at='2023-07-04T01:00:00Z', published_at='2023-07-04T01:01:00Z',
            payload_json=dumps(dict(indexed=7, highlights=[dict(title='本期行动', story_href='/radar/world/stories/x')]))))
        session.commit()
    client = TestClient(app)
    for suffix in ('', '?layer=market'):
        page = client.get('/radar/world' + suffix)
        assert page.status_code == 200
        assert 'data-world-view="signals" aria-pressed="true"' in page.text
        assert '商品研究线索' not in page.text
        assert '本期行动' in page.text and '2023-07-03' in page.text
    page = client.get('/radar/world', params={'layer': 'events'})
    assert 'data-world-view="events" aria-pressed="true"' in page.text
    target = client.get('/radar/world/semantic', params={'q':'查询 <进口>', 'day':'2023-07-03'})
    assert '查询 &lt;进口&gt;' in target.text and 'data-day="2023-07-03"' in target.text
    client.close()
    app.state.engine.dispose()
