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
from news2douyin.server.navigation import navigation, WIKI_ADMIN


def build(root,dispatch_options=None):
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
        shell=navigation(template,'wiki')
        shell.update(group='wiki',areas=(),admin=WIKI_ADMIN,sections=navigation('wiki_home')['sections'])
        return HTMLResponse(env.get_template(template).render(inbox_only=True,shell=shell, **context))
    register(app, root, render)
    register_pages(app, root, render,dispatch_options=dispatch_options)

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


def research_demo(root):
    """Illustrative trade case, isolated in a temporary directory by --research-demo."""
    app=build(root)
    app.state.wiki_inbox.agent_root=''
    app.state.wiki_inbox.scan()
    core=app.state.wiki_core
    def add(path,body,source,position,*relations):
        title=Path(path).stem
        core.manual(path,'# '+title+'\n\n'+body+'\n\n教学模拟，所有数量与记录均为虚构。','',
                    dict(sources=[dict(name=source,position=position,url='')],
                         relations=[dict(kind=k,target=t,note=n) for k,t,n in relations]),
                    note='关联研究演示 · 虚构案例')
    add('商品/智利车厘子.md','节前销售窗口短，进口商需要在到货时间、运费和剩余库存之间做选择。',
        '商品档案.md','节前销售窗口',('采用运输方式','冷链海运','模拟订单采用海运。'))
    add('物流/冷链海运.md','船期决定了到达港口的时间。提单上的数量不等同于最终签收数量。',
        '船期表.csv','第 2 条')
    add('单据/港口卸船.md','腊月廿八，提单 A07 对应的卸船量为 1,500 箱。还需核实离港交接。',
        '港口记录.csv','A07 · 卸船',('运输方式','冷链海运','海运到港。'))
    add('单据/市场签收.md','除夕中午，市场累计签收 1,350 箱。交接人员提到另一车仍在路上，未确认装载量。见 [[承运回单]]。',
        '收货表.jsonl','第 1 行',('后续环节','终端销售','两端记录截至同一时点。'))
    add('单据/终端销售.md','截至除夕 12 时，已售 1,200 箱。需要库存盘点、调拨和退货记录才能推算损耗。',
        '市场日报.pdf','第 3 页')
    add('方法/库存核对.md','核对到货、签收、已售三种口径。详见 [[节前到货差额]]。','复核说明.md','第 4 行')
    add('研究/进口商备货.md','进口商如何确定订货量？先排查不同统计环节产生的差额，再估算缺货风险。',
        '采购笔记.md','问题 2',('参考案例','节前到货差额','采购数量与实际到货的比较。'))
    add('专题/节前到货差额.md','同一批智利车厘子，卸船 1,500 箱，签收 1,350 箱，卖出 1,200 箱。两个环节相差各 150 箱，不能将总差额直接算作损耗。\n\n需要两份补充材料，一份是承运回单，一份是 [[库存盘点表]]。',
        '到货复核表.csv','批次 A07',('涉及商品','智利车厘子','比较同一批车厘子。'),
        ('核对卸船','港口卸船','记录第一段的起点。'),('核对签收','市场签收','核对两个环节的分界。'),
        ('核对销量','终端销售','核对同一批次的销售量。'))
    return app


def schedule_demo(root):
    """Fictional questions in an isolated Wiki. A new receipt wakes a waiting question."""
    from news2douyin.server import wiki_planning as planning
    app = research_demo(root)
    core = app.state.wiki_core
    def add(subject,domain,title,keywords,lane,priority,cost,level,target,urgency=0,reuse=2):
        fields=dict(subject=subject,domain=domain,title=title,keywords=keywords,lane=lane,
                    priority=priority,cost=cost,level=level,target=target,urgency=urgency,reuse=reuse)
        return planning.save(core,fields)
    def wait(key):
        row=next(x for x in planning.preview(core)['rows'] if x['id']==key)
        planning.transition(core,key,row['version'],'waiting',row['material_key'])
    add('智利','出口物流','车厘子走海运，船期怎样影响春节前的销售窗口？','智利 车厘子,冷链 船期','base',5,4,1,3,2,5)
    add('甲国','政府组织','哪些机构决定进口关税，哪些机构负责执行？','甲国 关税','base',4,3,0,2,1,4)
    add('甲国','国际贸易','这次关税调整涉及哪些商品，何时生效？','甲国 关税','event',5,6,0,2,5,4)
    add('甲国','工业体系','行业协会参与调整的证据有哪些？','甲国 行业协会','explore',2,1,0,3)
    add('中国','库存管理','核对市场签收和终端销售的统计时点','市场签收,终端销售','refresh',3,2,1,2)
    add('智利','定价','海运费变化会如何影响进口商的订货量？','海运,运费','gap',4,5,1,4)
    wait(add('中国','市场流通','签收后未售出的货物如何处理？','库存盘点表','gap',3,2,1,3))
    wait(add('智利','出口物流','卸船和签收之间相差的 150 箱去了哪里？','承运回单','gap',5,4,1,3,3,4))
    core.manual('单据/承运回单.md','# 承运回单\n模拟批次 A07，另车装载 150 箱，交接时间待核。','',
                dict(sources=[dict(name='承运回单（虚构）',position='第 1 行',url='')],relations=[]))
    return app


