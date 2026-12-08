"""Immutable policy snapshots and durable crawl control."""
from sqlalchemy import Index
from sqlmodel import Field, SQLModel


class PolicySourceSchedule(SQLModel, table=True):
    source_key: str = Field(primary_key=True, max_length=40)
    enabled: bool
    interval_minutes: int


class PolicySourceRun(SQLModel, table=True):
    source_key: str = Field(primary_key=True, max_length=40)
    checked_at: str = ''
    last_success: str = ''
    error: str = ''
    found: int = 0


class PolicySourceJob(SQLModel, table=True):
    __table_args__ = (Index('ix_policy_source_job_due', 'state','retry_at','priority','created_at'),)
    key: str = Field(primary_key=True, max_length=64)
    source_key: str = Field(index=True, max_length=40)
    kind: str = Field(max_length=20)
    url: str
    document_id: str = Field(default='', index=True, max_length=64)
    creation_title: str = ''
    state: str = 'queued'
    retry_at: float = 0
    attempts: int = 0
    priority: int = 3
    created_at: str = ''
    updated_at: str = ''
    error: str = ''


class PolicySourceDocument(SQLModel, table=True):
    __table_args__ = (Index('ix_policy_source_doc_notices', 'kind','updated_at','key'),)
    key: str = Field(primary_key=True, max_length=64)
    source_key: str = Field(index=True, max_length=40)
    kind: str = Field(max_length=20)
    url: str
    title: str = ''
    notice_id: str = Field(index=True, max_length=64)
    parent_version_id: str = Field(default='', index=True, max_length=64)
    latest_version_id: str = Field(default='', max_length=64)
    updated_at: str = ''
    state: str = 'queued'
    error: str = ''


class PolicySourceVersion(SQLModel, table=True):
    __table_args__ = (Index('ix_policy_source_version_doc', 'document_id','revision'),)
    key: str = Field(primary_key=True, max_length=64)
    document_id: str = Field(foreign_key='policysourcedocument.key', max_length=64)
    revision: int
    semantic_hash: str = Field(max_length=64)
    sha256: str = Field(max_length=64)
    url: str
    title: str
    body: str
    mime: str
    filename: str
    size_bytes: int
    published_at: str = ''
    issued_on: str = ''
    effective_on: str = ''
    notice_number: str = ''
    fetched_at: str
    origin: str
    extraction_error: str = ''
    policy_document_key: str = Field(default='', index=True, max_length=40)
