"""Reproducible cross-country trial on a disposable Wiki, without an Agent."""
from hashlib import sha256
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from sqlalchemy import insert

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from news2douyin.server import wiki_editions as ed, wiki_framework as fw, wiki_planning as planning
from news2douyin.server.wiki_core import Core, R, encode, now
from news2douyin.server.wiki_index import ResearchIndex


def check():
    with TemporaryDirectory(prefix='n2d-editions-check-') as folder:
        core=Core(Path(folder))
        core.research_index=ResearchIndex(core)
        core.root.mkdir()
        try:
            countries=[f'示例国{i:02d}' for i in range(20)]
            objects='，'.join(countries)
            rows=[]
            for i in range(1200):
                name=f'材料{i}.md'
                countries_here=objects if i<20 else countries[i%20]
                body=f'# 模拟档案 {i}\n{countries_here} 由海关签发证明。\n'
                (core.root/name).write_bytes(body.encode())
                rows.append(dict(path=name,digest=sha256(body.encode()).hexdigest(),body=body,
                                 details=encode(dict(sources=[],relations=[])),created=now(),
                                 actor='单机演示',job='',note=''))
            with core.engine.begin() as conn:
                conn.execute(insert(R),rows)
            title='证明由谁签发？'
            q=planning.save(core,dict(subject=countries[0],domain='贸易政策',title=title,keywords='签发'))
            key=fw.suggest(core,q,1,title,'签发','逐国调查签发机构')
            for n in (1,2):
                start=perf_counter()
                trial=ed.trial(core,key,subjects=objects)
                stats=trial['impact']
                assert stats['matched']==20 and stats['shared']==20 and stats['pages']==1200
                assert all(r['count']==79 for r in trial['rows'])
                assert stats['available']==19
                print(f'试填 {n}，20 个对象，去重后 1200 页，其中 20 页同时匹配多个对象，用时 {perf_counter()-start:.3f} 秒')
            assert planning.preview(core)['count']==1
            ed.commit(core,key,trial['token'],'publish','通过',subjects=objects)
            assert planning.preview(core)['count']==1
            view=ed.trial(core,key,subjects=objects)
            assert ed.commit(core,key,view['token'],'apply',selected=countries[1:],subjects=objects)['added']==19
            assert fw.apply_templates(core,objects,[view['code']],4,3)['kept']==20
            assert ed.trial(core,key,subjects=objects)['impact']['available']==0
            assert planning.preview(core)['count']==20
            print('检查通过。试填和发布未新增问题，选中后新建 19 题，重复使用保留全部 20 题。')
        finally:
            core.engine.dispose()


if __name__=='__main__':
    check()
