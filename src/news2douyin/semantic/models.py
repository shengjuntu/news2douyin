"""A single current representation per deduplicated action and map invalidation counters."""
from sqlalchemy import Index
from sqlmodel import Field, SQLModel


class ActionVector(SQLModel, table=True):
    __table_args__ = (
        Index('ix_actionvector_day_status', 'first_day', 'state', 'profile'),
        Index('ix_actionvector_earlier', 'profile', 'state', 'occurred_on'),
        Index('ix_actionvector_jobs', 'state', 'available_at', 'action_id'),
    )
    action_id: str = Field(primary_key=True)
    progress_key: str = ''
    story_id: str = ''
    title: str = ''
    country: str = ''
    category: str = ''
    first_day: str
    occurred_on: str = ''
    document: str = ''
    input_hash: str = ''
    state: str = 'pending'
    profile: str = ''
    embedding: bytes = b''
    lease: str = ''
    attempts: int = 0
    available_at: float = 0
    error: str = ''
    changed_at: str = ''


class SemanticDayChange(SQLModel, table=True):
    day: str = Field(primary_key=True)
    revision: int = 0


class ActionVectorControl(SQLModel, table=True):
    key: str = Field(primary_key=True)
    value: str = ''
    scanned: int = 0
    done: bool = False


class SemanticOfficialReceipt(SQLModel, table=True):
    """Retain earlier local receipt days only when an official row crosses dates."""
    event_id: str = Field(primary_key=True)
    first_day: str
