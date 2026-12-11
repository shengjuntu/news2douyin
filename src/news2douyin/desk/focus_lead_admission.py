"""Evidence-gated adoption on a focus-owned clock, including pre-upgrade leads."""
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

from sqlalchemy import tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import Session, select

from ..candidates.models import SourceReport
from ..candidates.promotion import attach_articles, stage_event, store_article
from ..dedup.normalize import canonicalize_url
from ..events.service import refresh_event
from ..events.workbench import audit, canonical_event, state_for, touch
from ..extraction import reader
from ..extraction.schema import stable_id
from ..intake.official_models import OfficialEvent
from ..selection.source_content import source_url, usable_title
from ..selection.source_models import SourcePreview
from ..storage.articles import identity_key, lock_news
from ..storage.models import Article, ArticleEventLink, ArticleIdentity, Event, EventState, utc_now_iso
from ..storage.utils import loads
from . import focus_admission, intent, rules, service
from .focus_lifecycle import visible_watch
from .focus_models import FocusCandidate, FocusDefinition, FocusLead, FocusLeadAdmission
from .models import DeskMeta, Watch, WatchEvent

CATCHUP_BATCH = 64
WORK_BATCH = 12


def enqueue_batch(session, leads, *, replay=False):
    if not leads:
        return
    table = FocusLeadAdmission
    insert = pg_insert if session.get_bind().dialect.name == 'postgresql' else sqlite_insert
    at = utc_now_iso()
    values = [dict(lead=lead.key, watch=lead.watch, scope_version=lead.scope_version,
                   observed_at=lead.observed_at, updated=at) for lead in leads]
    session.execute(insert(table).on_conflict_do_nothing(index_elements=['lead']), values)
    if replay:
        session.exec(update(table).where(table.lead.in_([row['lead'] for row in values]),
            table.state == 'held').values(state='pending', updated=at))


def enqueue_lead(session, lead, *, replay=False):
    enqueue_batch(session, [lead], replay=replay)


def _stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def seed_recent(session, now):
    """Incremental one-time catch-up over each active scope's existing time index."""
    watches = session.exec(select(Watch.key, Watch.version).where(Watch.enabled.is_(True), visible_watch())
                           .order_by(Watch.key)).all()
    keys = {f'focus_lead_upgrade/{watch}/{version}':(watch,version) for watch,version in watches}
    saved = dict(session.exec(select(DeskMeta.key, DeskMeta.value).where(DeskMeta.key.in_(keys))).all()) if keys else {}
    for key, (watch, version) in keys.items():
        state = loads(saved.get(key) or '{}', {})
        if state.get('done'):
            continue
        lock_news(session, 'focus-admission-seed')
        marker = session.get(DeskMeta, key)
        state = loads(marker.value, {}) if marker else {}
        if state.get('done'):
            continue
        end = state.get('end') or _stamp(now)
        after = state.get('after') or [_stamp(now - timedelta(days=1)), '']
        rows = session.exec(select(FocusLead.key, FocusLead.watch, FocusLead.scope_version, FocusLead.observed_at).where(FocusLead.watch == watch, FocusLead.scope_version == version,
            FocusLead.observed_at <= end, tuple_(FocusLead.observed_at, FocusLead.key) > tuple_(*after))
            .order_by(FocusLead.observed_at, FocusLead.key).limit(CATCHUP_BATCH)).all()
        enqueue_batch(session, rows)
        if rows:
            after = [rows[-1].observed_at, rows[-1].key]
        session.merge(DeskMeta(key=key, value=json.dumps(dict(end=end, after=after, done=len(rows) < CATCHUP_BATCH))))
        session.commit()
        return True
    return False


def _spec(session, watch):
    definition = session.get(FocusDefinition, watch.key)
    if definition:
        if definition.scope_version != watch.version:
            return None
        return intent.validate_spec(json.loads(definition.spec_json), description=definition.description)
    # Apply the same virtual draft shown in the editor, without creating a
    # definition or widening a legacy watch by truncating its exclusions.
    if len(rules.terms(watch.exclude)) > 12 or any(len(term) > 400 for term in rules.terms(watch.exclude)):
        return None
    from .focus_filter import legacy_spec
    return legacy_spec(watch)


