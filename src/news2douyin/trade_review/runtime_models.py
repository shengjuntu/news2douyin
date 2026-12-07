"""Durable scheduling checkpoints for read-only TradeView refreshes."""
from sqlalchemy import Index
from sqlmodel import Field, SQLModel


class TradeReviewPoll(SQLModel, table=True):
    __table_args__ = (Index('ix_trade_review_poll_due', 'due_at', 'need_id'),)

    need_id: str = Field(primary_key=True, foreign_key='tradedataneed.key', max_length=64)
    need_revision: str
    checked_at: str
    due_at: float
    failures: int = 0
    error: str = ''


class TradeReviewPeer(SQLModel, table=True):
    key: str = Field(primary_key=True, max_length=20)
    cooldown_until: float = 0
    failures: int = 0
    last_success: str = ''
    error: str = ''
