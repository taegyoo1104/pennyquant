"""The one-time proof update preserves trading configuration and rejects stale consent."""
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
from unittest.mock import Mock

import pytest
import yaml


SCRIPT = Path(__file__).parents[1] / 'deploy/gcp/confirm_live_eligibility_20261207.py'
CONFIRMED_AT = '2026-12-07T13:38:13+00:00'
NOW = datetime(2026, 12, 7, 13, 40, tzinfo=timezone.utc)
RAW = b'''# Preserve comments, formatting, and the already configured symbol scope.
base_config: /app/config/sessionquant.strategy-lab-websocket.example.yaml
db_path: /app/data/sessionquant-live-pullback-v1.db
allowed_symbols:
  - AAPL
  - MSFT
minimum_amount: '1.00'
eligibility_checked_at: '2026-12-04T13:30:00+00:00'
eligibility_evidence: 'Previous account confirmation'
poll_seconds: 2.0  # Existing polling remains unchanged.
'''


@pytest.fixture
def updater():
    spec = importlib.util.spec_from_file_location('confirm_live_eligibility_test', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parsed(raw=RAW):
    return yaml.safe_load(raw)


def test_update_changes_only_two_proof_lines_and_keeps_explicit_confirmation_time(updater):
    result = updater.updated_config(RAW, parsed(), NOW)
    before, after = parsed(), parsed(result)
    changed = {key for key in before if before[key] != after[key]}
    assert changed == {'eligibility_checked_at', 'eligibility_evidence'}
    assert updater.CONFIRMED_AT == CONFIRMED_AT
    assert after['eligibility_checked_at'] == CONFIRMED_AT
    assert after['eligibility_checked_at'] != NOW.isoformat()
    assert isinstance(after['eligibility_evidence'], str)
    assert len(after['eligibility_evidence']) >= 10

    before_lines, after_lines = RAW.splitlines(keepends=True), result.splitlines(keepends=True)
    assert len(before_lines) == len(after_lines)
    for old, new in zip(before_lines, after_lines):
        if old.startswith((b'eligibility_checked_at:', b'eligibility_evidence:')):
            key, value = new.decode().split(':', 1)
            assert json.loads(value.strip()) == after[key]
        else:
            assert new == old


def test_same_explicit_confirmation_is_idempotent_but_does_not_extend_consent(updater):
    recorded = updater.updated_config(RAW, parsed(), NOW)
    assert updater.updated_config(recorded, parsed(recorded), NOW + timedelta(minutes=5)) == recorded
    for invalid_now in (
            datetime.fromisoformat(CONFIRMED_AT) - timedelta(microseconds=1),
            datetime(2026, 12, 8, 5, tzinfo=timezone.utc)):
        with pytest.raises(ValueError):
            updater.updated_config(recorded, parsed(recorded), invalid_now)


@pytest.mark.parametrize('minimum', ['0.99', '1.01', '20', 'NaN', 'Infinity', None, True])
def test_update_cannot_change_or_assume_a_different_account_minimum(updater, minimum):
    data = parsed()
    data['minimum_amount'] = minimum
    with pytest.raises(ValueError):
        updater.updated_config(RAW, data, NOW)


@pytest.mark.parametrize('symbols', [[], None, '', {}])
def test_update_does_not_invent_a_symbol_scope(updater, symbols):
    data = parsed()
    data['allowed_symbols'] = symbols
    with pytest.raises(ValueError):
        updater.updated_config(RAW, data, NOW)


@pytest.mark.parametrize('key', [
    'base_config', 'db_path', 'allowed_symbols', 'minimum_amount',
    'eligibility_checked_at', 'eligibility_evidence', 'poll_seconds',
])
def test_missing_configuration_fields_are_rejected(updater, key):
    data = parsed()
    del data[key]
    with pytest.raises(ValueError):
        updater.updated_config(RAW, data, NOW)


@pytest.mark.parametrize('checked', [
    CONFIRMED_AT, '2026-12-07T13:38:14+00:00', 'invalid', '2026-12-04T13:30:00',
])
def test_existing_confirmation_must_be_older_and_well_formed(updater, checked):
    data = parsed()
    data['eligibility_checked_at'] = checked
    with pytest.raises(ValueError):
        updater.updated_config(RAW, data, NOW)


@pytest.mark.parametrize('now', [
    datetime.fromisoformat(CONFIRMED_AT) - timedelta(microseconds=1),
    datetime(2026, 12, 8, 5, tzinfo=timezone.utc),
    datetime.fromisoformat(CONFIRMED_AT) + timedelta(days=1, seconds=1),
])
def test_confirmation_is_not_future_dated_or_reused_on_another_new_york_day(updater, now):
    with pytest.raises(ValueError):
        updater.updated_config(RAW, parsed(), now)


def test_utc_midnight_does_not_expire_the_same_new_york_trading_day(updater):
    now = datetime(2026, 12, 8, 0, 1, tzinfo=timezone.utc)
    assert parsed(updater.updated_config(RAW, parsed(), now))['eligibility_checked_at'] == CONFIRMED_AT


@pytest.mark.parametrize('raw', [
    RAW + b"eligibility_checked_at: '2026-12-04T13:30:00+00:00'\n",
    RAW + b"eligibility_evidence: 'Repeated proof field'\n",
    RAW.replace(b"eligibility_checked_at: '2026-12-04T13:30:00+00:00'\n", b''),
])
def test_ambiguous_proof_fields_are_not_rewritten(updater, raw):
    with pytest.raises(ValueError):
        updater.updated_config(raw, parsed(raw), NOW)


@pytest.mark.parametrize('proof', [
    b'eligibility_evidence: |\n  Previous account confirmation\n  For the configured symbol scope\n',
    b"eligibility_evidence: 'Previous long account confirmation for the configured\n  symbol scope'\n",
])
def test_multiline_evidence_uses_valid_yaml_json_without_changing_other_configuration(updater, proof):
    raw = RAW.replace(b"eligibility_evidence: 'Previous account confirmation'\n", proof)
    before = parsed(raw)

    result = updater.updated_config(raw, before, NOW)

    after = parsed(result)
    assert json.loads(result) == after
    assert {key for key in before if before[key] != after[key]} == {
        'eligibility_checked_at', 'eligibility_evidence'}
    assert after['eligibility_checked_at'] == CONFIRMED_AT
    assert after['eligibility_evidence'] == updater.EVIDENCE
    assert {key: value for key, value in after.items()
            if key not in {'eligibility_checked_at', 'eligibility_evidence'}} == {
        key: value for key, value in before.items()
        if key not in {'eligibility_checked_at', 'eligibility_evidence'}}


@pytest.fixture
def config_file(updater, tmp_path, monkeypatch):
    config = tmp_path / 'strategy.yaml'
    config.write_bytes(RAW)
    config.chmod(0o640)
    monkeypatch.setattr(updater, 'CONFIG', config)
    monkeypatch.setattr(updater, 'OWNER', os.getuid())
    monkeypatch.setattr(updater, 'GROUP', os.getgid())
    return config


def test_atomic_update_keeps_private_exact_backup_and_original_permissions(updater, config_file, monkeypatch):
    result = updater.updated_config(RAW, parsed(), NOW)
    replace = updater.os.replace
    observed = []

    def checked_replace(source, destination):
        if Path(destination) == config_file:
            assert config_file.read_bytes() == RAW
            backups = list(config_file.parent.glob('strategy.yaml.before-eligibility-20261207.*'))
            archives = [path for path in backups if path.suffix != '.sha256']
            assert len(archives) == 1
            backup = archives[0]
            assert backup.read_bytes() == RAW
            assert stat.S_IMODE(backup.stat().st_mode) == 0o600
            checksum = Path(str(backup) + '.sha256')
            assert hashlib.sha256(RAW).hexdigest() in checksum.read_text()
            assert stat.S_IMODE(checksum.stat().st_mode) == 0o600
            observed.append(backup)
        return replace(source, destination)

    monkeypatch.setattr(updater.os, 'replace', checked_replace)
    receipt = updater.write_update(RAW, result)
    assert observed == [Path(receipt['backup'])]
    assert receipt['before_sha256'] == hashlib.sha256(RAW).hexdigest()
    assert receipt['after_sha256'] == hashlib.sha256(result).hexdigest()
    assert config_file.read_bytes() == result
    assert stat.S_IMODE(config_file.stat().st_mode) == 0o640
    assert config_file.stat().st_uid == updater.OWNER
    assert config_file.stat().st_gid == updater.GROUP


@pytest.mark.parametrize('problem', ['changed', 'symlink', 'wrong_mode'])
def test_changed_or_unsafe_target_is_rejected_before_backup_or_replace(updater, config_file, problem):
    result = updater.updated_config(RAW, parsed(), NOW)
    if problem == 'changed':
        config_file.write_bytes(RAW + b'# Concurrent operator edit\n')
    elif problem == 'symlink':
        target = config_file.with_name('actual.yaml')
        config_file.rename(target)
        config_file.symlink_to(target)
    else:
        config_file.chmod(0o666)
    before = config_file.read_bytes()
    with pytest.raises(ValueError):
        updater.write_update(RAW, result)
    assert config_file.read_bytes() == before
    assert not list(config_file.parent.glob('strategy.yaml.before-eligibility-20261207.*'))


def test_failed_atomic_replace_preserves_original_and_verified_backup(updater, config_file, monkeypatch):
    result = updater.updated_config(RAW, parsed(), NOW)
    replace = updater.os.replace

    def fail_replace(source, destination):
        if Path(destination) == config_file:
            raise OSError('simulated atomic replacement failure')
        return replace(source, destination)

    monkeypatch.setattr(updater.os, 'replace', fail_replace)
    with pytest.raises(OSError, match='replacement failure'):
        updater.write_update(RAW, result)
    assert config_file.read_bytes() == RAW
    backups = list(config_file.parent.glob('strategy.yaml.before-eligibility-20261207.*'))
    archives = [path for path in backups if path.suffix != '.sha256']
    assert len(archives) == 1
    assert archives[0].read_bytes() == RAW
    assert hashlib.sha256(RAW).hexdigest() in Path(str(archives[0]) + '.sha256').read_text()


def test_parser_uses_reviewed_immutable_image_without_network_or_host_mounts(updater, monkeypatch):
    image = 'sha256:' + 'a' * 64
    response = {'build': {'source': 'reviewed_archive', 'revision': updater.REVISION}, 'config': parsed()}
    command = Mock(return_value=json.dumps(response))
    monkeypatch.setattr(updater, 'command', command)
    assert updater.parse_config(image, RAW) == parsed()
    args = command.call_args.args[0]
    assert args[args.index('--network') + 1] == 'none'
    assert '--read-only' in args
    assert args[args.index('--pull') + 1] == 'never'
    assert args[args.index('--cap-drop') + 1] == 'ALL'
    assert args[args.index('--security-opt') + 1] == 'no-new-privileges'
    assert args[args.index('--entrypoint') + 1] == 'python'
    assert image in args and '-I' in args
    assert not set(args) & {'--env', '--env-file', '-e', '--volume', '-v', '--mount', '--privileged'}
    assert command.call_args.kwargs['input'] == RAW.decode()
    assert updater.REVISION == '5e974a793e31f24ac5f78f42c178b99038579abc'
    assert updater.REVISION in args[args.index('-c') + 1]


@pytest.mark.parametrize('problem', ['mutable_image', 'wrong_revision', 'unreviewed_source'])
def test_parser_rejects_unreviewed_images(updater, monkeypatch, problem):
    build = {'source': 'reviewed_archive', 'revision': updater.REVISION}
    if problem == 'wrong_revision':
        build['revision'] = '0' * 40
    elif problem == 'unreviewed_source':
        build['source'] = 'working_tree'
    command = Mock(return_value=json.dumps({'build': build, 'config': parsed()}))
    monkeypatch.setattr(updater, 'command', command)
    image = 'sessionquant:latest' if problem == 'mutable_image' else 'sha256:' + 'a' * 64
    with pytest.raises(ValueError):
        updater.parse_config(image, RAW)
    if problem == 'mutable_image':
        command.assert_not_called()


@pytest.mark.parametrize('problem', ['initial_guard', 'invalid_proof', 'reparse_change', 'final_guard'])
def test_apply_rejects_before_writing_when_preconditions_or_reparse_fail(
        updater, config_file, monkeypatch, problem):
    # Unit-test orchestration without opening host locks or invoking Docker.
    monkeypatch.setattr(updater, 'LOCK_NAMES', ())
    calls = []

    def guard():
        calls.append('guard')
        if (problem == 'initial_guard' and calls.count('guard') == 1
                or problem == 'final_guard' and calls.count('guard') == 2):
            raise ValueError('simulated guard refusal')

    def parse_config(image, raw):
        data = parsed(raw)
        if problem == 'invalid_proof':
            data['minimum_amount'] = '2.00'
        elif problem == 'reparse_change' and raw != RAW:
            data['allowed_symbols'] = ['TSLA']
        return data

    write = Mock()
    monkeypatch.setattr(updater, 'guard', guard)
    monkeypatch.setattr(updater, 'parse_config', parse_config)
    monkeypatch.setattr(updater, 'write_update', write)
    with pytest.raises(ValueError):
        updater.apply('sha256:' + 'a' * 64, now=NOW)
    write.assert_not_called()
    assert config_file.read_bytes() == RAW
    assert list(config_file.parent.iterdir()) == [config_file]


def test_apply_already_recorded_rechecks_guards_without_replacing_or_backing_up(
        updater, config_file, monkeypatch):
    recorded = updater.updated_config(RAW, parsed(), NOW)
    config_file.write_bytes(recorded)
    monkeypatch.setattr(updater, 'LOCK_NAMES', ())
    guard, write = Mock(), Mock()
    parser = Mock(side_effect=lambda image, raw: parsed(raw))
    monkeypatch.setattr(updater, 'guard', guard)
    monkeypatch.setattr(updater, 'parse_config', parser)
    monkeypatch.setattr(updater, 'write_update', write)

    receipt = updater.apply('sha256:' + 'a' * 64, now=NOW + timedelta(minutes=5))

    assert receipt == {'status': 'ALREADY_RECORDED', 'confirmed_at': CONFIRMED_AT,
                       'configuration_sha256': hashlib.sha256(recorded).hexdigest()}
    assert guard.call_count == 2
    assert parser.call_count == 2
    write.assert_not_called()
    assert config_file.read_bytes() == recorded
    assert list(config_file.parent.iterdir()) == [config_file]
