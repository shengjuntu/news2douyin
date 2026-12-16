"""Offline v1.3 acceptance check. Synthetic targets and Wiki pages in a temporary directory."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from news2douyin.server import wiki_goals as goals, wiki_framework as fw, wiki_tasks as tasks
from news2douyin.server.wiki_core import Core
from news2douyin.server.wiki_index import ResearchIndex
from sqlalchemy import event, select, func


def check():
    with TemporaryDirectory(prefix='n2d-task-check-') as folder:
        core=Core(Path(folder))
        core.research_index=ResearchIndex(core)
        core.root.mkdir()
        reads=[]
        def record(conn,cursor,stmt,params,context,many):
            if stmt.lstrip().upper().startswith('SELECT'):
                reads.append(stmt)
        event.listen(core.engine,'before_cursor_execute',record)
        try:
            countries=goals.directory()
            total=0
            started=perf_counter()
            for domain,slots in fw.TEMPLATES.items():
                params=dict(scope='directory',domain=domain,target=4,priority=3,days=90)
                goals.commit(core,goals.preview(core,**params)['token'],**params)
                args=dict(domain=domain,subject=countries[0],budget=2*len(countries))
                reads.clear()
                r=tasks.preview(core,**args)
                size=len(reads)
                assert size<20
                assert len(r['tasks'])==len({t['key'] for t in r['tasks']})==len(countries)*len(slots)
                assert r['plans']['breadth']['countries']==len(countries)
                assert r['plans']['breadth']['used']==args['budget']
                assert r['plans']['depth']['selected']==len(slots)
                assert r['plans']['depth']['countries']==1
                assert tasks.save(core,'breadth',r['token'],0,**args)
                assert not tasks.save(core,'breadth',r['token'],0,**args)
                repeat=tasks.preview(core,**args)
                assert repeat['token']==r['token'] and repeat['revision']==1 and repeat['draft_matches']
                assert len(repeat['draft']['items'])==len(countries)
                total+=len(r['tasks'])
                print(f"{domain} · {len(r['tasks'])} 个候选，首次试排读取 {size} 次")
            with core.engine.connect() as conn:
                assert conn.scalar(select(func.count()).select_from(tasks.D))==len(fw.TEMPLATES)
                assert conn.scalar(select(func.count()).select_from(fw.Q))==0
            print(f"{len(countries)} 个对象 · {total} 个候选 · {len(fw.TEMPLATES)} 份清单 · 0 道新题 · 合计 {perf_counter()-started:.3f} 秒")
        finally:
            core.engine.dispose()


if __name__=='__main__':
    check()