def _evidence(session, spec, lead, legacy_coded):
    from .focus_leads import source_observation
    source = source_observation(lead) or {}
    kind = lead.candidate.partition(':')[0]
    from .focus_leads import _observed
    if not source_url(lead.url) or '\\' in lead.url or not usable_title(lead.title) or not _observed(lead.observed_at):
        return None, '缺可读标题、来源地址或观测时间'
    if source.get('reconstructed'):
        return None, '仅有重建材料，等待报道原文'
    official = session.get(OfficialEvent, lead.candidate[6:]) if kind == 'gdelt' else None
    official_match = focus_admission._official_evidence(spec, official, lead) if official else ''
    verified_title = source.get('original_title') is True or kind in ('gkg', 'newsnow', 'report')
    published = source.get('published_at', '')
    report = session.get(SourceReport, lead.candidate) if kind == 'report' else None
    if report:
        published = report.published_at
    preview = None
    if kind == 'gdelt' and not verified_title:
        preview = session.get(SourcePreview, identity_key({'url': lead.url}))
        verified_title = bool(preview and preview.title == lead.title and canonicalize_url(preview.source_url) == canonicalize_url(lead.url))
        if verified_title:
            published = preview.published_at
    complete = bool(report and report.content_kind == 'text' and report.content.strip())
    if report:
        content = report.content if report.content_kind in ('text','excerpt') else ''
    elif preview and verified_title:
        content = preview.excerpt
    else:
        content = lead.excerpt if verified_title else ''
    if official_match and (verified_title or legacy_coded) and reader.scope_status(lead.title) == 'reported':
        return dict(origin=focus_admission.source_event_key(lead.candidate), method='graph_official',
            quote=lead.title, published=published, date=official.event_date, reason=official_match,
            official=official.event_id, content=content, complete=complete), ''
    if not verified_title:
        return None, '缺可核对的原报道标题'
    # Current and old GKG leads preserve PAGE_TITLE. Old GDELT excerpts may
    # contain ngram reconstruction, so only use identified source text below.
    doc = dict(title=lead.title, content=content[:4000], published_at=published)
    actions, _ = reader.extract(SimpleNamespace(article_key=lead.key, revision=1), doc, 'baseline')
    actions = [row for row in actions if row['status'] == 'reported']
    card = SimpleNamespace(sources=[dict(key=lead.key, revision=1, actions=actions, **doc)])
    result = focus_admission.direct(spec, card)
    # A model judgement is usable only with a pinned citation to an actual
    # reported action. Relevance by itself does not establish that action.
    evidence = loads(lead.evidence_json, []) if lead.decision == 'core' else []
    quote = result['evidence'][0]['quote'] if result else ''
    if not quote and evidence:
        for item in evidence:
            if not isinstance(item,dict) or item.get('article') != lead.key or item.get('revision') != 1:
                continue
            for action in actions:
                if action['quote'] == item.get('quote') and any(arg['role'] in ('actor','speaker','participant')
                        for arg in action['arguments']):
                    quote = action['quote']
                    break
    if not quote:
        return None, '缺符合当前过滤条件且能定位到原文的行动'
    matched = [row for row in actions if row['quote'] == quote]
    if len(matched) != 1:
        return None, '同一摘录包含多个动作，待拆分'
    action = matched[0]
    if (spec.time_start or spec.time_end) and not (action.get('date') and
            (not spec.time_start or action['date'] >= spec.time_start) and
            (not spec.time_end or action['date'] <= spec.time_end)):
        return None, '发生日期缺失或超出过滤范围'
    # An occurrence date permits joining verbatim syndicated accounts. With
    # only an observation time, keep different publisher reports independent.
    date = action.get('date') or ''
    provenance = date if date else [canonicalize_url(lead.url), (published or lead.observed_at)[:10]]
    origin = 'evt_focus_' + stable_id('report_action', provenance, action['kind'], rules.norm(quote))
    return dict(origin=origin, method='graph_report' if result else 'focus_report_model', quote=quote,
        date=date, published=published, reason=result['reason'] if result else lead.reason,
        official='', content=content, complete=complete), ''


