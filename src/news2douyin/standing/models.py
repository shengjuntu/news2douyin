"""Incremental, application-owned focus delivery receipts."""
from sqlalchemy import Index
from sqlmodel import Field, SQLModel

from ..storage.models import utc_now_iso


class StandingMission(SQLModel, table=True):
    __table_args__ = (
        Index('ix_standingmission_config', 'remote_status', 'next_try', 'updated_at', 'key'),
    )
    key: str = Field(primary_key=True)  # The focus owns one stable remote Bot key.
    question: str
    source: str
    condition: str
    due_at: str
    enabled: bool = True
    include_in_export_weekly: bool = False
    epoch: int = 1
    article_watermark: int = 0
    link_watermark: int = 0
    seed_epoch: int = 1
    registered_seed_epoch: int = 0
    last_observed_at: str = ''
    remote_status: str = 'pending'
    last_error: str = ''
    attempts: int = 0
    next_try: float = 0
    delivered_at: str = ''
    last_event_id: str = ''
    last_event_title: str = ''
    updated_at: str = Field(default_factory=utc_now_iso)

    @property
    def revision(self):
        return self.epoch


class StandingObservation(SQLModel, table=True):
    __table_args__ = (
        Index('ix_standingobservation_delivery', 'mission_key', 'epoch', 'status', 'observed_at', 'id'),
    )
    id: str = Field(primary_key=True)
    mission_key: str
    epoch: int
    event_key: str
    fingerprint: str
    title: str
    summary: str
    ref: str
    sources_json: str
    observed_at: str = Field(default_factory=utc_now_iso)
    status: str = 'pending'
    delivered_at: str = ''
