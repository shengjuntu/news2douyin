"""Small, read-only summaries from the existing workflows, never start collection."""

import json
from urllib.parse import quote
from sqlmodel import Session, select

from ..storage.models import RunRecord, VideoWork, TaskRecord
from ..topics.models import TopicWorkspace
from ..workbench.models import ContentTask
from ..workbench import service as work
from ..trade_discovery import config, service
from ..trade_discovery.models import TradeDiscoveryCandidate
from ..video.workbench import list_scripts

DESKS = {
    "discover": dict(
        title="贸易观察",
        action=("查看关税变化", "/radar/trade-policy/tariffs"),
        links=[
            (
                "趋势",
                "全市场发现",
                "按市场和商品查看税率变化，回查原始条文。",
                "/radar/trade-policy/discovery",
            ),
            (
                "线索",
                "出口线索",
                "筛选值得跟进的线索，补充证据并转入贸易研究。",
                "/workbench/export-discovery",
            ),
            (
                "文稿",
                "贸易研究",
                "打开已有研究事项，整理政策依据和待补数据。",
                "/workbench/trade-research",
            ),
        ],
        secondary=[
            ("数据需求", "/workbench/trade-needs"),
            ("政策证据", "/workbench/policy-evidence"),
            ("贸易政策", "/radar/trade-policy"),
            ("国家与地区", "/country-reference.html"),
        ],
        recent="待核对的出口线索",
        more="/workbench/export-discovery",
        empty="当前配置下没有待核对的出口线索。",
    ),
    "studio": dict(
        title="创作中心",
        action=("＋ 新建选题", "/workbench/new"),
        links=[],
        secondary=[
            ("从每日精选找选题", "/radar"),
            ("查看研究档案", "/workbench?view=research"),
            ("查看已采纳的补查", "/wiki/feedback?state=posted"),
            ("历史视频候选", "/radar/video"),
        ],
        recent="最近稿件",
        more="/scripts",
        empty="暂无稿件。可以从每日精选选择事件，或从已有选题继续研究。",
    ),
    "data": dict(
        title="数据中心",
        action=("查看执行任务", "/tasks"),
        links=[
            ("文稿", "新闻库", "按时间、语种、来源或关键词查找报道。", "/articles"),
            (
                "信源",
                "采集来源",
                "查看每个来源的采集方式、计划和最近登记。",
                "/admin/sources",
            ),
            (
                "订阅",
                "订阅与分发",
                "为不同来源安排订阅与处理策略。",
                "/admin/subscriptions",
            ),
        ],
        secondary=[
            ("采集候选", "/candidates"),
            ("策略库", "/admin/strategies"),
            ("历史归档", "/admin/history-archive"),
            ("知识处理状态", "/knowledge"),
        ],
        recent="最近采集记录",
        more="/runs",
        empty="暂无采集记录。配置采集来源后，最近的执行结果会显示在这里。",
    ),
}


def recent(session, area):
    if area == "data":
        names = {
            "running": "执行中",
            "succeeded": "成功",
            "success": "成功",
            "failed": "失败",
            "cancelled": "已取消",
            "queued": "排队中",
            "completed": "完成",
            "partial": "部分成功",
        }
        records = session.exec(
            select(
                RunRecord.id,
                RunRecord.profile_name,
                RunRecord.status,
                RunRecord.started_at,
            )
            .order_by(RunRecord.id.desc())
            .limit(6)
        )
        return [
            (name, names.get(state, state), date, f"/runs/{rid}")
            for rid, name, state, date in records
        ]
    if area == "studio":
        return [
            (
                r["title"] or r["package_key"],
                {
                    "draft": "草稿",
                    "in_review": "审核中",
                    "approved": "已通过",
                    "legacy": "旧版",
                }.get(r["status"], r["status"])
                + (" · 研究成果" if r["profile_name"] == "wiki_feedback" else ""),
                r["updated_at"],
                "/scripts/" + quote(r["package_key"], safe=""),
            )
            for r in list_scripts(session, limit=6)
        ]
    settings = config.load_settings()
    model = TradeDiscoveryCandidate
    stmt = (
        select(model.key, model.proposal_json, model.created_at)
        .where(
            model.config_key == service.config_key(settings),
            model.engine == service.active_engine(settings),
            model.state == "candidate",
        )
        .order_by(model.input_seq.desc(), model.key)
        .limit(6)
    )
    rows = []
    for key, raw, date in session.exec(stmt):
        details = json.loads(raw)
        rows.append(
            (
                details.get("title") or key,
                details.get("reason", "")[:130],
                date,
                "/workbench/export-discovery?candidate=" + quote(key, safe=""),
            )
        )
    return rows


def studio_activity(session):
    tasks = session.exec(
        select(
            ContentTask.key,
            TopicWorkspace.title,
            ContentTask.phase,
            ContentTask.updated,
        )
        .join(TopicWorkspace, TopicWorkspace.workspace_id == ContentTask.key)
        .where(
            work.visible_task(ContentTask.key),
            ContentTask.phase.in_(["selection", "research"]),
        )
        .order_by(ContentTask.updated.desc(), ContentTask.key)
        .limit(5)
    )
    proposals = [
        (
            title,
            work.PHASES.get(phase, phase),
            updated,
            "/workbench/" + quote(key, safe=""),
        )
        for key, title, phase, updated in tasks
    ]
    videos = session.exec(
        select(
            VideoWork.task_id, VideoWork.title, TaskRecord.status, VideoWork.updated_at
        )
        .join(TaskRecord, VideoWork.task_id == TaskRecord.task_id)
        .where(VideoWork.archived == False)
        .order_by(VideoWork.updated_at.desc(), VideoWork.task_id)
        .limit(5)
    )
    states = {
        "queued": "排队中",
        "running": "制作中",
        "succeeded": "已完成",
        "failed": "制作失败",
        "cancelled": "已取消",
        "canceled": "已取消",
        "paused": "已暂停",
    }
    works = [
        (title, states.get(state, state), date, "/videos/" + quote(key, safe=""))
        for key, title, state, date in videos
    ]
    return proposals, works


def register(app, engine, render):
    def make_view(area):
        def view():
            try:
                with Session(engine) as session:
                    rows = recent(session, area)
                    proposals, works = (
                        studio_activity(session) if area == "studio" else ([], [])
                    )
            except ValueError:
                return render(
                    "workspace.html",
                    active=area,
                    desk=DESKS[area],
                    rows=[],
                    warning="近期记录无法读取，请打开对应页面核对配置和资料。",
                )
            return render(
                "workspace.html",
                active=area,
                desk=DESKS[area],
                rows=rows,
                proposals=proposals,
                works=works,
            )

        view.__name__ = "workspace_" + area
        return view

    for area in DESKS:
        app.add_api_route(
            "/" + area, make_view(area), methods=["GET"], include_in_schema=False
        )
