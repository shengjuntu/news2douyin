"""Durable links between a shared trade evidence snapshot and a research case."""
from sqlmodel import Field, SQLModel

from ..storage.models import utc_now_iso


class TradeMatterResearchHandoff(SQLModel, table=True):
    case_id: str = Field(primary_key=True, max_length=40)
    matter_id: str = Field(index=True, max_length=120)
    snapshot_id: str = Field(max_length=64)
    created_at: str = Field(default_factory=utc_now_iso)
