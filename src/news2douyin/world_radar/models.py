"""Derived storyline index. Raw reports and their versions remain in their source stores."""
from sqlalchemy import Index
from sqlmodel import Field, SQLModel


class WorldStory(SQLModel, table=True):
    id: str = Field(primary_key=True)
    anchor_json: str


class WorldProgress(SQLModel, table=True):
    __table_args__ = (
        Index("ix_worldprogress_day_story", "day", "story_id"),
        Index("ix_worldprogress_country_day_story", "country", "day", "story_id"),
        Index("ix_worldprogress_story_order", "story_id", "day", "observed_at", "key"),
    )
    key: str = Field(primary_key=True)
    story_id: str = Field(foreign_key="worldstory.id")
    action_id: str = Field(index=True)
    event_key: str = Field(default="", index=True)
    day: str
    observed_at: str
    country: str
    card_json: str
    fingerprint: str


class WorldProgressCategory(SQLModel, table=True):
    __table_args__ = (Index("ix_worldprogresscategory_category_key", "category", "progress_key"),)
    progress_key: str = Field(primary_key=True, foreign_key="worldprogress.key")
    category: str = Field(primary_key=True)


class WorldStorySource(SQLModel, table=True):
    progress_key: str = Field(primary_key=True, foreign_key="worldprogress.key")
    reference_id: str = Field(primary_key=True)
    document_id: str
    ordinal: int
    url: str
    path: str
    title: str
    excerpt: str


class WorldBriefEdition(SQLModel, table=True):
    """An immutable daily world briefing, independent of the daily shortlist."""
    day: str = Field(primary_key=True)
    revision: int = Field(primary_key=True)
    started_at: str
    published_at: str
    payload_json: str


class WorldBriefJob(SQLModel, table=True):
    __table_args__ = (Index('ix_worldbriefjob_queue', 'state', 'due_at'),)
    day: str = Field(primary_key=True)
    state: str = 'queued'
    automatic: bool = False
    auto_requested: bool = False
    use_model: bool = False
    due_at: float
    lease_until: float = 0
    lease: str = ''
    attempts: int = 0
    published_revision: int = 0
    error: str = ''
