"""The launchers that create the neuron's container. The relay runs inside it
(strfry since 040e8dc), so a launcher hands it no Docker access, and removes
the relay's old sidecar containers, whose nginx would hold the relay port,
before its docker run."""
import os
import socket
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize('launcher, args, ui_port', [
    ('satori', ['1', 'restart'], 24601),
    ('satori-dev', ['restart'], 5001),
])
def test_launcher_removes_the_old_sidecars_and_mounts_no_docker_socket(
        tmp_path, launcher, args, ui_port):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    fake = bin_dir / 'docker'
    fake.write_text('#!/bin/bash\necho "$*" >> "$DOCKER_LOG"\n')
    fake.chmod(0o755)
    host_socket = socket.socket(socket.AF_UNIX)
    host_socket.bind(str(tmp_path / 'docker.sock'))
    log = tmp_path / 'docker.log'
    env = {
        **{k: v for k, v in os.environ.items() if k != 'DOCKER_HOST'},
        'PATH': f'{bin_dir}:{os.environ["PATH"]}',
        'DOCKER_LOG': str(log),
        'SATORI_DOCKER_SOCKET': str(tmp_path / 'docker.sock'),
    }
    try:
        subprocess.run([str(REPO / launcher), *args], cwd=tmp_path, env=env,
                       capture_output=True, text=True, timeout=30, check=True)
    finally:
        host_socket.close()
    calls = log.read_text().splitlines()
    run = next(i for i, call in enumerate(calls) if call.startswith('run '))
    removed = [call.split()[2:] for call in calls[:run] if call.startswith('rm -f ')]
    for mode in ('public', 'private'):
        for part in ('nginx', 'strfry'):
            name = f'satori-local-relay-{ui_port}-{mode}-{part}'
            assert any(name in names for names in removed), (name, calls)
    assert 'docker.sock' not in calls[run]
    assert 'DOCKER_HOST' not in calls[run]


# ---- the updater (satori only) ----

FAKE_DOCKER = r'''#!/bin/bash
# Logs every call. `inspect satori-updater` answers from $STATE: it fails
# unless $STATE/updater exists, and prints $STATE/label for a label query.
echo "$*" >> "$DOCKER_LOG"
# `ps` lists $STATE/names; inspect of a neuron prints $STATE/binds or mounts
if [ "$1" = ps ]; then cat "$STATE/names" 2>/dev/null; exit 0; fi
case "$1 $*" in
    inspect*satori-1) case "$*" in
            *.Mounts*) cat "$STATE/mounts" 2>/dev/null;;
            *) cat "$STATE/binds" 2>/dev/null;;
        esac
        exit 0;;
esac
if [ "$1" = inspect ] && [ "$#" -gt 0 ]; then
    [ -e "$STATE/updater" ] || exit 1
    case "$*" in *Labels*) cat "$STATE/label" 2>/dev/null;; esac
fi
exit 0
'''

DIGEST = 'nickfedor/watchtower:1.25.1@sha256:9d46211c4dcdb089b8a7e5245feb4be86e5c7c8ea099c13366cbd73db46106b6'


class Launcher:
    def __init__(self, tmp_path, with_socket=True):
        self.dir = tmp_path
        bin_dir = tmp_path / 'bin'
        bin_dir.mkdir()
        fake = bin_dir / 'docker'
        fake.write_text(FAKE_DOCKER)
        fake.chmod(0o755)
        self.state = tmp_path / 'state'
        self.state.mkdir()
        self.log = tmp_path / 'docker.log'
        self.sock_path = tmp_path / 'docker.sock'
        self.sock = None
        if with_socket:
            self.sock = socket.socket(socket.AF_UNIX)
            self.sock.bind(str(self.sock_path))
        self.env = {
            **{k: v for k, v in os.environ.items()
               if k not in ('DOCKER_HOST', 'SATORI_AUTO_UPDATE')},
            'PATH': f'{bin_dir}:{os.environ["PATH"]}',
            'DOCKER_LOG': str(self.log),
            'STATE': str(self.state),
            'SATORI_DOCKER_SOCKET': str(self.sock_path),
        }

    def updater_exists(self, label=''):
        (self.state / 'updater').write_text('')
        (self.state / 'label').write_text(label + '\n')

    def run(self, **extra_env):
        self.log.write_text('')
        proc = subprocess.run([str(REPO / 'satori'), '1', 'restart'], cwd=self.dir,
                              env={**self.env, **extra_env}, capture_output=True,
                              text=True, timeout=30, check=True)
        self.out = proc.stdout
        self.calls = self.log.read_text().splitlines()
        return self

    def neuron_run(self):
        return next(c for c in self.calls if c.startswith('run ') and '--name satori-1' in c)

    def updater_run(self):
        return [c for c in self.calls if c.startswith('run ') and '--name satori-updater' in c]

    def close(self):
        if self.sock:
            self.sock.close()


