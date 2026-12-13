"""Monitoring state is independent of the retained evidence in each story."""

from sqlalchemy import Index
from sqlmodel import Field, SQLModel


class TariffWatch(SQLModel, table=True):
    __table_args__ = (Index("ix_tariff_queue", "enabled", "due"),)
    key: str = Field(primary_key=True, max_length=20)
    reporter: str
    partner: str
    hs: str
    product: str
    enabled: bool = True
    local: bool = False
    interval: int = 360
    threshold: float = 0
    revision: int = 1
    due: float = 0
    running: bool = False
    force: bool = False
    checked: str = ""
    last_success: str = ""
    status: str = ""
    error: str = ""
    state: str = "{}"


class TariffIdea(SQLModel, table=True):
    __table_args__ = (
        Index("ix_tariff_idea_inbox", "status", "found"),
        Index("ix_tariff_idea_watch", "watch", "found"),
    )
    key: str = Field(primary_key=True, max_length=64)
    watch: str = Field(foreign_key="tariffwatch.key", max_length=20)
    found: str
    status: str
    kind: str
    product: str
    day: str
    story: str
    evidence: str
    context: str = "{}"
    matter: str = ""
    enrich_due: float = Field(default=0, index=True)
    attempts: int = 0
    slot: str = Field(default="", max_length=64, index=True)
    superseded_by: str = ""


class MarketReview(SQLModel, table=True):
    """Editorial decisions stay local even if the provider refreshes its index."""

    key: str = Field(primary_key=True, max_length=64)
    matter: str = ""
    evidence: str = ""
    decided: str
