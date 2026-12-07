"""Registry rows, independent research matters, and the append-only feed."""

from sqlalchemy import BigInteger, Column, Index, Integer, text
from sqlmodel import Field, SQLModel


class TradeResearchMatter(SQLModel, table=True):
    key: str = Field(primary_key=True, max_length=120)
    title: str = Field(max_length=240)
    source_url: str = Field(default='', max_length=2048)
    note: str = Field(default='', max_length=1600)
    created_at: str
    updated_at: str


class TradeDataNeed(SQLModel, table=True):
    key: str = Field(primary_key=True, max_length=64)
    query: str
    active: bool = False
    created_at: str
    updated_at: str


class TradeSubscription(SQLModel, table=True):
    __table_args__ = (Index('ix_trade_subscription_need_active', 'need_id', 'active'),
                      Index('ix_trade_subscription_matter_active', 'matter_id', 'active'))
    owner: str = Field(primary_key=True, max_length=120)
    need_id: str = Field(primary_key=True, foreign_key='tradedataneed.key', max_length=64)
    matter_id: str = Field(foreign_key='traderesearchmatter.key', max_length=120)
    active: bool = True
    created_at: str
    updated_at: str


class TradeSubscriptionPeriod(SQLModel, table=True):
    """A matter's right to use a shared observation, retained after withdrawal."""
    __table_args__ = (
        Index('ix_trade_period_owner_open', 'owner', 'need_id', unique=True,
              sqlite_where=text('ended_at IS NULL'), postgresql_where=text('ended_at IS NULL')),
        Index('ix_trade_period_matter_need', 'matter_id', 'need_id', 'started_at'),
        Index('ix_trade_period_need_start', 'need_id', 'started_at'),
        Index('ix_trade_period_start', 'started_at'),
    )
    id: int | None = Field(default=None, primary_key=True)
    owner: str = Field(max_length=120)
    need_id: str = Field(foreign_key='tradedataneed.key', max_length=64)
    matter_id: str = Field(foreign_key='traderesearchmatter.key', max_length=120)
    started_at: str
    ended_at: str | None = None


class TradeNeedChange(SQLModel, table=True):
    seq: int | None = Field(default=None, sa_column=Column(
        BigInteger().with_variant(Integer(), 'sqlite'), primary_key=True, autoincrement=True))
    need_id: str = Field(foreign_key='tradedataneed.key', max_length=64)
    active: bool
    query: str
    created_at: str


class TradeNeedStream(SQLModel, table=True):
    name: str = Field(primary_key=True, max_length=20)
    stream_id: str = Field(max_length=32)
