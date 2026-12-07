"""Versioned discovery results, review history and replay checkpoints."""
from sqlalchemy import BigInteger, Index
from sqlmodel import Field, SQLModel


class TradeDiscoveryCursor(SQLModel, table=True):
    key: str = Field(primary_key=True, max_length=64)
    config_key: str = Field(index=True, max_length=64)
    engine: str = Field(max_length=12)
    seq: int = Field(default=0, sa_type=BigInteger)
    updated_at: str = ''


class TradeDiscoveryAssessment(SQLModel, table=True):
    __table_args__ = (Index('ix_trade_discovery_eval_input', 'config_key', 'input_seq', 'engine'),)
    key: str = Field(primary_key=True, max_length=64)
    config_key: str = Field(max_length=64)
    input_seq: int = Field(sa_type=BigInteger)
    engine: str = Field(max_length=12)
    model_version: str = Field(max_length=80)
    candidates_json: str = '[]'
    candidate_count: int = 0
    assessed_at: str


class TradeDiscoveryCandidate(SQLModel, table=True):
    __table_args__ = (Index('ix_trade_discovery_state_key', 'state', 'input_seq', 'key'),
                      Index('ix_trade_discovery_view', 'config_key', 'engine', 'state', 'input_seq', 'key'))
    key: str = Field(primary_key=True, max_length=64)
    config_key: str = Field(max_length=64)
    input_seq: int = Field(sa_type=BigInteger)
    engine: str = Field(max_length=12)
    mechanism: str = Field(max_length=80)
    model_version: str = Field(max_length=80)
    config_revision: str = Field(max_length=80)
    config_json: str
    matter_id: str = Field(index=True, max_length=120)
    proposal_json: str
    state: str = 'candidate'
    revision: int = 1
    created_at: str
    updated_at: str


class TradeDiscoveryDecision(SQLModel, table=True):
    candidate_id: str = Field(primary_key=True, foreign_key='tradediscoverycandidate.key', max_length=64)
    revision: int = Field(primary_key=True)
    decision: str = Field(max_length=12)
    note: str
    at: str


class TradeDiscoveryReplay(SQLModel, table=True):
    __table_args__ = (Index('ix_trade_discovery_replay_due', 'config_key', 'state', 'created_at'),)
    key: str = Field(primary_key=True, max_length=64)
    config_key: str = Field(max_length=64)
    start_day: str
    end_day: str
    state: str = 'queued'
    source_index: int = 0
    source_cursor: str = ''
    input_seq: int = Field(default=0, sa_type=BigInteger)
    input_until: int = Field(default=0, sa_type=BigInteger)
    processed: int = 0
    assessed: int = 0
    error: str = ''
    created_at: str
    updated_at: str
