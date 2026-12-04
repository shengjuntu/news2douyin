from pathlib import Path
import hashlib

from sqlmodel import Session, select

from news2douyin.intake import schedule, service
from news2douyin.intake.models import FeedState, IntakeBatch, IntakeGap
from news2douyin.intake.runtime import IntakeWorker
from test_gdelt_pipeline_integration import pipeline_engine, postgres_url
from test_intake_archive import archive, line

FEED = 'gkg_english'


def status(engine):
    with Session(engine) as s:
        state = s.get(FeedState, FEED)
        return schedule.coverage_snapshot(s, [state])[FEED]


def test_failed_old_slot_cannot_block_new_offers_across_restarts(pipeline_engine, tmp_path, monkeypatch):
    engine=pipeline_engine
    first = '20261204120000'
    latest = ['20261204121500']
    broken = {first}
    fetched = []

    payloads = {}
    def payload(stamp):
        if stamp not in payloads:
            payloads[stamp] = archive([line(1)], stamp=stamp)
        return payloads[stamp]

    def discover(feed):
        stamp = latest[0]
        blob = payload(stamp)
        return dict(stamp=stamp, bytes=len(blob), md5=hashlib.md5(blob).hexdigest())

    def download(feed, stamp, destination, *args):
        fetched.append(stamp)
        if stamp in broken:
            raise service.IntakeHTTPError(404)
        path = Path(destination)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload(stamp))

    monkeypatch.setattr(service, 'discover', discover)
    monkeypatch.setattr(service, 'download', download)
    service.initialize(engine)
    service.configure(engine, FEED, True, first)
    assert service.step(engine, tmp_path, FEED, now=1000)
    assert status(engine)['next_gap_retry'] == 1030
    assert status(engine)['gap_slots'] == 2

    worker = IntakeWorker(engine, tmp_path)
    assert worker.step(FEED, now=1006)
    assert fetched == [first, latest[0]]
    snap = status(engine)
    assert snap['gap_slots'] == 1 and snap['latest_archived'] == latest[0]
    assert snap['contiguous_through'] == ''
    latest[0] = '20261204124500'
    assert worker.step(FEED, now=1061)
    assert fetched[-1] == latest[0]
    broken.clear()
    assert worker.step(FEED, now=1062)
    assert worker.step(FEED, now=1063)
    snap = status(engine)
    assert snap['contiguous_through'] == snap['latest_archived'] == latest[0]
    assert snap['gap_slots'] == 0 and snap['next_gap_retry'] is None
    with Session(engine) as s:
        assert not s.exec(select(IntakeGap)).first()
        assert len(s.exec(select(IntakeBatch).where(IntakeBatch.state == 'archived')).all()) == 4


def test_multiyear_span_is_one_range_and_checks_preexisting_receipt_without_downloading(engine,tmp_path,monkeypatch):
    service.initialize(engine)
    first = '20220223141500'
    latest = '20261204124500'
    with Session(engine) as s:
        state = s.get(FeedState, FEED)
        state.next_batch = first
        state.last_complete = schedule.shift(first,-1)
        s.add(state)
        s.add(IntakeBatch(key=FEED+'_'+latest,feed=FEED,stamp=latest,state='archived',rows=900,projected_offset=45))
        s.commit()
    monkeypatch.setattr(service,'discover',lambda *_:dict(stamp=latest,md5='c'*32,bytes=17))
    def forbidden(*_):
        raise AssertionError('verified receipt must not be downloaded twice')
    monkeypatch.setattr(service,'download',forbidden)
    assert service.step(engine,tmp_path,FEED,now=1000)
    with Session(engine) as s:
        gaps=s.exec(select(IntakeGap)).all()
        assert len(gaps)==1 and gaps[0].first_stamp==first and gaps[0].last_stamp==schedule.shift(latest,-1)
        assert s.get(IntakeBatch,FEED+'_'+latest).projected_offset==45
    snap=status(engine)
    assert snap['gap_slots'] > 150000 and snap['latest_archived']==latest
    assert snap['contiguous_through']==schedule.shift(first,-1)


def test_history_repairs_get_a_bounded_turn_and_use_idle_receiver_immediately(monkeypatch,tmp_path):
    from news2douyin.digest import backfill
    turns=[]
    def live(*args,**kwargs):
        turns.append('live')
        return True
    def history(*args,**kwargs):
        turns.append('history')
        return True
    monkeypatch.setattr(service,'step',live)
    monkeypatch.setattr(backfill,'step',history)
    worker=IntakeWorker(None,tmp_path)
    for _ in range(9):
        assert worker.step()
    assert turns==['live']*7+['history','live']
    monkeypatch.setattr(service,'step',lambda *a,**kw:False)
    assert worker.step() and turns[-1]=='history'


def test_cached_manifest_can_fill_uncertain_slots_while_discovery_backs_off(engine,tmp_path,monkeypatch):
    first='20261204000000'
    latest='20261204003000'
    service.initialize(engine)
    with Session(engine) as s:
        state=s.get(FeedState,FEED)
        state.next_batch=first
        state.latest_available=latest
        state.manifest_checked=950
        s.add(state)
        s.commit()
    calls=[]
    def no_manifest(*_):
        calls.append('poll')
        raise service.IntakeHTTPError(503)
    def fetch(feed,stamp,path,*args):
        calls.append(stamp)
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(archive([line(1)],stamp=stamp))
    monkeypatch.setattr(service,'discover',no_manifest)
    monkeypatch.setattr(service,'download',fetch)
    assert service.step(engine,tmp_path,FEED,now=1000)
    assert service.step(engine,tmp_path,FEED,now=1011)
    assert service.step(engine,tmp_path,FEED,now=1017)
    assert calls==[first,'poll',latest]
    snap=status(engine)
    assert snap['gap_slots']==1 and snap['latest_archived']==latest and snap['contiguous_through']==first


def test_conflicting_old_receipt_never_closes_gap_or_erases_archived_data(engine,tmp_path,monkeypatch):
    service.initialize(engine)
    stamp='20261204121500'
    with Session(engine) as s:
        s.add(IntakeBatch(key=FEED+'_'+stamp,feed=FEED,stamp=stamp,state='archived',
                          completed_at='2026-12-04T12:18:01Z',md5='a'*32,compressed_bytes=324,rows=17))
        s.commit()
    monkeypatch.setattr(service,'discover',lambda *_:dict(stamp=stamp,bytes=324,md5='b'*32))
    assert service.step(engine,tmp_path,FEED,now=1000)
    with Session(engine) as s:
        batch=s.get(IntakeBatch,FEED+'_'+stamp)
        assert batch.state=='archived' and batch.md5=='a'*32 and batch.rows==17
    snap=status(engine)
    assert snap['gap_slots']==1 and snap['next_gap_retry']==1030 and not snap['latest_archived']
