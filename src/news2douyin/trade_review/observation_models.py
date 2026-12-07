"""Immutable, shared statistical vintages for registered research needs."""
from sqlalchemy import Index
from sqlmodel import Field, SQLModel


class TradeObservationVersion(SQLModel, table=True):
    __table_args__ = (Index('ix_trade_observation_observed', 'observed_at', 'need_id'),)

    need_id: str = Field(primary_key=True, foreign_key='tradedataneed.key', max_length=64)
    version: int = Field(primary_key=True)
    observed_at: str
    fingerprint: str = Field(max_length=64)
    payload: str
