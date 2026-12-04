from sqlalchemy import Index
from sqlmodel import Field, SQLModel


class FinanceDocument(SQLModel, table=True):
    """Immutable metadata revision observed on an institutional source page."""

    __table_args__ = (Index('ix_finance_document_feed_day', 'feed', 'edition_day'),)
    key: str = Field(primary_key=True, max_length=64)
    identity: str = Field(index=True, max_length=64)
    feed: str
    title: str
    url: str
    published: str = ''
    edition_label: str = ''
    observed_at: str
    edition_day: str
    revision: int


class FinanceFeed(SQLModel, table=True):
    key: str = Field(primary_key=True, max_length=40)
    checked: str = ''
    last_success: str = ''
    error: str = ''
    found: int = 0


class FinanceEvidence(SQLModel, table=True):
    """Source snapshot retained for links from published editions and research."""

    key: str = Field(primary_key=True, max_length=80)
    payload: str


class FinanceEdition(SQLModel, table=True):
    day: str = Field(primary_key=True, max_length=10)
    state: str = Field(default='pending', index=True)
    requested: str = ''
    attempted: str = ''
    published: str = ''
    final: bool = False
    revision: int = 0
    error: str = ''
    payload: str = '{}'
