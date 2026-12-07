from hashlib import sha256

import pytest
from sqlmodel import SQLModel, Session

from news2douyin.policy_goods import service
from news2douyin.policy_goods.candidates import MAX_CANDIDATES, proposals
from news2douyin.policy_goods.models import PolicyGoodsRelation, PolicyGoodsReview
from news2douyin.storage.db import make_engine
from news2douyin.storage.models import NewsWriteLock
from test_postgres_integration import postgres_url  # noqa: F401


TARIFF_HEADER = '序号 货物种类 海关商品编号 货物名称 单位'
TOWER_ROW = '8426200000 塔式起重机 台/千克'
TECHNICAL = '进口样品应符合标签要求，收货人填报相关资质代码616。'


def evidence(text, *, notice_id='notice-a', kind='attachment'):
    digest = sha256(text.encode()).hexdigest()
    return {'id': digest, 'document_id': 'doc:' + digest, 'notice_id': notice_id, 'kind': kind,
            'body': text, 'title': '归档政策材料', 'url': 'https://www.mofcom.gov.cn/attachment.pdf',
            'sha256': digest, 'published_at': '2025-12-30', 'effective_on': '2026-01-01'}


@pytest.fixture(params=['sqlite', 'postgres'])
def ledger(request, monkeypatch, tmp_path):
    database = f'sqlite:///{tmp_path}/relations.db' if request.param == 'sqlite' else request.getfixturevalue('postgres_url')
    engine = make_engine(database)
    SQLModel.metadata.create_all(engine,
        tables=[NewsWriteLock.__table__, PolicyGoodsRelation.__table__, PolicyGoodsReview.__table__])
    with Session(engine) as session:
        if session.get(NewsWriteLock, 'collection') is None:
            session.add(NewsWriteLock(name='collection'))
            session.commit()
    archive = {}
    monkeypatch.setattr(service, 'get_evidence', lambda session, identity: archive.get(identity))
    try:
        yield engine, archive
    finally:
        engine.dispose()


def test_policy_table_proposals_need_header_and_merchandise():
    body = f'第 4 页\n{TARIFF_HEADER}\n4 工程机械\n{TOWER_ROW}\n'
    body += '9999999999\n\f\n1234567890 无税号表头的附页数据\n' + TECHNICAL
    results = proposals(body)
    tower, = [r for r in results if r.code]
    assert tower.code == '8426200000'
    assert body[tower.start:tower.end] == TOWER_ROW
    assert body[tower.context_start:tower.context_end] == TARIFF_HEADER
    assert tower.source_page == 4
    technical, = [r for r in results if not r.code]
    assert technical.relation_type == 'technical_scope' and '616' in technical.excerpt


def test_explicit_code_lookup_survives_bounded_batch():
    lines = [f'{8000000000 + index} 货物名称 台' for index in range(MAX_CANDIDATES + 9)]
    body = '\n'.join([TARIFF_HEADER, *lines, TOWER_ROW])
    batch = proposals(body)
    assert len(batch) == MAX_CANDIDATES
    assert all(item.code != '8426200000' for item in batch)
    exact, = proposals(body, code='8426200000')
    assert exact.excerpt == TOWER_ROW


