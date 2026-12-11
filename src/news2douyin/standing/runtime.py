"""Poll RunDesk's durable bot actions, including due actions with an empty inbox."""
import json
import logging
import threading
import time
from functools import partial
from uuid import uuid4

from sqlalchemy import or_
from sqlmodel import Session, select

from ..research import service as svc
from ..research.models import ResearchRun
from ..research.rundesk import RemoteError
from ..storage.articles import lock_news
from ..storage.models import utc_now_iso
from . import actions, connector
from .action_models import StandingAction, StandingHostView
from .check import check_watch
from .models import StandingMission


LOG = logging.getLogger(__name__)


class StandingWorker:
    def __init__(self, engine, research, *, checker=None):
        self.engine, self.research = engine, research
        self.checker = checker or partial(check_watch, engine=engine)
        self.closed, self.signal = threading.Event(), threading.Event()
        self.thread = None
        self.cursor = ''

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.closed.clear()
        self.thread = threading.Thread(target=self._loop, name='standing-research', daemon=True)
        self.thread.start()

    def stop(self):
        self.closed.set()
        self.signal.set()
        if self.thread:
            self.thread.join(timeout=3)

    def _loop(self):
        while not self.closed.is_set():
            self.signal.clear()
            try:
                self.tick()
            except Exception:
                LOG.exception('Standing research poll failed')
            self.signal.wait(10)

    def _retire_old_epochs(self):
        with Session(self.engine) as s:
            old = s.exec(select(StandingAction.key, StandingAction.mission_key)
                         .join(StandingMission, StandingMission.key == StandingAction.mission_key)
                         .where(StandingAction.state.in_(actions.OPEN), or_(StandingMission.epoch != StandingAction.epoch,
                                StandingMission.enabled.is_(False))).limit(32)).all()
        for identity, key in old:
            with Session(self.engine) as s:
                lock_news(s, 'watch:' + key)
                binding, mission = s.get(StandingAction, identity), s.get(StandingMission, key)
                if binding and mission and (not mission.enabled or mission.epoch != binding.epoch):
                    actions.retire(s, binding)
                    s.commit()

    def tick(self):
        self._retire_old_epochs()
        # A disabled configuration must still reach RunDesk, even without observations.
        connector.sync_once(self.engine, self.research.settings, client_factory=self.research.client_factory)
        with Session(self.engine) as s:
            ready = select(StandingMission.key, StandingMission.epoch).where(
                StandingMission.enabled.is_(True), StandingMission.remote_status == 'synced').order_by(StandingMission.key)
            rows = s.exec(ready.where(StandingMission.key > self.cursor).limit(8)).all()
            if not rows and self.cursor:
                rows = s.exec(ready.limit(8)).all()
        if not rows:
            self.cursor = ''
            return 0
        client = self.research.client_factory(self.research.settings.get())
        for key, epoch in rows:
            if self.closed.is_set():
                break
            self.cursor = key
            try:
                self._poll(client, key, epoch)
            except actions.StaleAction:
                continue
            except RemoteError as exc:
                if exc.code in {'bot_not_found', 'application_not_found'}:
                    connector.invalidate(self.engine, key, epoch, str(exc))
                else:
                    self._record_error(key, epoch, str(exc))
            except Exception:
                LOG.exception('Standing mission poll failed for %s', key)
                self._record_error(key, epoch, '常驻研究同步失败，将继续使用原行动编号重试')
        return len(rows)

    def _record_error(self, key, epoch, message):
        with Session(self.engine) as s:
            try:
                actions.guard(s, key, epoch)
            except actions.StaleAction:
                return
            view = s.get(StandingHostView, key)
            if not view:
                mission = s.get(StandingMission, key)
                view = StandingHostView(mission_key=key, epoch=epoch, seed_epoch=mission.seed_epoch)
            if view.epoch == epoch:
                view.last_error = message[:1500]
                s.add(view)
                s.commit()

    def _poll(self, client, key, epoch):
        path = connector.bot_path(key)
        with Session(self.engine, expire_on_commit=False) as s:
            actions.require_current(s, key, epoch)
            result = s.exec(select(StandingAction).where(StandingAction.mission_key == key,
                       StandingAction.epoch == epoch, StandingAction.state == 'ready')
                       .order_by(StandingAction.created_at).limit(1)).first()
        # A prior POST may already have advanced the host to its next action. Replay
        # the exact durable receipt before asking for another action.
        if result:
            self._deliver(client, path, result)
            return
        view = client.request('POST', path + '/step', {'epoch': epoch})
        if not view.get('action') and view.get('appId') == 'news2douyin' and view.get('key') == key and view.get('epoch') == epoch:
            with Session(self.engine) as s:
                saved = s.get(StandingHostView, key)
                if saved and saved.epoch == epoch and saved.host_updated_at == view.get('updatedAt') and not saved.last_error:
                    return
        with Session(self.engine, expire_on_commit=False) as s:
            actions.guard(s, key, epoch)
            identity = actions.remember(s, key, epoch, view)
            s.commit()
        if not identity:
            return
        with Session(self.engine, expire_on_commit=False) as s:
            actions.require_current(s, key, epoch)
            row = s.get(StandingAction, identity)
        if row.state in ('pending', 'researching'):
            if row.kind == 'observe':
                self._observe(row)
            else:
                try:
                    self._investigate(row)
                except ValueError as exc:
                    # Validation may fail before the case or run is created. Roll
                    # that transaction back and return a durable, bounded error.
                    with Session(self.engine) as s:
                        actions.guard(s, key, epoch)
                        binding = s.get(StandingAction, identity)
                        saved = s.get(ResearchRun, binding.run_id)
                        if binding.state in ('pending', 'researching') and (not saved or saved.status not in svc.ACTIVE):
                            self._freeze(s, binding, dict(epoch=epoch, actionId=row.action_id, error=str(exc)[:1500]))
                            s.commit()
        with Session(self.engine, expire_on_commit=False) as s:
            row = s.get(StandingAction, identity)
        if row.state == 'ready':
            self._deliver(client, path, row)

    def _freeze(self, s, binding, payload, report_id=''):
        binding.report_id, binding.result_json = report_id, svc.dump(payload)
        binding.state, binding.updated_at = 'ready', utc_now_iso()
        binding.lease_id, binding.lease_until = '', 0
        binding.last_error = payload.get('error', '')
        s.add(binding)

    def _observe(self, row):
        owner = uuid4().hex
        with Session(self.engine) as s:
            actions.guard(s, row.mission_key, row.epoch)
            binding = s.get(StandingAction, row.key)
            if binding.state != 'pending' or binding.lease_until > time.time():
                return
            binding.lease_id, binding.lease_until = owner, time.time() + 120
            s.add(binding)
            s.commit()
        action = json.loads(row.action_json)
        # No transaction is held during source I/O. If the process dies before
        # freezing a sample, the next owner may sample after the lease expires.
        if action.get('watch'):
            try:
                check = dict(self.checker(action['watch'], action['dueAt']))
            except Exception:
                check = dict(source=action['watch']['source'], outcome='unavailable', checkedAt=utc_now_iso(),
                             detail='未能完成指定来源的核对')
            doc = check.pop('checked_document', None)
            payload = dict(epoch=row.epoch, actionId=row.action_id, check=check)
        else:
            # Unscoped legacy coverage checks carry no claim about source completeness.
            doc, check = None, {}
            payload = dict(epoch=row.epoch, actionId=row.action_id, coverage={'status': 'unknown'})
        with Session(self.engine) as s:
            actions.guard(s, row.mission_key, row.epoch)
            binding = s.get(StandingAction, row.key)
            if binding.state != 'pending' or binding.lease_id != owner:
                return
            binding.checked_document_json = svc.dump(doc) if doc else ''
            binding.evidence_ref = check.get('evidenceRef', '')
            binding.checked_at = check.get('checkedAt', '')
            self._freeze(s, binding, payload)
            s.commit()

    def _investigate(self, row):
        with Session(self.engine, expire_on_commit=False) as s:
            actions.guard(s, row.mission_key, row.epoch)
            binding = s.get(StandingAction, row.key)
            if binding.state not in ('pending', 'researching'):
                return
            run = s.get(ResearchRun, binding.run_id)
            if run:
                if run.status in svc.ACTIVE:
                    return
                payload, report_id = actions.report_result(s, binding, run)
                self._freeze(s, binding, payload, report_id)
                s.commit()
                return
            actions.prepare_case(s, self.engine, binding)
            s.commit()

        def fence_submission(s):
            actions.guard(s, row.mission_key, row.epoch)
            binding = s.get(StandingAction, row.key)
            if binding.state not in ('pending', 'researching'):
                raise actions.StaleAction()
            binding.state, binding.updated_at = 'researching', utc_now_iso()
            s.add(binding)

        run = self.research.enqueue(row.case_id, request_run_id=row.run_id, transaction_guard=fence_submission)
        if run['run_id'] != row.run_id:
            raise ValueError('该课题已有其他研究执行，未采用其他轮次的报告')

    def _deliver(self, client, path, row):
        with Session(self.engine) as s:
            actions.require_current(s, row.mission_key, row.epoch)
        payload = json.loads(row.result_json)
        try:
            view = client.request('POST', path + '/results', payload)
        except RemoteError as exc:
            if exc.code != 'bot_conflict':
                raise
            view = client.request('GET', path)
            if (view.get('epoch') != row.epoch or view.get('key') != row.mission_key or
                    view.get('appId') != 'news2douyin' or view.get('enabled') is not True or
                    (view.get('action') or {}).get('id') == row.action_id):
                raise exc
            with Session(self.engine) as s:
                actions.guard(s, row.mission_key, row.epoch)
                binding = s.get(StandingAction, row.key)
                actions.retire(s, binding)
                s.commit()
            return
        with Session(self.engine) as s:
            actions.guard(s, row.mission_key, row.epoch)
            binding = s.get(StandingAction, row.key)
            if binding.state != 'ready':
                return
            actions.remember(s, row.mission_key, row.epoch, view)
            if (view.get('action') or {}).get('id') == row.action_id:
                raise ValueError('RunDesk 尚未确认行动结果')
            binding.state = 'failed' if payload.get('error') else 'delivered'
            binding.updated_at = utc_now_iso()
            s.add(binding)
            host = s.get(StandingHostView, row.mission_key)
            if binding.report_id and host:
                host.latest_report_action = binding.key
                s.add(host)
            s.commit()
