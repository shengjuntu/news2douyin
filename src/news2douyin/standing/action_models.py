"""Durable host receipts and local research bindings for standing missions."""
from sqlalchemy import Index
from sqlmodel import Field, SQLModel

from ..storage.models import utc_now_iso


class StandingAction(SQLModel, table=True):
    __table_args__ = (
        Index('ix_standingaction_pending', 'mission_key', 'epoch', 'state', 'created_at'),
        Index('ix_standingaction_weekly', 'kind', 'state', 'updated_at'),
        Index('ix_standingaction_checked', 'mission_key', 'evidence_ref', 'checked_at'),
    )
    key: str = Field(primary_key=True, max_length=64)
    mission_key: str = Field(max_length=160)
    epoch: int
    action_id: str = Field(max_length=200)
    kind: str
    state: str = 'pending'
    action_json: str = '{}'
    previous_judgment: str = ''
    case_id: str = ''
    run_id: str = ''
    report_id: str = ''
    result_json: str = ''
    evidence_ref: str = ''
    checked_at: str = ''
    checked_document_json: str = ''
    lease_id: str = ''
    lease_until: float = 0
    last_error: str = ''
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)


class StandingHostView(SQLModel, table=True):
    mission_key: str = Field(primary_key=True, max_length=160)
    epoch: int
    seed_epoch: int = 1
    host_updated_at: str = ''
    decision: str = ''
    decision_at: str = ''
    action_id: str = ''
    judgment: str = ''
    judgment_at: str = ''
    latest_report_action: str = ''
    check_json: str = '{}'
    next_due_at: str = ''
    retry_at: str = ''
    last_error: str = ''
