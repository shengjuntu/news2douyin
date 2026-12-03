"""Daily indexed actions remain source-grounded when a hypothesis retrieves them."""
from struct import pack

from sqlmodel import Session, select

from news2douyin.causal import retrieval
from news2douyin.semantic.models import ActionVector
from news2douyin.storage.models import ArticleVersion
from news2douyin.storage.utils import dumps
from news2douyin.world_radar.index import index_rows
from test_causal_hypothesis_recall import Encoder, STRIKE, QUOTE, causal_db, postgres_url
from test_world_story_index import card


def test_action_hypothesis_reuses_stored_vector_and_cites_earlier_original(causal_db, monkeypatch):
    engine = causal_db
    client = Encoder(engine)
    monkeypatch.setattr(retrieval, 'vector_client', lambda: client)
    cases = [
        ('valid', '2014-02-04', '2014-02-05', True),
        ('revised-later', '2014-02-04', '2014-02-12', True),
        ('unpublished', '', '', True),
        ('wrong-revision', '2014-02-04', '', False),
        ('future', '2014-02-11', '', True),
    ]
    with Session(engine) as session:
        rows = [card('gdelt:' + name, day='2014-02-04', local='', raw=name) for name, *_ in cases]
        # A second GDELT id shares the action signature. Only that member has
        # a dated source; the lexicographic representative's link is missing.
        rows[0]['action_signature'] = 'shared'
        rows.append(dict(card('gdelt:earlier-id', day='2014-02-04', local='', raw='missing'),
                         action_signature='shared'))
        index_rows(session, rows)
        vectors = session.exec(select(ActionVector)).all()
        for row in vectors:
            row.state = 'ready'
            row.profile = retrieval.profile(client)
            row.embedding = pack('<ff', 1., 0.)
            session.add(row)
        ids = {row.progress_key: row.action_id for row in vectors}
        for name, published, modified, pinned in cases:
            doc = dict(title='Dispatch from the unloading dock', content=QUOTE, url='https://example.com/' + name,
                       published_at=published)
            if modified:
                doc['modified_at'] = modified
            session.add(ArticleVersion(article_key=name, revision=1 if pinned else 2, content_hash='fixture',
                                       payload_json=dumps(doc)))
        session.commit()

    def lookup(excluded):
        return retrieval.collect_tree_pool(engine, [STRIKE], lower='2014-02-01T00:00:00Z',
                    upper='2014-02-10T00:00:00Z', exclude=excluded)

    pool = lookup(set())
    ranked = retrieval.rank_tree_pool(engine, pool)
    ref = 'action:' + ids['gdelt:earlier-id']
    assert pool.local['action_vector_hits'] == [[ref]]
    assert [row['ref'] for row in ranked.rows] == [ref]
    row = ranked.rows[0]
    assert row['occurred_at'] == '' and row['retrieval']['candidate_vector'] == 'stored'
    assert row['sources'][0]['progress_key'] == 'gdelt:valid'
    assert row['published_at'] == '2014-02-05'
    assert row['sources'][0]['quote'] == QUOTE and row['sources'][0]['revision'] == 1
    assert client.calls == [[STRIKE]]
    assert not lookup({ref}).candidates
    assert not lookup({'gdelt:valid'}).candidates
    with Session(engine) as session:
        assert set(session.exec(select(ActionVector.action_id))) == set(ids.values())
