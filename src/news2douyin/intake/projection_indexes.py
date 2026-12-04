"""Optional performance indexes: installation never gates source projection."""
import logging
from contextlib import contextmanager
from threading import Event, Lock, Thread
from time import monotonic, time

from sqlalchemy import text

from ..desk.official_indexes import ensure_worker_index

log = logging.getLogger(__name__)
RETRY_SECONDS = 900


class ProjectionIndexes:
    def __init__(self, engine, stop: Event):
        self.engine, self.stop_event = engine, stop
        self.thread = self.driver = None
        self.guard = Lock()
        self.status = dict(state='idle', error='', retry_after=0)

    @contextmanager
    def _interruptible(self, driver):
        with self.guard:
            if self.stop_event.is_set():
                raise InterruptedError()
            self.driver = driver
        try:
            yield
        finally:
            # Clear the handle before restoring settings/returning it to the pool.
            with self.guard:
                self.driver = None

    @contextmanager
    def _limits(self, connection):
        driver = connection.connection.driver_connection
        if connection.dialect.name == 'sqlite':
            timeout = connection.exec_driver_sql('PRAGMA busy_timeout').scalar_one()
            connection.exec_driver_sql(f'PRAGMA busy_timeout={min(2000, timeout)}')
            deadline = monotonic() + 30
            driver.set_progress_handler(lambda: int(monotonic() >= deadline or self.stop_event.is_set()), 10000)
            try:
                with self._interruptible(driver):
                    yield
            finally:
                driver.set_progress_handler(None, 0)
                connection.exec_driver_sql(f'PRAGMA busy_timeout={timeout}')
            return

        original = {}
        try:
            for name, millis in [('lock_timeout', 2000), ('statement_timeout', 600000)]:
                old = int(connection.execute(text('SELECT setting FROM pg_settings WHERE name=:name'),
                                             {'name': name}).scalar_one())
                if old == 0 or old > millis:
                    connection.execute(text('SELECT set_config(:name, :value, false)'),
                                       {'name': name, 'value': f'{millis}ms'})
                    original[name] = old
            with self._interruptible(driver):
                yield
        finally:
            for name, old in original.items():
                connection.execute(text('SELECT set_config(:name, :value, false)'),
                                   {'name': name, 'value': f'{old}ms'})

    def ensure(self):
        # Raw URLs can exceed a PostgreSQL B-tree entry. Hash indexes support
        # exact equality on long values and keep only the hash in the index.
        raw_url = 'article USING hash (url)' if self.engine.dialect.name == 'postgresql' else 'article (url)'
        ensure_worker_index(self.engine, 'ix_intakebatch_projection_pending',
            "intakebatch (feed, stamp) WHERE state='archived' AND projected_offset < rows",
            67451157031, limits=self._limits)
        ensure_worker_index(self.engine, 'ix_article_projection_source_url', raw_url, 67451157032,
                            limits=self._limits)
        # A preview lookup is optional as well. Keep DDL outside the focus
        # replay loop so a missing CREATE privilege never blocks historical work.
        ensure_worker_index(self.engine, 'ix_focuslead_recent', 'focuslead (watch, observed_at, key)',
                            67451157029, limits=self._limits)

    def run(self):
        while not self.stop_event.is_set():
            self.status = dict(state='building', error='', retry_after=0)
            try:
                self.ensure()
            except Exception as exc:
                if self.stop_event.is_set():
                    break
                error = getattr(getattr(exc, 'orig', None), 'sqlstate', None) or type(exc).__name__
                self.status = dict(state='waiting', error=error, retry_after=time()+RETRY_SECONDS)
                log.warning('Optional intake projection index maintenance deferred: %s', error)
                self.stop_event.wait(RETRY_SECONDS)
            else:
                self.status = dict(state='ready', error='', retry_after=0)
                return
        self.status = dict(state='idle', error='', retry_after=0)

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.thread = Thread(target=self.run, name='intake-projection-indexes', daemon=True)
        self.thread.start()

    def stop(self):
        with self.guard:
            if self.driver is not None:
                try:
                    if self.engine.dialect.name == 'postgresql':
                        cancel = getattr(self.driver, 'cancel_safe', None)
                        if cancel is not None:
                            cancel(timeout=2)
                        else:
                            self.driver.cancel()
                    else:
                        self.driver.interrupt()
                except Exception:
                    log.warning('Optional projection index cancellation failed', exc_info=True)
        if self.thread:
            self.thread.join(timeout=3)
