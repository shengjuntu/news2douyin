"""Read-only authenticated demand feed for the TradeView collector."""

from fastapi import Depends, Query, Response

from ..server.interop import require_news_key
from ..storage.db import session_scope
from .service import read_changes


FEED_PATH = '/api/v1/interop/trade-needs'


def register(app, engine):
    @app.get(FEED_PATH, dependencies=[Depends(require_news_key)])
    def trade_needs(response: Response, after: int = Query(0, ge=0, le=2**63 - 1),
                    limit: int = Query(100, ge=1, le=200)):
        with session_scope(engine) as session:
            data = read_changes(session, after, limit)
        response.headers['Cache-Control'] = 'no-store'
        return data