def atlas_demo(root):
    """Simulated records only, isolated from the user's knowledge base."""
    from news2douyin.server import wiki_framework as fw
    app=research_demo(root)
    core=app.state.wiki_core
    def add(name,body,source,position,relations=()):
        core.manual(name,body,'',dict(sources=[dict(name=source,position=position,url='')],
            relations=[dict(kind=k,target=t,note=n) for k,t,n in relations]))
        return core.head(name)
    doc=add('甲国/贸易通告.md','# 进口关税调整通告\n\n> 教学案例 · 甲国及相关机构均为虚构。\n\n'
        '## 哪一天开始执行？\n\n甲国贸易署在 3 月 1 日公布了新的进口关税安排。4 月 1 日起，本通告仅适用于表中由乙国直接出口至甲国、原产地为乙国的冷藏水果。\n\n'
        '## 涉及哪些商品？\n\n| 商品 | 公告前 | 公告后 |\n| --- | ---: | ---: |\n| 鲜樱桃 | 8% | 5% |\n| 蓝莓 | 6% | 6% |\n\n'
        '## 从公告到港口\n\n[[港口申报办法]]要求进口商提交原产地文件。海关按申报日执行新税率。'
        '通告没有列明税率的最终决定机构，需核对 [[税则授权书]]。\n\n'
        '出口商还要看船期。参见 [冷链运输](../物流/冷链海运.md)。',
        '甲国贸易通告（模拟）','第 2 页 · 生效条款',[('发布机构','甲国贸易署','负责公布生效日期')])
    agency=add('甲国/甲国贸易署.md','# 甲国贸易署\n\n甲国经济部门包含贸易署，负责发布进出口政策通知。详见 [[进口关税调整通告]]。','机构名录（模拟）','第 5 行')
    port=add('甲国/港口申报办法.md','# 港口申报办法\n\n甲国海关审核商品申报和原产地证书，按申报日执行 [[进口关税调整通告]]。','通关公告（模拟）','第 1 页')
    slots=[s[0] for template in fw.TEMPLATES.values() for s in template]
    fw.apply_templates(core,'甲国、乙国',slots,3,3)
    fw.apply_templates(core,'智利、巴西、印度',[s[0] for s in fw.TEMPLATES['贸易政策']],2,3)
    fw.apply_templates(core,'丙国',[s[0] for s in fw.TEMPLATES['政府机构']],2,3)
    demo={q['code']:q for q in fw.questions(core,core.research_index.read()) if q['subject']=='甲国'}
    def check(code,level,note,*documents):
        q=demo[code]
        fw.record(core,q['id'],q['version'],level,note,[d.id for d in documents])
    check('trade-doc',1,'通告公布于 3 月 1 日，4 月 1 日起生效。',doc)
    check('trade-scope',1,'适用于乙国原产、由乙国直接出口至甲国的鲜樱桃和蓝莓。鲜樱桃降税，蓝莓税率不变。',doc,port)
    check('trade-roles',1,'已知由贸易署发布、海关征收，决定权待核对。',doc)
    check('gov-agencies',1,'名录确认由贸易署公布通知。',agency)
    core.manual(agency.path,agency.body+'\n\n机构名录新增一栏，注明主管经济的上级部门。',agency.digest)
    return app


def claims_demo(root):
    """Three separate, fictitious batches. No model or user's data is involved."""
    from news2douyin.server import wiki_claims as claims, wiki_planning as planning
    app=build(root)
    core=app.state.wiki_core
    box=app.state.wiki_inbox
    box.agent_root=''
    box.scan()
    q=planning.save(core,dict(subject='甲国',domain='贸易政策',title='乙国鲜樱桃的进口税率如何调整？',
                    keywords='鲜樱桃 进口税率,关税 通告',target=2))
    records=[
        ('行业快讯','早报称，4 月 1 日起，甲国对乙国鲜樱桃的进口税率降至 3%。','快讯引述的是尚未签署的草案。'),
        ('关税通告','甲国关税委员会通告。4 月 1 日起，乙国鲜樱桃的进口税率由 8% 降至 5%。','通告附表已生效，适用乙国原产鲜果。'),
        ('海关执行表','甲国海关按申报日计征。4 月 1 日起，乙国鲜樱桃的进口税率为 5%。','执行表注明适用日期与原产地。')]
    heads=[]
    for title,text,reason in records:
        name=title+'.txt'
        (box.source/name).write_text(text,encoding='utf-8')
        box.scan()
        box.scan()
        item=next(i for i in box.listing()['rows'] if i['name']==name)
        job=box.jobs/box.submit(item['key'],item['revision'],item['last'])[0]
        path='甲国/'+title+'.md'
        draft=job/'drafts'/path
        draft.parent.mkdir(parents=True,exist_ok=True)
        draft.write_text('# '+title+'\n\n> 虚构案例，仅供演示。\n\n'+text+'\n\n'+reason,encoding='utf-8')
        changes=[dict(path=path,base='',sources=[dict(name=name,position='第 1 行 · 模拟资料')])]
        (job/'proposals.json').write_text(json.dumps(dict(job_id=job.name,changes=changes)),encoding='utf-8')
        (job/'report.md').write_text('演示导入，非真实资讯。',encoding='utf-8')
        box.scan()
        heads.append(core.head(path))
    common=dict(entity='鲜樱桃',qualifier='乙国原产 · 鲜果',predicate='进口税率',scope='甲国 · 4 月 1 日起 · 从价税',kind='fact')
    candidates=[dict(common,version=h.id,quote=text,value='3%' if i==0 else '5%',reason=reason)
                for i,(h,(_,text,reason)) in enumerate(zip(heads,records))]
    candidates.append(dict(common,scope='甲国 · 4 月 1 日前 · 从价税',version=heads[1].id,
                           quote=records[1][1],value='8%',reason='通告标出调整前的税率。'))
    candidates.append(dict(common,version=heads[2].id,predicate='计征日期',value='申报日',
                           quote='甲国海关按申报日计征。',reason='执行表写明计征日期。'))
    claims.submit(core,q,1,candidates,actor='模拟提案')
    with core.engine.connect() as conn:
        date=next(g for g in claims.groups(conn,core.research_index.read()) if g['predicate']=='计征日期')
    claims.decide(core,date['key'],date['token'],[date['options'][0]['evidence'][0]['id']],'执行表明确了计征日期。')
    return app


