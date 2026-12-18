"""One navigation model across the main UI, research routes and legacy editors."""

AREAS = (
    ("radar", "事件雷达", "/radar/world"),
    ("topics", "专题研究", "/focus"),
    ("wiki", "知识库", "/wiki"),
    ("studio", "创作中心", "/studio"),
)

SECTIONS = {
    "topics": (
        (
            "我的专题",
            "/focus",
            "desk_focus focus_standing_sample focus_standing_error focus_survey focus_updates",
        ),
        (
            "研究项目",
            "/workbench",
            "workbench workbench_new workbench_stage research_case topics finance_materials finance_research",
        ),
        (
            "贸易观察",
            "/discover",
            "trade_review_list trade_review trade_needs policy_evidence policy_evidence_version market_radar export_discovery",
        ),
    ),
    "wiki": (
        (
            "我的知识",
            "/wiki",
            "wiki_home wiki_read wiki_reader wiki_edit wiki_version wiki_inbox wiki_explore country-reference",
        ),
        (
            "知识体系",
            "/wiki/countries",
            "wiki_countries wiki_atlas wiki_templates wiki_cell wiki_assess wiki_branches wiki_branch wiki_trial wiki_promote wiki_goal_board wiki_goal_cell wiki_goal_editor wiki_goal_preview",
        ),
        ("知识发现", "/wiki/discovery", "wiki_discovery wiki_daily wiki_probe"),
        (
            "待我处理",
            "/wiki/todo",
            "wiki_todo wiki_queue wiki_decision wiki_withdraw wiki_claims wiki_comparison wiki_statement wiki_feedback",
        ),
    ),
    "studio": (
        ("进行中", "/studio", "studio"),
        (
            "外贸周报",
            "/workbench/export-weekly",
            "export_weekly export_weekly_references",
        ),
        (
            "稿件",
            "/scripts",
            "historical_scripts script_editor script_generate short_scripts",
        ),
        ("视频作品", "/videos", "videos video_detail video_setup"),
        ("制作交接", "/handoff", "handoff"),
    ),
}
ADMIN = (
    ("数据概览", "/data", "data"),
    ("采集来源", "/admin/sources", "flow_sources"),
    ("订阅与分发", "/admin/subscriptions", "flow_subscriptions flow_strategies"),
    ("定向采集策略", "/profiles", "profiles"),
    ("全量采集接收", "/intake", "intake"),
    ("采集记录", "/runs", "runs run_detail"),
    ("运行概览", "/admin", "operations dashboard"),
    ("执行任务", "/tasks", "tasks task_detail diagnostics"),
    ("日报管理", "/admin/daily-radar", "daily_management"),
    ("历史归档", "/admin/history-archive", "history_archive"),
    ("知识处理状态", "/knowledge", "knowledge"),
    ("图数据库浏览器", "/knowledge/browser", "graph_browser"),
    ("研究助手设置", "/research/settings", "research_settings"),
    ("首次运行检查", "/setup", "setup"),
)
WIKI_ADMIN = (
    ("任务试排", "/wiki/research-tasks", "wiki_tasks"),
    ("联合预算", "/wiki/research-budget", "wiki_budget"),
    ("调度回放", "/wiki/research-replay", "wiki_replay"),
    ("任务派发", "/wiki/dispatch", "wiki_dispatch"),
    ("研究调度", "/wiki/schedule", "wiki_schedule"),
    ("连接 Agent", "/wiki/agent", "wiki_agent"),
)
TEMPLATES = {
    name: (group, url)
    for group, rows in {
        **SECTIONS,
        "admin": ADMIN,
        "wiki": SECTIONS["wiki"] + WIKI_ADMIN,
    }.items()
    for _, url, names in rows
    for name in names.split()
}


def navigation(template, active="", work=False):
    default = {
        "workbench": "topics",
        "focus": "topics",
        "scripts": "studio",
        "videos": "studio",
        "tasks": "admin",
        "articles": "radar",
        "timeline": "admin",
        "runs": "admin",
        "short_scripts": "studio",
        "knowledge": "admin",
        "discover": "topics",
        "data": "admin",
        "studio": "studio",
    }
    group, current = TEMPLATES.get(
        template.removesuffix(".html"), (default.get(active, "radar"), "")
    )
    if template.removesuffix(".html") == "workspace" and active in (
        "discover",
        "studio",
        "data",
    ):
        current = "/" + active
    if work and group not in ("studio", "admin") and current != "/discover":
        group, current = "topics", "/workbench"
    return dict(
        areas=AREAS,
        group=group,
        current=current,
        sections=SECTIONS.get(group, ()),
        admin=ADMIN + WIKI_ADMIN,
    )