@pytest.fixture
def launcher(tmp_path):
    lau = Launcher(tmp_path)
    yield lau
    lau.close()


def test_first_run_creates_the_pinned_scoped_updater(launcher):
    launcher.run()
    (run,) = launcher.updater_run()
    assert DIGEST in run
    assert '--scope satori' in run
    assert '--update-on-start' in run
    assert '--cooldown-delay 6h' in run
    assert f'-v {launcher.sock_path}:/var/run/docker.sock' in run
    assert '--label satori.updater.config=' in run and DIGEST in run.split('satori.updater.config=')[1]
    neuron = launcher.neuron_run()
    assert '--label com.centurylinklabs.watchtower.enable=true' in neuron
    assert '--label com.centurylinklabs.watchtower.scope=satori' in neuron
    assert '-e SATORI_UPDATER=1' in neuron
    assert 'docker.sock' not in neuron


def _config_label(launcher):
    launcher.run()
    (run,) = launcher.updater_run()
    return run.split('--label satori.updater.config=')[1].split(' -v ')[0]


def test_changed_config_recreates_the_updater(launcher):
    launcher.updater_exists('an older config')
    launcher.run()
    assert 'rm -f satori-updater' in launcher.calls
    assert len(launcher.updater_run()) == 1


def test_equal_config_only_starts_the_updater(launcher):
    label = _config_label(launcher)
    launcher.updater_exists(label)
    launcher.run()
    assert 'start satori-updater' in launcher.calls
    assert 'rm -f satori-updater' not in launcher.calls
    assert launcher.updater_run() == []


def test_off_is_remembered_and_never_removes_the_updater(launcher):
    launcher.updater_exists('whatever')
    launcher.run(SATORI_AUTO_UPDATE='0')
    assert (launcher.dir / '1' / 'auto-update').read_text().strip() == 'off'
    neuron = launcher.neuron_run()
    assert 'watchtower' not in neuron
    assert '-e SATORI_UPDATER=1' in neuron
    assert not any('satori-updater' in c and c.startswith(('rm', 'run', 'stop')) for c in launcher.calls)
    # a later run with no env stays off
    launcher.run()
    assert 'watchtower' not in launcher.neuron_run()
    assert launcher.updater_run() == []
    # and SATORI_AUTO_UPDATE=1 turns it back on
    launcher.run(SATORI_AUTO_UPDATE='1')
    assert (launcher.dir / '1' / 'auto-update').read_text().strip() == 'on'
    assert 'watchtower.enable=true' in launcher.neuron_run()


def test_missing_socket_warns_and_runs_no_updater(tmp_path):
    lau = Launcher(tmp_path, with_socket=False)
    lau.run()
    assert 'Warning' in lau.out and str(lau.sock_path) in lau.out
    assert lau.updater_run() == []
    assert 'watchtower.enable=true' in lau.neuron_run()


def test_socket_follows_docker_host(tmp_path):
    lau = Launcher(tmp_path)
    try:
        del lau.env['SATORI_DOCKER_SOCKET']
        lau.run(DOCKER_HOST=f'unix://{lau.sock_path}')
        (run,) = lau.updater_run()
        assert f'-v {lau.sock_path}:/var/run/docker.sock' in run
    finally:
        lau.close()


# ---- install.sh ----

INSTALL_DOCKER = r'''#!/bin/bash
# Logs every call. `ps` lists the names in $STATE/names, `inspect` prints the
# binds in $STATE/binds.
echo "$*" >> "$DOCKER_LOG"
case "$1" in
    ps) cat "$STATE/names" 2>/dev/null;;
    inspect) cat "$STATE/binds" 2>/dev/null;;
esac
exit 0
'''

FAKE_SATORI = '#!/bin/bash\necho "$PWD $*" >> "$SATORI_LOG"\n'

# The image has no curl: this one copies the file:// URL to the -o path.
FAKE_CURL = r'''#!/bin/bash
while [ $# -gt 0 ]; do
    case "$1" in -o) out="$2"; shift;; file://*) src="${1#file://}";; esac
    shift
done
cp "$src" "$out"
'''


