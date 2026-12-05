import json

from sqlmodel import Session

from news2douyin.desk.models import RadarEntry, Watch
from news2douyin.desk.person_contacts import focus_contacts
from news2douyin.extraction.models import MentionReview, TextMention
from news2douyin.storage.models import Article, ArticleVersion, EventMoment

from test_focus_people_view import add, focus, people_db
from test_postgres_integration import postgres_url


DAY = '2026-11-20'
ROLES = [('Donald Trump', 'actor', 'person'), ('Alice Brown', 'participant', 'person')]


def _action(session, event, roles, *, quote=None, kind='meeting',
            status='reported', title=False, rejected=False, stale=False, watch='watched'):
    article_key, version_id = add(session, event, watch=watch)
    document = session.get(ArticleVersion, version_id)
    article = session.exec(Article.__table__.select().where(Article.article_key == article_key)).one()
    entry = session.get(RadarEntry, event)
    doc = json.loads(document.payload_json)
    sources = json.loads(entry.sources)
    if title:
        assert quote
        doc['title'] = quote
        session.get(Article, article.id).title = quote
        sources[0]['title'] = quote
        entry.title = quote
    else:
        quote = quote or 'Donald Trump and Alice Brown held talks. Carol Chen was mentioned.'
        doc['content'] = quote
        session.get(Article, article.id).content = quote
    document.payload_json = json.dumps(doc)
    entry.sources = json.dumps(sources)
    data = dict(kind=kind, quote=quote, status=status, field='title' if title else 'content',
                arguments=[dict(role=role, text=name, entity_type=entity_type)
                           for name, role, entity_type in roles])
    id = 'interaction-' + event
    session.add(TextMention(id=id, version_id=version_id, revision=1, article=article_key, data=json.dumps(data)))
    if rejected:
        session.add(MentionReview(id=id, decision='rejected'))
    if stale:
        session.add(ArticleVersion(article_key=article_key, revision=2, content_hash=event, payload_json='{}'))
    return dict(key=event, title=entry.title, day=DAY, seen=entry.seen, relevance=0, reason='')


def test_contact_groups_keep_reported_joint_evidence_only(people_db):
    with Session(people_db) as session:
        focus(session)
        watch = session.get(Watch, 'watched')
        watch.scope = '特朗普'
        records = [
            _action(session, 'one', ROLES + [('Carol Chen', 'target', 'person')]),
            _action(session, 'two', ROLES),
            _action(session, 'plan', ROLES, status='planned'),
            _action(session, 'statement', ROLES, kind='statement'),
            _action(session, 'removed', ROLES, rejected=True),
            _action(session, 'old', ROLES, stale=True),
        ]
        _action(session, 'outside-shortlist', ROLES)
        session.commit()
        data = focus_contacts(session, watch, DAY, DAY, 'observed', records)
        group, = data['groups']
        assert group['title'] == 'Alice Brown' and group['count'] == 2
        assert [row['key'] for row in group['items']] == ['one', 'two']
        assert group['items'][0]['source_path'] == '/articles/article-one?revision=1#m-interaction-one'
        assert group['items'][0]['quote'].startswith('Donald Trump and Alice Brown')
        # An ineligible representative may be retained in the time view, but
        # the contact must open the admitted variant and its own source revision.
        progress = [dict(key='old', variants=[{'key':'one'}, {'key':'two'}])]
        contacts = focus_contacts(session, watch, DAY, DAY, 'observed', records, progress=progress)
        collapsed, = contacts['groups']
        assert collapsed['count'] == 1 and collapsed['items'][0]['key'] == 'one'
        assert collapsed['items'][0]['source_path'] == group['items'][0]['source_path']


def test_contact_groups_use_dated_event_scope_and_typed_headline(people_db):
    with Session(people_db) as session:
        focus(session)
        watch = session.get(Watch, 'watched')
        watch.scope = '特朗普'
        records = [
            _action(session, 'headline', [('Trump','actor','unknown'), ('President Alice Brown','participant','unknown')],
                    quote='Trump meets President Alice Brown', title=True),
            _action(session, 'place', [('Trump','actor','unknown'), ('New York','participant','unknown')],
                    quote='Trump meets New York', title=True),
            _action(session, 'unverified-clock', ROLES),
        ]
        for key in ('headline', 'place'):
            session.add(EventMoment(moment_key=key, event_key=key, title=key, date_start=DAY, reviewed=True, time_kind='occurred'))
        session.commit()
        data = focus_contacts(session, watch, DAY, DAY, 'occurred', records)
        group, = data['groups']
        assert group['title'] == 'Alice Brown' and group['count'] == 1
        assert group['items'][0]['key'] == 'headline'


def test_people_dimension_links_to_selected_person_and_revision(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from news2douyin.desk.people_evidence import identity
    from news2douyin.server.app import create_app

    monkeypatch.setenv('NEWS2DOUYIN_FALKOR_URL', '')
    app = create_app(db_url=f'sqlite:///{tmp_path / "contacts.db"}', storage_root=str(tmp_path))
    watch_key = 'w_' + 'f' * 32
    with Session(app.state.engine) as session:
        focus(session, watch_key)
        session.get(Watch, watch_key).scope = '特朗普'
        _action(session, 'alice-meeting', ROLES, watch=watch_key)
        _action(session, 'david-meeting', [ROLES[0], ('David Reed', 'participant', 'person')],
                quote='Donald Trump and David Reed held talks.', watch=watch_key)
        session.commit()
    client = TestClient(app)
    try:
        path = f'/focus/{watch_key}'
        query = dict(view='person', dimension='people', anchor=DAY, period='day')
        page = client.get(path, params=query)
        assert page.status_code == 200
        assert '选择交往人物' in page.text and 'Alice Brown' in page.text and 'David Reed' in page.text
        selection = client.get(path, params=dict(query, group=identity('Alice Brown', 'person')['key']))
        assert selection.status_code == 200
        assert '/events/alice-meeting' in selection.text and '/events/david-meeting' not in selection.text
        assert '/articles/article-alice-meeting?revision=1#m-interaction-alice-meeting' in selection.text
    finally:
        client.close()
        app.state.engine.dispose()
