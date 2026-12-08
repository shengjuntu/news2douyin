"""Observations are immutable pointers to source versions. A delivery is a destination receipt."""
from sqlalchemy import BigInteger, Column, Index, Integer, UniqueConstraint
from sqlmodel import Field, SQLModel


def _sequence():
    return Column(BigInteger().with_variant(Integer(), 'sqlite'), primary_key=True, autoincrement=True)


class FlowMaterialHead(SQLModel, table=True):
    """Last source state for feeds which provide snapshots instead of revision IDs."""
    key: str = Field(primary_key=True, max_length=64)
    source_cursor: str
    material: str
    version: str


class FlowObservation(SQLModel, table=True):
    __table_args__ = (
        Index('ix_flow_observation_received', 'recorded_at', 'id'),
        Index('ix_flow_observation_source_time', 'source', 'recorded_at'),
        Index('ix_flow_observation_subject', 'subject_id', 'source'),
    )
    id: int | None = Field(default=None, sa_column=_sequence())
    identity: str = Field(unique=True, max_length=64)
    kind: str
    source: str
    subject_id: str
    version: str
    evidence_ref: str
    publisher: str = ''
    title: str
    url: str = ''
    observed_at: str
    published_at: str = ''
    recorded_at: str
    mode: str = 'live'
    attributes_json: str = '{}'
    # Batch and material counts are different units. NULL means not measured.
    record_count: int | None = Field(default=None, sa_column=Column(BigInteger))
    valid_count: int | None = Field(default=None, sa_column=Column(BigInteger))


class FlowSubscription(SQLModel, table=True):
    key: str = Field(primary_key=True)
    label: str
    target: str
    enabled: bool = True
    rule_json: str
    updated_at: str


class FlowDelivery(SQLModel, table=True):
    __table_args__ = (
        UniqueConstraint('target', 'obs_id', name='uq_flow_delivery_target_obs'),
        Index('ix_flow_delivery_for_worker', 'target', 'state', 'id'),
        Index('ix_flow_delivery_routed', 'routed_at', 'id'),
        Index('ix_flow_delivery_observation', 'obs_id'),
    )
    id: int | None = Field(default=None, sa_column=_sequence())
    obs_id: int = Field(foreign_key='flowobservation.id')
    subscription_key: str = Field(foreign_key='flowsubscription.key')
    target: str
    reason: str
    state: str = 'pending'
    detail: str = ''
    routed_at: str
    received_at: str = ''