def branches_demo(root):
    """Two separate Wiki pages, one common missing document and one simulated Agent suggestion."""
    from news2douyin.server import wiki_branches as br, wiki_planning as planning
    app=build(root)
    core=app.state.wiki_core
    app.state.wiki_inbox.scan()
    key=planning.save(core,dict(subject='甲国',domain='贸易政策',title='谁有权决定鲜果进口税率？',
                   keywords='甲国 鲜果',target=2,priority=4))
    planning.save(core,dict(subject='乙国',domain='贸易政策',title='谁有权决定鲜果进口税率？',
                  keywords='乙国 鲜果',target=2,priority=2))
    files=[
        ('甲国/贸易通告.md','# 鲜果进口通告\n\n甲国贸易署发布了鲜果进口税率调整公告。\n\n'
         '公告援引了 [[税则授权书]]，未附正文。\n\n关税委员会的建议需经内阁批准。'),
        ('甲国/海关执行表.md','# 海关执行表\n\n甲国海关按新税率征收鲜果进口关税。'
         '权限范围见 [[税则授权书|授权条款]]。参看 [[鲜果进口通告]]。')]
    for path,body in files:
        core.manual(path,body,'',dict(sources=[dict(name='虚构演示材料',position='演示用',url='')],relations=[]))
    br.scan(core,key,1)
    br.propose(core,key,1,'内阁是否可以否决关税委员会的建议？','甲国 内阁,关税委员会',2,
               '模拟 Agent 提议。原文说明需要批准，但没有交代否决权限与适用范围。',[
               dict(version=core.head(files[0][0]).id,quote='关税委员会的建议需经内阁批准。')])
    return app


def templates_demo(root):
    """Three fictitious jurisdictions. A shared procedure and a local exception."""
    from news2douyin.server import wiki_framework as fw, wiki_planning as planning
    app=build(root)
    core=app.state.wiki_core
    app.state.wiki_inbox.scan()
    for path,text in [('甲国/签发办法.md','甲国海关签发原产地证明。北河试验区另设双章复核。'),
                      ('乙国/商会指引.md','乙国授权商会签发原产地证明，海关负责查验。'),
                      ('乙国/核验办法.md','乙国海关查验电子证书时可向商会核验。'),
                      ('丙国/港口公告.md','丙国南港从六月起调整集装箱堆存费。')]:
        core.manual(path,'# '+path[3:-3]+'\n\n'+text+'\n\n> 虚构材料，仅供试填演示。','')
    title='由谁签发原产地证明？'
    key=planning.save(core,dict(subject='甲国',domain='贸易政策',title=title,keywords='甲国 签发',target=2))
    fw.record(core,key,1,2,'甲国海关签发，北河试验区另有规定。',[core.head('甲国/签发办法.md').id])
    for name in ['乙国','丙国']:
        planning.save(core,dict(subject=name,domain='贸易政策',title='通关有哪些要求？',keywords=name+' 通关'))
    fw.suggest(core,key,2,title,'签发 原产地','比较不同国家的签发主体。每个国家的答案需要单独核对。')
    local=planning.save(core,dict(subject='甲国',domain='贸易政策',title='北河试验区由谁盖第二枚章？',
                       keywords='甲国 双章复核',target=1))
    fw.suggest(core,local,1,'双章复核的签章顺序是什么？','双章复核','试验区的特殊做法能否推广，有待查证。')
    return app


