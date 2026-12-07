"""Durable, append-only discovery input log."""
from sqlalchemy import BigInteger, Column, Index, Integer
from sqlmodel import Field, SQLModel


class DiscoveryInput(SQLModel, table=True):
    __table_args__ = (Index('ix_discovery_input_observed_seq', 'observed_at', 'seq'),)

    seq: int | None = Field(default=None, sa_column=Column(
        BigInteger().with_variant(Integer(), 'sqlite'), primary_key=True, autoincrement=True))
    identity: str = Field(unique=True, max_length=64)
    observed_at: str
    payload: str