def _install(tmp_path, names='', binds=''):
    """Run install.sh with a fake docker, curl and satori command; the
    neuron's home is tmp_path/home."""
    bin_dir, state, home = tmp_path / 'bin', tmp_path / 'state', tmp_path / 'home'
    for d in (bin_dir, state, home, tmp_path / 'installed'):
        d.mkdir()
    for name, text in (('docker', INSTALL_DOCKER), ('curl', FAKE_CURL)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    (tmp_path / 'satori').write_text(FAKE_SATORI)
    (state / 'names').write_text(names)
    (state / 'binds').write_text(binds)
    env = {
        **os.environ,
        'PATH': f'{bin_dir}:{os.environ["PATH"]}',
        'DOCKER_LOG': str(tmp_path / 'docker.log'),
        'SATORI_LOG': str(tmp_path / 'satori.log'),
        'STATE': str(state),
        'SATORI_HOME': str(home),
        'SATORI_INSTALL_DIR': str(tmp_path / 'installed'),
        'SATORI_WRAPPER_URL': f'file://{tmp_path / "satori"}',
    }
    proc = subprocess.run(['bash', str(REPO / 'install.sh')], env=env,
                          capture_output=True, text=True, timeout=30)
    log = tmp_path / 'satori.log'
    return proc, home, (log.read_text() if log.exists() else '')


@pytest.mark.parametrize('binds, where', [
    ('/work/satori-lite/1/wallet:/Satori/Neuron/wallet\n'
     '/work/satori-lite/1/config:/Satori/Neuron/config\n', '/work/satori-lite/1/wallet'),
    ('', 'the container itself'),
])
def test_install_stops_when_satori_1_keeps_its_wallet_elsewhere(tmp_path, binds, where):
    proc, home, ran = _install(tmp_path, names='satori-1\n', binds=binds)
    assert proc.returncode != 0
    assert where in proc.stdout and 'nothing was changed' in proc.stdout
    assert ran == ''
    assert not (tmp_path / 'installed' / 'satori').exists()
    assert not (home / '1').exists()


def test_install_goes_on_when_satori_1_keeps_its_wallet_here(tmp_path):
    home = tmp_path / 'home'
    proc, _, ran = _install(tmp_path, names='satori-1\n',
                            binds=f'{home}/1/config:/Satori/Neuron/config\n'
                                  f'{home}/1/wallet:/Satori/Neuron/wallet\n')
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert ran == f'{home} restart\n'


def test_install_goes_on_with_no_neuron_yet(tmp_path):
    proc, home, ran = _install(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert ran == f'{home} restart\n'


# ---- stop ----

def test_stop_only_stops(launcher):
    launcher.log.write_text('')
    proc = subprocess.run([str(REPO / 'satori'), '1', 'stop'], cwd=launcher.dir,
                          env=launcher.env, capture_output=True, text=True,
                          timeout=30, check=True)
    calls = launcher.log.read_text().splitlines()
    assert 'stop satori-1' in calls
    assert not any(c.startswith('rm') for c in calls), calls
    assert 'removed' not in proc.stdout


# ---- restart and the wallet ----

def _keys(folder, name='wallet.yaml', text='key\n'):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text)
    return folder


def _restart(launcher, names='satori-1\n', binds='', mounts=''):
    (launcher.state / 'names').write_text(names)
    (launcher.state / 'binds').write_text(binds)
    (launcher.state / 'mounts').write_text(mounts)
    launcher.log.write_text('')
    proc = subprocess.run([str(REPO / 'satori'), '1', 'restart'], cwd=launcher.dir,
                          env=launcher.env, capture_output=True, text=True, timeout=30)
    launcher.calls = launcher.log.read_text().splitlines()
    return proc


def _bind(folder):
    return f'{folder}:/Satori/Neuron/wallet\n'


def _refused(launcher, proc):
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert 'nothing was changed' in proc.stdout
    assert not any(c.split()[0] in ('stop', 'rm', 'run', 'pull', 'rename', 'cp', 'network')
                   for c in launcher.calls), launcher.calls
    assert 'docker rm' not in proc.stdout


def _went_on(launcher, proc):
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert 'rm satori-1' in launcher.calls
    launcher.neuron_run()


def _run_printed(launcher, proc):
    """Paste the printed commands into a shell, with the same fake docker."""
    lines = proc.stdout.splitlines()
    first = next(i for i, line in enumerate(lines) if line.startswith('  '))
    block = []
    for line in lines[first:]:
        block.append(line)
        if not line.endswith('\\'):
            break
    launcher.log.write_text('')
    done = subprocess.run(['bash', '-c', '\n'.join(block)], cwd='/', env=launcher.env,
                          capture_output=True, text=True, timeout=30)
    return done, launcher.log.read_text().splitlines()


@pytest.fixture
def spaced(tmp_path):
    folder = tmp_path / "my neuron's home"
    folder.mkdir()
    lau = Launcher(folder)
    yield lau
    lau.close()


def test_restart_refuses_a_wallet_inside_the_container(spaced):
    proc = _restart(spaced)
    _refused(spaced, proc)
    assert 'inside the container itself' in proc.stdout
    here = spaced.dir / '1' / 'wallet'
    assert not here.exists()
    _, calls = _run_printed(spaced, proc)
    assert calls[0] == f'cp satori-1:/Satori/Neuron/wallet/. {here}/'
    assert calls[1] == 'stop satori-1'
    assert calls[2].startswith('rename satori-1 satori-1-old-')
    assert here.is_dir()


def test_restart_never_has_a_copy_go_over_keys(spaced):
    here = _keys(spaced.dir / '1' / 'wallet')
    proc = _restart(spaced)
    _refused(spaced, proc)
    _, calls = _run_printed(spaced, proc)
    copy = next(c for c in calls if c.startswith('cp '))
    assert copy.split('wallet/. ')[1].startswith(f'{here}-from-satori-1-old-')
    assert (here / 'wallet.yaml').read_text() == 'key\n'


@pytest.mark.parametrize('here_has_keys', [True, False])
def test_restart_refuses_another_folder_with_keys(spaced, here_has_keys):
    there = _keys(spaced.dir / 'other place' / '1' / 'wallet')
    if here_has_keys:
        _keys(spaced.dir / '1' / 'wallet')
    proc = _restart(spaced, binds=_bind(there))
    _refused(spaced, proc)
    assert str(there) in proc.stdout and 'run restart from its folder' in proc.stdout
    assert ('new, empty wallet' in proc.stdout) != here_has_keys
    # the first command restarts from the old folder, on its wallet
    done, calls = _run_printed(spaced, proc)
    assert done.returncode == 0, done.stdout + done.stderr
    assert f'-v {there}:/Satori/Neuron/wallet' in ' '.join(calls)


@pytest.mark.parametrize('there', ['missing', 'empty', 'volume', 'windows', 'locked'])
def test_restart_refuses_when_it_cannot_keep_the_wallet(launcher, there):
    if there == 'volume':
        _keys(launcher.dir / '1' / 'wallet')
        binds = _bind('satori-wallet')
    elif there == 'windows':
        _keys(launcher.dir / '1' / 'wallet')
        binds = _bind('C:\\Users\\me\\1\\wallet')
    elif there == 'locked':
        if os.geteuid() == 0:
            pytest.skip('root can read any folder')
        _keys(launcher.dir / '1' / 'wallet')
        folder = _keys(launcher.dir / 'locked' / 'wallet')
        binds = _bind(folder)
        folder.parent.chmod(0)
    else:
        if there == 'empty':
            (launcher.dir / 'old' / '1' / 'wallet').mkdir(parents=True)
        binds = _bind(launcher.dir / 'old' / '1' / 'wallet')
    try:
        _refused(launcher, _restart(launcher, binds=binds))
    finally:
        if there == 'locked':
            (launcher.dir / 'locked').chmod(0o755)


@pytest.mark.parametrize('mounts', [
    '/Satori/Neuron/wallet|satori-wallet|/var/lib/docker/volumes/satori-wallet/_data\n',
    '/Satori/Neuron/wallet||{other}\n',
    '/Satori/Neuron||{other_parent}\n',
])
def test_restart_refuses_another_mounted_wallet(launcher, mounts):
    other = _keys(launcher.dir / 'other' / 'wallet')
    proc = _restart(launcher, mounts=mounts.format(other=other, other_parent=other.parent))
    _refused(launcher, proc)
    assert 'inside the container' not in proc.stdout


def test_restart_goes_on_with_its_own_folder(launcher):
    here = _keys(launcher.dir / '1' / 'wallet')
    _went_on(launcher, _restart(launcher, binds=_bind(here)))
    (launcher.dir / 'link').symlink_to(launcher.dir)
    _went_on(launcher, _restart(launcher, binds=_bind(launcher.dir / 'link' / '1' / 'wallet')))
    _went_on(launcher, _restart(launcher, mounts=f'/Satori/Neuron/wallet||{here}\n'))


@pytest.mark.parametrize('old_is_there', [False, True])
def test_restart_goes_on_when_only_this_folder_has_keys(launcher, old_is_there):
    _keys(launcher.dir / '1' / 'wallet', 'alias.yaml')
    old = launcher.dir / 'old' / '1' / 'wallet'
    if old_is_there:
        old.mkdir(parents=True)
    proc = _restart(launcher, binds=_bind(old))
    _went_on(launcher, proc)
    assert 'Note:' not in proc.stdout


def test_a_new_wallet_is_announced(launcher):
    proc = _restart(launcher, names='satori-10\n')
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.count('a new wallet will be made there') == 1
    launcher.neuron_run()
