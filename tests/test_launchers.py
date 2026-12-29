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
# the neuron's run one argument a line, to tell where each begins
case "$*" in "run -d --name satori-1 "*) printf '%s\n' "$@" > "$STATE/neuron-args";; esac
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
               if k not in ('DOCKER_HOST', 'SATORI_AUTO_UPDATE', 'SATORI_UI_BIND',
                            'SATORI_RELAY_PUBLIC_HOST')},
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


def test_ui_bind_is_remembered(launcher):
    # never given: every address, and nothing written
    launcher.run()
    assert '-p 24601:24601 ' in launcher.neuron_run()
    assert not (launcher.dir / '1' / 'ui-bind').exists()
    # given once: a later run with no env keeps it
    launcher.run(SATORI_UI_BIND='127.0.0.1')
    assert '-p 127.0.0.1:24601:24601 ' in launcher.neuron_run()
    launcher.run()
    assert '-p 127.0.0.1:24601:24601 ' in launcher.neuron_run()
    # and 0.0.0.0 opens it again
    launcher.run(SATORI_UI_BIND='0.0.0.0')
    launcher.run()
    assert '-p 0.0.0.0:24601:24601 ' in launcher.neuron_run()


# ---- a relay given by the line ----

HOST = 'SATORI_RELAY_PUBLIC_HOST'


@pytest.mark.parametrize('value', ['203.0.113.10', 'my relay', '[2001:db8::1]'])
def test_the_relay_host_is_passed_in_as_one_argument(launcher, value):
    launcher.run(**{HOST: value})
    args = (launcher.state / 'neuron-args').read_text().splitlines()
    assert args[args.index(f'{HOST}={value}') - 1] == '-e'
    assert args[-1] == 'satorinet/satori-lite:latest'


def test_no_relay_host_is_passed_in_when_none_is_given(launcher):
    launcher.run()
    assert HOST not in launcher.neuron_run()


def test_a_relay_given_by_the_line_keeps_the_page_on_this_machine(launcher):
    launcher.run(**{HOST: '203.0.113.10'})
    assert '-p 127.0.0.1:24601:24601 ' in launcher.neuron_run()
    launcher.run()      # `satori restart` with nothing
    assert '-p 127.0.0.1:24601:24601 ' in launcher.neuron_run()


def test_a_bind_given_with_the_relay_host_wins(launcher):
    launcher.run(SATORI_UI_BIND='0.0.0.0', **{HOST: '203.0.113.10'})
    assert '-p 0.0.0.0:24601:24601 ' in launcher.neuron_run()


def test_a_remembered_bind_wins_over_the_relay_hosts_default(launcher):
    launcher.run(SATORI_UI_BIND='0.0.0.0')
    launcher.run(**{HOST: '203.0.113.10'})
    assert '-p 0.0.0.0:24601:24601 ' in launcher.neuron_run()


@pytest.mark.parametrize('instance', ['1', '2'])
def test_relay_key_runs_the_images_file(launcher, instance):
    launcher.log.write_text('')
    subprocess.run([str(REPO / 'satori'), instance, 'relay-key'], cwd=launcher.dir, env=launcher.env,
                   capture_output=True, text=True, timeout=30, check=True)
    assert launcher.log.read_text().splitlines()[-1] == (
        f'exec satori-{instance} python /Satori/Neuron/relay_key.py')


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
# binds in $STATE/binds or the mounts in $STATE/mounts. A container's wallet
# folder is $STATE/<name>; without it `cp` finds nothing.
echo "$*" >> "$DOCKER_LOG"
case "$1" in
    ps) cat "$STATE/names" 2>/dev/null;;
    inspect) case "$*" in
            *AutoRemove*) cat "$STATE/autoremove" 2>/dev/null || echo false;;
            *.Mounts*) cat "$STATE/mounts" 2>/dev/null;;
            *) cat "$STATE/binds" 2>/dev/null;;
        esac;;
    stop) if grep -qx true "$STATE/autoremove" 2>/dev/null; then rm -rf "$STATE/$2"; fi;;
    rename) [ -e "$STATE/$2" ] && mv "$STATE/$2" "$STATE/$3";;
    cp) from="$STATE/${2%%:*}"
        [ -e "$from.broken" ] && { echo "Error response from daemon: broken" >&2; exit 1; }
        [ -d "$from" ] || { echo "Error response from daemon: Could not find the file" >&2; exit 1; }
        case "$2" in
            */.) [ "$3" = - ] || cp -R "$from/." "$3";;
            */wallet) [ "$3" = - ] || exit 0
                t="$(mktemp -d)"; cp -R "$from" "$t/wallet"; tar -C "$t" -cf - wallet; rm -rf "$t";;
            *) file="$from/${2#*:/Satori/Neuron/wallet/}"
                [ -f "$file" ] || exit 1
                [ "$3" = - ] && tar -C "${file%/*}" -cf - "${file##*/}";;
        esac;;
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