def country_plan_demo(root,*,with_industry=True):
    """Fictitious targets, one changed source, one due review and one custom department."""
    from datetime import timedelta
    from sqlalchemy import update
    from news2douyin.server import wiki_framework as fw, wiki_goals as goals
    app=build(root)
    core=app.state.wiki_core
    app.state.wiki_inbox.scan()

    def goal(scope,subjects,domain,priority,target,days,label=''):
        params=dict(scope=scope,subjects=subjects,domain=domain,priority=priority,
                    target=target,days=days,label=label,note='仅用于演示国别规划。')
        goals.commit(core,goals.preview(core,**params)['token'],**params)
    group='甲国、乙国、丙国'
    goal('group',group,'工业体系',2,1,90,'贸易伙伴')
    goal('group',group,'政府机构',3,1,120,'贸易伙伴')
    goal('focus','甲国','工业体系',5,3,30)
    goal('focus','乙国','媒体关系',4,2,60)
    goal('focus','丙国','政要关系',4,1,30)
    goal('focus','甲国','贸易政策',4,2,45)
    goal('focus','乙国','财政部',3,2,60)
    title='工业概况'
    for name in (['甲国','乙国'] if with_industry else []):
        path=name+'/'+title+'.md'
        core.manual(path,'# '+title+'\n\n'+name+'制造企业主要生产制冷设备，装配工厂集中在北部。虚构材料。','')
        fw.apply_templates(core,name,['industry-products'],1,3)
        question=next(q for q in fw.questions(core,core.research_index.read()) if q['subject']==name)
        fw.record(core,question['id'],1,1,'主产制冷设备。',[core.head(path).id])
    fw.apply_templates(core,'甲国',['gov-agencies','gov-leaders'],1,3)
    fw.apply_templates(core,'乙国',['media-outlets'],1,4)
    fw.apply_templates(core,'丙国',['leaders-roles'],1,4)
    for code,path,text in [('media-outlets','乙国/媒体.md','乙国有三家主要媒体。'),
                          ('leaders-roles','丙国/人事.md','丙国发布了内阁任命公报。')]:
        core.manual(path,'# 演示资料\n\n'+text+'（虚构）','')
        q=next(r for r in fw.questions(core,core.research_index.read()) if r['code']==code)
        h=core.head(path)
        key=fw.record(core,q['id'],1,1,text,[h.id])
        if code=='media-outlets':
            core.manual(path,'# 演示资料\n\n乙国公布了新的媒体名录。（虚构）',h.digest)
        else:
            stamp=(goals.datetime.now(goals.ZONE)-timedelta(days=35)).isoformat()
            with core.engine.begin() as conn:
                conn.execute(update(fw.V).where(fw.V.c.id==key).values(created=stamp))
    return app


def research_tasks_demo(root):
    """Three fictional countries. No live sources, production database or model."""
    from news2douyin.server import wiki_framework as fw, wiki_claims as claims
    app=country_plan_demo(root,with_industry=False)
    core=app.state.wiki_core
    fw.apply_templates(core,'甲国',['trade-doc'],1,4)
    q=next(r for r in fw.questions(core,core.research_index.read()) if r['code']=='trade-doc')
    records=[]
    for i,rate in enumerate(('5%','8%')):
        path=f'甲国/模拟公告{i+1}.md'
        quote=f'本年模拟商品进口税率为 {rate}。'
        core.manual(path,'# 虚构材料，仅供试排\n\n'+quote,'')
        records.append(dict(version=core.head(path).id,quote=quote,entity='模拟商品',predicate='进口税率',
                            qualifier='一般进口',scope='本年',kind='fact',value=rate,reason='两份模拟公告口径一致，数值不同'))
    claims.submit(core,q['id'],q['version'],records)
    return app


def daily_demo(root):
    """Populate real read-model tables with fictional rows in a disposable local workspace."""
    from sqlalchemy import insert
    from news2douyin.server import wiki_daily as daily, wiki_goals as goals, wiki_planning as pl
    from news2douyin.server.wiki_core import encode,now
    from news2douyin.digest.models import DailyDigestIssue
    from news2douyin.desk.models import Watch, WatchEvent, RadarEntry
    from news2douyin.desk.focus_models import FocusLead, FocusTrash, FocusCandidate, FocusDefinition, FocusFilterPolicy
    from news2douyin.world_radar.models import WorldProgress, WorldStory, WorldStorySource
    app=build(root)
    core=app.state.wiki_core
    app.state.wiki_inbox.scan()
    tables=(DailyDigestIssue,Watch,WatchEvent,RadarEntry,FocusLead,FocusTrash,FocusCandidate,FocusDefinition,FocusFilterPolicy,
            WorldStory,WorldProgress,WorldStorySource)
    Watch.metadata.create_all(core.engine,tables=[t.__table__ for t in tables])
    pl.save(core,dict(subject='甲国',domain='贸易政策',title='甲国关税的生效日期如何确定？',keywords='甲国 关税'))
    params=dict(scope='focus',domain='工业体系',subjects='乙国',priority=4,target=1,days=90)
    goals.commit(core,goals.preview(core,**params)['token'],**params)
    day=goals.local_day().isoformat()
    title='甲国公布水果进口关税调整公告'
    link='https://example.org/fruit/notice'
    stamp=now()
    excerpt='甲国在公告中列出了关税调整时间，并说明生效时间应以正式文件为准。这里是虚构的演示材料，仅用于检查不同渠道转载的去重结果。'
    with core.engine.begin() as conn:
        def add(model,**kwargs):
            conn.execute(insert(model.__table__).values(**kwargs))
        add(DailyDigestIssue,day=day,status='ready',items_json=encode([dict(key='d1',
            title=title,source_url=link,source_key='local:fruit',excerpt=excerpt)]))
        add(WorldStory,id='ws_demo',anchor_json='{}')
        add(WorldProgress,key='p1',story_id='ws_demo',action_id='a1',day=day,country='',
            observed_at=stamp,card_json=encode(dict(title=title)),fingerprint='demo')
        add(WorldStorySource,progress_key='p1',reference_id='r1',document_id='d1',
            ordinal=0,url=link+'?utm_source=world',path=link,title=title,excerpt=excerpt)
        add(Watch,key='demo',name='贸易与工业',kind='keywords',scope='贸易')
        add(RadarEntry,key='fruit',title=title,seen=stamp,priority=3,band='优先看',reason='演示',
            evidence='',headings='',material='',geography='[]',sources=encode([
                dict(key='article-1',title=title,url=link),
                dict(key='article-2',duplicate_of='article-1',title='转载 · '+title,url='https://example.net/reprint')]))
        add(WatchEvent,watch='demo',event='fruit',choice='include',first_seen=stamp)
        for i,(name,body,url) in enumerate([(title,excerpt,'https://example.com/copy'),
            ('乙国发布工业产量月报','乙国首次列出三家工厂的产量口径。','https://example.org/plants'),
            ('丙国周末天气预报','本周末部分地区有小雨。','https://example.org/weather')]):
            add(FocusLead,key='demo'+str(i),watch='demo',scope_version=1,candidate='report:'+str(i),
                observed_at=stamp,title=name,excerpt=body,url=url,provider='演示')
    core.manual('甲国/水果公告.md','# 水果公告核对记录\n甲国关税日期待核实。','',
                details=dict(sources=[dict(name='演示公告',position='第一段',url=link)],relations=[]))
    daily.run(core,day,daily.reserve(core,day),propagate=True)
    return app