def test_direct_review_requires_printed_code_and_edition_and_preserves_old_version(ledger):
    engine, archive = ledger
    old = evidence(f'{TARIFF_HEADER}\n{TOWER_ROW}')
    fresh = evidence(f'{TARIFF_HEADER}\n8426200001 改版塔式起重机 台/千克')
    other = evidence('海关商品编号8426200002 商品模型', notice_id='another')
    archive.update({item['id']: item for item in (old, fresh, other)})
    with Session(engine) as session:
        former, = service.generate_candidates(session, old['id'])
        successor, = service.generate_candidates(session, fresh['id'])
        unrelated, = service.generate_candidates(session, other['id'])
        keys = former.id, successor.id, unrelated.id
        assert former.reviewed_taxonomy == '' and former.status == 'candidate'
        assert former.proposed_code == '8426200000'
        assert former.context_excerpt == TARIFF_HEADER
        assert service.generate_candidates(session, old['id'], code=former.proposed_code)[0].id == former.id
        with pytest.raises(ValueError, match='公告原文'):
            service.review(session, former.id, decision='confirm', expected_revision=1, note='审核',
                           taxonomy='CNHS2026', code='8426200001')
        with pytest.raises(ValueError, match='版本'):
            service.review(session, former.id, decision='confirm', expected_revision=1, note='审核', code=former.proposed_code)
        with pytest.raises(ValueError, match='位数'):
            service.review(session, former.id, decision='confirm', expected_revision=1, note='审核',
                           taxonomy='H6', code=former.proposed_code)
        for row in (former, successor, unrelated):
            service.review(session, row.id, decision='confirm', expected_revision=1, note='核对官方原文及分类年份',
                           taxonomy='CNHS2026', code=row.proposed_code)
        session.commit()
    with Session(engine) as session:
        with pytest.raises(service.ReviewConflict, match='刷新'):
            service.review(session, keys[0], decision='supersede', expected_revision=1,
                           note='旧表已替换', replacement_id=keys[1])
        with pytest.raises(ValueError, match='同一公告'):
            service.review(session, keys[0], decision='supersede', expected_revision=2,
                           note='不同来源待核', replacement_id=keys[2])
        previous = service.review(session, keys[0], decision='supersede', expected_revision=2,
                                  note='旧表已替换', replacement_id=keys[1])
        assert previous.replacement_id == keys[1]
        assert previous.status == 'superseded'
        assert previous.source_version_id == old['id']
        assert previous.source_sha256 == old['sha256']
        assert previous.excerpt == old['body'][previous.excerpt_start:previous.excerpt_end]
        assert previous.reviewed_taxonomy == 'CNHS2026'
        assert previous.verification_state == 'policy_text' and not previous.catalog_url
        rows = service.history(session, keys[0])
        assert [(row.revision, row.status, row.code) for row in rows] == [
            (3, 'superseded', '8426200000'), (2, 'confirmed', '8426200000')]


def test_technical_proposals_never_invent_code_and_manual_mapping_requires_review(ledger):
    engine, archive = ledger
    info = evidence(TECHNICAL, kind='notice')
    archive[info['id']] = info
    with Session(engine) as session:
        technical, = service.generate_candidates(session, info['id'])
        assert technical.proposed_code == '' and technical.relation_type == 'technical_scope'
        with pytest.raises(ValueError, match='未出现在'):
            service.add_candidate(session, info['id'], relation_type='use', concept='检验',
                                  excerpt='政策文件没有这句话。')
        manual = service.add_candidate(session, info['id'], relation_type='use', concept='样品合规',
                                       excerpt='进口样品应符合标签要求')
        with pytest.raises(ValueError, match='目录依据'):
            service.review(session, manual.id, decision='confirm', expected_revision=1, note='人工核对',
                           taxonomy='H6', code='330499')
        catalogue = {'contract_version': 1, 'scheme': 'HS', 'edition': 'H6', 'code': '330499', 'status': 'exact',
                     'reference': {'source_url': 'https://comtradeapi.un.org/files/v1/app/reference/H6.json',
                                   'sha256': '1' * 64, 'description': '其他'}}
        with pytest.raises(ValueError, match='未核验'):
            service.review(session, manual.id, decision='confirm', expected_revision=1, note='人工核对',
                           taxonomy='H6', code='330491', catalogue_reference=catalogue)
        service.review(session, manual.id, decision='confirm', expected_revision=1, note='人工核对',
                       taxonomy='H6', code='330499', catalogue_reference=catalogue)
        assert manual.verification_state == 'official_catalogue'
        assert manual.catalogue_sha256 == '1' * 64 and manual.proposed_code == ''
        assert [row.id for row in service.list_for_notice(session, info['notice_id'], code='330499')] == [manual.id]
        service.review(session, technical.id, decision='confirm', expected_revision=1, note='只确认标签要求')
        assert technical.verification_state == 'concept_review' and not technical.reviewed_code
        negative = service.add_candidate(session, info['id'], relation_type='substitute', concept='推测替代物',
                                         excerpt='收货人填报相关资质代码616')
        service.review(session, negative.id, decision='reject', expected_revision=1, note='仅为资质编号')
        assert service.history(session, negative.id)[0].status == 'rejected'
