"""Scale and consistency check on isolated, synthetic archived days only."""
import argparse
from datetime import datetime,time,timedelta,timezone
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from sqlalchemy import event, select, func, insert
from news2douyin.server import wiki_budget as budget, wiki_goals as goals, wiki_framework as fw
from news2douyin.server import wiki_replay as replay, wiki_replay_archive as archive
from news2douyin.server.wiki_core import Core,encode
from news2douyin.server.wiki_index import ResearchIndex


def check(days):
    with TemporaryDirectory(prefix='n2d-replay-check-') as folder:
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
            n=len(countries)*sum(len(slots) for slots in fw.TEMPLATES.values())
            end=goals.local_day()-timedelta(days=1)
            start=end-timedelta(days=days-1)
            with core.engine.begin() as conn:
                for i in range(days):
                    d=start+timedelta(days=i)
                    f=budget._read(core,conn,d,{},include_pending=True)
                    stamp=datetime.combine(d,time(11,30),tzinfo=goals.ZONE).astimezone(timezone.utc).isoformat()
                    assert len(f['rows'])==n
                    conn.execute(insert(budget.D).values(day=f['day'],revision=1,token=f['token'],updated=stamp,
                        settings=encode(f['params']),pending=encode(f['pending']),snapshot=encode(budget.snapshot(f,stamp,1))))
                    archive.replace(conn,f,stamp,1)
                size=conn.scalar(select(func.sum(func.length(archive.R.c.payload))))
            event.listen(core.engine,'before_cursor_execute',record)
            for _ in range(2):
                reads.clear()
                then=perf_counter()
                r=replay.report(core,start=start.isoformat(),end=end.isoformat())
                elapsed=perf_counter()-then
                assert len(reads)==1 and 'wiki_replay_day' in reads[0]
                assert len(r['summary'])==6 and len(r['daily'])==days and len(r['rows'])==n
                assert all(t['plans']['mixed_dynamic']['original'] for t in r['daily'])
                assert all(t['cost']<=t['budget']==20*days for t in r['summary'].values())
                print(f"{days} 天 · 每日 {n} 题 · 6 组 · 压缩后 {size} 字节 · 读取 {len(reads)} 次 · {elapsed:.3f} 秒",flush=True)
                if _:
                    assert r['fingerprint']==original
                original=r['fingerprint']
                del r
            print('报告校验值一致，逐日联合动态入选顺序与原计划一致')
        finally:
            core.engine.dispose()


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--days',type=int,choices=range(1,32),default=7)
    check(parser.parse_args().days)