def event_demo(root):
    """Fictional, isolated news and TradeView-shaped records, with no external calls."""
    from sqlalchemy import insert
    from news2douyin.server import wiki_daily as daily, wiki_goals as goals, wiki_framework as fw, wiki_planning as pl
    from news2douyin.server.wiki_core import encode,now
    from news2douyin.digest.models import DailyDigestIssue
    from news2douyin.tariff_watch.models import TariffWatch, TariffIdea
    from news2douyin.tariff_watch.detect import compare, fingerprint, slot
    from news2douyin.policy_sources.models import PolicySignal
    app=build(root)
    app.state.wiki_event_demo=True
    core=app.state.wiki_core
    app.state.wiki_inbox.scan()
    tables=(DailyDigestIssue,TariffWatch,TariffIdea,PolicySignal)
    TariffWatch.metadata.create_all(core.engine,tables=[t.__table__ for t in tables])
    for scope,domain,subjects,priority in [
        ('group','贸易政策','中国、智利、新西兰',3),('focus','贸易政策','新西兰',5),
        ('focus','海关总署','中国',3)]:
        params=dict(scope=scope,domain=domain,subjects=subjects,priority=priority,target=2,days=90,
                    label='水果贸易' if scope=='group' else '')
        goals.commit(core,goals.preview(core,**params)['token'],**params)
    fw.apply_templates(core,'中国、智利、新西兰',['trade-doc','trade-scope','trade-roles'],2,3)
    pl.save(core,dict(subject='中国',domain='海关总署',title='进口鲜果申报需要哪些材料？',keywords='中国 鲜果 申报'))
    today=goals.local_day()
    day=today.isoformat()
    title='演示｜中国发布鲜果进口关税调整公告'
    snap=dict(annual=[],wits_error='',actions=[
        dict(effective=day,before=3,after=5,delta=2,line=12,edition='H6',measure='虚构记录',reference='')],
        wto=dict(batch=8,sha='a'*64,release=day))
    _,changes,_=compare({'actions':{}},snap,today,0)
    ev=changes[0]
    watch='156-152-080929'
    with core.engine.begin() as conn:
        def add(model,**kw):
            conn.execute(insert(model.__table__).values(**kw))
        add(DailyDigestIssue,day=day,status='ready',items_json=encode([
            dict(key=str(i),title=title,source_url=f'https://example.org/demo?utm_source={i}') for i in range(5)]))
        add(TariffWatch,key=watch,reporter='156',partner='152',hs='080929',product='车厘子')
        add(TariffIdea,key=fingerprint(watch,ev),watch=watch,found=now(),status='new',kind='action',
            product='车厘子（模拟）',day=day,story=title,evidence=encode(ev),slot=slot(watch,ev))
        add(PolicySignal,key='notice-demo',source='gacc',action='notice',topic='access',
            title='模拟｜海关总署发布鲜果进口申报材料变更公告',observed_at=now(),
            url='https://example.org/demo/gacc',current_ref='demo-1')
    daily.run(core,day,daily.reserve(core,day),propagate=True)
    return app


def budget_demo(root,case='hot',dispatch_options=None):
    """Offline preview with a fictional, saved previous round and an optional news spike."""
    from datetime import datetime,time,timedelta
    from sqlalchemy import insert
    from news2douyin.server import wiki_daily as daily, wiki_goals as goals, wiki_framework as fw, wiki_budget as budget
    from news2douyin.server.wiki_core import encode
    from news2douyin.digest.models import DailyDigestIssue
    app=build(root,dispatch_options=dispatch_options)
    app.state.wiki_budget_demo={'hot':'热点日','quiet':'安静日','sparse':'长期题不足'}[case]
    core=app.state.wiki_core
    app.state.wiki_inbox.scan()
    DailyDigestIssue.metadata.create_all(core.engine,tables=[DailyDigestIssue.__table__])
    names=['甲国','乙国','丙国','丁国','戊国','己国']
    subjects='、'.join(names)
    for domain,members,target in [('贸易政策',subjects,1),('工业体系','甲国、乙国' if case=='sparse' else subjects,
                                                       1 if case=='sparse' else 2)]:
        args=dict(scope='group',domain=domain,subjects=members,label='演示六国' if members==subjects else '演示两国',
                  priority=3,target=target,days=90)
        goals.commit(core,goals.preview(core,**args)['token'],**args)
    fw.apply_templates(core,subjects,['trade-doc','trade-scope'],1,3)
    today=goals.local_day()
    prior=today-timedelta(days=1)
    with core.engine.begin() as conn:
        old=budget._read(core,conn,prior,dict(budget=20),include_pending=True)
        stamp=datetime.combine(prior,time(10),tzinfo=goals.ZONE).isoformat()
        conn.execute(insert(budget.D).values(day=prior.isoformat(),revision=1,token=old['token'],updated=stamp,
                     settings=encode(old['params']),pending=encode(old['pending']),
                     snapshot=encode(budget.snapshot(old,stamp,1))))
        reports=[] if case=='quiet' else [
            dict(key=f'{i}-{j}',title=name+'宣布调整关税和原产地范围（演示）',
                 source_url=f'https://example.org/demo/{i}?utm_source={j}') for i,name in enumerate(names) for j in range(5)]
        conn.execute(insert(DailyDigestIssue.__table__).values(day=today.isoformat(),status='ready',items_json=encode(reports)))
    day=today.isoformat()
    daily.run(core,day,daily.reserve(core,day),propagate=True)
    return app


