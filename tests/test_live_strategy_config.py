"""실계좌 실행 확인·설정 분리와 주문 없는 점검을 외부 호출 없이 검사한다."""
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from sessionquant.cli import parser
from sessionquant.collectors.common import CapabilityUnavailable
from sessionquant.database.repository import Repository
from sessionquant.live.strategy_config import load_live_strategy_config
from sessionquant.live import strategy_runtime as runtime


ROOT = Path(__file__).parents[1]
BASE = ROOT / 'config/sessionquant.strategy-lab-websocket.example.yaml'
NOW = datetime(2026, 12, 3, 16, tzinfo=timezone.utc)


@pytest.fixture
def live_yaml(tmp_path):
    def write(**changes):
        data = {'base_config': str(BASE), 'db_path': str(tmp_path / 'strategy-live.db'),
                'allowed_symbols': ['AAPL'], 'minimum_amount': '1.00',
                'eligibility_checked_at': NOW.isoformat(),
                'eligibility_evidence': '본인 계좌에서 AAPL의 소수점 거래 지원과 최소 금액 확인',
                'poll_seconds': 2.0}
        data.update(changes)
        path = tmp_path / 'live.yaml'
        path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding='utf-8')
        return path
    return write


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    for name in ('SQ_DB_NAMESPACE', 'PQ_DB_NAMESPACE', 'SQ_DB_BACKEND', 'PQ_DB_BACKEND',
                 'SQ_LIVE_HEALTH_PATH', 'SQ_LIVE_HEALTH_RUN_ID'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('SQ_ENVIRONMENT', 'PAPER_LOCAL')


def test_wrapper_keeps_budget_but_never_inherits_paper_fill_flags(live_yaml):
    config = load_live_strategy_config(live_yaml())
    assert config.environment == 'LIVE_LOCAL'
    assert config.base.environment == 'PAPER_LOCAL'
    assert config.database_backend == 'mysql'
    assert not config.submission_quote_buys and not config.submission_quote_sells
    assert not config.actual_account_monitor_enabled
    assert config.settings.initial_cash == Decimal('100')
    assert config.settings.initial_weight == Decimal('.20')
    assert config.settings.max_positions == 3
    assert config.settings.max_gross_weight == Decimal('.80')
    assert config.strategy == 'pullback_simple' and config.focus_size == 10
    assert config.db_path != config.base.db_path


def test_missing_proof_is_reportable_but_cannot_authorize_a_buy(live_yaml):
    config = load_live_strategy_config(live_yaml(minimum_amount=None, eligibility_checked_at=None,
                                               eligibility_evidence=''))
    assert len(config.entry_blockers('AAPL', NOW)) == 3
    with pytest.raises(CapabilityUnavailable):
        config.verify_entry('AAPL', NOW, amount='20')


@pytest.mark.parametrize('age,allowed', [(0, True), (1800, True), (1801, True),
                                       (12 * 3600, True), (365 * 86400, True), (-1, False)])
def test_account_evidence_does_not_expire_but_rejects_future(live_yaml, age, allowed):
    checked = (NOW - timedelta(seconds=age)).isoformat()
    config = load_live_strategy_config(live_yaml(eligibility_checked_at=checked))
    assert (not config.entry_blockers('AAPL', NOW, amount='20')) == allowed
    assert config.eligibility_checked_at == checked


@pytest.mark.parametrize('checked', [None, '', 'not-a-date', '2026-12-03T15:00:00'])
def test_missing_malformed_or_naive_confirmation_cannot_authorize_a_buy(live_yaml, checked):
    config = load_live_strategy_config(live_yaml(eligibility_checked_at=checked))
    with pytest.raises(CapabilityUnavailable, match='확인 시각 필요'):
        config.verify_entry('AAPL', NOW, amount='20')


@pytest.mark.parametrize('checked,entry', [
    ('2026-12-03T13:00:00+00:00', '2026-12-03T15:45:00+00:00'),
    ('2026-07-06T12:00:00+00:00', '2026-07-06T14:45:00+00:00'),
])
def test_premarket_proof_remains_valid_at_entry_start_after_75_minutes(live_yaml, checked, entry):
    config = load_live_strategy_config(live_yaml(eligibility_checked_at=checked))
    config.validate_activation(datetime.fromisoformat(checked))
    assert config.verify_entry('AAPL', datetime.fromisoformat(entry), amount='20')
    assert config.eligibility_checked_at == checked


@pytest.mark.parametrize('checked,now,allowed', [
    ('2026-12-03T23:30:00+00:00', '2026-12-04T00:15:00+00:00', True),
    ('2026-12-04T04:59:00+00:00', '2026-12-04T05:00:00+00:00', True),
    ('2026-07-06T03:59:00+00:00', '2026-07-06T04:00:00+00:00', True),
    ('2026-12-02T21:00:00+00:00', '2026-12-03T16:00:00+00:00', True),
    ('2026-12-03T16:00:01+00:00', '2026-12-03T16:00:00+00:00', False),
])
def test_new_york_date_change_does_not_expire_proof(live_yaml, checked, now, allowed):
    config = load_live_strategy_config(live_yaml(eligibility_checked_at=checked))
    assert (not config.entry_blockers('AAPL', datetime.fromisoformat(now), amount='20')) == allowed


@pytest.mark.parametrize('seconds', [24 * 3600, 24 * 3600 + 1, 25 * 3600])
def test_confirmation_survives_dst_change_and_config_reload(live_yaml, seconds):
    # 서머타임 전환과 재시작도 최초 확인 근거를 만료시키거나 갱신하지 않는다.
    checked = datetime(2026, 11, 1, 4, tzinfo=timezone.utc)
    path = live_yaml(eligibility_checked_at=checked.isoformat())
    for _ in range(2):
        config = load_live_strategy_config(path)
        assert config.verify_entry('AAPL', checked + timedelta(seconds=seconds), amount='20')
        assert config.eligibility_checked_at == checked.isoformat()


def test_allowlist_and_minimum_are_enforced_at_each_entry(live_yaml):
    config = load_live_strategy_config(live_yaml())
    assert config.verify_entry('AAPL', NOW, amount='20')
    with pytest.raises(CapabilityUnavailable, match='허용 종목'):
        config.verify_entry('MSFT', NOW, amount='20')
    with pytest.raises(CapabilityUnavailable, match='최소 주문 금액 미달'):
        config.verify_entry('AAPL', NOW, amount='.99')


def test_multiple_verified_symbols_keep_existing_focus_and_risk_limits(live_yaml):
    symbols = ['MSFT', 'NVDA', 'AMD', 'TSLA', 'MU', 'GOOG', 'AMZN', 'META', 'AVGO', 'TSM', 'JPM']
    config = load_live_strategy_config(live_yaml(allowed_symbols=symbols,
        eligibility_evidence='본인 계좌에서 목록 전체 종목의 소수점 거래 지원과 최소 금액 확인'))
    assert all(config.verify_entry(symbol, NOW, amount='20') for symbol in symbols)
    config.validate_activation(NOW)
    assert config.focus_size == config.base.focus_size == 10
    assert config.settings.max_positions == 3 and config.settings.initial_cash == Decimal('100')
    with pytest.raises(CapabilityUnavailable, match='허용 종목'):
        config.verify_entry('AAPL', NOW, amount='20')
    assert config.verify_entry('MSFT', NOW + timedelta(days=1), amount='20')


def test_verified_symbol_pool_has_explicit_fifty_symbol_cap(live_yaml):
    symbols = [f'SYM{index:02d}' for index in range(50)]
    config = load_live_strategy_config(live_yaml(allowed_symbols=symbols))
    assert len(config.allowed_symbols) == 50
    assert config.verify_entry(symbols[-1], NOW, amount='20')
    with pytest.raises(ValueError, match='50개'):
        load_live_strategy_config(live_yaml(allowed_symbols=[*symbols, 'EXTRA']))


def test_empty_verified_list_is_unconfigured_even_with_other_valid_proofs(live_yaml):
    config = load_live_strategy_config(live_yaml(allowed_symbols=[]))
    assert config.allowed_symbols == ()
    assert len(config.configuration_blockers(NOW)) == 1
    with pytest.raises(CapabilityUnavailable, match='목록 미설정'):
        config.validate_activation(NOW)
    for symbol in ('AAPL', 'MSFT'):
        with pytest.raises(CapabilityUnavailable, match='목록 미설정'):
            config.verify_entry(symbol, NOW, amount='20')


def test_example_does_not_assume_any_symbol_is_account_eligible():
    config = load_live_strategy_config(ROOT / 'config/sessionquant.live-pullback.example.yaml')
    assert not config.allowed_symbols
    with pytest.raises(CapabilityUnavailable, match='목록 미설정'):
        config.validate_activation(NOW)


@pytest.mark.parametrize('changes', [
    {'allowed_symbols': 'focus'}, {'allowed_symbols': ['AAPL', 'AAPL']},
    {'allowed_symbols': [{}]}, {'allowed_symbols': ['bad symbol']},
    {'poll_seconds': 1}, {'poll_seconds': True}, {'poll_seconds': float('inf')},
    {'minimum_amount': 'NaN'}, {'db_path': str(BASE.parent.parent / 'data/sessionquant-paper.db')},
    {'execute': True}, {'eligibility_checked_at': NOW},
])
def test_invalid_live_settings_fail_before_any_connection(live_yaml, changes):
    with pytest.raises((ValueError, TypeError)):
        load_live_strategy_config(live_yaml(**changes))


@pytest.mark.parametrize('portfolio', [{'initial_cash': '101'}, {'max_positions': 4},
                                     {'initial_weight': '.21'}, {'daily_loss_limit': '.03'}])
def test_base_profile_cannot_silently_increase_live_budget(live_yaml, tmp_path, portfolio):
    base = yaml.safe_load(BASE.read_text())
    base['portfolio'].update(portfolio)
    alternate = tmp_path / 'base.yaml'
    alternate.write_text(yaml.safe_dump(base))
    with pytest.raises(ValueError, match='준비 한도'):
        load_live_strategy_config(live_yaml(base_config=str(alternate)))


@pytest.mark.parametrize('backend', ['sqlite', 'memory'])
def test_environment_backend_cannot_replace_mysql(live_yaml, monkeypatch, backend):
    monkeypatch.setenv('SQ_DB_BACKEND', backend)
    with pytest.raises(ValueError, match='MySQL'):
        runtime.prepare_environment()


@pytest.mark.parametrize('name', ['SQ_DB_NAMESPACE', 'PQ_DB_NAMESPACE'])
def test_namespace_override_cannot_route_live_into_paper(monkeypatch, name):
    monkeypatch.setenv(name, 'sessionquant-strategy-lab-ws-v1')
    with pytest.raises(ValueError, match='강제 지정'):
        runtime.prepare_environment()


@pytest.mark.parametrize('kwargs', [
    {'execute': True}, {'execute': True, 'acknowledge': True},
    {'execute': True, 'confirm_account_seq': 7}, {'execute': False, 'acknowledge': True},
    {'execute': False, 'confirm_account_seq': 7}, {'execute': True, 'acknowledge': True, 'confirm_account_seq': True},
])
async def test_missing_activation_never_constructs_account_client(live_yaml, monkeypatch, kwargs):
    monkeypatch.setattr(runtime, 'TossMarketClient', lambda: pytest.fail('계좌 연결 전에 차단해야 합니다.'))
    with pytest.raises(ValueError):
        await runtime.live_strategy(live_yaml(), **kwargs)


def test_cli_default_is_preflight_and_live_options_stay_explicit():
    args = parser().parse_args(['live-strategy'])
    assert args.execute is False and args.acknowledge_live_orders is False
    assert args.confirm_account_seq is None and args.port == 8503


class ReadonlyMarket:
    def __init__(self, *, cash='100', positions=None, account_seq=None, commission_rate='0.001', commission_error=None):
        self.account_seq = account_seq
        self.cash = cash
        self.positions = positions or {}
        self.calls = []
        self.closed = False
        self.commission_rate = commission_rate
        self.commission_error = commission_error

    async def accounts(self):
        self.calls.append('accounts')
        return [{'accountSeq': 7, 'accountType': 'BROKERAGE'}]

    async def holdings(self):
        self.calls.append('holdings')
        return {'items': [{'symbol': symbol, 'quantity': qty, 'marketCountry': 'US', 'currency': 'USD'}
                          for symbol, qty in self.positions.items()]}

    async def orders(self, status):
        self.calls.append('orders:' + status)
        return {'orders': [], 'hasNext': False}

    async def conditional_orders(self, status, *, cursor=None, limit=100):
        self.calls.append('conditional_orders:' + status)
        return {'conditionalOrders': [], 'hasNext': False, 'nextCursor': None}

    async def _get(self, path, **kwargs):
        self.calls.append(path)
        if path == '/api/v1/commissions':
            assert kwargs == {'account': True}
            if self.commission_error:
                raise self.commission_error
            return [{'marketCountry': 'US', 'commissionRate': self.commission_rate}]
        assert path == '/api/v1/buying-power'
        return {'currency': 'USD', 'cashBuyingPower': self.cash}

    async def aclose(self):
        self.closed = True


async def test_default_preflight_reads_account_and_never_creates_orders(live_yaml, monkeypatch, tmp_path):
    market = ReadonlyMarket()
    monkeypatch.setattr(runtime, 'TossMarketClient', lambda: market)
    monkeypatch.setattr(runtime, 'Repository', lambda path, backend: Repository(path, backend='sqlite'))
    monkeypatch.setattr(runtime, 'account_lease', lambda *args: nullcontext())
    report = await runtime.live_strategy(live_yaml())
    assert report['account_verified'] and report['reconciled']
    assert report['live_orders_enabled'] is False
    assert report['actual_order_permissions_verified'] is False
    assert report['symbol_configuration_status'] == 'CONFIGURED'
    assert report['storage_supervised'] is False and report['storage_ready'] is None
    assert report['cash_buying_power'] == '100'
    assert report['commission_verified'] is True
    assert report['commission_rate_estimate'] == '0.001'
    assert report['commission_error'] is None
    assert report['commission_checked_day'] is not None
    assert market.closed
    assert set(market.calls) == {'accounts', 'holdings', 'orders:OPEN', 'conditional_orders:OPEN',
                                 '/api/v1/buying-power', '/api/v1/commissions'}
    with closing(Repository(tmp_path / 'strategy-live.db', backend='sqlite')) as repo:
        assert repo.all('orders') == [] and repo.all('executions') == []
        assert repo.get_control(runtime.PREFLIGHT) == report
        assert repo.get_control(runtime.IDENTITY)['account_seq'] == 7


async def test_gcp_preflight_reports_missing_storage_supervision(live_yaml, monkeypatch, tmp_path):
    monkeypatch.setenv('SQ_LIVE_HEALTH_PATH', str(tmp_path / 'missing-health.json'))
    monkeypatch.setenv('SQ_LIVE_HEALTH_RUN_ID', 'current-host-run')
    market = ReadonlyMarket()
    monkeypatch.setattr(runtime, 'TossMarketClient', lambda: market)
    monkeypatch.setattr(runtime, 'Repository', lambda path, backend: Repository(path, backend='sqlite'))
    monkeypatch.setattr(runtime, 'account_lease', lambda *args: nullcontext())
    report = await runtime.live_strategy(live_yaml())
    assert report['storage_supervised'] is True and report['storage_ready'] is False
    assert any('저장 공간' in reason for reason in report['buy_blockers'])
    assert report['live_orders_enabled'] is False and market.closed


async def test_empty_symbol_preflight_reports_blocker_without_submitting(live_yaml, monkeypatch, tmp_path):
    market = ReadonlyMarket()
    monkeypatch.setattr(runtime, 'TossMarketClient', lambda: market)
    monkeypatch.setattr(runtime, 'Repository', lambda path, backend: Repository(path, backend='sqlite'))
    monkeypatch.setattr(runtime, 'account_lease', lambda *args: nullcontext())
    report = await runtime.live_strategy(live_yaml(allowed_symbols=[],
        eligibility_checked_at=datetime.now(timezone.utc).isoformat()))
    assert report['account_verified'] and report['reconciled'] and report['commission_verified']
    assert report['allowed_symbols'] == []
    assert report['symbol_configuration_status'] == 'UNCONFIGURED'
    assert report['buy_blockers'] == ['계좌별 소수점 주문 자격을 확인한 종목 목록 미설정']
    assert report['live_orders_enabled'] is False and market.closed
    with closing(Repository(tmp_path / 'strategy-live.db', backend='sqlite')) as repo:
        assert repo.all('orders') == [] and repo.all('executions') == []


@pytest.mark.parametrize('market_kwargs', [
    {'commission_error': RuntimeError('network unavailable')},
    {'commission_rate': None}, {'commission_rate': 'NaN'},
])
async def test_preflight_cannot_assume_zero_fees_when_account_rate_is_unknown(live_yaml, monkeypatch, market_kwargs):
    market = ReadonlyMarket(**market_kwargs)
    monkeypatch.setattr(runtime, 'TossMarketClient', lambda: market)
    monkeypatch.setattr(runtime, 'Repository', lambda path, backend: Repository(path, backend='sqlite'))
    monkeypatch.setattr(runtime, 'account_lease', lambda *args: nullcontext())
    report = await runtime.live_strategy(live_yaml())
    assert report['reconciled'] is True
    assert report['commission_verified'] is False
    assert report['commission_rate_estimate'] is None
    assert report['commission_checked_day'] is None
    assert report['commission_error'] in report['buy_blockers']
    assert report['live_orders_enabled'] is False and market.closed


async def test_preflight_distinguishes_confirmed_zero_rate_from_unknown(live_yaml, monkeypatch):
    market = ReadonlyMarket(commission_rate='0')
    monkeypatch.setattr(runtime, 'TossMarketClient', lambda: market)
    monkeypatch.setattr(runtime, 'Repository', lambda path, backend: Repository(path, backend='sqlite'))
    monkeypatch.setattr(runtime, 'account_lease', lambda *args: nullcontext())
    report = await runtime.live_strategy(live_yaml())
    assert report['commission_verified'] is True
    assert report['commission_rate_estimate'] == '0'
    assert report['commission_error'] is None


@pytest.mark.parametrize('cash,positions,fragment', [
    ('99', {}, '초기 배정 자금'), ('100', {'AAPL': '1'}, '기존 보유 주식'),
])
async def test_preflight_reports_missing_funds_or_unmanaged_positions(live_yaml, monkeypatch, cash, positions, fragment):
    market = ReadonlyMarket(cash=cash, positions=positions)
    monkeypatch.setattr(runtime, 'TossMarketClient', lambda: market)
    monkeypatch.setattr(runtime, 'Repository', lambda path, backend: Repository(path, backend='sqlite'))
    monkeypatch.setattr(runtime, 'account_lease', lambda *args: nullcontext())
    report = await runtime.live_strategy(live_yaml())
    assert any(fragment in reason for reason in report['buy_blockers'])
    assert report['live_orders_enabled'] is False


async def test_execute_confirms_selected_account_before_starting_runtime(live_yaml, monkeypatch):
    market = ReadonlyMarket()
    monkeypatch.setattr(runtime, 'TossMarketClient', lambda: market)
    with pytest.raises(ValueError, match='계좌가 다릅니다'):
        await runtime.live_strategy(live_yaml(), execute=True, acknowledge=True, confirm_account_seq=8)
    assert market.closed and market.calls == ['accounts']


async def test_expired_entry_proof_does_not_prevent_residual_management_restart(live_yaml, monkeypatch):
    market = ReadonlyMarket()
    monkeypatch.setattr(runtime, 'TossMarketClient', lambda: market)
    from sessionquant import session_runtime
    calls = []

    async def run(config, **kwargs):
        calls.append(kwargs)
        assert config.entry_blockers('AAPL', NOW)
        assert kwargs['live_context'].account_seq == 7
        return 0

    monkeypatch.setattr(session_runtime, 'run_session', run)
    code = await runtime.live_strategy(live_yaml(eligibility_checked_at=None),
        execute=True, acknowledge=True, confirm_account_seq=7, no_dashboard=True, max_cycles=1)
    assert code == 0 and market.closed
    assert len(calls) == 1 and calls[0]['desktop_notifications'] is False


def test_identity_rejects_account_risk_changes_and_paper_state(live_yaml, tmp_path):
    config = load_live_strategy_config(live_yaml())
    with closing(Repository(tmp_path / 'identity.db', backend='sqlite')) as repo:
        runtime.bind_live_identity(repo, config, 7)
        with pytest.raises(ValueError, match='계좌 또는 위험 한도'):
            runtime.bind_live_identity(repo, config, 8)
        changed = replace(config, base=replace(config.base, portfolio={**config.portfolio, 'initial_cash': '90'}))
        with pytest.raises(ValueError, match='계좌 또는 위험 한도'):
            runtime.bind_live_identity(repo, changed, 7)
    with closing(Repository(tmp_path / 'paper.db', backend='sqlite')) as repo:
        repo.save_state({'environment': 'PAPER_LOCAL'})
        with pytest.raises(ValueError, match='모의 장부'):
            runtime.bind_live_identity(repo, config, 7)


@pytest.mark.parametrize('kind', ['orders', 'executions', 'positions'])
def test_unbound_existing_ledger_is_never_claimed_by_new_account(live_yaml, tmp_path, kind):
    config = load_live_strategy_config(live_yaml())
    with closing(Repository(tmp_path / 'unbound.db', backend='sqlite')) as repo:
        repo.record(kind, {'id': 'prior-record', 'symbol': 'AAPL'})
        with pytest.raises(ValueError, match='계좌 확인 기록 없는'):
            runtime.bind_live_identity(repo, config, 7)
        assert repo.get_control(runtime.IDENTITY) is None
