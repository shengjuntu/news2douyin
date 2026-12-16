"""Append-only Wiki revisions and one durable change per proposed page."""
from sqlalchemy import Column, Integer, String, Table, Text, Index
from sqlmodel import SQLModel

revision = Table(
    'wiki_revision', SQLModel.metadata,
    Column('id', Integer, primary_key=True),
    Column('path', String(640), nullable=False),
    Column('digest', String(64), nullable=False),
    Column('body', Text, nullable=False),
    Column('details', Text, nullable=False),
    Column('created', String(40), nullable=False),
    Column('actor', String(40), nullable=False),
    Column('job', String(32), nullable=False),
    Column('note', Text, nullable=False),
    Index('ix_wiki_revision_path_id', 'path', 'id'),
)

change = Table(
    'wiki_change', SQLModel.metadata,
    Column('key', String(64), primary_key=True),
    Column('job', String(32), nullable=False, index=True),
    Column('path', String(640), nullable=False),
    Column('base', String(64), nullable=False),
    Column('draft', Text, nullable=False),
    Column('details', Text, nullable=False),
    Column('reason', Text, nullable=False),
    Column('created', String(40), nullable=False),
    Column('state', String(20), nullable=False, index=True),
    Column('decided', String(40), nullable=False, default=''),
    Column('note', Text, nullable=False, default=''),
    Column('prior_id', Integer, nullable=True),
    Column('result_id', Integer, nullable=True),
)

# A receipt and all associated review entries are committed in the same SQL transaction.
submission = Table(
    'wiki_mcp_submission', SQLModel.metadata,
    Column('request_hash', String(64), primary_key=True),
    Column('payload_hash', String(64), nullable=False),
    Column('job', String(32), nullable=False, unique=True),
    Column('report', Text, nullable=False),
    Column('created', String(40), nullable=False),
)
