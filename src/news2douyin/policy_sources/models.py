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


class PolicySnapshot(SQLModel, table=True):
    """One validated CSL state, including the original bytes in the shared archive."""
    revision: int = Field(primary_key=True)
    sha256: str = Field(max_length=64)
    size_bytes: int
    row_count: int
    list_count: int
    fetched_at: str
    additions: int = 0
    removals: int = 0
    modifications: int = 0


class PolicyInitialNotice(SQLModel, table=True):
    """Keep the first catalogue membership across delay and worker restart."""
    document_id: str = Field(primary_key=True, max_length=64)


class PolicySignal(SQLModel, table=True):
    __table_args__ = (
        Index('ix_policy_signal_when', 'observed_at', 'key'),
        Index('ix_policy_signal_source', 'source', 'observed_at', 'key'),
    )
    key: str = Field(primary_key=True, max_length=64)
    source: str = Field(max_length=40)
    action: str = Field(index=True, max_length=24)
    topic: str = Field(index=True, max_length=24)
    title: str
    observed_at: str
    published: str = ''
    effective: str = ''
    url: str
    current_ref: str
    previous_ref: str = ''
    list_name: str = ''
    record_id: str = ''
    details: str = '{}'
