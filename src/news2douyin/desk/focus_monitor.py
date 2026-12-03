"""Small checkpoints for diagnosing focus intake without replaying the source stream."""

from collections import Counter
from datetime import timezone
import json
import re

from ..storage.models import utc_now_iso
from .models import DeskMeta

SCAN = 'focus_monitor_scan'
PREVIEW = 'focus_monitor_preview'
SOURCE_COUNTS = (
    'official_seen', 'official_no_readable', 'official_emitted',
    'gkg_archives', 'gkg_seen', 'gkg_no_readable', 'gkg_emitted',
    'collected_emitted', 'newsnow_emitted', 'local_emitted',
)


def read_meta(session, key):
    row = session.get(DeskMeta, key)
    return json.loads(row.value) if row else {}


class Batch:
    def __init__(self):
        self.counts = Counter()
        self.anchors = Counter()
        self.matches = Counter()
        self.inserted = Counter()

    def save(self, session, key, scopes, instant, **window):
        row = session.get(DeskMeta, key)
        saved = json.loads(row.value) if row else {}
        at = instant.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
        has_input = any(self.counts.values())
        old = saved.get('focus', {})
        report = {}
        for watch, _ in scopes:
            prior = old.get(watch.key, {})
            if prior.get('version') != watch.version:
                prior = {}
            outcomes = dict(anchors=self.anchors[watch.key], matched=self.matches[watch.key],
                            inserted=self.inserted[watch.key])
            report[watch.key] = dict(version=watch.version, **outcomes,
                last_input=outcomes if has_input else prior.get('last_input'),
                last_inserted_at=at if self.inserted[watch.key] else prior.get('last_inserted_at', ''))
        value = dict(at=at, counts=dict(self.counts), focus=report, **window)
        value['last_input_at'] = at if has_input else saved.get('last_input_at', '')
        value['last_input_counts'] = dict(self.counts) if has_input else saved.get('last_input_counts', {})
        if row is None:
            row = DeskMeta(key=key)
        row.value = json.dumps(value, separators=(',', ':'))
        session.add(row)


class Pulse:
    """Process-local heartbeat, including errors where SQL itself is unavailable."""

    def __init__(self, interval):
        self.interval = interval
        self.data = {'state': 'not_started', 'phase': '', 'phase_at': '', 'started_at': '',
                     'finished_at': '', 'error': '', 'sqlstate': '', 'failures': 0}

    def begin(self):
        at = utc_now_iso()
        self.data = dict(self.data, state='running', phase='check', phase_at=at, started_at=at)

    def phase(self, name):
        self.data = dict(self.data, phase=name, phase_at=utc_now_iso())

    def finish(self, changed):
        self.data = dict(self.data, state='completed' if changed else 'idle', finished_at=utc_now_iso(),
                         error='', sqlstate='', failures=0)

    def fail(self, exc):
        orig = getattr(exc, 'orig', None)
        code = getattr(orig, 'sqlstate', None) or getattr(orig, 'pgcode', None)
        self.data = dict(self.data, state='error', finished_at=utc_now_iso(), error=type(exc).__name__,
                         sqlstate=code if isinstance(code, str) and re.fullmatch(r'[0-9A-Z]{5}', code) else '',
                         failures=self.data['failures'] + 1)

    def snapshot(self):
        return dict(self.data, interval_seconds=self.interval)
