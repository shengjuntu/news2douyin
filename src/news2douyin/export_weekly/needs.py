"""Bridge weekly watches to the persistent, shared trade requirements."""
from hashlib import sha256

from sqlalchemy import literal
from sqlmodel import Session, select

from . import trade
from .models import ExportNeedRegistration, ExportWatch, ExportWatchSource
from ..selection.source_content import source_url
from ..storage.articles import lock_news
from ..trade_needs import service
from ..trade_needs.models import TradeSubscription


def weekly_owner(watch_key):
    return 'weekly:' + watch_key


def weekly_matter(watch):
    return 'weekly:' + sha256((watch.matter or watch.key).encode()).hexdigest()


def sync(session, watch, selection):
    owner = weekly_owner(watch.key)
    matter_key = weekly_matter(watch)
    if not watch.active:
        service.replace_subscriptions(session, owner, None, ())
        return

    queries = trade.need_queries(watch, selection)
    if queries:
        origin = source_url(watch.source)
        if len(origin) > 2048 or '\\' in origin:
            origin = ''
        title = watch.title[:240].strip() or '周报贸易观察'
        service.save_matter(session, matter_key, title, source_url=origin, note=watch.mechanism[:1600])
        service.replace_subscriptions(session, owner, matter_key, queries)
    else:
        service.replace_subscriptions(session, owner, None, ())
    if session.get(ExportNeedRegistration, watch.key) is None:
        session.add(ExportNeedRegistration(watch=watch.key))


def reconcile_customs_scopes(engine):
    """Withdraw previously registered needs of a mismatched watch, retaining other subscribers."""
    with Session(engine) as session:
        subscribed = select(TradeSubscription.owner).where(TradeSubscription.active.is_(True))
        active = select(ExportWatch, ExportWatchSource).join(
            ExportWatchSource, ExportWatchSource.watch == ExportWatch.key).where(
                (literal('weekly:') + ExportWatch.key).in_(subscribed))
        keys = [watch.key for watch, source in session.exec(active) if trade.scope_error(watch, source)]
    for key in keys:
        with Session(engine) as session:
            lock_news(session, 'export-watch/' + key)
            watch = session.get(ExportWatch, key)
            source = session.get(ExportWatchSource, key)
            if watch and trade.scope_error(watch, source):
                service.replace_subscriptions(session, weekly_owner(key), None, ())
                session.commit()
