"""Daily publication metadata is separate from the compact rendered snapshot."""
from sqlalchemy import Index
from sqlmodel import Field, SQLModel


class SemanticMapDay(SQLModel, table=True):
    __table_args__ = (Index('ix_semantic_map_due', 'state', 'due_at', 'priority', 'day'),)
    day: str = Field(primary_key=True)
    state: str = 'queued'
    revision: int = 0
    priority: int = 10
    due_at: float = 0
    lease: str = ''
    lease_until: float = 0
    rerun: bool = False
    attempts: int = 0
    error: str = ''
    generated_at: str = ''
    cutoff_at: str = ''
    profile: str = ''
    layout_version: str = ''
    stable_basis: bool = False
    bootstrap_complete: bool = False
    next_refresh_at: float = 0
    coverage_json: str = '{}'
    background_json: str = '{}'


class SemanticMapSnapshot(SQLModel, table=True):
    day: str = Field(primary_key=True)
    layout_json: str


class SemanticMapInput(SQLModel, table=True):
    """Track the exact seven per-day input revisions that produced a snapshot."""
    day: str = Field(primary_key=True)
    source_day: str = Field(primary_key=True, index=True)
    revision: int


class SemanticMapBasis(SQLModel, table=True):
    profile: str = Field(primary_key=True)
    version: str = Field(primary_key=True)
    basis_json: str


class SemanticMapCalendar(SQLModel, table=True):
    key: str = Field(primary_key=True)
    last_day: str
