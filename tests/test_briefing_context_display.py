"""판단 기록의 부재와 갱신 지연을 구분하고 실제 평가 시각을 표시한다."""
from copy import deepcopy

import pytest
from streamlit.testing.v1 import AppTest

from sessionquant.dashboard.explanation_panel import (
    explanation_section, explanation_text, missing_strategy_decision,
    strategy_basis, unavailable_strategy_decision,
)


AS_OF = '2026-12-01T17:54:59.987654+00:00'
EVALUATED = '2026-12-01T17:54:20.123456+00:00'
INVENTED = '현재 AAPL은 부정적인 뉴스 때문에 매수가 금지됐습니다.'


def saved(strategy):
    return {'status':'SUCCEEDED', 'as_of':AS_OF, 'generated_at':AS_OF,
            'facts':{'as_of':AS_OF, 'strategy':strategy},
            'sections':{'strategy':{'text':INVENTED, 'evidence_ids':['strategy:unavailable']},
                        'market':{'text':'시장 뉴스 설명입니다.'},
                        'trades':{'text':'모의 체결 설명입니다.'}}}


@pytest.mark.parametrize(('reason', 'expected'), [
    ('STALE', '최근 2분 이내의 판단이 없습니다'),
    ('PREVIOUS_SESSION', '이번 미국 정규장의 전략 판단이 없습니다'),
    ('TIME_UNKNOWN', '전략 판단 기록의 시각을 확인할 수 없어'),
    ('UNRECOGNIZED', '현재 전략 설명에 사용할 수 없습니다'),
    ([], '현재 전략 설명에 사용할 수 없습니다'),
])
def test_unusable_record_state_replaces_unproven_current_causality(reason, expected):
    view = saved([{'id':'strategy:unavailable', 'status':'NO_CURRENT_DECISION', 'reason':reason,
                   'last_evaluated_at':'2026-12-01T17:50:00.000001+00:00'}])
    original = deepcopy(view)
    assert unavailable_strategy_decision(view) and not missing_strategy_decision(view)
    text = explanation_text(view, 'strategy')
    assert expected in text and '마지막 판단 기록: 12.02 02:50 KST' in text
    assert '집중 종목 카드' in text and INVENTED not in text
    assert 'NO_CURRENT_DECISION' not in text and '000001' not in text
    assert explanation_text(view, 'market') == '시장 뉴스 설명입니다.'
    assert view == original


@pytest.mark.parametrize('value', [None, 'broken', '2026-12-01T17:50:00', [], {}, '2026-12-01T18:00:00Z'])
def test_unusable_record_time_is_not_guessed(value):
    view = saved([{'id':'strategy:unavailable', 'status':'NO_CURRENT_DECISION',
                   'reason':'TIME_UNKNOWN', 'last_evaluated_at':value}])
    assert '마지막 판단 기록:' not in explanation_text(view, 'strategy')


def test_known_absence_and_legacy_narration_keep_their_existing_meaning():
    absent = saved([{'id':'strategy:none', 'status':'NO_RECORDED_DECISION'}])
    assert missing_strategy_decision(absent) and not unavailable_strategy_decision(absent)
    assert '기록된 전략 판단이 없습니다' in explanation_text(absent, 'strategy')
    for facts in (None, {}, {'strategy':[]}, {'strategy':[{'id':'strategy:unavailable', 'status':'UNKNOWN'}]}):
        legacy = {**saved([]), 'facts':facts}
        assert explanation_text(legacy, 'strategy') == INVENTED
        assert not strategy_basis(legacy)


def test_basis_uses_original_assessment_times_and_escapes_symbols_in_both_sections():
    symbol = '<script>bad</script>'
    rows = [{'id':'decision:'+symbol, 'symbol':symbol, 'evaluated_at':EVALUATED},
            {'id':'decision:AMD', 'symbol':'AMD', 'evaluated_at':'2026-12-01T17:53:01+00:00'}]
    view = saved(rows)
    original = deepcopy(view)
    for title in ('전략 상태', '전략 판단'):
        section = explanation_section(view, 'strategy', title)
        assert '판단 기록 · &lt;script&gt;bad&lt;/script&gt; 12.02 02:54 KST' in section
        assert 'AMD 12.02 02:53 KST' in section and '현재 상태는 집중 종목 카드' in section
        assert '브리핑 작성 당시의 판단입니다' in section
        assert '<script>' not in section and ':20' not in section and ':59' not in section
        assert '123456' not in section and '987654' not in section
    assert view == original


def test_basis_is_bounded_and_ignores_invalid_duplicate_or_future_records():
    rows = [{'id':f'decision:T{i}', 'symbol':f'T{i}', 'evaluated_at':EVALUATED} for i in range(100)]
    view = saved(rows)
    assert strategy_basis(view).count(' KST') == 5 and 'T5 ' not in strategy_basis(view)
    rows[:5] = [rows[0], rows[0], None,
                {'id':'decision:BAD', 'symbol':'BAD', 'evaluated_at':'not-a-time'},
                {'id':'decision:FUTURE', 'symbol':'FUTURE', 'evaluated_at':'2026-12-01T18:00:00Z'}]
    assert strategy_basis(view) == '판단 기록 · T0 12.02 02:54 KST'


@pytest.mark.parametrize('function', ['render_explanation_summary', 'render_explanation'])
@pytest.mark.parametrize('mode', ['paper', 'live'])
@pytest.mark.parametrize('status', ['SUCCEEDED', 'GENERATING', 'BUDGET_BLOCKED'])
def test_home_and_detail_show_only_saved_news_without_querying_database(monkeypatch, function, mode, status):
    def forbidden(*args, **kwargs):
        raise AssertionError('브리핑 표시는 추가 DB 조회를 하지 않습니다.')
    monkeypatch.setattr('sessionquant.database.repository.Repository', forbidden)
    monkeypatch.setattr('sessionquant.database.mysql_repository.MySQLRepository', forbidden)
    view = saved([{'id':'strategy:unavailable', 'status':'NO_CURRENT_DECISION', 'reason':'STALE',
                   'last_evaluated_at':'2026-12-01T17:50:00Z'}])
    view['facts']['execution_mode'] = mode
    view['facts']['trades'] = [{'id':'fill:private-account-fill','client_id':'private-account-order'}]
    view['facts']['market'] = [{'id':'news:public-story','summary':'공개 가능한 뉴스 내용입니다.'}]
    view = view if status == 'SUCCEEDED' else {'status':status, 'last_success':view, 'as_of':AS_OF}
    script = f'from sessionquant.dashboard.explanation_panel import {function}\n{function}({view!r}, execution_mode={mode!r})'
    app = AppTest.from_string(script).run()
    assert not app.exception
    displayed = '\n'.join(str(item.value) for name in ('markdown','caption','info','json')
                          for item in getattr(app,name))
    assert '시장 뉴스 설명입니다.' in displayed and '뉴스 요약' in displayed
    for hidden in (INVENTED, '최근 2분 이내의 판단이 없습니다', '12.02 02:50 KST',
                   '최근 전략 판단을 확인할 수 없어', '모의 체결 설명입니다.', 'private-account-fill',
                   'private-account-order', 'NO_CURRENT_DECISION'):
        assert hidden not in displayed
    for expander in app.expander:
        assert all(hidden not in expander.label for hidden in ('전략', '매매', '체결'))
