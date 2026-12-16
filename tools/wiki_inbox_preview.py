"""Run only the Wiki inbox locally. No PostgreSQL or other news workers."""
from contextlib import asynccontextmanager
from pathlib import Path
import argparse
import json
from tempfile import TemporaryDirectory
import sys

import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'src'))
from news2douyin.server.wiki_inbox import register
from news2douyin.server.wiki_pages import register as register_pages
from news2douyin.server.template_filters import local_ts


def build(root):
    @asynccontextmanager
    async def lifespan(app):
        app.state.wiki_inbox.start()
        try:
            yield
        finally:
            app.state.wiki_inbox.stop()
            app.state.wiki_core.engine.dispose()

    app = FastAPI(lifespan=lifespan)
    env = Environment(loader=FileSystemLoader(ROOT/'src/news2douyin/server/templates'),
                      autoescape=select_autoescape(['html']))
    env.filters['local_ts'] = local_ts
    def render(template, **context):
        return HTMLResponse(env.get_template(template).render(inbox_only=True, **context))
    register(app, root, render)
    register_pages(app, root, render)

    @app.get('/')
    def home():
        return RedirectResponse('/wiki/inbox')
    return app


def demo(root):
    """Populate only the temporary test directory created by --demo."""
    app=build(root)
    box=app.state.wiki_inbox
    box.agent_root=''
    core=app.state.wiki_core
    box.scan()
    title='车厘子的春节销售窗口.md'
    group=box.source/'跨境供应链研究（演示）'
    group.mkdir()
    (group/'到货汇总.md').write_text('演示数字，截至除夕到货 1,500 箱。',encoding='utf-8')
    (group/'销售周报.md').write_text('演示数字，截至除夕销售 1,200 箱。',encoding='utf-8')
    core.manual(title,'# 车厘子的春节销售窗口\n\n节前销售量为 1,200 箱，统计截至除夕。\n\n这批货采用海运。','',
        dict(sources=[dict(name='销售周报.md（演示）',position='第 1 行 · 终端销售',url='')],
             relations=[dict(kind='分析方法',target='报童模型',note='需求不确定时如何安排进货量')]),
        note='整理销售记录，统一单位为箱。')
    box.scan()
    box.scan()
    item=box.listing()['rows'][0]
    job=box.jobs/box.submit(item['key'],item['revision'],'')[0]
    changes=[]
    def draft(path,body,**values):
        file=job/'drafts'/path
        file.parent.mkdir(parents=True,exist_ok=True)
        file.write_text(body,encoding='utf-8')
        changes.append(dict({'path':path,'base':''},**values))
    draft(title,'# 车厘子的春节销售窗口\n\n节前到货量为 1,500 箱，统计截至除夕。\n\n这批货采用海运。',
          base=core.head(title).digest,reason='两份材料分别统计到货量和销售量，差了 300 箱。原文是否要保留两个数字，分别注明口径？',
          sources=[dict(name='到货汇总.md（演示）',position='第 1 行 · 已签收货物')],
          relations=[dict(kind='关联商品',target='智利车厘子',note='春节前集中到港')])
    draft('方法/报童模型.md','# 报童模型\n\n如何平衡缺货损失和剩货成本？参见 [[车厘子的春节销售窗口]]。')
    draft('商品/智利车厘子.md','# 智利车厘子\n\n参见 [[车厘子的春节销售窗口]]。',
          relations=[dict(kind='跟踪主题',target='车厘子的春节销售窗口',note='节前到货及周转')])
    (job/'proposals.json').write_text(json.dumps({'job_id':job.name,'changes':changes}),encoding='utf-8')
    (job/'report.md').write_text('模拟导入。两张新页，一处口径分歧。数字为演示用。',encoding='utf-8')
    box.scan()
    return app



def agent_demo(root):
    """Feed raw mixed fixtures through the real command-line worker in a temporary directory."""
    from news2douyin.wiki_agent.cli import main
    app=build(root)
    box=app.state.wiki_inbox
    box.agent_root=''
    box.scan()
    group=box.source/'智利车厘子 · 节前到港（模拟）'
    group.mkdir()
    (group/'说明.md').write_text('本批为虚构示例。请分别核对到货、销售和运输方式。',encoding='utf-8')
    (group/'到港记录.csv').write_text(
        '主题,指标,口径,数值\n车厘子到货量,到货,截至除夕,1500 箱\n运输方式,干线,首批,海运\n',encoding='utf-8')
    (group/'复核.jsonl').write_text(json.dumps(
        dict(主题='车厘子到货量',指标='到货',口径='截至除夕',数值='1350 箱'),ensure_ascii=False)+'\n',encoding='utf-8')
    (group/'现场').mkdir()
    (group/'现场'/'说明会.vtt').write_text(
        'WEBVTT\n\n00:00:08.000 --> 00:00:12.000\n销售记录是 1200 箱，和到货分开统计。\n',encoding='utf-8')
    (group/'现场'/'说明会.mp4').write_bytes(b'demo placeholder, no media')
    box.scan()
    box.scan()
    item=box.listing()['rows'][0]
    job=box.submit(item['key'],item['revision'],'')[0]
    if main(['once','--root',str(root),'--job',job]):
        raise RuntimeError('模拟资料导入失败')
    box.scan()
    return app


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='在本地独立试用 Wiki 收件箱')
    parser.add_argument('--storage-root', default='runs_v7')
    parser.add_argument('--port', type=int, default=18087)
    parser.add_argument('--demo',action='store_true',help='在临时目录试用车厘子裁决示例，退出即清理')
    parser.add_argument('--agent-demo',action='store_true',help='临时目录实跑 Agent，示例数据均为模拟')
    args = parser.parse_args()
    if args.demo or args.agent_demo:
        with TemporaryDirectory(prefix='n2d-wiki-demo-') as folder:
            print('演示数据仅保存在临时目录。请打开 http://127.0.0.1:%d/wiki/review' % args.port)
            uvicorn.run((agent_demo if args.agent_demo else demo)(folder),host='127.0.0.1',port=args.port)
        sys.exit(0)
    uvicorn.run(build(args.storage_root), host='127.0.0.1', port=args.port)
