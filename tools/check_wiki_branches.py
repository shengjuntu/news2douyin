"""Offline repeatability check, using only a temporary Wiki and a SQLite ledger."""
from hashlib import sha256
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from sqlalchemy import insert

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from news2douyin.server import wiki_branches as br, wiki_planning as planning
from news2douyin.server.wiki_core import Core, R, encode, now
from news2douyin.server.wiki_index import ResearchIndex


def check():
    with TemporaryDirectory(prefix='n2d-branch-check-') as folder:
        core=Core(Path(folder))
        core.research_index=ResearchIndex(core)
        core.root.mkdir()
        try:
            rows=[]
            for i in range(1200):
                name=f'材料{i}.md'
                country='甲国' if i%2==0 else '乙国'
                body=f'# 模拟档案 {i}\n{country}税率依据 [[授权文件{i//2%75:02d}]]。\n'
                (core.root/name).write_bytes(body.encode())
                rows.append(dict(path=name,digest=sha256(body.encode()).hexdigest(),body=body,
                                 details=encode(dict(sources=[],relations=[])),created=now(),
                                 actor='单机演示',job='',note=''))
            with core.engine.begin() as conn:
                conn.execute(insert(R),rows)
            q=planning.save(core,dict(subject='甲国',domain='贸易政策',title='税率由谁决定？',
                                      keywords='甲国 税率'))
            for step,expected in enumerate((50,25,0),1):
                started=perf_counter()
                result=br.scan(core,q,1)
                print(f"第 {step} 轮，匹配 {result['matched']} 页，缺页目标 {result['targets']} 个，"
                      f"新增或更新 {result['changed']} 项，耗时 {perf_counter()-started:.3f} 秒")
                assert (result['matched'],result['targets'],result['changed'])==(600,75,expected)
            records=br.listing(core,q,0,100)['items']
            assert len(records)==75
            assert all(len(r['versions'])==8 for r in records)
            assert planning.preview(core)['count']==1
            print('检查通过。未审核的 75 项候选没有进入问题库。')
        finally:
            core.engine.dispose()


if __name__=='__main__':
    check()
