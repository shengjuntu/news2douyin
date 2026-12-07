"""Build one as-of evidence packet for all trade study entry points."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from urllib.parse import urlsplit

from sqlalchemy import and_, func
from sqlmodel import select

from ..desk.focus_lifecycle import require_active, visible_watch
from ..desk.models import Watch
from ..export_weekly.models import ExportWeekEdition
from ..geoeconomics.service import moment
from ..policy_goods.models import PolicyGoodsRelation, PolicyGoodsReview
from ..policy_sources.models import PolicySourceDocument, PolicySourceVersion
from ..storage.articles import lock_news
from ..trade_discovery import ingress
from ..trade_discovery.ingress_models import DiscoveryInput
from ..trade_discovery.models import TradeDiscoveryCandidate, TradeDiscoveryDecision
from ..trade_needs.models import TradeDataNeed, TradeResearchMatter, TradeSubscriptionPeriod
from ..trade_observations import CUSTOMS_SCOPE_PENDING, customs_scope_pending
from . import observations
from .models import TradeMatterFocus, TradeMatterHeader, TradeReviewPacket


PACKET_VERSION = 1
MAX_HYPOTHESES = 25
MAX_RELATIONS = 25


def _instant(value=None):
    if value is None:
        return datetime.now(timezone.utc)
    result = value if isinstance(value, datetime) else moment(value)
    if not result or not result.tzinfo:
        raise ValueError('截止时间须包含时区')
    return result.astimezone(timezone.utc)


def _stamp(value=None):
    return _instant(value).isoformat(timespec='microseconds')


def _key_time(value):
    return _instant(value).strftime('%Y-%m-%dT%H:%M:%S')


def _before(value, cutoff):
    when = moment(value)
    return when is not None and when < cutoff


def _before_column(column, cutoff):
    earlier = column < _stamp(cutoff)
    if not cutoff.microsecond:
        earlier = and_(earlier, column != cutoff.isoformat(timespec='seconds'))
    return earlier


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _packet_id(payload):
    content = {k: v for k, v in payload.items() if k not in ('as_of','snapshot_id')}
    return sha256(_json(content).encode()).hexdigest()


def _external(value):
    try:
        parts = urlsplit(value or '')
    except ValueError:
        return ''
    if (parts.scheme in ('http','https') and parts.hostname and not parts.username
            and not parts.password and not any(ord(char) < 33 or char == '\\' for char in value)):
        return value
    return ''


def _policy_path(version):
    return '/workbench/policy-evidence/versions/' + version if (
        len(version) == 64 and all(char in '0123456789abcdef' for char in version)) else ''


def set_focus(session, matter_id, focus_id, *, active=True):
    lock_news(session, 'trade-matter-focus:' + matter_id, 'watch:' + focus_id,
              'lease/watch-lifecycle/' + focus_id)
    if session.get(TradeResearchMatter, matter_id) is None:
        raise ValueError('研究事项不存在')
    if active:
        try:
            require_active(session, focus_id)
        except KeyError:
            raise ValueError('焦点不存在或已移入回收站') from None
    row = session.get(TradeMatterFocus, (matter_id, focus_id))
    at = _stamp()
    if row is None and active:
        session.add(TradeMatterFocus(matter_id=matter_id, focus_id=focus_id, linked_at=at, updated_at=at))
    elif row and row.active != active:
        row.active, row.updated_at = active, at
    session.flush()


def focuses_for(session, matter_id):
    rows = session.exec(select(Watch.key, Watch.name).join(TradeMatterFocus, TradeMatterFocus.focus_id == Watch.key)
        .where(TradeMatterFocus.matter_id == matter_id, TradeMatterFocus.active.is_(True), visible_watch())
        .order_by(Watch.name, Watch.key).limit(50))
    return [dict(id=key, name=name) for key, name in rows]


def matters_for_focus(session, focus_id, limit=20):
    return session.exec(select(TradeResearchMatter).join(TradeMatterFocus,
        TradeMatterFocus.matter_id == TradeResearchMatter.key).join(Watch, Watch.key == TradeMatterFocus.focus_id)
        .where(Watch.key == focus_id, TradeMatterFocus.active.is_(True), visible_watch())
        .order_by(TradeMatterFocus.updated_at.desc(), TradeResearchMatter.key).limit(limit)).all()


def list_matters(session, q='', offset=0, limit=21):
    stmt = select(TradeResearchMatter)
    if q.strip():
        stmt = stmt.where(TradeResearchMatter.title.contains(q.strip(), autoescape=True))
    return session.exec(stmt.order_by(TradeResearchMatter.updated_at.desc(), TradeResearchMatter.key)
        .offset(offset).limit(limit)).all()


def _hypotheses(session, matter_id, cutoff):
    # A later reopening cannot retroactively erase a previously accepted hypothesis.
    decision = TradeDiscoveryDecision
    history = (select(decision.candidate_id, decision.revision, decision.decision, decision.at, decision.note,
                     func.row_number().over(partition_by=decision.candidate_id,
                                            order_by=decision.revision.desc()).label('position'))
               .join(TradeDiscoveryCandidate, TradeDiscoveryCandidate.key == decision.candidate_id)
               .where(TradeDiscoveryCandidate.matter_id == matter_id,
                      decision.at < _stamp(cutoff)).subquery())
    rows = session.exec(select(TradeDiscoveryCandidate, history.c.at, history.c.note, DiscoveryInput)
        .join(history, history.c.candidate_id == TradeDiscoveryCandidate.key)
        .join(DiscoveryInput, DiscoveryInput.seq == TradeDiscoveryCandidate.input_seq)
        .where(history.c.position == 1, history.c.decision == 'accept')
        .order_by(history.c.at.desc(), TradeDiscoveryCandidate.key).limit(MAX_HYPOTHESES))
    proposals, sources, notice_ids = [], {}, set()
    for row, approved, note, raw in rows:
        source = ingress.snapshot(raw)
        proposal = json.loads(row.proposal_json)
        quote = proposal.get('quote') or ''
        anchor = sha256(_json([source.kind,source.ref_id,source.version,quote]).encode()).hexdigest()
        policy = source.kind in ('policy_notice','policy_attachment')
        sources[anchor] = dict(id=anchor, label=source.title, kind=source.kind, url=_external(source.url),
            quote=quote, observed_at=source.observed_at, version=source.version, sha256=source.sha256,
            source_path=_policy_path(source.version) if policy else '')
        proposals.append({key: proposal.get(key) or default for key, default in
            (('title',''), ('reason',''), ('gaps',[]), ('actor',''), ('product',''), ('markets',[]))} |
            dict(id=row.key, mechanism=row.mechanism, reviewed_at=approved, model_version=row.model_version,
                 config_revision=row.config_revision, evidence_id=anchor, review_note=note))
        if policy:
            document = session.get(PolicySourceDocument, source.ref_id)
            if document:
                notice_ids.add(document.notice_id)
    return proposals, sources, notice_ids


def _official(session, matter_id, url, cutoff, notice_ids, evidence):
    # Direct entry from a V4 notice and entry from V5 discovery use the same matter ID.
    if matter_id.startswith('policy:') and url:
        rows = session.exec(select(PolicySourceDocument).where(PolicySourceDocument.url == url,
            PolicySourceDocument.kind == 'notice').limit(12))
        for row in rows:
            expected = 'policy:' + sha256(row.notice_id.encode()).hexdigest()[:40]
            if matter_id == expected:
                notice_ids.add(row.notice_id)
    for notice_id in sorted(notice_ids):
        version = session.exec(select(PolicySourceVersion).join(PolicySourceDocument,
            PolicySourceDocument.key == PolicySourceVersion.document_id).where(
                PolicySourceDocument.notice_id == notice_id, PolicySourceDocument.kind == 'notice',
                _before_column(PolicySourceVersion.fetched_at, cutoff)).order_by(PolicySourceVersion.revision.desc(),
                    PolicySourceVersion.key).limit(1)).first()
        if not version or not _before(version.fetched_at, cutoff):
            continue
        label = '公告原件 · ' + version.title
        evidence.setdefault(version.key, dict(id=version.key, label=label, kind='policy_archive',
            url=_external(version.url), quote='', observed_at=version.fetched_at, version=version.key,
            sha256=version.sha256, source_path=_policy_path(version.key), published_at=version.published_at,
            effective_on=version.effective_on, origin=version.origin))
    if not notice_ids:
        return []

    review = PolicyGoodsReview
    reviews = (select(review.relation_id, review.revision, review.status,
                     func.row_number().over(partition_by=review.relation_id,
                                            order_by=review.revision.desc()).label('position'))
               .join(PolicyGoodsRelation, PolicyGoodsRelation.id == review.relation_id)
               .where(PolicyGoodsRelation.notice_id.in_(sorted(notice_ids)),
                      _before_column(review.reviewed_at, cutoff)).subquery())
    rows = session.exec(select(PolicyGoodsRelation, review)
            .join(reviews, reviews.c.relation_id == PolicyGoodsRelation.id)
            .join(review, and_(review.relation_id == reviews.c.relation_id,
                               review.revision == reviews.c.revision))
            .where(reviews.c.position == 1, reviews.c.status == 'confirmed')
            .order_by(review.reviewed_at.desc(), PolicyGoodsRelation.id).limit(MAX_RELATIONS))
    relations = []
    for row, decision in rows:
        ident = row.id
        evidence[ident] = dict(id=ident, label=row.source_title, kind='policy_goods',
            url=_external(row.source_url), quote=row.excerpt, observed_at=decision.reviewed_at,
            version=row.source_version_id, sha256=row.source_sha256,
            source_path=_policy_path(row.source_version_id), page=row.source_page)
        relations.append(dict(id=ident, version=decision.revision, concept=row.concept,
            relation_type=row.relation_type, taxonomy=decision.taxonomy, code=decision.code,
            verification_state=decision.verification_state, catalogue_url=_external(decision.catalogue_url),
            catalogue_sha256=decision.catalogue_sha256, reviewed_at=decision.reviewed_at, evidence_id=ident))
    return relations


def _open_at(period, cutoff):
    boundary = _stamp(cutoff)
    return and_(period.started_at < boundary,
                period.ended_at.is_(None) | (period.ended_at >= boundary))


def _pending_readings(session, matter_id, cutoff, readings):
    period = TradeSubscriptionPeriod
    stmt = (select(TradeDataNeed.query).join(period, period.need_id == TradeDataNeed.key)
            .where(period.matter_id == matter_id, ~period.owner.startswith('weekly:'), _open_at(period, cutoff))
            .group_by(TradeDataNeed.key, TradeDataNeed.query)
            .order_by(func.max(period.started_at).desc(), TradeDataNeed.key))
    if readings:
        stmt = stmt.where(TradeDataNeed.key.not_in([point['need_id'] for point in readings]))
    queries = [json.loads(row) for row in session.exec(stmt.limit(4))]
    gaps = []
    for q in queries[:3]:
        metric = '进口份额' if q['metric'] == 'import_share' else {'X': '出口金额', 'M': '进口金额'}[q['flow_code']]
        source = '中国海关' if q['source'] == 'gacc' else 'UN Comtrade'
        currency = q.get('currency') or ('USD' if q['metric'] == 'trade_value' else '%')
        gaps.append(f"已登记观测，本版暂无读数 · {q['period']} · {source} · {metric}（{currency}） · "
                    f"{q['classification_code']} / HS {q['cmd_code']} · 报告方 {q['reporter_code']} / 伙伴 {q['partner_code']}。")
    if len(queries) > 3:
        gaps.append('另有待核观测，可在事项的数据需求中查看。')
    return gaps


def build_packet(session, matter_id, *, as_of=None):
    cutoff = _instant(as_of)
    matter = session.get(TradeResearchMatter, matter_id)
    if matter is None or not _before(matter.created_at, cutoff):
        return None
    hypotheses, evidence, notice_ids = _hypotheses(session, matter_id, cutoff)
    header = session.exec(select(TradeMatterHeader).where(TradeMatterHeader.matter_id == matter_id,
        TradeMatterHeader.known_at < _stamp(cutoff)).order_by(TradeMatterHeader.known_at.desc()).limit(1)).first()
    if header is None and _before(matter.updated_at, cutoff):
        header = matter
    earliest = next(iter(evidence.values()), {})
    title = header.title if header else earliest.get('label') or '研究事项 · ' + matter_id
    note = header.note if header else ''
    url = _external(header.source_url if header else earliest.get('url', ''))
    relations = _official(session, matter_id, url, cutoff, notice_ids, evidence)
    if url and not any(item['url'] == url for item in evidence.values()):
        registered = session.exec(select(func.min(TradeMatterHeader.known_at)).where(
            TradeMatterHeader.matter_id == matter_id, TradeMatterHeader.source_url == url,
            TradeMatterHeader.known_at < _stamp(cutoff))).one()
        evidence['matter-link'] = dict(id='matter-link', label='研究事项登记的来源', kind='registered_link',
            url=url, quote='', observed_at=registered or matter.updated_at, version='', sha256='', source_path='')
    readings = []
    missing_scope = False
    for reading in observations.latest(session, matter_id, as_of=cutoff):
        point = reading['payload']
        if customs_scope_pending(point['query']['source'], point['coverage'], point['evidence'], point['value']):
            missing_scope = True
        else:
            readings.append(reading)
    compare = observations.comparisons(readings)
    gaps = list(dict.fromkeys(gap for proposal in hypotheses for gap in proposal['gaps']))
    if missing_scope:
        gaps.append(CUSTOMS_SCOPE_PENDING)
    pending = _pending_readings(session, matter_id, cutoff, readings)
    gaps.extend(pending)
    if not pending and not any(point['payload'].get('value') is not None for point in readings):
        gaps.append('尚无可引用的贸易观测值，请核对商品、市场、覆盖和统计月份。')
    payload = dict(packet_version=PACKET_VERSION, as_of=_stamp(cutoff),
        matter=dict(id=matter.key, title=title, source_url=url, note=note, created_at=matter.created_at),
        evidence=list(evidence.values()), hypotheses=hypotheses, relations=relations,
        observations=readings, comparisons=compare, gaps=gaps)
    payload['snapshot_id'] = _packet_id(payload)
    return payload


def pin_packet(session, packet):
    identity = packet['snapshot_id']
    if identity != _packet_id(packet):
        raise ValueError('研究证据内容与版本不一致')
    lock_news(session, 'trade-review-packet:' + identity)
    if session.get(TradeReviewPacket, identity) is None:
        session.add(TradeReviewPacket(snapshot_id=identity, matter_id=packet['matter']['id'],
                                      as_of=packet['as_of'], payload=_json(packet)))
    return identity


def pinned_packet(session, matter_id, snapshot_id):
    stored = session.get(TradeReviewPacket, snapshot_id)
    if stored and stored.matter_id == matter_id:
        return json.loads(stored.payload)
    return None


def weekly_packet(session, matter_id, week, revision):
    edition = session.get(ExportWeekEdition, (week, revision))
    if edition:
        return next((packet for packet in json.loads(edition.payload).get('studies', [])
                     if packet.get('matter', {}).get('id') == matter_id), None)
    return None


def _in_week(session, stmt, time_field, start, end, limit):
    # V3/V4 store either ISO UTC offsets or "Z"; canonicalize the boundary
    # check before using records to declare them known in a week.
    if not (start.microsecond or end.microsecond):
        ident = stmt.selected_columns[0]
        last = func.max(time_field)
        rows = session.exec(stmt.with_only_columns(ident, last).where(
            time_field >= _key_time(start), time_field < _key_time(end)).group_by(ident)
            .order_by(last.desc(), ident).limit(limit))
    else:
        rows = session.exec(stmt.where(time_field >= _key_time(start),
                        time_field < _key_time(end + timedelta(seconds=1)))
                        .order_by(time_field.desc()).limit(limit))
    return [(ident, instant) for ident, text in rows if (instant := moment(text)) and start <= instant < end]


def packets_for_week(session, start, end, *, limit=8):
    start, end = _instant(start), _instant(end)
    row_cap = limit * 25
    changed = {}

    def offer(matter_id, instant, *, navigation=False):
        priority = (not navigation, instant)
        previous = changed.get(matter_id)
        if previous is None or previous < priority:
            changed[matter_id] = priority

    # Weekly watch registrations are also created by a historical backfill.
    # Their actual evidence changes enter independently below.
    matter = TradeResearchMatter
    header = TradeMatterHeader
    period = TradeSubscriptionPeriod
    editorial = (
        (select(matter.key, matter.created_at).where(~matter.key.startswith('weekly:')), matter.created_at),
        (select(matter.key, matter.updated_at).where(~matter.key.startswith('weekly:'),
             ~select(header.matter_id).where(header.matter_id == matter.key).exists()), matter.updated_at),
        (select(header.matter_id, header.known_at).where(~header.matter_id.startswith('weekly:')), header.known_at),
        (select(period.matter_id, period.started_at).where(~period.owner.startswith('weekly:'),
            _open_at(period, end)), period.started_at),
    )
    for stmt, at in editorial:
        for matter_id, instant in _in_week(session, stmt, at, start, end, row_cap):
            offer(matter_id, instant)

    decision = TradeDiscoveryDecision
    checked = select(TradeDiscoveryCandidate.matter_id, decision.at).join(decision,
        decision.candidate_id == TradeDiscoveryCandidate.key).where(decision.decision.in_(('accept','reopen')))
    for matter_id, instant in _in_week(session, checked, decision.at, start, end, row_cap):
        offer(matter_id, instant)
    association = TradeMatterFocus
    linked = select(association.matter_id, association.updated_at)
    for matter_id, instant in _in_week(session, linked, association.updated_at, start, end, row_cap):
        offer(matter_id, instant, navigation=True)
    for item in observations.changes(session, start, end, limit=row_cap):
        matter_id, value = item if isinstance(item, (tuple,list)) else (item,end)
        offer(matter_id, _instant(value))

    review = PolicyGoodsReview
    relation = PolicyGoodsRelation
    notices = PolicySourceDocument
    policy = (select(matter.key, review.reviewed_at).join(notices, notices.url == matter.source_url)
        .join(relation, relation.notice_id == notices.notice_id).join(review, review.relation_id == relation.id)
        .where(matter.key.startswith('policy:'), notices.kind == 'notice'))
    for matter_id, instant in _in_week(session, policy, review.reviewed_at, start, end, row_cap):
        offer(matter_id, instant)
    revisions = (select(matter.key, PolicySourceVersion.fetched_at).join(notices, notices.url == matter.source_url)
        .join(PolicySourceVersion, PolicySourceVersion.document_id == notices.key)
        .where(matter.key.startswith('policy:'), notices.kind == 'notice'))
    for matter_id, instant in _in_week(session, revisions, PolicySourceVersion.fetched_at, start, end, row_cap):
        offer(matter_id, instant)
    result = []
    for matter_id in sorted(changed, key=lambda ident: (changed[ident], ident), reverse=True):
        if len(result) >= limit:
            break
        packet = build_packet(session, matter_id, as_of=end)
        if packet:
            result.append(packet)
    return result
