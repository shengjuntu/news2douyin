"""Resumable positions in the two SQL source indexes."""
from sqlmodel import Field, SQLModel


class WorldIndexCursor(SQLModel, table=True):
    stream: str = Field(primary_key=True)
    # The history pass walks primary keys descending, independently from live observations.
    history_key: str = ''
    passes: int = 0
    scanned: int = 0
    indexed: int = 0
    completed_at: str = ''
    updated_at: str = ''
    live_time: str = ''
    live_key: str = ''
    live_scanned: int = 0
    live_indexed: int = 0
