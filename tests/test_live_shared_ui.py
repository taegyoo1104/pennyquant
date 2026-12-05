"""공개 실계좌 화면도 공통 카드·차트·탐색을 유지하며 숨긴 값을 0으로 만들지 않는다."""
from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

from sessionquant.dashboard import live_public


@pytest.fixture
def public_data(monkeypatch):
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    millis = int(now.timestamp()*1000)
    data = {'connected': True, 'updated_at': now.isoformat(), 'status': 'READY',
        'focus': [{'symbol': 'NVDA', 'name': '엔비디아', 'price': 151.25,
                   'price_at': now.isoformat(), 'focused': True, 'stage': 'CORRECTION',
                   'evaluated_at': now.isoformat(), 'change_pct': 1.5}],
        'benchmarks': [{'symbol': 'SPY', 'price': 601, 'price_at': now.isoformat(),
                        'points': [[millis-60000, 600], [millis, 601]], 'segments': [3, 3]}],
        'analyses': [{'symbol': 'NVDA', 'sentiment': 'POSITIVE', 'analyzed_at': now.isoformat()}],
        'news': [], 'system': {'news': {'status': 'READY', 'updated_at': now.isoformat()},
                              'retention': {'status': 'COMPLETE', 'scanned': 18, 'deleted': 16}},
        'account': {'equity': 'PRIVATE_MONEY', 'holdings': 'PRIVATE_HOLDING'}}
    reader = Mock(side_effect=lambda *args, **kwargs: deepcopy(data))
    monkeypatch.setattr(live_public, 'read_public_data', reader)
    from sessionquant.dashboard import live_public_news
    monkeypatch.setattr(live_public_news, 'read_news_data', reader)
    return data, reader


def screen(page='대시보드'):
    return AppTest.from_string(f"from sessionquant.dashboard.live_public import render_live_public\n"
                              f"render_live_public('unused.db', selected_page={page!r}, auto_refresh=False)").run(timeout=20)


def html(app):
    return '\n'.join(row.value for row in app.markdown)


def test_public_home_reuses_card_chart_sections_and_masks_financial_metrics(public_data):
    app = screen()
    assert not app.exception
    content = html(app)
    assert 'sq-hero' in content and 'sq-focus-card' in content and 'sq-benchmark-chart' in content
    assert '<polyline' in content
    assert content.index('시장 흐름') < content.index('집중 감시') < content.index('보유 종목') < content.index('매매 기록')
    values = {item.label: item.value for item in app.metric}
    for label in ('전략 총자산', '매수 가능 금액', '일간 수익률', '총 수익률'):
        assert values[label] == '비공개'
    assert values['종목'] == '1개 관찰'
    assert 'PRIVATE_' not in content
    assert all(button.disabled for button in app.button)
    assert not app.dataframe and not app.table


@pytest.mark.parametrize('segments', [[1, 2], [None, None], [1]])
def test_public_benchmark_does_not_draw_across_reconnect_or_unknown_segments(public_data, segments):
    public_data[0]['benchmarks'][0]['segments'] = segments
    app = screen()
    assert not app.exception
    content = html(app)
    assert 'sq-benchmark-chart' in content and '<circle' in content
    assert '<polyline' not in content
    assert '연결 끊김·수신 공백' in content


def test_strategy_page_shows_observed_stage_but_not_account_performance(public_data):
    app = screen('전략·백테스트')
    assert not app.exception
    content = html(app)
    assert 'NVDA' in content and '반등 대기' in content
    assert any('자산과 수익률' in row.value for row in app.info)
    assert len(app.get('file_uploader')) == 1
    assert 'public_research_report' in app.get('file_uploader')[0].proto.id


def test_system_page_shows_projected_operating_status(public_data):
    from unittest.mock import patch
    data = {'status': 'READY', 'loaded': ['warmup', 'retention', 'news', 'llm'],
            'warmup': {}, 'llm': {}, 'news': {'status': 'READY', 'providers': []},
            'retention': {'status': 'COMPLETE', 'scanned': 18, 'deleted': 16,
                          'backlog': 'UNKNOWN', 'stop_reason': 'SESSION_COMPLETE', 'tables': []}}
    with patch('sessionquant.dashboard.live_public_system.read_public_system', return_value=data):
        app = screen('시스템·설정')
    assert not app.exception
    assert {'자료 보관·정리', '자료 준비', '뉴스 수집 상태', 'AI 연결 상태'} <= {row.value for row in app.subheader}
    assert any('상태: 준비 완료' in row.value for row in app.caption)
    assert '검사 18행 · 삭제 16행' in html(app)
    assert not app.json


def test_news_page_shows_structured_classification_without_briefing_text(public_data):
    public_data[0]['analyses'][0]['rationale'] = 'PRIVATE_MONEY'
    public_data[0]['strategy_explanation'] = {'sections': {'market': 'PRIVATE_MONEY'}}
    app = screen('뉴스·LLM')
    assert not app.exception and len(app.dataframe) == 1
    assert app.dataframe[0].value.iloc[0]['분류'] == '긍정'
    assert 'PRIVATE_' not in html(app)
