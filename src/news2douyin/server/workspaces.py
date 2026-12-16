"""Small, read-only summaries from the existing workflows, never start collection."""
import json
from urllib.parse import quote
from sqlmodel import Session, select

from ..storage.models import RunRecord
from ..trade_discovery import config, service
from ..trade_discovery.models import TradeDiscoveryCandidate
from ..video.workbench import list_scripts

DESKS = {
    'discover': dict(
        title='研究发现', action=('查看关税变化','/radar/trade-policy/tariffs'),
        links=[('趋势','全市场发现','按市场和商品查看税率变化，回查原始条文。','/radar/trade-policy/discovery'),
               ('线索','出口线索','筛选值得跟进的线索，补充证据并转入贸易研究。','/workbench/export-discovery'),
               ('关系','国家关系','从双边互动找到相关事件和报道。','/radar/world/country-relations')],
        secondary=[('世界态势简报','/radar/world/brief'),('贸易政策','/radar/trade-policy'),
                   ('全球活动图','/graphs'),('地缘风险','/radar/georisk')],
        recent='待核对的出口线索', more='/workbench/export-discovery',
        empty='当前配置下没有待核对的出口线索。'),
    'studio': dict(
        title='创作中心',action=('＋ 新建选题','/workbench/new'),
        links=[('线索','选题与研究','从已有选题继续调查，整理报道和背景材料。','/workbench'),
               ('文稿','外贸周报','编排本周材料，核对出处并导出周报。','/workbench/export-weekly'),
               ('视频','视频作品','检查制作进度，查看成片和制作记录。','/videos')],
        secondary=[('每日精选','/radar'),('研究档案','/workbench?view=research'),
                   ('历史视频候选','/radar/video'),('交给视频应用','/handoff')],
        recent='最近创建的稿件',more='/scripts',empty='暂无稿件。可以从每日精选选择事件，或从已有选题继续研究。'),
    'data': dict(
        title='数据中心',action=('查看执行任务','/tasks'),
        links=[('文稿','新闻库','按时间、语种、来源或关键词查找报道。','/articles'),
               ('信源','采集来源','查看每个来源的采集方式、计划和最近登记。','/admin/sources'),
               ('订阅','订阅与分发','为不同来源安排订阅与处理策略。','/admin/subscriptions')],
        secondary=[('采集候选','/candidates'),('策略库','/admin/strategies'),
                   ('历史归档','/admin/history-archive'),('知识处理状态','/knowledge')],
        recent='最近采集记录',more='/runs',empty='暂无采集记录。配置采集来源后，最近的执行结果会显示在这里。'),
}


def recent(session, area):
    if area=='data':
        names = {'running':'执行中','succeeded':'成功','success':'成功','failed':'失败','cancelled':'已取消',
                 'queued':'排队中','completed':'完成','partial':'部分成功'}
        records = session.exec(select(RunRecord.id, RunRecord.profile_name, RunRecord.status, RunRecord.started_at)
                               .order_by(RunRecord.id.desc()).limit(6))
        return [(name, names.get(state,state), date, f'/runs/{rid}') for rid,name,state,date in records]
    if area=='studio':
        return [(r['title'] or r['package_key'],r['profile_name'],r['created_at'],
                 '/scripts/'+quote(r['package_key'],safe='')) for r in list_scripts(session,limit=6)]
    settings = config.load_settings()
    model = TradeDiscoveryCandidate
    stmt = select(model.key,model.proposal_json,model.created_at).where(
        model.config_key==service.config_key(settings), model.engine==service.active_engine(settings),
        model.state=='candidate').order_by(model.input_seq.desc(),model.key).limit(6)
    rows=[]
    for key, raw, date in session.exec(stmt):
        details=json.loads(raw)
        rows.append((details.get('title') or key, details.get('reason','')[:130], date,
                     '/workbench/export-discovery?candidate='+quote(key,safe='')))
    return rows


def register(app,engine,render):
    def make_view(area):
        def view():
            try:
                with Session(engine) as session:
                    rows = recent(session,area)
            except ValueError:
                return render('workspace.html',active=area,desk=DESKS[area],rows=[],
                              warning='近期记录无法读取，请打开对应页面核对配置和资料。')
            return render('workspace.html',active=area,desk=DESKS[area],rows=rows)
        view.__name__='workspace_'+area
        return view
    for area in DESKS:
        app.add_api_route('/'+area,make_view(area),methods=['GET'],include_in_schema=False)
