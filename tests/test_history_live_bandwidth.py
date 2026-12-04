from threading import Event
from types import SimpleNamespace

from sqlmodel import Session

from news2douyin.history_archive import bandwidth
from news2douyin.intake.models import FeedState


def test_long_archive_yields_only_during_live_receipt(engine, monkeypatch):
    monkeypatch.setenv('NEWS2DOUYIN_GDELT_STREAM_ENABLED', '1')
    monkeypatch.setenv('NEWS2DOUYIN_HISTORY_LIVE_KIB_PER_SECOND', '32')
    now = [100.]
    monkeypatch.setattr(bandwidth, 'time', lambda: now[0])
    monkeypatch.setattr(bandwidth, 'monotonic', lambda: now[0])
    worker = SimpleNamespace(is_set=lambda: False, stop_event=SimpleNamespace(
        wait=lambda seconds: now.__setitem__(0, now[0] + seconds)))
    with Session(engine) as session:
        session.merge(FeedState(key='gkg_english', lease='active', lease_until=110))
        session.commit()
    budget = bandwidth.HistoryBandwidth(engine)
    assert budget.charge(0, worker) == 32768
    assert budget.charge(65536, worker) == 32768
    assert now[0] == 102
    now[0] = 106  # a slow source already used its allowance
    budget.charge(65536, worker)
    assert now[0] == 106
    now[0] = 112
    assert budget.charge(65536, worker) == 0
    assert now[0] == 112


def test_throttle_can_pause_before_next_network_block(engine, monkeypatch):
    import pytest
    from news2douyin.history_archive.service import ArchiveWorker

    monkeypatch.setenv('NEWS2DOUYIN_GDELT_STREAM_ENABLED', '1')
    monkeypatch.setenv('NEWS2DOUYIN_HISTORY_LIVE_KIB_PER_SECOND', '1')
    worker = SimpleNamespace(is_set=lambda: True, stop_event=Event())
    budget = bandwidth.HistoryBandwidth(engine)
    monkeypatch.setattr(budget, '_live_transfer', lambda: True)
    with pytest.raises(InterruptedError):
        budget.charge(65536, worker)
    # Existing bytes in .part do not consume the live bandwidth allowance.
    charged = []
    owner = SimpleNamespace(transfer=None, bandwidth=SimpleNamespace(
        charge=lambda size, worker: charged.append(size) or 1024))
    report = ArchiveWorker._track_transfer(owner, phase='downloading')
    report('test.zip', 200000, 200010)
    report('test.zip', 200010, 200010)
    report('test.zip', 200010, 200010)
    assert charged == [0, 10, 0]
    assert owner.transfer['live_bandwidth_limit_bps'] == 1024