def _find_event(session, lead, proof):
    origin = proof['origin']
    marker = session.get(DeskMeta, 'focus_source/' + origin)
    if marker:
        return canonical_event(session, marker.value)
    ident = session.get(ArticleIdentity, identity_key({'url': lead.url}))
    if ident:
        article_key = ident.article_key
    else:
        keys = session.exec(select(Article.article_key).where(Article.canonical_url == canonicalize_url(lead.url))
                            .order_by(Article.id).limit(2)).all()
        if len(keys) != 1:
            return '' if keys else origin
        article_key = keys[0]
    query = select(EventState, Event.event_title, Event.first_seen_at).join(
        ArticleEventLink, ArticleEventLink.event_key == EventState.event_key
        ).join(Event, Event.event_key == EventState.event_key).where(ArticleEventLink.article_key == article_key)
    rows = session.exec(query.limit(13)).all()
    if len(rows) > 12:
        return ''
    matches = set()
    for state, title, first_seen in rows:
        note = loads(state.source_notes_json, {}).get(article_key, {})
        if proof['official']:
            same = note.get('candidate_key') == lead.candidate and note.get('attribution') != 'report'
        else:
            if note.get('focus_action_origin'):
                same = note['focus_action_origin'] == origin
            else:
                same_source = (note.get('candidate_key') == lead.candidate or
                    (note.get('origin') == 'legacy_auto' and
                     (proof['date'] or (first_seen or '')[:10] == (proof['published'] or lead.observed_at)[:10])))
                same = same_source and rules.norm(title) == rules.norm(proof['quote']) and not note.get('official_event_id')
        if same:
            matches.add(canonical_event(session, state.event_key))
    return next(iter(matches), origin) if len(matches) <= 1 else ''


def _adopt(session, lead, task, watch, proof, instant):
    origin = proof['origin']
    lock_news(session, 'event:'+origin, 'article:'+identity_key({'url': lead.url}))
    event_key = _find_event(session, lead, proof)
    if not event_key:
        return 'held', '同一材料可能对应多个事件，待人工核对'
    if event_key != origin:
        lock_news(session, 'event:'+event_key)
    member = session.get(WatchEvent, (watch.key, event_key))
    if member and member.choice == 'exclude':
        return 'excluded', '保留人工排除'
    event = session.exec(select(Event).where(Event.event_key == event_key)).first()
    content, complete = proof['content'], proof['complete']
    item = dict(provider=lead.provider, url=lead.url, title=lead.title, content=content,
        fetched_at=lead.observed_at, published_at=proof['published'], language=lead.language,
        candidate_key=lead.candidate, source_kind=lead.candidate.partition(':')[0],
        material_kind='candidate_document' if complete else 'candidate_lead',
        content_kind='text' if complete else 'excerpt', requires_original_text=not complete)
    article, revision, disposition = store_article(session, item, origin='focus_admission')
    document = loads(revision.payload_json, {})
    quote = proof['quote']
    if not any(quote in (document.get(field) or '') for field in ('title', 'content')):
        return 'held', '报道当前归档版本与行动引文不一致'
    if event:
        state = state_for(session, event_key)
    else:
        event, state = stage_event(session, key=event_key, title=quote[:500], seen_at=lead.observed_at, manual=False)
    reference = dict(candidate_key=lead.candidate, source_kind=item['source_kind'], source_url=lead.url,
        observed_at=lead.observed_at, content_kind=item['content_kind'], requires_original_text=not complete,
        focus_action_origin=origin, quote=quote, occurred_on=proof['date'],
        attribution='official' if proof['official'] else 'report')
    if proof['official']:
        reference.update(official_event_id=proof['official'], source_ref=dict(provider='gdelt',event_id=proof['official']))
    added = attach_articles(session, state, [article.article_key], origin='focus_admission',
                            sources={article.article_key:reference})
    upgraded = False
    if not added and disposition == 'original_text_added':
        notes = loads(state.source_notes_json, {})
        prior = notes.get(article.article_key, {})
        if prior.get('origin') in ('focus_graph','focus_admission'):
            notes[article.article_key] = dict(prior, **reference, revision=revision.revision)
            state.source_notes_json = json.dumps(notes, ensure_ascii=False)
            upgraded = True
    if added or upgraded:
        audit(session, event_key, 'focus_graph_adopt', dict(focus=watch.key, lead=lead.key,
            article=article.article_key, revision=revision.revision, **reference))
        refresh_event(session, event_key, touch_version=False)
        touch(session, state)
    candidate_key = 'fo_' + stable_id(watch.key, watch.version, event_key)
    evidence = [dict(article=article.article_key, revision=revision.revision, quote=quote)]
    if not member or member.choice == 'auto':
        saved = session.get(FocusCandidate, candidate_key)
        saved = saved or FocusCandidate(key=candidate_key, watch=watch.key, event=event_key,
            scope_version=watch.version, event_fingerprint=stable_id(origin), created=instant)
        saved.status, saved.decision, saved.method = 'done', 'core', proof['method']
        saved.reason, saved.evidence_json, saved.updated = proof['reason'], json.dumps(evidence, ensure_ascii=False), instant
        session.add(saved)
        session.exec(update(FocusCandidate).where(FocusCandidate.watch == watch.key, FocusCandidate.event == event_key,
            FocusCandidate.scope_version == watch.version, FocusCandidate.key != candidate_key,
            FocusCandidate.status.in_(['pending','running'])).values(status='superseded'))

        if not member:
            session.add(WatchEvent(watch=watch.key, event=event_key, choice='auto', relevance=2,
                branch='核心进展', reason=proof['reason'], first_seen=instant))
        if not member or added or upgraded:
            from ..knowledge.service import note_change
            from ..standing.focus import capture
            capture(session, watch.key, event_key)
            note_change(session, watch.key, event_key, 'updated' if member else 'added', quote,
                        stable_id(watch.version, lead.key, revision.revision))
        service.enqueue_graph(session, 'watch/'+watch.key)
    session.merge(DeskMeta(key='focus_source/' + origin, value=event_key))
    lead.decision, lead.reason = 'core', proof['reason']
    task.event = event_key
    return 'admitted', proof['reason']


