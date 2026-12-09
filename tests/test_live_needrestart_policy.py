"""별도 임시 디렉터리에서 정책 범위·원자성·기존 파일 보존을 검사한다."""
import importlib.util
import os
from pathlib import Path
import subprocess

import pytest


SOURCE = Path(__file__).parents[1] / 'deploy/gcp/live_needrestart_policy.py'
spec = importlib.util.spec_from_file_location('live_needrestart_policy', SOURCE)
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)


@pytest.fixture
def configuration(tmp_path):
    root = tmp_path / 'needrestart'
    root.mkdir()
    (root / 'needrestart.conf').write_text("# fixture\nif(-d q(" + str(root / 'conf.d') + ")) {}\n")
    return root


def install(root):
    return policy.install(root, owner_uid=os.getuid())


def test_exact_service_scope_and_preservation_of_existing_overrides():
    # needrestart v3.6의 자동 모드와 동일하게 정규식 해시를 적용한다.
    script = b'''our %nrconf = (override_rc => {qr(^another[.]service$) => 1});
''' + policy.POLICY + b'''
sub selected {
    my ($service) = @_;
    my $selected = 1;
    for my $pattern (keys %{$nrconf{override_rc}}) {
        next unless $service =~ /$pattern/;
        $selected = $nrconf{override_rc}{$pattern}; last;
    }
    return $selected;
}
for my $service ('sessionquant-live-controller', 'sessionquant-live-controller.service') {
    die 'live was selected' if selected($service);
}
for my $service ('sessionquant-live-cd.service', 'sessionquant-live-controller-other.service',
                 'another.service', 'docker.service', 'ssh.service', 'mysql.service') {
    die 'unrelated was excluded' unless selected($service);
}
die 'existing settings replaced' unless scalar(keys %{$nrconf{override_rc}}) == 2;
'''
    result = subprocess.run(['/usr/bin/perl', '-'], input=script, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr.decode()
    policy.validate_policy()


def test_install_is_idempotent_and_does_not_modify_main_configuration(configuration):
    original = (configuration / 'needrestart.conf').read_bytes()
    assert install(configuration) == 'INSTALLED'
    target = configuration / 'conf.d' / policy.POLICY_NAME
    assert target.read_bytes() == policy.POLICY
    assert target.stat().st_mode & 0o777 == 0o644
    before = target.stat()
    assert install(configuration) == 'UNCHANGED'
    assert target.stat().st_ino == before.st_ino
    assert target.stat().st_mtime_ns == before.st_mtime_ns
    assert (configuration / 'needrestart.conf').read_bytes() == original
    assert not list((configuration / 'conf.d').glob('.sessionquant-*'))


def test_different_existing_policy_is_preserved(configuration):
    directory = configuration / 'conf.d'
    directory.mkdir()
    target = directory / policy.POLICY_NAME
    target.write_text('# existing operator configuration\n')
    with pytest.raises(ValueError, match='EXISTING_NEEDRESTART_POLICY_DIFFERS'):
        install(configuration)
    assert target.read_text() == '# existing operator configuration\n'


@pytest.mark.parametrize('part', ['root', 'directory', 'target'])
def test_symlink_destinations_are_rejected(configuration, tmp_path, part):
    directory = configuration / 'conf.d'
    if part == 'root':
        link = tmp_path / 'linked'
        link.symlink_to(configuration, target_is_directory=True)
        root = link
    elif part == 'directory':
        other = tmp_path / 'other'
        other.mkdir()
        directory.symlink_to(other, target_is_directory=True)
        root = configuration
    else:
        directory.mkdir()
        (directory / policy.POLICY_NAME).symlink_to(tmp_path / 'missing')
        root = configuration
    with pytest.raises(ValueError, match='UNSAFE_NEEDRESTART_PATH'):
        install(root)


def test_writable_configuration_directory_is_rejected(configuration):
    directory = configuration / 'conf.d'
    directory.mkdir()
    directory.chmod(0o777)
    with pytest.raises(ValueError, match='UNSAFE_NEEDRESTART_PATH'):
        install(configuration)


def test_config_without_snippet_loader_is_not_modified(configuration):
    (configuration / 'needrestart.conf').write_text('# no conf.d loader\n')
    with pytest.raises(ValueError, match='NEEDRESTART_SNIPPETS_NOT_CONFIGURED'):
        install(configuration)
    assert not (configuration / 'conf.d').exists()


def test_concurrent_created_policy_is_not_overwritten(configuration, monkeypatch):
    original_link = os.link
    def conflict(source, target):
        Path(target).write_text('# another writer\n')
        original_link(source, target)
    monkeypatch.setattr(policy.os, 'link', conflict)
    with pytest.raises(FileExistsError):
        install(configuration)
    assert (configuration / 'conf.d' / policy.POLICY_NAME).read_text() == '# another writer\n'
    assert not list((configuration / 'conf.d').glob('.sessionquant-*'))


def test_installer_invokes_only_perl_syntax_check(configuration, monkeypatch):
    invoked = []
    real_run = subprocess.run
    def checked_run(command, **kwargs):
        invoked.append(command)
        return real_run(command, **kwargs)
    monkeypatch.setattr(policy.subprocess, 'run', checked_run)
    install(configuration)
    assert invoked == [['/usr/bin/perl', '-c', '-']]
