"""Exercise an offline burst and check that trials don't reread raw news or multiply costs."""
import argparse
from datetime import timedelta
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from sqlalchemy import event, func, insert, select

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))

from news2douyin.desk.focus_models import FocusLead, FocusTrash
from news2douyin.desk.models import Watch
from news2douyin.server import wiki_daily as daily, wiki_tasks as tasks, wiki_event_index as index
from news2douyin.server import wiki_goals as goals, wiki_framework as fw
from news2douyin.server.wiki_core import Core,now
from news2douyin.server.wiki_index import ResearchIndex


def check(count):
    with TemporaryDirectory(prefix='wiki-events-') as folder:
        core=Core(Path(folder))
        core.research_index=ResearchIndex(core)
        core.root.mkdir()
        try:
            Watch.metadata.create_all(core.engine,tables=[t.__table__ for t in (FocusLead,FocusTrash,Watch)])
            plan=dict(scope='group',domain='贸易政策',subjects='甲国、乙国',label='示例组',priority=3,target=2,days=90)
            goals.commit(core,goals.preview(core,**plan)['token'],**plan)
            fw.apply_templates(core,'甲国、乙国',['trade-doc','trade-scope','trade-roles'],2,3)
            today=goals.local_day()
            day=today.isoformat()
            stamp=now()
            original=tasks.preview(core,subject='甲国',budget=2)
            with core.engine.begin() as conn:
                conn.execute(insert(Watch.__table__).values(key='w',name='虚构焦点',kind='keywords',scope='示例'))
                for lo in range(0,count,500):
                    conn.execute(insert(FocusLead.__table__),[dict(
                        key=f'lead-{i}',watch='w',scope_version=1,candidate=f'report:{i}',
                        title=f'甲国宣布对乙国加征关税 · 示例 {i//5}',
                        url=f'https://example.org/news/{i//5}?utm_source={i}',observed_at=stamp,provider='local')
                        for i in range(lo,min(lo+500,count))])
            first=None
            for _ in range(2):
                start=perf_counter()
                batch=daily.run(core,day,daily.reserve(core,day),propagate=True)
                intake=perf_counter()-start
                with core.engine.connect() as conn:
                    events=conn.scalar(select(func.count()).select_from(index.E))
                    assert events==(count+4)//5
                queries=[]
                def record(conn,cursor,stmt,*args):
                    if stmt.lstrip().upper().startswith('SELECT'):
                        queries.append(stmt.lower())
                event.listen(core.engine,'before_cursor_execute',record)
                try:
                    start=perf_counter()
                    r=tasks.preview(core,subject='甲国',budget=2)
                    elapsed=perf_counter()-start
                finally:
                    event.remove(core.engine,'before_cursor_execute',record)
                assert first is None or first==(batch,r['token'])
                first=(batch,r['token'])
                assert not any('from focuslead' in sql or 'wiki_daily_item.payload' in sql for sql in queries)
                assert len(queries)<20
                promoted,=[t for t in r['tasks'] if 'event' in t]
                assert promoted['subject']=='甲国' and promoted['slot']=='trade-doc'
                assert all(p['used']==2 and p['selected']==1 for p in r['plans'].values())
                print(f"批次 #{batch} · {count} 条输入 · {events} 组 · 影响 1 题 · 整理 {intake:.3f} 秒 · 试排 {elapsed:.3f} 秒 · {len(queries)} 次读取")
            restored=tasks.preview(core,subject='甲国',budget=2,today=today+timedelta(days=index.NEWS_DAYS))
            assert restored['token']==original['token']
            print("到期顺序、预算和候选指纹恢复。")
        finally:
            core.engine.dispose()


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--rows',type=int,default=10000)
    args=parser.parse_args()
    if args.rows<1:
        parser.error('请提供正数。')
    check(args.rows)
