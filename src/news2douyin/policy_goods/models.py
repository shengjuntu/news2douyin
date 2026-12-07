"""Stable goods proposals and an append-only record of their reviews."""
from sqlalchemy import Index
from sqlmodel import Field, SQLModel


class PolicyGoodsRelation(SQLModel, table=True):
    __table_args__ = (
        Index('ix_policy_goods_notice', 'notice_id', 'updated_at', 'id'),
        Index('ix_policy_goods_source', 'source_version_id', 'id'),
    )
    id: str = Field(primary_key=True, max_length=64)
    notice_id: str = Field(max_length=96)
    source_version_id: str = Field(max_length=96)
    source_title: str
    source_url: str
    source_kind: str
    source_sha256: str
    relation_type: str
    excerpt: str
    excerpt_start: int
    excerpt_end: int
    context_excerpt: str = ''
    context_start: int = 0
    context_end: int = 0
    source_page: int | None = None
    concept: str
    proposed_code: str = ''
    candidate_basis: str
    status: str = 'candidate'
    revision: int = 1
    reviewed_taxonomy: str = ''
    reviewed_code: str = ''
    catalogue_url: str = ''
    catalogue_sha256: str = ''
    verification_state: str = ''
    replacement_id: str = ''
    created_at: str
    updated_at: str

    @property
    def catalog_url(self):
        return self.catalogue_url


class PolicyGoodsReview(SQLModel, table=True):
    relation_id: str = Field(primary_key=True, foreign_key='policygoodsrelation.id', max_length=64)
    revision: int = Field(primary_key=True)
    decision: str
    status: str
    note: str
    taxonomy: str = ''
    code: str = ''
    catalogue_url: str = ''
    catalogue_sha256: str = ''
    verification_state: str = ''
    replacement_id: str = ''
    reviewed_at: str
