"""One navigation model across the main UI, research routes and legacy editors."""

AREAS = (
    ('radar', '事件雷达', '/radar/world'),
    ('topics', '专题研究', '/focus'),
    ('wiki', '知识库', '/wiki'),
    ('discover', '研究发现', '/discover'),
    ('studio', '创作中心', '/studio'),
    ('data', '数据中心', '/data'),
)

SECTIONS = {
    'topics': (
        ('焦点', '/focus', 'desk_focus focus_standing_sample focus_standing_error focus_survey focus_updates'),
        ('研究工作台', '/workbench', 'workbench workbench_new workbench_stage research_case topics'),
        ('贸易研究', '/workbench/trade-research', 'trade_review_list trade_review'),
        ('数据需求', '/workbench/trade-needs', 'trade_needs'),
        ('政策证据', '/workbench/policy-evidence', 'policy_evidence policy_evidence_version'),
        ('研究资料', '/research/materials', 'finance_materials finance_research'),
        ('国家与地区', '/country-reference.html', ''),
    ),
    'wiki': (
        ('Wiki 页面', '/wiki', 'wiki_home wiki_read wiki_edit wiki_version'),
        ('阅读器', '/wiki/reader', 'wiki_reader'),
        ('知识体系', '/wiki/atlas', 'wiki_atlas wiki_templates wiki_cell wiki_assess wiki_branches wiki_branch wiki_trial wiki_promote'),
        ('主张归并', '/wiki/claims', 'wiki_claims wiki_comparison wiki_statement'),
        ('关联研究', '/wiki/explore', 'wiki_explore'),
        ('国别规划', '/wiki/country-plan', 'wiki_goal_board wiki_goal_cell wiki_goal_editor wiki_goal_preview'),
        ('任务试排', '/wiki/research-tasks', 'wiki_tasks'),
        ('联合预算', '/wiki/research-budget', 'wiki_budget'),
        ('调度回放', '/wiki/research-replay', 'wiki_replay'),
        ('任务派发', '/wiki/dispatch', 'wiki_dispatch'),
        ('研究成果', '/wiki/feedback', 'wiki_feedback'),
        ('每日增量', '/wiki/daily', 'wiki_daily'),
        ('研究调度', '/wiki/schedule', 'wiki_schedule'),
        ('Wiki 收件箱', '/wiki/inbox', 'wiki_inbox'),
        ('合并与裁决', '/wiki/review', 'wiki_queue wiki_decision wiki_withdraw'),
        ('连接 Agent', '/wiki/agent', 'wiki_agent'),
        ('国家与地区', '/country-reference.html', 'country-reference'),
    ),
    'discover': (
        ('发现概览', '/discover', 'discover'),
        ('全市场发现', '/radar/trade-policy/discovery', 'market_radar'),
        ('出口线索', '/workbench/export-discovery', 'export_discovery'),
        ('国家关系', '/radar/world/country-relations', 'country_relations'),
        ('语义地图', '/radar/world/semantic', 'semantic_map'),
        ('查找前因', '/radar/causes', 'causal causal_revision'),
    ),
    'studio': (
        ('创作概览', '/studio', 'studio'),
        ('外贸周报', '/workbench/export-weekly', 'export_weekly export_weekly_references'),
        ('历史稿件', '/scripts', 'historical_scripts script_editor script_generate short_scripts'),
        ('视频作品', '/videos', 'videos video_detail video_setup'),
        ('制作交接', '/handoff', 'handoff'),
    ),
    'data': (
        ('数据概览', '/data', 'data'),
        ('新闻库', '/articles', 'articles article_detail'),
        ('采集来源', '/admin/sources', 'flow_sources'),
        ('订阅与分发', '/admin/subscriptions', 'flow_subscriptions flow_strategies'),
        ('定向采集策略', '/profiles', 'profiles'),
        ('全量采集接收', '/intake', 'intake'),
        ('采集记录', '/runs', 'runs run_detail'),
    ),
}
ADMIN = (
    ('运行概览', '/admin', 'operations dashboard'),
    ('执行任务', '/tasks', 'tasks task_detail diagnostics'),
    ('日报管理', '/admin/daily-radar', 'daily_management'),
    ('历史归档', '/admin/history-archive', 'history_archive'),
    ('知识处理状态', '/knowledge', 'knowledge'),
    ('图数据库浏览器', '/knowledge/browser', 'graph_browser'),
    ('研究助手设置', '/research/settings', 'research_settings'),
    ('首次运行检查', '/setup', 'setup'),
)
TEMPLATES = {name:(group,url)
             for group, rows in {**SECTIONS, 'admin':ADMIN}.items()
             for _,url,names in rows for name in names.split()}


def navigation(template, active='', work=False):
    default = {'workbench':'topics', 'focus':'topics', 'scripts':'studio', 'videos':'studio',
               'tasks':'admin', 'articles':'data', 'timeline':'data', 'runs':'data',
               'short_scripts':'studio', 'knowledge':'admin', 'discover':'discover', 'data':'data', 'studio':'studio'}
    group, current = TEMPLATES.get(template.removesuffix('.html'),(default.get(active,'radar'),''))
    if work:
        group, current = 'topics', '/workbench'
    return dict(areas=AREAS, group=group, current=current, sections=SECTIONS.get(group,()), admin=ADMIN)
