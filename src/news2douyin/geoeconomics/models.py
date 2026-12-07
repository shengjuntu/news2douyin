"""Observed documents, grounded actions, and dated trade observations."""
from sqlalchemy import Index
from sqlmodel import Field, SQLModel


class PolicyScan(SQLModel, table=True):
    day: str = Field(primary_key=True)
    state: str = 'pending'
    checked: str = ''
    error: str = ''
    counts: str = '{}'


class PolicyDocument(SQLModel, table=True):
    __table_args__ = (Index('ix_policy_queue', 'state', 'retry_at', 'day'),)
    key: str = Field(primary_key=True)
    day: str
    observed: str
    published: str = ''
    title: str
    excerpt: str
    url: str
    provider: str
    state: str = 'pending'
    retry_at: float = 0
    attempts: int = 0


class PolicyAction(SQLModel, table=True):
    __table_args__ = (Index('ix_policy_pair', 'actor', 'target', 'day'),
                      Index('ix_policy_matter', 'matter', 'day'))
    key: str = Field(primary_key=True)
    document: str = Field(foreign_key='policydocument.key', index=True)
    matter: str
    actor: str
    target: str
    agency: str
    issue: str
    stage: str
    quote: str
    day: str = Field(index=True)
    action_day: str
    official: bool
    method: str


class TradeExposure(SQLModel, table=True):
    key: str = Field(primary_key=True)
    matter: str = Field(index=True)
    buyer: str
    supplier: str
    hs: str
    revision: str
    period: str
    observed: str
    share: float
    total_usd: float
    supplier_usd: float


class TradeExposureEvidence(SQLModel, table=True):
    """Archive new source references without rewriting historical observations."""

    exposure: str = Field(primary_key=True, foreign_key='tradeexposure.key')
    payload: str
