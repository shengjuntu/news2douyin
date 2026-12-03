"""Editorial claims survive rebuilds and retain the evidence used at review time."""
from sqlalchemy import Index
from sqlmodel import Field, SQLModel

from ..storage.models import utc_now_iso


class WorldProgressRelation(SQLModel, table=True):
    __table_args__ = tuple(Index(f'ix_worldrelation_{col}_updated', col, 'updated_at', 'id')
                           for col in ('from_key', 'to_key', 'from_action', 'to_action'))
    id: str = Field(primary_key=True)
    from_key: str
    to_key: str
    from_action: str
    to_action: str
    from_semantic: str
    to_semantic: str
    from_title: str
    to_title: str
    from_day: str
    to_day: str
    kind: str
    mechanism: str
    alternative: str = ''
    origin: str
    origin_ref: str = ''
    origin_url: str = ''
    origin_quote: str = ''
    state: str = 'candidate'
    article_key: str = ''
    revision: int = 0
    content_hash: str = ''
    source_url: str = ''
    source_title: str = ''
    quote: str = ''
    reviewed_at: str = ''
    revoked_at: str = ''
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)
