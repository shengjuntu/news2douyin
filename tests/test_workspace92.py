from pathlib import Path
import re
import pytest
from fastapi.testclient import TestClient
from news2douyin.server.app import create_app
from news2douyin.server.navigation import AREAS, SECTIONS, ADMIN
from news2douyin.server.workspaces import DESKS


@pytest.fixture(scope='module')
def desk(tmp_path_factory):
    tmp=tmp_path_factory.mktemp('nav')
    app=create_app(db_url='sqlite:///'+str(tmp/'app.db'),storage_root=str(tmp/'storage'))
    yield TestClient(app),tmp/'storage'
    app.state.engine.dispose()


def test_nav_areas_and_routes(desk):
    c,_=desk
    for name,title,href in AREAS:
        r=c.get(href)
        assert r.status_code==200,(href,r.text[:200])
        assert r.text.count('data-area="')==4
        assert 'data-area="'+name+'" aria-current="true">'+title in r.text
        assert 'href="/admin/history-archive"' in r.text
    routes={r.path for r in c.app.routes if 'GET' in getattr(r,'methods',())}
    urls=[url for items in [ADMIN,*SECTIONS.values()] for _,url,_ in items]
    for d in DESKS.values():
        urls += [r[-1] for r in d['links']+d['secondary']]+[d['action'][1],d['more']]
    assert set(x.split('?')[0] for x in urls)-routes==set()


def test_old_entrypoints(desk):
    c,_=desk
    for link,area in [('/radar','radar'), ('/workbench','topics'),('/research/settings','admin'),
                      ('/wiki/inbox','wiki'),('/scripts','studio'),('/articles','radar'),
                      ('/knowledge','admin'),('/admin','admin'),('/workbench/export-weekly','studio'),
                      ('/workbench/export-discovery','topics'),('/workbench/trade-research','topics')]:
        r=c.get(link)
        assert r.status_code==200,(link,r.status_code)
        assert ('id="n2d-admin" class="n2d-selected"' if area=='admin' else f'data-area="{area}" aria-current="true"') in r.text,link


def test_wiki_create_search_edit_restore(desk):
    c,root=desk
    r=c.post('/wiki/save',data={'title':'关税','body':'# 关税\n\n例子见 [[产业链]]。'})
    assert r.status_code==200 and '未创建' in r.text
    assert c.post('/wiki/save',data={'title':'关税','body':'重复'}).status_code==409
    p=c.post('/wiki/save',data={'title':'产业链','body':'# 产业链\n\n中文检索与反向链接'})
    assert '反向链接 · 1' in p.text
    assert '产业链.md' in c.get('/wiki',params={'q':'中文检索'}).text
    page=c.get('/wiki/edit',params={'path':'产业链.md'})
    version=re.search(r'name="rev" value="([a-f0-9]{64})"',page.text)[1]
    post={'path':'产业链.md','rev':version,'body':'# 修订\n<script>alert(7)</script> [link](javascript:alert())'}
    r=c.post('/wiki/save',data=post)
    assert '修订' in r.text and '<script>alert(7)' not in r.text and 'href="javascript:' not in r.text
    assert c.post('/wiki/save',data=post).status_code==409
    old=c.get('/wiki/edit',params={'path':'产业链.md','restore':version})
    assert '中文检索' in old.text
    new=re.search(r'name="rev" value="([a-f0-9]{64})"',old.text)[1]
    assert new!=version
    r=c.post('/wiki/save',data=dict(path='产业链.md',rev=new,body='# 产业链\n\n中文检索与反向链接'))
    assert '反向链接 · 1' in r.text and '编辑前快照 · 2' in r.text


def test_disambiguation_and_file_safety(desk):
    c,root=desk
    folder=root/'wiki'
    folder.mkdir(exist_ok=True)
    for name in ('甲国','乙国'):
        (folder/name).mkdir()
        (folder/name/'商务部.md').write_text('# 商务部\n\n财政数据',encoding='utf-8')
    page=c.post('/wiki/save',data={'title':'注释','body':'[[商务部]] [[甲国/商务部.md|甲部]]'})
    assert '同名待选' in page.text and '甲部' in page.text
    assert '反向链接 · 1' in c.get('/wiki/page',params={'path':'甲国/商务部.md'}).text
    assert '反向链接 · 0' in c.get('/wiki/page',params={'path':'乙国/商务部.md'}).text
    assert c.get('/wiki/page',params={'path':'../x.md'}).status_code==404
    assert c.post('/wiki/save',data={'title':'../test','body':'test'}).status_code==422
    assert c.post('/wiki/save',data={'title':'test','body':'q'},headers={'Origin':'https://example.org'}).status_code==403
    if hasattr(Path, 'symlink_to'):
        try:
            (folder/'external.md').symlink_to(folder/'注释.md')
        except OSError:
            return
        assert c.get('/wiki/page',params={'path':'external.md'}).status_code==404
        folder=(root/'wiki-history')
        folder.mkdir(exist_ok=True)
        import hashlib
        fake=folder/hashlib.sha256('注释.md'.encode()).hexdigest()
        fake.symlink_to(root/'wiki', target_is_directory=True)
        assert '无法读取编辑快照' in c.get('/wiki/page',params={'path':'注释.md'}).text


def test_topic_navigation_and_trade_bookmarks(desk):
    c, _ = desk
    assert [x[0] for x in SECTIONS['topics']] == ['我的专题','研究项目','贸易观察']
    p=c.get('/discover')
    assert p.status_code==200 and 'data-area="topics" aria-current="true"' in p.text
    for url in ('/workbench/export-discovery','/workbench/trade-research','/workbench/trade-needs','/workbench/policy-evidence','/radar/trade-policy/discovery'):
        assert f'href="{url}"' in p.text
    assert '新建选题' in c.get('/workbench/new').text


def test_studio_active_list_and_weekly(desk):
    from sqlmodel import Session
    from news2douyin.storage.models import VideoWork, TaskRecord
    from news2douyin.desk.models import Watch
    c,_=desk
    with Session(c.app.state.engine) as s:
        for key,archive in [('work1',False),('work2',True)]:
            s.add(TaskRecord(task_id=key,profile_name='video',profile_json='{}',request_hash=key,status='succeeded'))
            s.add(VideoWork(task_id=key, title='作品'+key, archived=archive))
        s.add(Watch(key="w_vn",name="越南",kind="长期事件",scope="主题"))
        s.commit()
    page=c.get('/workbench/new?watch=w_vn')
    assert '来自专题' in page.text and '/focus/w_vn' in page.text
    body=dict(request_id='test-vietnam-project',watch='w_vn',title='越南原产地规则')
    made=c.post('/api/workbench',json=body)
    assert made.status_code==201, made.text[:200]
    key=made.json()['key']
    page=c.get('/studio')
    assert '越南原产地规则' in page.text and '/workbench/'+key in page.text
    assert '作品work1' in page.text and '作品work2' not in page.text
    for path in ('/workbench/export-weekly','/scripts','/videos','/handoff'):
        assert 'href="'+path+'"' in page.text
    assert c.delete('/api/workbench/'+key+'?version=0').status_code==200
    assert '越南原产地规则' not in c.get('/studio').text
    with Session(c.app.state.engine) as s:
        assert s.get(Watch,'w_vn').enabled
