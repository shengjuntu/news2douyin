"""Focus associations and immutable packets selected for research."""
from sqlalchemy import Index
from sqlmodel import Field, SQLModel


class TradeMatterFocus(SQLModel, table=True):
    __table_args__ = (Index('ix_trade_matter_focus_watch', 'focus_id', 'active', 'matter_id'),)

    matter_id: str = Field(primary_key=True, foreign_key='traderesearchmatter.key', max_length=120)
    focus_id: str = Field(primary_key=True, foreign_key='watch.key', max_length=120)
    active: bool = True
    linked_at: str
    updated_at: str


class TradeReviewPacket(SQLModel, table=True):
    snapshot_id: str = Field(primary_key=True, max_length=64)
    matter_id: str = Field(index=True, foreign_key='traderesearchmatter.key', max_length=120)
    as_of: str
    payload: str


class TradeMatterHeader(SQLModel, table=True):
    matter_id: str = Field(primary_key=True, foreign_key='traderesearchmatter.key', max_length=120)
    known_at: str = Field(primary_key=True)
    title: str
    source_url: str
    note: str
