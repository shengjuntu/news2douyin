"""Offline scale check for v1.6. Does not read or modify the operating database."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from sqlalchemy import event, select, func
from news2douyin.server import wiki_budget as budget, wiki_goals as goals, wiki_framework as fw
from news2douyin.server.wiki_core import Core
from news2douyin.server.wiki_index import ResearchIndex


def check():
    with TemporaryDirectory(prefix='n2d-budget-check-') as folder:
        core=Core(Path(folder))
        core.research_index=ResearchIndex(core)
        core.root.mkdir()
        reads=[]
        def record(conn,cursor,stmt,params,context,many):
            if stmt.lstrip().upper().startswith('SELECT'):
                reads.append(stmt)
        try:
            countries=goals.directory()
            for domain in fw.TEMPLATES:
                p=dict(scope='directory',domain=domain,target=4,priority=3,days=90)
                goals.commit(core,goals.preview(core,**p)['token'],**p)
            event.listen(core.engine,'before_cursor_execute',record)
            expected=len(countries)*sum(len(slots) for slots in fw.TEMPLATES.values())
            for total in (20,10000):
                reads.clear()
                started=perf_counter()
                r=budget.preview(core,budget=total)
                elapsed=perf_counter()-started
                s=r['stats']
                assert len(reads)<20*len(fw.TEMPLATES)
                assert len(r['subjects'])==len(countries) and len(r['domains'])==len(fw.TEMPLATES)
                assert s['count']==len({t['key'] for t in r['rows']})==expected
                assert s['floor']<=s['used']==s['research']['used']<=total and s['event']['used']==0
                assert s['used']==sum(t['cost'] for t in r['rows'] if t['order'])
                assert 0<=total-s['used']==s['remaining']<min(t['cost'] for t in r['rows'] if not t['order'])
                assert s['selected']+s['pending']==expected
                assert min(s['selected'],len(countries))==len({t['subject'] for t in r['rows'] if t['order']})
                print(f"{len(countries)} 个对象 · {len(r['domains'])} 个领域 · {expected} 个候选 · "
                      f"预算 {total} 点 · 入选 {s['selected']} 题 · 剩余 {s['remaining']} 点 · 读取 {len(reads)} 次 · 试排 {elapsed:.3f} 秒")
            assert budget.commit(core,r['token'],0,**r['params'])
            assert not budget.commit(core,r['token'],0,**r['params'])
            saved=budget.saved_plan(core,r['day'])
            assert saved['items']==[t for t in r['rows'] if t['order']]
            assert budget.preview(core)['matches']
            with core.engine.connect() as conn:
                assert conn.scalar(select(func.count()).select_from(budget.D))==1
                assert conn.scalar(select(func.count()).select_from(fw.Q))==0
            print('重复保存后仍是 1 份联合计划，新增登记问题 0 道')
        finally:
            core.engine.dispose()


if __name__=='__main__':
    check()
