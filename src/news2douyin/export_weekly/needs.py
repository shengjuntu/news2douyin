"""Bridge weekly watches to the persistent, shared trade requirements."""
from hashlib import sha256

from . import trade
from .models import ExportNeedRegistration
from ..selection.source_content import source_url
from ..trade_needs import service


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
    if session.get(ExportNeedRegistration, watch.key) is None:
        session.add(ExportNeedRegistration(watch=watch.key))