def process(session, key, now):
    try:
        return _process(session, key, now)
    except ValueError:
        # Roll back all staged article/event changes. Operational/database
        # exceptions propagate so a transient failure retains its work item.
        session.rollback()
        lock_news(session, 'focus-lead/'+key)
        lead = session.get(FocusLead, key)
        if not lead:
            return False
        enqueue_lead(session, lead)
        task = session.get(FocusLeadAdmission, key)
        if task.state != 'pending':
            return False
        task.state, task.reason, task.updated = 'held', '来源材料或过滤定义的格式无法校验', _stamp(now)
        if lead.status == 'graph_pending':
            lead.status = 'done'
            session.add(lead)
        session.add(task)
        session.commit()
        return True


def _process(session, key, now):
    lock_news(session, 'focus-lead/'+key)
    lead = session.get(FocusLead, key)
    if not lead:
        return False
    lock_news(session, 'watch:'+lead.watch)
    task = session.get(FocusLeadAdmission, key)
    if task is None:
        enqueue_lead(session, lead)
        session.flush()
        task = session.get(FocusLeadAdmission, key)
    if task.state != 'pending':
        return False
    watch = session.exec(select(Watch).where(Watch.key == lead.watch, Watch.enabled.is_(True),
        Watch.version == lead.scope_version, visible_watch())).first()
    if not watch:
        task.state, task.reason = 'obsolete', '焦点暂停、已删除或过滤范围版本已变'
    elif lead.decision in ('exclude', 'excluded'):
        task.state, task.reason = 'excluded', '保留候选报道的排除决定'
    else:
        spec = _spec(session, watch)
        proof, reason = (_evidence(session, spec, lead, lead.status == 'graph_pending') if spec else
                         (None, '缺具名行动主体或适用的焦点过滤定义'))
        task.state, task.reason = _adopt(session, lead, task, watch, proof, _stamp(now)) if proof else ('held', reason)
    if lead.status == 'graph_pending' or task.state == 'admitted':
        lead.status = 'done'
    task.updated = _stamp(now)
    session.add(task)
    session.add(lead)
    session.commit()
    return True


def step(engine, *, now=None, phase=None):
    now = now or datetime.now(timezone.utc)
    with Session(engine) as session:
        seeded = seed_recent(session, now)
    task = FocusLeadAdmission
    with Session(engine) as session:
        newest = session.exec(select(task.lead).where(task.state == 'pending')
            .order_by(task.observed_at.desc(), task.lead.desc()).limit(WORK_BATCH - 2)).all()
        oldest = session.exec(select(task.lead).where(task.state == 'pending')
            .order_by(task.observed_at, task.lead).limit(2)).all()
    changed = seeded
    for key in dict.fromkeys([*newest, *oldest]):
        if phase:
            phase('admit_evidence')
        with Session(engine) as session:
            changed = process(session, key, now) or changed
    return changed
