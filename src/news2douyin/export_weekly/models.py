"""Weekly editions, durable work, and the data vintages behind them."""
from sqlalchemy import Index
from sqlmodel import Field, SQLModel


class ExportWeekJob(SQLModel, table=True):
    week: str = Field(primary_key=True)
    automatic: bool = False
    state: str = 'queued'
    due: float = 0
    attempts: int = 0
    error: str = ''


class ExportWeekEdition(SQLModel, table=True):
    week: str = Field(primary_key=True)
    revision: int = Field(primary_key=True)
    published: str
    reviewed: str = ''
    payload: str


class ExportWatch(SQLModel, table=True):
    __table_args__ = (Index('ix_exportwatch_due', 'active', 'due'),)
    key: str = Field(primary_key=True)
    matter: str = Field(index=True)
    title: str
    source: str
    market: str
    hs: str
    classification: str
    effective: str
    mechanism: str
    created: str
    active: bool = True
    stopped: str = ''
    due: float = 0
    checked: str = ''
    status: str = '待查询'
    failures: int = 0


class ExportWatchSource(SQLModel, table=True):
    """Persist the selected amount series alongside the existing watch identity."""
    watch: str = Field(primary_key=True, foreign_key='exportwatch.key')
    source: str
    currency: str
    partner_code: str
    share_hs: str = ''
    share_classification: str = ''
    share_basis: str = ''


class ExportNeedRegistration(SQLModel, table=True):
    """Mark a weekly watch as considered by the repeatable subscription backfill."""
    watch: str = Field(primary_key=True, foreign_key='exportwatch.key')


class ExportReading(SQLModel, table=True):
    __table_args__ = (Index('ix_exportreading_observed', 'observed', 'watch'),)
    watch: str = Field(primary_key=True, foreign_key='exportwatch.key')
    version: int = Field(primary_key=True)
    observed: str
    payload: str
