"""공개 시장 하위 탭이 각 구역의 실제 표를 보여 주고 금융 정보를 제외한다."""
import pytest
from streamlit.testing.v1 import AppTest

from test_live_public_market_data import market_db, public_db


@pytest.mark.parametrize('panel,column,expected', [
    ('시세·품질', '누락 분', 2), ('거래량 비교', '마지막 계산값·참고', '1.80'),
    ('감시·집중 종목', '선정 순위', 1), ('매수 판단', '조정', '미충족'),
    ('시장 참고', '관측 가격(USD)', '600.00'), ('처리 속도', '작업', 'DB 요청·응답'),
    ('분석 이력', '점수', '87.20'),
])
def test_public_market_tabs_have_distinct_observed_tables(market_db, panel, column, expected):
    app = AppTest.from_string('from sessionquant.dashboard.live_public_market import render_public_market\n'
        f'render_public_market({str(market_db)!r}, panel={panel!r})').run(timeout=20)
    assert not app.exception
    frames = [item.value for item in app.dataframe]
    table = next(frame for frame in frames if column in frame.columns)
    assert table.iloc[0][column] == expected
    combined = '\n'.join(frame.to_string() for frame in frames)
    assert 'SECRETHELD' not in combined and 'PRIVATE_' not in combined
    assert not app.json and not app.get('download_button')
    if panel == '시장 참고':
        assert any('sq-benchmark-chart' in row.value for row in app.markdown)
    if panel == '매수 판단':
        assert any('주문 승인과 차단 사유는 관리자 로그인' in row.value for row in app.info)
    if panel == '거래량 비교':
        assert table.iloc[0]['계산 상태'] == '계산 완료'
        assert table.iloc[0]['비교 근거'] == '검증 완료'


@pytest.mark.parametrize('status,label', [('DELAYED', '지연 자료'), ('UNKNOWN_LATENCY', '지연 여부 미확인')])
def test_public_reference_keeps_known_provider_latency_classification(market_db, status, label):
    from contextlib import closing
    from sessionquant.database.repository import Repository
    from sessionquant.dashboard.live_public_market_data import _snapshot
    with closing(Repository(market_db, backend='sqlite', initialize=False)) as repo:
        state = repo.get_control('market_reference_view_v1')
        state['items']['SPY']['quality_status'] = status
        repo.set_control('market_reference_view_v1', state)
    _snapshot.clear()
    app = AppTest.from_string('from sessionquant.dashboard.live_public_market import render_public_market\n'
        f'render_public_market({str(market_db)!r}, panel="시장 참고")').run(timeout=20)
    assert not app.exception
    table = next(item.value for item in app.dataframe if '자료 품질' in item.value.columns)
    assert table.iloc[0]['자료 품질'] == label


def test_public_watchlist_unknown_selection_is_not_reported_as_false(monkeypatch):
    from sessionquant.dashboard import live_public_market as market
    monkeypatch.setattr(market, 'read_public_market_data', lambda *args, **kwargs: {
        'connected': True, 'status': 'READY', 'loaded': ['감시·집중 종목'],
        'rows': [{'symbol': 'AAPL', 'operating': None, 'focused': None}]})
    app = AppTest.from_string('from sessionquant.dashboard.live_public_market import render_public_market\n'
        'render_public_market("unused.db", panel="감시·집중 종목")').run(timeout=20)
    assert not app.exception
    table = app.dataframe[0].value
    assert table.iloc[0]['운영 대상'] == '미확인'
    assert table.iloc[0]['집중 분석'] == '미확인'
