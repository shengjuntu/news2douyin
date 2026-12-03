"""Durable action-vector generation. The embedding call runs outside database transactions."""
from datetime import date, datetime
import logging
from struct import pack
from threading import Event, Thread
from time import time
from uuid import uuid4

from sqlalchemy import update
from sqlmodel import Session, select

from ..digest.calendar import BEIJING
from ..event_embeddings.documents import profile
from ..event_embeddings.queue import enqueue_enabled
from ..event_embeddings.runtime import BATCH_SIZE, LEASE_SECONDS, RETRY_DELAYS, normalized, vector_client
from ..llm.client.embedding import EmbeddingError
from ..storage.articles import lock_news
from ..storage.models import utc_now_iso
from ..world_radar.models import WorldProgress
from .models import ActionVector, ActionVectorControl
from .vector_inputs import bump_days, refresh_actions


def source_coverage(session):
    cursor = session.get(ActionVectorControl, 'scan')
    return dict(bootstrap_complete=bool(cursor and cursor.done), scanned=cursor.scanned if cursor else 0)


def active_profile(session):
    row = session.get(ActionVectorControl, 'profile')
    return row.value if row else ''


def retry_day(session, day):
    day = date.fromisoformat(str(day)).isoformat()
    count = session.execute(update(ActionVector).where(ActionVector.first_day == day, ActionVector.state == 'failed')
                            .values(state='pending', attempts=0, available_at=0, error='', lease='')).rowcount
    if count:
        bump_days(session, [day])
    return count


def _bootstrap(engine):
    with Session(engine) as session:
        if source_coverage(session)['bootstrap_complete']:
            return False
        lock_news(session, 'semantic-action-inputs')
        row = session.get(ActionVectorControl, 'scan', populate_existing=True) or ActionVectorControl(key='scan')
        if row.done:
            return False
        records = session.exec(select(WorldProgress.key, WorldProgress.action_id).where(WorldProgress.key > row.value)
                               .order_by(WorldProgress.key).limit(128)).all()
        if records:
            keys, ids = zip(*records)
            refresh_actions(session, ids, keys)
            row.value = keys[-1]
            row.scanned += len(keys)
        row.done = len(records) < 128
        session.add(row)
        session.commit()
        return True


def _sync_profile(engine, current):
    # A fresh model revision requires one keyset sweep. Polls for ordinary
    # queued work never scan the ready vector table.
    with Session(engine) as session:
        change = session.get(ActionVectorControl, 'reprofile')
        if active_profile(session) == current and (not change or change.done):
            return False
        lock_news(session, 'semantic-profile')
        previous = active_profile(session)
        change = session.get(ActionVectorControl, 'reprofile')
        if previous != current:
            session.merge(ActionVectorControl(key='profile', value=current))
            change = session.merge(ActionVectorControl(key='reprofile', done=not previous))
        if not change or change.done:
            session.commit()
            return False
        rows = session.exec(select(ActionVector.action_id).where(ActionVector.action_id > change.value)
                            .order_by(ActionVector.action_id).limit(256)).all()
        if rows:
            updated = session.execute(update(ActionVector).where(ActionVector.action_id.in_(rows),
                ActionVector.state != 'missing', ActionVector.profile != current, ActionVector.profile != '')
                .values(state='pending', attempts=0, error='', embedding=b'', profile='', lease='', available_at=0,
                        changed_at=utc_now_iso()).returning(ActionVector.first_day)).scalars().all()
            bump_days(session, updated)
            change.value = rows[-1]
        change.done = len(rows) < 256
        session.commit()
        return True


def _claim(engine, current):
    now = time()
    due = [ActionVector.state.in_(['pending', 'running']), ActionVector.available_at <= now]
    with Session(engine) as session:
        if not session.exec(select(ActionVector.action_id).where(*due).limit(1)).first():
            return []
        if engine.dialect.name == 'sqlite':
            lock_news(session, 'semantic-claim')
        today = datetime.now(BEIJING).date().isoformat()
        candidates = (select(ActionVector).where(*due)
                      .order_by(ActionVector.available_at, ActionVector.action_id).with_for_update(skip_locked=True))
        # Reserve a quarter for history even during a permanent live backlog.
        # Unused historical slots immediately go to live; only unfilled live
        # slots are offered to a second historical batch.
        history = candidates.where(ActionVector.first_day != today)
        rows = list(session.exec(history.limit(max(BATCH_SIZE // 4, 1))))
        historical_ids = [row.action_id for row in rows]
        rows.extend(session.exec(candidates.where(ActionVector.first_day == today).limit(BATCH_SIZE - len(rows))))
        if len(rows) < BATCH_SIZE and historical_ids:
            rows.extend(session.exec(history.where(ActionVector.action_id.not_in(historical_ids))
                                     .limit(BATCH_SIZE - len(rows))))
        claims = []
        for row in rows:
            if row.profile != current:
                row.attempts = 0
            row.profile, row.state, row.available_at = current, 'running', now + LEASE_SECONDS
            row.lease = uuid4().hex
            claims.append((row.action_id, row.lease, row.document))
        session.commit()
        return claims


def _finish(engine, claims, vectors, error):
    now = time()
    with Session(engine) as session:
        if engine.dialect.name == 'sqlite':
            lock_news(session, 'semantic-finish')
        keys = [key for key, _, _ in claims]
        rows = {r.action_id: r for r in session.exec(select(ActionVector).where(ActionVector.action_id.in_(keys))
                .order_by(ActionVector.action_id).with_for_update())}
        days = set()
        for key, lease, _ in claims:
            row = rows.get(key)
            if not row or row.lease != lease:
                continue
            if error:
                row.attempts += 1
                row.error = error
                if row.attempts <= len(RETRY_DELAYS):
                    row.state, row.available_at = 'pending', now + RETRY_DELAYS[row.attempts - 1]
                else:
                    row.state, row.available_at = 'failed', 0
            else:
                row.embedding = vectors[key]
                row.state, row.available_at, row.attempts, row.error = 'ready', 0, 0, ''
            row.lease, row.changed_at = '', utc_now_iso()
            days.add(row.first_day)
        bump_days(session, days)
        session.commit()


class ActionVectorWorker:
    def __init__(self, engine, client=None):
        self.engine = engine
        self.client = client
        self.injected = client is not None
        self.thread = None
        self.stop_event = Event()
        self.error = ''

    def step(self):
        scanned = _bootstrap(self.engine)
        if not self.injected and not enqueue_enabled():
            return scanned
        if self.client is None:
            self.client = vector_client()
        self.client.resolve_model()
        current = profile(self.client)
        changed = _sync_profile(self.engine, current)
        claims = _claim(self.engine, current)
        if not claims:
            return scanned or changed
        vectors = {}
        error = ''
        try:
            batch = self.client.get_embedding([doc for _, _, doc in claims])
            for (key, _, _), vector in zip(claims, batch, strict=True):
                if len(vector) != self.client.dimensions:
                    raise EmbeddingError('向量维度不匹配')
                values = normalized(vector)
                vectors[key] = pack(f'<{len(values)}f', *values)
        except (ValueError, OverflowError, EmbeddingError) as exc:
            error = str(exc)
        _finish(self.engine, claims, vectors, error)
        self.error = error
        return True

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                delay = .2 if self.step() else 5
            except EmbeddingError as exc:
                self.error, delay = str(exc), 10
            except Exception:
                self.error, delay = '进展向量后台遇错，将重试', 10
                logging.getLogger(__name__).exception('Progress embedding worker deferred')
            self.stop_event.wait(delay)

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = Thread(target=self._loop, name='action-vectors', daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(5)