def replay_demo(root):
    """Build 7 synthetic days before starting the preview service, with no network."""
    from contextlib import ExitStack
    from datetime import datetime,time,timedelta,timezone
    from unittest.mock import patch
    from sqlalchemy import insert
    from news2douyin.server import wiki_daily as daily, wiki_goals as goals, wiki_framework as fw, wiki_budget as budget
    from news2douyin.server.wiki_core import encode
    from news2douyin.digest.models import DailyDigestIssue
    app=build(root)
    app.state.wiki_replay_demo=True
    core=app.state.wiki_core
    app.state.wiki_inbox.scan()
    DailyDigestIssue.metadata.create_all(core.engine,tables=[DailyDigestIssue.__table__])
    names=['甲国','乙国','丙国','丁国','戊国','己国']
    subjects='、'.join(names)
    today=goals.local_day()
    for i,spike in enumerate([0,6,0,0,0,0,2]):
        d=today-timedelta(days=6-i)
        day=d.isoformat()
        clock=min(datetime.combine(d,time(11,30),tzinfo=goals.ZONE),datetime.now(goals.ZONE))
        stamp=clock.astimezone(timezone.utc).isoformat()
        # The clock is scoped to the isolated demo builder, never a request.
        with ExitStack() as stack:
            stack.enter_context(patch.object(goals,'local_day',return_value=d))
            for module in (goals,fw,daily,budget):
                stack.enter_context(patch.object(module,'now',return_value=stamp))
            if i==0:
                for domain,target in [('贸易政策',1),('工业体系',2)]:
                    args=dict(scope='group',domain=domain,subjects=subjects,label='演示六国',
                              priority=3,target=target,days=90)
                    goals.commit(core,goals.preview(core,**args)['token'],**args)
                fw.apply_templates(core,subjects,['trade-doc','trade-scope'],1,3)
            reports=[dict(key=f'{i}-{j}-{n}',title=name+'宣布调整关税和原产地范围（演示）',
                          source_url=f'https://example.org/demo/{i}/{j}?utm_source={n}')
                     for j,name in enumerate(names[:spike]) for n in range(5)]
            with core.engine.begin() as conn:
                conn.execute(insert(DailyDigestIssue.__table__).values(day=day,status='ready',items_json=encode(reports)))
            daily.run(core,day,daily.reserve(core,day),propagate=True)
            result=budget.preview(core,budget=20)
            budget.commit(core,result['token'],result['revision'],**result['params'])
    return app



