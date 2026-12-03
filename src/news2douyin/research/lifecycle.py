"""Local research archive and permanent deletion."""
from sqlalchemy import delete
from sqlmodel import Session, select

from ..storage.models import utc_now_iso
from ..tasks.control import TaskConflict
from ..topics.models import TopicHandoff, TopicWorkspace
from . import models as m
from . import service


class ResearchConflict(TaskConflict):
    pass


def visible(case_id):
    return ~select(m.ResearchCaseTrash.case_id).where(
        m.ResearchCaseTrash.case_id == case_id, m.ResearchCaseTrash.deleted_at != ''
    ).correlate_except(m.ResearchCaseTrash).exists()


def archive_state(session, case_id):
    state = session.get(m.ResearchCaseTrash, case_id)
    return {'version': state.version if state else 0, 'deleted_at': state.deleted_at if state else ''}


def require_open(session, case_id):
    if archive_state(session, case_id)['deleted_at']:
        raise ResearchConflict('研究已归档，请先从回收站恢复')


def listing(session, *, archived, query, offset, limit):
    from ..workbench.models import ContentBinding
    from ..workbench.service import visible_task

    stmt = (select(m.ResearchCase.case_id, m.ResearchCase.title, m.ResearchCase.updated_at,
                   m.ResearchCaseTrash.version, m.ResearchCaseTrash.deleted_at, m.ResearchRun.status)
            .outerjoin(m.ResearchCaseTrash, m.ResearchCaseTrash.case_id == m.ResearchCase.case_id)
            .outerjoin(m.ResearchRun, m.ResearchRun.run_id == m.ResearchCase.active_run_id)
            .where(~select(TopicWorkspace.workspace_id).where(
                TopicWorkspace.case_id == m.ResearchCase.case_id).exists()))
    if archived:
        stmt = stmt.where(m.ResearchCaseTrash.deleted_at != '').order_by(m.ResearchCaseTrash.deleted_at.desc())
    else:
        stmt = stmt.where(visible(m.ResearchCase.case_id), ~select(ContentBinding.key).where(
            ContentBinding.kind == 'case', ContentBinding.ref == m.ResearchCase.case_id,
            ~visible_task(ContentBinding.task)).exists())
    if query:
        stmt = stmt.where(m.ResearchCase.title.contains(query, autoescape=True))
    rows = session.exec(stmt.order_by(m.ResearchCase.updated_at.desc(), m.ResearchCase.case_id)
                        .offset(offset).limit(limit))
    return [dict(id=key, title=title, updated_at=updated, version=version or 0,
                 deleted_at=deleted or '', running=status in service.ACTIVE)
            for key, title, updated, version, deleted, status in rows]


def change(engine, case_id, version, action):
    from ..desk.models import WatchReview

    with Session(engine) as session:
        service.locked(session)
        service.require_case(session, case_id)
        if session.exec(select(TopicWorkspace.workspace_id).where(TopicWorkspace.case_id == case_id)).first():
            raise ResearchConflict('这是选题讨论，请在选题页管理')
        state = session.get(m.ResearchCaseTrash, case_id) or m.ResearchCaseTrash(case_id=case_id)
        if state.version != version:
            raise ResearchConflict('研究的归档状态已更新，请刷新后重试')
        if action == 'purge' and not state.deleted_at:
            raise ResearchConflict('请先将研究归档到回收站')
        if action == 'archive' and state.deleted_at or action == 'restore' and not state.deleted_at:
            return {'case_id': case_id, **archive_state(session, case_id)}
        if action != 'restore':
            active = session.exec(select(m.ResearchRun.run_id).where(
                m.ResearchRun.case_id == case_id, m.ResearchRun.status.in_(service.ACTIVE)).limit(1)).first()
            pending = session.exec(select(WatchReview.key).where(
                WatchReview.case_key == case_id, WatchReview.status == 'pending').limit(1)).first()
            if active or pending:
                raise ResearchConflict('研究任务仍在执行或提交中，请停止任务或等本轮结束后再归档')
        if action == 'purge':
            _purge(session, case_id)
        state.deleted_at = utc_now_iso() if action == 'archive' else ''
        state.version += 1
        # Keep the version so an old browser cannot act on a recreated deterministic case ID.
        session.add(state)
        session.commit()
        return {'case_id': case_id, 'version': state.version, 'deleted_at': state.deleted_at}


def _purge(session, case_id):
    from ..causal.models import CausalAgentLink, CausalAgentQuery
    from ..desk.models import WatchReview
    from ..desk.service import enqueue_graph
    from ..extraction.models import PointReview, SurveyPacket
    from ..workbench.models import ContentBinding

    run_ids = select(m.ResearchRun.run_id).where(m.ResearchRun.case_id == case_id)
    for model in (m.ResearchSubmission, m.ResearchEnvironment, m.ResearchToolCall, CausalAgentQuery):
        session.exec(delete(model).where(model.run_id.in_(run_ids)))
    tickets = session.exec(select(WatchReview.key, WatchReview.watch).where(WatchReview.case_key == case_id)).all()
    if tickets:
        session.exec(delete(PointReview).where(PointReview.ticket.in_([key for key, _ in tickets])))
        session.exec(delete(WatchReview).where(WatchReview.case_key == case_id))
        for watch in {watch for _, watch in tickets}:
            enqueue_graph(session, 'watch/' + watch)
    session.exec(delete(CausalAgentLink).where(CausalAgentLink.research_case_id == case_id))
    session.exec(delete(ContentBinding).where(ContentBinding.kind == 'case', ContentBinding.ref == case_id))
    for model in (TopicHandoff, SurveyPacket, m.ShortScriptBrief, m.ResearchActivity, m.ResearchQuestion,
                  m.ResearchClaim, m.ResearchSource, m.ResearchReport, m.ResearchRun, m.ResearchCase):
        session.exec(delete(model).where(model.case_id == case_id))
