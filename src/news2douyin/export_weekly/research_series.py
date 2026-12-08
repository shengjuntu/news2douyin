"""Case-scoped, evidence-bound enrollment in TradeView's monthly series."""
import json
import re

from sqlalchemy import func
from sqlmodel import select

from ..research import service as research
from ..research.models import ResearchSource
from ..trade_needs import service as needs
from ..trade_needs.models import TradeResearchMatter, TradeSubscription
from ..trade_review.observation_models import TradeObservationVersion
from .research_events import TradeEventResearch


TOOL = 'research_follow_trade_series'


def follow(session, case, run, args):
    item = session.exec(select(TradeEventResearch).where(
        TradeEventResearch.run_id == run.run_id, TradeEventResearch.case_id == case.case_id)).first()
    if item is None:
        raise ValueError('只有从外贸订阅发起的研究轮次可登记贸易数据')
    source = session.get(ResearchSource, args['source_id'])
    if (source is None or source.case_id != case.case_id or source.kind in
            {'search_snippet', 'event_metadata', 'newsnow_metadata', 'trade_observation'}):
        raise ValueError('请引用本课题已核实的商品或政策原文')
    quote = args['quote'].strip()
    paragraph = next((p for p in json.loads(source.paragraphs_json) if p['id'] == args['paragraph_id']), None)
    if not paragraph or not 1 <= len(quote) <= 1500 or quote not in paragraph['text']:
        raise ValueError('须提供该段中实际存在的连续引文')
    query = needs.normalize_query(args['query'])
    if not re.search(r'(?<!\d)' + re.escape(query['cmd_code']) + r'(?!\d)', quote):
        raise ValueError('请从可核对的税则目录或商品文件引用该 HS 码及其依据')
    key = needs.need_key(query)
    owner = 'trade-agent:' + research.digest([item.matter_id, key])[:48]
    if session.get(TradeResearchMatter, item.matter_id) is None:
        needs.save_matter(session, item.matter_id, case.title[:240], source_url=source.url if len(source.url) <= 2048 else '')
    old = session.get(TradeSubscription, (owner, key))
    if old is None or not old.active:
        enrolled = session.exec(select(func.count()).select_from(TradeSubscription).where(
            TradeSubscription.matter_id == item.matter_id, TradeSubscription.active.is_(True),
            TradeSubscription.owner.startswith('trade-agent:'))).one()
        if enrolled >= 24:
            raise ValueError('本事项已有 24 项活动的 Agent 贸易数据需求，请先复核现有需求')
        needs.replace_subscriptions(session, owner, item.matter_id, [query])
    result = dict(need_id=key, matter_id=item.matter_id, query=query, evidence_source=source.source_id,
                  paragraph_id=paragraph['id'], quote=quote, state='registered')
    # A newly registered consumer can see a shared vintage that already existed
    # at this run's cutoff. Date of the statistic alone cannot establish that.
    snapshot = session.exec(select(TradeObservationVersion).where(TradeObservationVersion.need_id == key,
        TradeObservationVersion.observed_at <= research.timestamp(run.cutoff or case.cutoff).isoformat(timespec='microseconds'))
        .order_by(TradeObservationVersion.version.desc()).limit(1)).first()
    if snapshot:
        saved = json.loads(snapshot.payload)
        result['coverage'] = saved['coverage']
        if (saved['coverage']['local'] == 'verified' and saved['coverage']['record'] == 'present'
                and saved['value'] is not None and saved['evidence'].get('files')):
            archived = research.add_source(session, case, title=f"{query['period']} · HS {query['cmd_code']}",
                url='', kind='trade_observation', text=snapshot.payload, provenance=dict(
                    need_id=key, observation_version=snapshot.version, observed_at=snapshot.observed_at,
                    fingerprint=snapshot.fingerprint, files=saved['evidence']['files']))
            result.update(state='available', value=saved['value'], unit=saved['unit'], source_id=archived.source_id)
    return result