def dispatch_demo(root,config=None):
    """No operating data. Default to an in-process fake, never the configured server."""
    import secrets
    from threading import Lock
    from news2douyin.server import wiki_budget as jb, wiki_dispatch_remote as rd

    class DemoQueue:
        def __init__(self):
            self.receipts={}
            self.tasks={}
            self.lock=Lock()

        def request(self,method,path,payload=None,*,key=None,params=None):
            with self.lock:
                if path=='/meta':
                    return dict(apiVersions=['v1'],capabilities=['api-v1','idempotency','configuration-summary'],demo=True)
                if path.startswith('/requests/'):
                    if path[10:] not in self.receipts:
                        raise rd.RemoteError('无回执',status=404,code='request_not_found')
                    return self.receipts[path[10:]]
                if path=='/tasks' and method=='POST':
                    if key in self.receipts:
                        return self.receipts[key]['response']
                    task='demo-'+str(len(self.tasks)+1)
                    t=dict(id=task,sessionId='session-'+task,runId='r-'+task,status='queued',spec=payload)
                    self.receipts[key]=dict(method=method,path=path,state='completed',httpStatus=202,response=dict(t))
                    self.tasks[task]=[t,0]
                    return t
                if path.startswith('/sessions/'):
                    sid=path.split('/')[2]
                    tid=sid.removeprefix('session-')
                    task=self.tasks[tid][0]
                    if params.get('after'):
                        return []
                    data=json.loads(task['spec']['input']['text'].rsplit('\n',1)[1])
                    def finding(value,source):
                        return dict(entity=data['subject'],qualifier='演示果品供应链',predicate='冷藏箱来源',
                            scope='2025 年 · 产区甲',value=value,kind='fact',reason='年报的供应商附注明确列出采购来源。',
                            quote='果品经当地分选后交付出口商，冷藏箱'+value+'。',source=source,
                            position='2025 年度 · 第 8 页',url='https://example.org/demo/'+('a' if value=='主要由本地供应' else 'b'))
                    findings=[finding('主要由本地供应','港区年报（模拟）')]
                    summary='分选厂将果品交给出口商。港区年报称，冷藏箱主要由本地供应。'
                    unresolved=''
                    if tid=='demo-3':
                        findings.append(finding('主要从境外采购','行业调查（模拟）'))
                        summary='两份报告对同一产区的冷藏箱来源说法相反。'
                        unresolved='两份报告是否把租赁箱也统计为采购？'
                    if tid=='demo-4':
                        summary='仅找到港口吞吐量，缺少冷藏箱供应商的记录。'
                        findings=[]
                        unresolved='寻找产区分选厂的采购附注或港口设备租赁记录。'
                    text=json.dumps(dict(summary=summary,findings=findings,unresolved=unresolved),ensure_ascii=False)
                    def event(i,name,direction,**kw):
                        return dict(id=i,sessionId=sid,method=name,direction=direction,data=kw)
                    return [event(1,'run/input','internal',taskId=tid,runId=task['runId']),
                            event(2,'item/completed','in',params=dict(turnId='t',item=dict(type='agentMessage',text=text))),
                            event(3,'turn/completed','in',params=dict(turn=dict(id='t',status='completed'))),
                            event(4,'run/state','internal',runId=task['runId'],status='completed')]
                item=self.tasks[path.split('/')[2]]
                t=item[0]
                if method=='POST':
                    t['status']='canceled'
                elif t['status'] in ('queued','running'):
                    item[1]+=1
                    if item[1]==2:
                        t['status']='running'
                    if item[1]>2:
                        t['status']='failed' if t['id']=='demo-1' else 'completed'
                return t

    if config is None:
        queue=DemoQueue()
        config=rd.Config({rd.PREFIX+k:v for k,v in dict(MODE='sandbox',TOKEN=secrets.token_urlsafe(),
            URL='http://127.0.0.1',RUNDESK_TOKEN=secrets.token_urlsafe(),WORKSPACE='demo',INSTANCE='default').items()})
        options=dict(config=config,client_factory=lambda cfg:queue)
    else:
        if config.mode!='sandbox':
            raise ValueError('演示仅支持隔离模式。')
        options=dict(config=config)
    app=budget_demo(root,dispatch_options=options)
    app.state.wiki_feedback_sandbox=True
    app.state.wiki_dispatch_demo='client_factory' in options
    core=app.state.wiki_core
    r=jb.preview(core)
    jb.commit(core,r['token'],r['revision'],**r['params'])
    return app



