"""Reproducible, offline replay of locally generated focus leads and country goals."""
from tempfile import TemporaryDirectory
from pathlib import Path
from time import perf_counter
import argparse
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))

from sqlalchemy import insert, select, func
from news2douyin.server import wiki_daily as daily, wiki_goals as goals, wiki_planning as pl
from news2douyin.server.wiki_core import Core, now
from news2douyin.server.wiki_index import ResearchIndex
from news2douyin.desk.focus_models import FocusLead, FocusTrash
from news2douyin.desk.models import Watch


def check(count):
    with TemporaryDirectory(prefix='n2d-daily-test-') as folder:
        core=Core(Path(folder))
        core.research_index=ResearchIndex(core)
        core.root.mkdir()
        try:
            Watch.metadata.create_all(core.engine,tables=[t.__table__ for t in (FocusLead,FocusTrash,Watch)])
            for domain in goals.DOMAINS:
                params=dict(scope='directory',domain=domain,target=4,priority=3,days=90)
                goals.commit(core,goals.preview(core,**params)['token'],**params)
            pl.save(core,dict(subject='甲国',domain='贸易政策',title='关税什么时候生效？',keywords='甲国 关税'))
            stamp=now()
            day=goals.datetime.fromisoformat(stamp).astimezone(goals.ZONE).date().isoformat()
            with core.engine.begin() as conn:
                conn.execute(insert(Watch.__table__).values(key='w',name='虚构焦点',kind='keywords',scope='示例'))
                for lo in range(0,count,500):
                    rows=[]
                    for i in range(lo,min(lo+500,count)):
                        j=i//5
                        title=['甲国关税变更','智利工业产量','丙国天气通报'][j%3]
                        rows.append(dict(key='lead-'+str(i),watch='w',scope_version=1,candidate='report:'+str(i),
                          title=title+str(j),url=f'https://example.org/item/{j}?utm_source={i}',
                          provider='local',observed_at=stamp,excerpt='仅用于测试，不代表实际事件。'))
                    conn.execute(insert(FocusLead.__table__),rows)
            first=None
            for _ in range(2):
                start=perf_counter()
                batch=daily.run(core,day,daily.reserve(core,day),propagate=True)
                view=daily.read(core,day)
                stats=view['stats']
                assert stats['total']==count and stats['unique']==(count+4)//5
                assert all(stats[k]>0 for k in daily.ROUTES)
                assert stats['suggestions']==1
                assert daily.read(core,day,route='suggestions')['items'][0]['hits'][0]['support']==stats['proposed']
                assert first is None or first==batch
                print(f"批次 #{batch} · {count} 条输入 · {stats['unique']} 组 · 匹配 {stats['matched']} · "
                      f"提议 {stats['proposed']} · 归档 {stats['archive']} · {perf_counter()-start:.3f} 秒")
                first=batch
            with core.engine.connect() as conn:
                assert conn.scalar(select(func.count()).select_from(daily.I))==(count+4)//5
                assert conn.scalar(select(func.count()).select_from(daily.B))==1
                assert conn.scalar(select(func.count()).select_from(pl.Q))==1
        finally:
            core.engine.dispose()


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--rows',type=int,default=10000)
    args=parser.parse_args()
    if args.rows<15:
        parser.error('请提供至少 15 条记录。')
    check(args.rows)