def _install(tmp_path, names='', binds='', mounts='', **extra_env):
    """Run install.sh with a fake docker, curl and satori command, from
    tmp_path/cwd; HOME is tmp_path/user and the neuron's home tmp_path/home."""
    bin_dir, state, home = tmp_path / 'bin', tmp_path / 'state', tmp_path / 'home'
    for d in (bin_dir, state, home, tmp_path / 'installed', tmp_path / 'user',
              tmp_path / 'cwd'):
        d.mkdir(exist_ok=True)
    for name, text in (('docker', INSTALL_DOCKER), ('curl', FAKE_CURL)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    (tmp_path / 'satori').write_text(FAKE_SATORI)
    (state / 'names').write_text(names)
    (state / 'binds').write_text(binds)
    (state / 'mounts').write_text(mounts)
    env = {
        **{k: v for k, v in os.environ.items() if k != 'SATORI_NEW_WALLET'},
        'HOME': str(tmp_path / 'user'),
        'PATH': f'{bin_dir}:{os.environ["PATH"]}',
        'DOCKER_LOG': str(tmp_path / 'docker.log'),
        'SATORI_LOG': str(tmp_path / 'satori.log'),
        'STATE': str(state),
        'SATORI_HOME': str(home),
        'SATORI_INSTALL_DIR': str(tmp_path / 'installed'),
        'SATORI_WRAPPER_URL': f'file://{tmp_path / "satori"}',
        **extra_env,
    }
    proc = subprocess.run(['bash', str(REPO / 'install.sh')], env=env, cwd=tmp_path / 'cwd',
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
    here = launcher.dir / '1' / 'wallet'
    assert f'kept its wallet in {old}; the new one uses {here}.' in proc.stdout


def test_a_new_wallet_is_announced(launcher):
    proc = _restart(launcher, names='satori-10\n')
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.count('a new wallet will be made there') == 1
    launcher.neuron_run()


def _untouched(tmp_path, proc, ran):
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert 'nothing was changed' in proc.stdout
    assert ran == ''
    assert not (tmp_path / 'installed' / 'satori').exists()
    calls = (tmp_path / 'docker.log').read_text().splitlines()
    assert not any(c.split()[0] in ('stop', 'rm', 'rename', 'update', 'run') for c in calls), calls
    assert 'docker rm' not in proc.stdout


def _paste(tmp_path, command):
    env = {**os.environ, 'PATH': f'{tmp_path / "bin"}:{os.environ["PATH"]}',
           'STATE': str(tmp_path / 'state'), 'DOCKER_LOG': str(tmp_path / 'paste.log')}
    subprocess.run(['bash', '-c', command], cwd='/', env=env, check=True,
                   capture_output=True, text=True, timeout=30)


def _printed(proc):
    lines = [line for line in proc.stdout.splitlines()
             if line.startswith('  ') and 'curl ' not in line]
    return '\n'.join(lines)


@pytest.mark.parametrize('here_has_keys', [False, True])
def test_install_gives_safe_commands_for_a_wallet_inside_satori_1(tmp_path, here_has_keys):
    wallet = tmp_path / 'home' / '1' / 'wallet'
    if here_has_keys:
        _keys(wallet, text='mine\n')
    _keys(tmp_path / 'state' / 'satori-1', text='inside\n')
    proc, _, ran = _install(tmp_path, names='satori-1\n')
    _untouched(tmp_path, proc, ran)
    assert 'the container itself' in proc.stdout and 'restart' not in proc.stdout
    _paste(tmp_path, _printed(proc))
    calls = (tmp_path / 'paste.log').read_text()
    assert 'stop satori-1\nrename satori-1 satori-1-old-' in calls
    if here_has_keys:
        assert (wallet / 'wallet.yaml').read_text() == 'mine\n'
        (saved,) = wallet.parent.glob('wallet-from-satori-1-old-*')
        assert (saved / 'wallet.yaml').read_text() == 'inside\n'
    else:
        assert (wallet / 'wallet.yaml').read_text() == 'inside\n'


def test_install_names_a_mounted_wallet_of_satori_1(tmp_path):
    proc, _, ran = _install(tmp_path, names='satori-1\n',
                            mounts='/Satori/Neuron/wallet|satori-wallet|/var/x\n')
    _untouched(tmp_path, proc, ran)
    assert 'keeps its wallet in satori-wallet' in proc.stdout


@pytest.mark.parametrize('place', [
    'user/.satori/wallet', 'cwd/1/wallet', 'user/1/wallet', 'user/satori-lite/1/wallet'])
def test_install_points_to_a_wallet_from_before(tmp_path, place):
    old = _keys(tmp_path / place, 'vault.yaml', 'old\n')
    wallet = tmp_path / 'home' / '1' / 'wallet'
    _keys(wallet, 'nostr.yaml', 'nostr\n')  # set aside, never copied over
    proc, _, ran = _install(tmp_path)
    _untouched(tmp_path, proc, ran)
    assert str(old) in proc.stdout and 'SATORI_NEW_WALLET=1 bash' in proc.stdout
    _paste(tmp_path, _printed(proc))
    assert (wallet / 'vault.yaml').read_text() == 'old\n'
    assert (old / 'vault.yaml').exists()
    (aside,) = wallet.parent.glob('wallet-aside-*')
    assert (aside / 'nostr.yaml').read_text() == 'nostr\n'
    proc, home, ran = _install(tmp_path)
    assert ran == f'{home} restart\n', proc.stdout


def test_install_points_to_the_wallet_of_a_satorineuron_container(tmp_path):
    _keys(tmp_path / 'state' / 'satorineuron', 'wallet.yaml', 'old\n')
    proc, home, ran = _install(tmp_path, names='satorineuron\n')
    _untouched(tmp_path, proc, ran)
    assert "container 'satorineuron'" in proc.stdout
    _paste(tmp_path, _printed(proc))
    assert (home / '1' / 'wallet' / 'wallet.yaml').read_text() == 'old\n'


def test_install_stops_when_it_cannot_look_in_a_container(tmp_path):
    (tmp_path / 'state').mkdir()
    (tmp_path / 'state' / 'satorineuron.broken').write_text('')
    proc, _, ran = _install(tmp_path, names='satorineuron\n')
    _untouched(tmp_path, proc, ran)


def test_install_makes_a_new_wallet_when_asked(tmp_path):
    _keys(tmp_path / 'user' / '.satori' / 'wallet')
    proc, home, ran = _install(tmp_path, SATORI_NEW_WALLET='1')
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert ran == f'{home} restart\n'


def test_install_rescues_the_old_container_without_looking_elsewhere(tmp_path):
    _keys(tmp_path / 'user' / '.satori' / 'wallet', text='other\n')
    _keys(tmp_path / 'state' / 'satori', text='rescued\n')
    proc, home, ran = _install(tmp_path, names='satori\n')
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (home / '1' / 'wallet' / 'wallet.yaml').read_text() == 'rescued\n'
    assert ran == f'{home} restart\n'


def test_install_looks_elsewhere_when_the_old_container_has_no_wallet(tmp_path):
    _keys(tmp_path / 'user' / '.satori' / 'wallet')
    proc, _, ran = _install(tmp_path, names='satori\n')
    _untouched(tmp_path, proc, ran)


@pytest.mark.parametrize('here, there, says', [
    ({'wallet.yaml': 'a\n', 'vault.yaml': 'b\n'}, {'wallet.yaml': 'a\n', 'vault.yaml': 'b\n'},
     'you can remove it'),
    ({'wallet.yaml': 'a\n'}, {'wallet.yaml': 'other\n'}, 'missing from'),
    ({'wallet.yaml': 'a\n'}, {'wallet.yaml': 'a\n', 'vault.yaml': 'b\n'}, 'missing from'),
    ({'alias.yaml': 'a\n', 'nostr.yaml': 'n\n'}, {'alias.yaml': 'a\n', 'nostr.yaml': 'm\n'},
     'missing from'),
    ({'wallet.yaml': 'a\n'}, {'wallet.yaml': 'a\n', 'wallet.yaml.bak': 'old\n'}, 'missing from'),
    ({'wallet.yaml': 'a\n'}, {'wallet.yaml': 'a\n', 'backup_1/wallet.yaml': 'old\n'},
     'missing from'),
    ({'wallet.yaml': 'a\n', 'backup_1/wallet.yaml': 'b\n'},
     {'wallet.yaml': 'a\n', 'backup_1/wallet.yaml': 'c\n'}, 'missing from'),
    ({'wallet.yaml': 'a\n', 'backup_1/wallet.yaml': 'b\n'},
     {'wallet.yaml': 'a\n', 'backup_1/wallet.yaml': 'b\n'}, 'you can remove it'),
    ({'wallet.yaml': 'a\n'}, {}, 'could be compared'),
])
def test_install_only_lets_an_identical_old_container_go(tmp_path, here, there, says):
    for folder, files in ((tmp_path / 'home' / '1' / 'wallet', here),
                          (tmp_path / 'state' / 'satori', there)):
        folder.mkdir(parents=True)
        for name, text in files.items():
            (folder / name).parent.mkdir(exist_ok=True)
            (folder / name).write_text(f'secret-{text}')
    proc, home, ran = _install(tmp_path, names='satori\n')
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert ran == f'{home} restart\n'
    assert says in proc.stdout and 'secret-' not in proc.stdout + proc.stderr
    removable = says == 'you can remove it'
    assert ('you can remove it' in proc.stdout) == removable
    assert ('docker rm' in proc.stdout) == removable
    if not removable:
        assert proc.stdout.count('do not remove it') == 2


# ---- start and the wallet ----

def _satori(launcher, *args, binds=''):
    (launcher.state / 'binds').write_text(binds)
    launcher.log.write_text('')
    proc = subprocess.run([str(REPO / 'satori'), '1', *args], cwd=launcher.dir,
                          env=launcher.env, capture_output=True, text=True, timeout=30)
    launcher.calls = launcher.log.read_text().splitlines()
    return proc


@pytest.mark.parametrize('args', [['start'], []])
def test_start_does_not_bring_back_a_gone_wallet_folder(launcher, args):
    gone = launcher.dir / 'old' / '1' / 'wallet'
    proc = _satori(launcher, *args, binds=_bind(gone))
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert str(gone) in proc.stdout and 'is gone' in proc.stdout
    assert '1 restart' in proc.stdout
    assert not any(c.split()[0] in ('start', 'run', 'exec', 'pull', 'stop', 'rm')
                   for c in launcher.calls), launcher.calls
    assert not gone.exists()


@pytest.mark.parametrize('args', [['start'], []])
def test_start_goes_on_with_an_existing_folder(launcher, args):
    empty = launcher.dir / 'old' / '1' / 'wallet'
    empty.mkdir(parents=True)
    for binds in (_bind(empty), _bind('satori-wallet'), ''):
        proc = _satori(launcher, *args, binds=binds)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert 'start satori-1' in launcher.calls


def test_install_stops_without_a_temporary_file(tmp_path):
    (tmp_path / 'bin').mkdir()
    (tmp_path / 'bin' / 'mktemp').write_text('#!/bin/bash\nexit 1\n')
    (tmp_path / 'bin' / 'mktemp').chmod(0o755)
    proc, home, ran = _install(tmp_path, names='satori\n')
    _untouched(tmp_path, proc, ran)
    assert not (home / '1').exists()


def test_install_removes_its_temporary_file(tmp_path):
    (tmp_path / 'tmp').mkdir()
    (tmp_path / 'bin').mkdir()
    fake = tmp_path / 'bin' / 'mktemp'
    fake.write_text(f'#!/bin/bash\n: > {tmp_path}/tmp/err\necho {tmp_path}/tmp/err\n')
    fake.chmod(0o755)
    proc, _, _ = _install(tmp_path, names='satori\n')
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not (tmp_path / 'tmp' / 'err').exists()
    assert 'satori-install-cp.err' not in (REPO / 'install.sh').read_text()


@pytest.mark.parametrize('mounted', [False, True])
def test_install_stops_satorineuron_before_any_copy(tmp_path, mounted):
    old = _keys(tmp_path / 'user' / '.satori' / 'wallet', text='old\n')
    _keys(tmp_path / 'state' / 'satorineuron', text='old\n')
    proc, home, ran = _install(tmp_path, names='satorineuron\n',
                               binds=_bind(old) if mounted else '')
    _untouched(tmp_path, proc, ran)
    commands = _printed(proc).splitlines()
    assert len(commands) == (1 if mounted else 2), proc.stdout  # the same folder once
    for command in commands:
        assert command.startswith('  docker update --restart=no satorineuron && '
                                  'docker stop satorineuron && '), command
    assert 'docker rm' not in proc.stdout
    _paste(tmp_path, commands[-1])
    assert (home / '1' / 'wallet' / 'wallet.yaml').read_text() == 'old\n'


@pytest.mark.parametrize('other_place', [False, True])
def test_install_saves_a_self_removing_satorineuron_before_stopping_it(tmp_path, other_place):
    if other_place:
        _keys(tmp_path / 'user' / '.satori' / 'wallet', text='other\n')
    _keys(tmp_path / 'state' / 'satorineuron', text='inside\n')
    (tmp_path / 'state' / 'autoremove').write_text('true\n')
    proc, home, ran = _install(tmp_path, names='satorineuron\n')
    _untouched(tmp_path, proc, ran)
    assert 'may remove itself' in proc.stdout
    _paste(tmp_path, _printed(proc).splitlines()[-1])
    assert not (tmp_path / 'state' / 'satorineuron').exists()
    assert (home / '1' / 'wallet' / 'wallet.yaml').read_text() == 'inside\n'
    (spare,) = (home / '1').glob('wallet-from-satorineuron-*')
    assert (spare / 'wallet.yaml').read_text() == 'inside\n'


@pytest.mark.parametrize('set_home', [True, False])
def test_install_new_wallet_command_keeps_a_set_home(tmp_path, set_home):
    _keys(tmp_path / 'user' / '.satori' / 'wallet')
    home = tmp_path / 'my home'
    proc, _, ran = _install(tmp_path, SATORI_HOME=str(home) if set_home else '')
    assert proc.returncode == 1 and ran == '', proc.stdout + proc.stderr
    command = next(line for line in proc.stdout.splitlines() if line.startswith('  curl '))
    assert command.endswith(f"| SATORI_HOME='{home}' SATORI_NEW_WALLET=1 bash" if set_home
                            else 'install.sh | SATORI_NEW_WALLET=1 bash'), command


def test_install_looks_in_the_old_container_when_other_key_files_are_here(tmp_path):
    wallet = _keys(tmp_path / 'home' / '1' / 'wallet', 'nostr.yaml', 'nostr\n')
    _keys(tmp_path / 'state' / 'satori', text='old\n')
    proc, _, ran = _install(tmp_path, names='satori\n')
    _untouched(tmp_path, proc, ran)
    assert "Found in container 'satori'" in proc.stdout
    _paste(tmp_path, _printed(proc))
    assert (wallet / 'wallet.yaml').read_text() == 'old\n'
    (aside,) = wallet.parent.glob('wallet-aside-*')
    assert (aside / 'nostr.yaml').read_text() == 'nostr\n'
