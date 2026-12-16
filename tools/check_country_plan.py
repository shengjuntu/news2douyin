"""Plan the entire offline country directory. Exercise all templates without creating work."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from news2douyin.server import wiki_goals as goals, wiki_framework as fw, wiki_planning as planning
from news2douyin.server.wiki_core import Core
from news2douyin.server.wiki_index import ResearchIndex


def check():
    with TemporaryDirectory(prefix='n2d-country-goals-') as folder:
        core=Core(Path(folder))
        core.research_index=ResearchIndex(core)
        core.root.mkdir()
        try:
            countries=goals.directory()
            for domain in goals.DOMAINS:
                params=dict(scope='directory',domain=domain,target=1,priority=2,days=180)
                trial=goals.preview(core,**params)
                assert trial['changed']==len(countries)
                goals.commit(core,trial['token'],**params)
            override=dict(scope='focus',domain='工业体系',subjects='智利',priority=5,target=3,days=30)
            key=goals.commit(core,goals.preview(core,**override)['token'],**override)
            start=perf_counter()
            model=goals.board(core)
            view=goals.matrix(model)
            assert view['planned']==len(countries)*len(goals.DOMAINS)
            assert view['counts']['empty']==view['planned']
            assert view['rows'][0]['subject']=='智利'
            assert view['rows'][0]['best']['target']==3
            print(f"{len(countries)} 个对象，{view['planned']} 个规划单元，计算用时 {perf_counter()-start:.3f} 秒")
            cancel=dict(series=key,version=1,action='retire')
            goals.commit(core,goals.preview(core,**cancel)['token'],**cancel)
            cell=goals.board(core)['cells']['智利','工业体系']
            assert (cell['priority'],cell['days'],cell['target'])==(2,180,1)
            count=0
            for name in countries:
                for domain,slots in fw.TEMPLATES.items():
                    for code,n,title,terms in slots:
                        fw.template_fields(name,domain,title,terms,n)
                        count+=1
            assert not planning.preview(core)['count']
            print(f'全部 {count} 组建题参数通过校验。撤销单国重点后恢复共同目标，未创建问题或任务。')
        finally:
            core.engine.dispose()


if __name__=='__main__':
    check()