def feedback_demo(root):
    """Three simulated reports in a temporary workspace. Billing numbers are fixtures."""
    from news2douyin.server import wiki_feedback as feedback
    app=dispatch_demo(root)
    s=app.state.wiki_dispatch
    b=s.board()
    jobs=s.approve(b['day'],b['revision'],b['token'],b['binding'],[t['key'] for t in b['choices'][:3]])
    for i,job in enumerate(jobs):
        key=job['id']
        s.act('claim',key,0)
        s.act('sync',key,1)
        result=s.act('sync',key,1)
        if result['state']=='failed':
            feedback.cost(s,key,1,'CNY','0.02','DEMO-0',origin='模拟')
            s.act('retry',key,1)
            s.act('sync',key,2)
            result=s.act('sync',key,2)
        assert result['state']=='completed'
        if i<2:
            feedback.receive(s,key,result['attempt'])
            feedback.cost(s,key,result['attempt'],'CNY','0.16','DEMO-'+str(i+1),origin='模拟')
    return app


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='在本地独立试用 Wiki 收件箱')
    parser.add_argument('--storage-root', default='runs_v7')
    parser.add_argument('--port', type=int, default=18087)
    parser.add_argument('--demo',action='store_true',help='在临时目录试用车厘子裁决示例，退出即清理')
    parser.add_argument('--agent-demo',action='store_true',help='临时目录实跑 Agent，示例数据均为模拟')
    parser.add_argument('--research-demo',action='store_true',help='临时目录试用关联研究和引用导出，全部数据为模拟')
    parser.add_argument('--schedule-demo',action='store_true',help='临时目录试排研究问题，所有数据为虚构示例')
    parser.add_argument('--branches-demo',action='store_true',help='使用虚构材料试用研究分支的发现与审核')
    parser.add_argument('--claims-demo',action='store_true',help='使用三批虚构材料试用主张归并和裁决')
    parser.add_argument('--atlas-demo',action='store_true',help='临时目录试用阅读器与知识体系，示例为虚构案例')
    parser.add_argument('--templates-demo',action='store_true',help='使用三个虚构国家试填模板、发布与回退')
    parser.add_argument('--country-plan-demo',action='store_true',help='在临时目录试用国别目标、部门优先级和复核周期')
    parser.add_argument('--research-tasks-demo',action='store_true',help='比较单国纵深与跨国横向研究清单')
    parser.add_argument('--daily-demo',action='store_true',help='在临时目录试用每日增量整理、去重与提议审核')
    parser.add_argument('--event-demo',action='store_true',help='临时库演示事件对研究试排的影响，所有资料均为模拟')
    parser.add_argument('--budget-demo',nargs='?',const='hot',choices=['hot','quiet','sparse'],
                        help='在临时库演示联合预算，可选热点日、安静日或长期题不足')
    parser.add_argument('--replay-demo',action='store_true',help='临时库回放七个模拟研究日，对比六组安排')
    parser.add_argument('--dispatch-demo',action='store_true',help='临时库演示逐题派发、重试和取消，使用内置模拟队列')
    parser.add_argument('--feedback-demo',action='store_true',help='临时库试用研究回传、分歧裁决、补证与撤回')
    args = parser.parse_args()
    if args.feedback_demo:
        with TemporaryDirectory(prefix='n2d-feedback-demo-') as folder:
            print('请打开 http://127.0.0.1:%d/wiki/feedback' % args.port)
            uvicorn.run(feedback_demo(folder),host='127.0.0.1',port=args.port)
        sys.exit(0)
    if args.dispatch_demo:
        with TemporaryDirectory(prefix='n2d-dispatch-demo-') as folder:
            print('请打开 http://127.0.0.1:%d/wiki/dispatch' % args.port)
            uvicorn.run(dispatch_demo(folder),host='127.0.0.1',port=args.port)
        sys.exit(0)
    if args.replay_demo:
        with TemporaryDirectory(prefix='n2d-replay-demo-') as folder:
            print('请打开 http://127.0.0.1:%d/wiki/research-replay' % args.port)
            uvicorn.run(replay_demo(folder),host='127.0.0.1',port=args.port)
        sys.exit(0)
    if args.budget_demo:
        with TemporaryDirectory(prefix='n2d-budget-demo-') as folder:
            print('请打开 http://127.0.0.1:%d/wiki/research-budget' % args.port)
            uvicorn.run(budget_demo(folder,args.budget_demo),host='127.0.0.1',port=args.port)
        sys.exit(0)
    if args.event_demo:
        with TemporaryDirectory(prefix='n2d-event-demo-') as folder:
            print('请打开 http://127.0.0.1:%d/wiki/research-tasks?budget=4' % args.port)
            uvicorn.run(event_demo(folder),host='127.0.0.1',port=args.port)
        sys.exit(0)
    if args.daily_demo:
        with TemporaryDirectory(prefix='n2d-daily-demo-') as folder:
            print('请打开 http://127.0.0.1:%d/wiki/daily' % args.port)
            uvicorn.run(daily_demo(folder),host='127.0.0.1',port=args.port)
        sys.exit(0)
    if args.research_tasks_demo:
        with TemporaryDirectory(prefix='n2d-research-tasks-') as folder:
            print('请打开 http://127.0.0.1:%d/wiki/research-tasks' % args.port)
            uvicorn.run(research_tasks_demo(folder),host='127.0.0.1',port=args.port)
        sys.exit(0)
    if args.country_plan_demo:
        with TemporaryDirectory(prefix='n2d-country-goals-') as folder:
            print('请打开 http://127.0.0.1:%d/wiki/country-plan' % args.port)
            uvicorn.run(country_plan_demo(folder),host='127.0.0.1',port=args.port)
        sys.exit(0)
    if args.templates_demo:
        with TemporaryDirectory(prefix='n2d-templates-demo-') as folder:
            print('请打开 http://127.0.0.1:%d/wiki/claims/templates' % args.port)
            uvicorn.run(templates_demo(folder),host='127.0.0.1',port=args.port)
        sys.exit(0)
    if args.branches_demo:
        with TemporaryDirectory(prefix='n2d-branches-demo-') as folder:
            print('请打开 http://127.0.0.1:%d/wiki/branches?q=1' % args.port)
            uvicorn.run(branches_demo(folder),host='127.0.0.1',port=args.port)
        sys.exit(0)
    if args.claims_demo:
        with TemporaryDirectory(prefix='n2d-claims-demo-') as folder:
            print('请打开 http://127.0.0.1:%d/wiki/claims' % args.port)
            uvicorn.run(claims_demo(folder),host='127.0.0.1',port=args.port)
        sys.exit(0)
    if args.atlas_demo:
        with TemporaryDirectory(prefix='n2d-atlas-demo-') as folder:
            print('请打开 http://127.0.0.1:%d/wiki/atlas' % args.port)
            uvicorn.run(atlas_demo(folder),host='127.0.0.1',port=args.port)
        sys.exit(0)
    if args.schedule_demo:
        with TemporaryDirectory(prefix='n2d-schedule-demo-') as folder:
            print('请打开 http://127.0.0.1:%d/wiki/schedule' % args.port)
            uvicorn.run(schedule_demo(folder),host='127.0.0.1',port=args.port)
        sys.exit(0)
    if args.research_demo:
        with TemporaryDirectory(prefix='n2d-explore-demo-') as folder:
            print('请打开 http://127.0.0.1:%d/wiki/explore' % args.port)
            uvicorn.run(research_demo(folder),host='127.0.0.1',port=args.port)
        sys.exit(0)
    if args.demo or args.agent_demo:
        with TemporaryDirectory(prefix='n2d-wiki-demo-') as folder:
            print('演示数据仅保存在临时目录。请打开 http://127.0.0.1:%d/wiki/review' % args.port)
            uvicorn.run((agent_demo if args.agent_demo else demo)(folder),host='127.0.0.1',port=args.port)
        sys.exit(0)
    uvicorn.run(build(args.storage_root), host='127.0.0.1', port=args.port)
