"""satori.bat never loses or silently swaps a wallet.

The real satori.bat runs in cmd with a fake docker.exe (fake_docker.c): on
Windows as it is, or in Wine when SATORI_TEST_WINE=1. FAKE_DOCKER_EXE names a
built fake, else gcc builds one. Elsewhere the tests are skipped."""
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
WINE = os.environ.get('SATORI_TEST_WINE') == '1'
DRIVE_C = '/wp/drive_c'
WALLET = '/Satori/Neuron/wallet'

pytestmark = pytest.mark.skipif(not (WINE or os.name == 'nt'),
                                reason='needs cmd: Windows or Wine')


def win(path):
    """The path as cmd knows it."""
    if WINE:
        return 'C:' + str(path)[len(DRIVE_C):].replace('/', '\\')
    return str(path)


@pytest.fixture(scope='session')
def fake_exe(tmp_path_factory):
    exe = os.environ.get('FAKE_DOCKER_EXE')
    if exe:
        return Path(exe)
    # a failure, not a skip: CI must not pass with nothing run
    if not shutil.which('gcc'):
        pytest.fail('no FAKE_DOCKER_EXE and no gcc to build the fake docker')
    exe = tmp_path_factory.mktemp('fake') / 'docker.exe'
    subprocess.run(['gcc', '-o', str(exe), str(REPO / 'tests' / 'fake_docker.c')],
                   check=True)
    return exe


class Box:
    """A user's machine: a folder to run satori.bat from, and a fake docker."""

    def __init__(self, root, exe):
        self.root = root
        for name in ('bin', 'state', 'appdata'):
            (root / name).mkdir()
        shutil.copy(exe, root / 'bin' / 'docker.exe')
        self.home = self.folder('my folder & co (1)')

    def folder(self, name):
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / 'satori.bat', path / 'satori.bat')
        return path

    def keys(self, folder, name='wallet.yaml'):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text('keys of ' + str(folder))

    def state(self, name, *lines):
        # LF only, as docker prints
        (self.root / 'state' / name).write_bytes(
            ''.join(line + '\n' for line in lines).encode())

    def container(self, wallet=None, name='satori-1'):
        """A container; wallet is the source of its wallet bind."""
        self.state('names', 'satori-10', name)
        binds = [win(self.home / '1' / 'config') + ':/Satori/Neuron/config']
        if wallet is not None:
            source = win(wallet) if isinstance(wallet, Path) else wallet
            binds.append(source + ':' + WALLET)
        self.state('binds', *binds)

    def _cmd(self, lines, cwd):
        wrapper = self.root / 'wrapper.cmd'
        head = ['@echo off',
                'set "PATH=%s;%%PATH%%"' % win(self.root / 'bin'),
                'set "FAKE_DOCKER=%s"' % win(self.root / 'state'),
                'set "APPDATA=%s"' % win(self.root / 'appdata'),
                # the path is UTF-8 here; satori.bat starts in the usual page
                'chcp 65001 >nul 2>&1',
                'cd /d "%s"' % win(cwd),
                'chcp 437 >nul 2>&1']
        wrapper.write_bytes('\r\n'.join(head + lines + ['']).encode())
        cmd = ['wine', 'cmd', '/c'] if WINE else ['cmd', '/c']
        done = subprocess.run(cmd + [win(wrapper)], cwd=self.root,
                              stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=60)
        out = (done.stdout + done.stderr).decode('utf-8', 'replace')
        return done.returncode, out.replace('\r\n', '\n')

    def run(self, *args, cwd=None, script=None, env=()):
        """satori.bat through `call`, so the code is what a caller sees."""
        cwd = cwd or self.home
        script = '"%s"' % win(script) if script else 'satori.bat'
        lines = ['set "%s"' % pair for pair in env]
        lines += ['call %s %s' % (script, ' '.join(args)),
                  'exit /b %errorlevel%']
        return self._cmd(lines, cwd)

    def paste(self, out, cwd=None):
        """Run the commands satori.bat printed, as a user would in cmd."""
        return self._cmd(commands(out), cwd or self.home)

    def calls(self):
        log = self.root / 'state' / 'log'
        return log.read_text(errors='replace').splitlines() if log.exists() else []

    def clear(self):
        (self.root / 'state' / 'log').unlink(missing_ok=True)

    def assert_untouched(self):
        """Nothing was stopped, removed, renamed, pulled or run."""
        changed = [call for call in self.calls()
                   if call.split()[0] not in ('info', 'ps', 'inspect', 'start')]
        assert not changed, changed
        assert 'start satori-1' not in self.calls()


def commands(out):
    return [line[2:].rstrip() for line in out.splitlines() if line.startswith('  ')]


def again(box, *args, script=None):
    """The printed line that runs satori.bat again."""
    return '"%s" %s' % (win(script or box.home / 'satori.bat'), ' '.join(args))


def cd(folder):
    return 'cd /d "%s"' % win(folder)


def assert_says_cmd(out):
    """Each block of commands is preceded by where to run it."""
    lines = out.splitlines()
    starts = [i for i, line in enumerate(lines)
              if line.startswith('  ') and not lines[i - 1].startswith('  ')]
    assert starts, out
    for i in starts:
        assert lines[i - 1] == ('Run these in Command Prompt '
                                '(in PowerShell, type cmd first):'), out


def mounted(box):
    """The docker run that made the neuron."""
    return next(c for c in box.calls() if c.startswith('run -d --name satori-1 '))


@pytest.fixture
def box(tmp_path, fake_exe):
    if not WINE:
        yield Box(tmp_path, fake_exe)
        return
    root = Path(tempfile.mkdtemp(prefix='t', dir=DRIVE_C))
    yield Box(root, fake_exe)
    shutil.rmtree(root, ignore_errors=True)


def test_every_line_ends_with_crlf():
    data = (REPO / 'satori.bat').read_bytes()
    assert data.count(b'\n') == data.count(b'\r\n')


# ---- restart: the wallet the new container gets ----

def test_restart_with_the_wallet_here_goes_on(box):
    box.keys(box.home / '1' / 'wallet')
    box.container(box.home / '1' / 'wallet')
    code, out = box.run('restart')
    assert code == 0, out
    assert 'rm satori-1' in box.calls()
    assert '-v %s:%s' % (win(box.home / '1' / 'wallet'), WALLET) in mounted(box)


def test_restart_ignores_case_slashes_and_mode(box):
    box.keys(box.home / '1' / 'wallet')
    there = win(box.home / '1' / 'wallet').upper().replace('\\', '/')
    box.container(there)
    box.state('binds', there + ':' + WALLET + ':rw')
    code, out = box.run('restart')
    assert code == 0, out
    assert 'rm satori-1' in box.calls()


def test_restart_without_a_container_goes_on(box):
    box.state('names', 'satori-10', 'xsatori-1')
    code, out = box.run('restart')
    assert code == 0, out
    assert not any(c.startswith('inspect -f {{range') for c in box.calls())
    assert mounted(box)


def test_restart_with_the_wallet_inside_the_container_refuses(box):
    box.container(None)
    code, out = box.run('restart')
    assert code == 1, out
    box.assert_untouched()
    here = win(box.home / '1' / 'wallet')
    lines = commands(out)
    assert lines[0] == 'mkdir "%s"' % here
    assert lines[1] == 'docker cp satori-1:%s/. "%s"' % (WALLET, here)
    assert lines[2] == 'docker stop satori-1'
    assert lines[3].startswith('docker rename satori-1 satori-1-old-')
    assert lines[4:] == [cd(box.home), again(box, 'restart')]
    assert_says_cmd(out)
    assert not (box.home / '1').exists()
    box.clear()
    box.paste(out)
    assert (box.home / '1' / 'wallet').is_dir()
    assert any(c.startswith('cp satori-1:') and c.endswith(here) for c in box.calls())
    calls = box.calls()
    renamed = next(i for i, c in enumerate(calls)
                   if c.startswith('rename satori-1 satori-1-old-'))
    assert 'rm satori-1' not in calls[:renamed]


def test_a_bind_of_a_longer_folder_is_not_the_wallet(box):
    box.container(None)
    box.state('binds', win(box.home) + ':' + WALLET + '-backup')
    code, out = box.run('restart')
    assert code == 1, out
    assert 'inside the container' in out
    box.assert_untouched()


@pytest.mark.parametrize('name', ['wallet.yaml', 'wallet.yaml.bak'])
def test_the_copy_never_goes_into_a_folder_with_wallet_files(box, name):
    box.keys(box.home / '1' / 'wallet', name)
    box.container(None)
    code, out = box.run('restart')
    assert code == 1, out
    box.assert_untouched()
    here = win(box.home / '1' / 'wallet')
    lines = commands(out)
    assert lines[1].startswith(
        'docker cp satori-1:%s/. "%s-from-satori-1-old-' % (WALLET, here))
    assert len(lines) == 4
    assert 'restart here uses %s' % here in out


@pytest.mark.parametrize('here_has_keys', [False, True])
def test_restart_from_another_folder_names_the_right_one(box, here_has_keys):
    other = box.folder('other & place (2)')
    box.keys(box.home / '1' / 'wallet')
    if here_has_keys:
        box.keys(other / '1' / 'wallet')
    box.container(box.home / '1' / 'wallet')
    code, out = box.run('restart', cwd=other)
    assert code == 1, out
    box.assert_untouched()
    lines = commands(out)
    # this script, not whatever copy the other folder has
    script = other / 'satori.bat'
    assert lines[:2] == [cd(box.home), again(box, 'restart', script=script)]
    assert_says_cmd(out)
    assert lines[2] == 'docker stop satori-1'
    assert lines[3].startswith('docker rename satori-1 satori-1-old-')
    assert lines[4:] == [cd(other), again(box, 'restart', script=script)]
    assert ('new, empty wallet' in out) is not here_has_keys
    # the first two lines, pasted, restart on the wallet the container had
    box.clear()
    box.paste('\n'.join('  ' + line for line in lines[:2]), cwd=other)
    assert '-v %s:%s' % (win(box.home / '1' / 'wallet'), WALLET) in mounted(box)


@pytest.mark.parametrize('name', ['tools (x86) & more', 'R&D'])
def test_a_script_kept_elsewhere_is_called_by_its_full_path(box, name):
    tools = box.folder(name)
    box.container(None)
    code, out = box.run('restart', script=tools / 'satori.bat')
    assert code == 1, out
    assert commands(out)[-1] == again(box, 'restart', script=tools / 'satori.bat')
    box.container(box.home / '1' / 'wallet')
    box.clear()
    box.paste('  ' + commands(out)[-1])
    assert 'rm satori-1' in box.calls()


def test_a_moved_folder_goes_on(box):
    box.keys(box.home / '1' / 'wallet')
    box.container(box.root / 'was here' / '1' / 'wallet')
    code, out = box.run('restart')
    assert code == 0, out
    line = next(s for s in out.splitlines() if 'no longer exists' in s)
    assert win(box.root / 'was here') in line and win(box.home) in line
    assert 'rm satori-1' in box.calls()


@pytest.mark.parametrize('there', [
    'Q:\\satori\\1\\wallet',            # a drive that is not connected
    '\\\\nas\\share\\satori\\1\\wallet',  # a share that cannot be reached
    '/mnt/c/satori/1/wallet',           # made from WSL
    'walletvolume',                     # a docker volume
])
def test_a_wallet_that_cannot_be_looked_at_is_not_a_moved_one(box, there):
    box.keys(box.home / '1' / 'wallet')
    box.container(there)
    code, out = box.run('restart')
    assert code == 1, out
    assert there in out
    box.assert_untouched()


@pytest.mark.parametrize('command', ['ps', 'inspect'])
def test_restart_refuses_when_docker_cannot_be_asked(box, command):
    box.keys(box.home / '1' / 'wallet')
    box.container(box.home / '1' / 'wallet')
    box.state('fail-' + command)
    code, out = box.run('restart')
    assert code == 1, out
    assert 'nothing was changed' in out
    box.assert_untouched()


def test_restart_refuses_a_folder_cmd_cannot_handle(box):
    home = box.folder('wow! it works!')
    box.state('names', 'satori-10')
    code, out = box.run('restart', cwd=home)
    assert code == 1, out
    assert 'exclamation mark' in out and 'wow! it works!' in out
    assert 'Press any key' not in out
    box.assert_untouched()
    assert not (home / '1').exists()


@pytest.mark.skipif(WINE, reason="Wine's findstr has no [0-9], so no instance number")
def test_the_commands_name_the_instance(box):
    box.state('names', 'satori-2')
    box.state('binds')
    code, out = box.run('2', 'restart')
    assert code == 1, out
    assert 'docker stop satori-2' in commands(out)
    assert commands(out)[-1] == again(box, '2', 'restart')
    box.assert_untouched()


# ---- start and bare: a wallet folder that is gone ----

def stopped(box, wallet):
    box.container(wallet)
    box.state('running')


@pytest.mark.parametrize('args', [['start'], []])
@pytest.mark.parametrize('there', ['gone', 'Q:\\satori\\1\\wallet',
                                   '\\\\nas\\share\\1\\wallet'])
def test_nothing_starts_on_a_wallet_folder_that_is_gone(box, args, there):
    if there == 'gone':
        there = win(box.root / 'was here' / '1' / 'wallet')
    stopped(box, there)
    code, out = box.run(*args)
    assert code == 1, out
    assert there in out and 'nothing was started' in out
    assert commands(out) == [again(box, 'restart')]
    assert_says_cmd(out)
    assert ('Press any key' in out) is not bool(args)   # a double click
    box.assert_untouched()
    assert not any(c.startswith(('start ', 'exec ')) for c in box.calls())


@pytest.mark.parametrize('args', [['start'], []])
@pytest.mark.parametrize('there', ['here', '/mnt/c/satori/1/wallet',
                                   'walletvolume', None])
def test_a_wallet_that_is_there_or_not_a_windows_folder_starts(box, args, there):
    if there == 'here':
        there = box.home / '1' / 'wallet'
        box.keys(there)
    stopped(box, there)
    code, out = box.run(*args)
    assert code == 0, out
    assert 'start satori-1' in box.calls()


# ---- the web page's bind ----

def test_the_ui_bind_is_remembered(box):
    def run(*env):
        box.clear()
        code, out = box.run('restart', env=env)
        assert code == 0, out
        return mounted(box)

    assert '-p 24601:24601 ' in run()
    assert not (box.home / '1' / 'ui-bind').exists()
    assert '-p 127.0.0.1:24601:24601 ' in run('SATORI_UI_BIND=127.0.0.1')
    assert '-p 127.0.0.1:24601:24601 ' in run()
    run('SATORI_UI_BIND=0.0.0.0')
    assert '-p 0.0.0.0:24601:24601 ' in run()


# ---- a relay given by the line ----

HOST = 'SATORI_RELAY_PUBLIC_HOST'


def restart(box, *env):
    box.clear()
    code, out = box.run('restart', env=env)
    assert code == 0, out
    return mounted(box)


@pytest.mark.parametrize('value', ['203.0.113.10', 'my relay', 'a&b', '[2001:db8::1]'])
def test_the_relay_host_is_passed_in_as_one_argument(box, value):
    restart(box, '%s=%s' % (HOST, value))
    args = (box.root / 'state' / 'neuron-args').read_text().splitlines()
    assert args[args.index('%s=%s' % (HOST, value)) - 1] == '-e'
    assert args[-1] == 'satorinet/satori-lite:latest'


def test_no_relay_host_is_passed_in_when_none_is_given(box):
    assert HOST not in restart(box)


def test_a_relay_given_by_the_line_keeps_the_page_on_this_computer(box):
    assert '-p 127.0.0.1:24601:24601 ' in restart(box, HOST + '=203.0.113.10')
    assert '-p 127.0.0.1:24601:24601 ' in restart(box)


def test_a_bind_given_with_the_relay_host_wins(box):
    assert '-p 0.0.0.0:24601:24601 ' in restart(box, 'SATORI_UI_BIND=0.0.0.0', HOST + '=203.0.113.10')


def test_a_remembered_bind_wins_over_the_relay_hosts_default(box):
    restart(box, 'SATORI_UI_BIND=0.0.0.0')
    assert '-p 0.0.0.0:24601:24601 ' in restart(box, HOST + '=203.0.113.10')


@pytest.mark.parametrize('args, name', [
    (('relay-key',), 'satori-1'),
    pytest.param(('2', 'relay-key'), 'satori-2', marks=pytest.mark.skipif(
        WINE, reason="Wine's findstr has no [0-9], so no instance number")),
])
def test_relay_key_runs_the_images_file(box, args, name):
    code, out = box.run(*args)
    assert code == 0, out
    assert box.calls()[-1] == 'exec %s python /Satori/Neuron/relay_key.py' % name


# ---- stop ----

def test_stop_keeps_the_container(box):
    box.container(None)     # its wallet would be lost with it
    code, out = box.run('stop')
    assert code == 0, out
    assert 'Satori neuron 1 stopped' in out and 'removed' not in out
    assert box.calls()[1:] == ['stop satori-1']


# ---- a new container with no keys here ----

NOTE = 'so a new wallet will be made there'


def old_install(box):
    old = box.root / 'appdata' / 'Satori' / 'wallet'
    box.keys(old)
    return old


def nothing_yet(box):
    """No container: docker start fails, as it does for a missing one."""
    box.state('names', 'satori-10')
    box.state('fail-start')


@pytest.mark.parametrize('args', [['restart'], []])
def test_an_old_install_is_not_left_behind(box, args):
    old = old_install(box)
    nothing_yet(box)
    code, out = box.run(*args)
    assert code == 1, out
    box.assert_untouched()
    assert not (box.home / '1').exists()
    here = win(box.home / '1' / 'wallet')
    assert_says_cmd(out)
    assert ('Press any key' in out) is not bool(args)
    assert commands(out) == [
        'docker stop satorineuron',
        'mkdir "%s"' % here,
        'copy "%s\\*" "%s"' % (win(old), here),
        cd(box.home),
        again(box, *args).rstrip()]
    # pasted, they bring the wallet here and the neuron is made with it
    box.clear()
    code, out = box.paste(out)
    assert (box.home / '1' / 'wallet' / 'wallet.yaml').read_text() == 'keys of %s' % old
    assert mounted(box) and NOTE not in out


def test_other_wallet_files_here_are_moved_aside_first(box):
    old_install(box)
    box.keys(box.home / '1' / 'wallet', 'wallet.yaml.bak')
    nothing_yet(box)
    code, out = box.run('restart')
    assert code == 1, out
    assert commands(out)[1].startswith(
        'move "%s" ' % win(box.home / '1' / 'wallet'))
    box.paste(out)
    wallets = box.home / '1'
    assert (wallets / 'wallet' / 'wallet.yaml').exists()
    assert list(wallets.glob('wallet-aside-*/wallet.yaml.bak'))


@pytest.mark.parametrize('args', [['restart'], []])
def test_a_new_wallet_can_be_asked_for(box, args):
    old_install(box)
    nothing_yet(box)
    code, out = box.run(*args, env=['SATORI_NEW_WALLET=1'])
    assert code == 0, out
    assert mounted(box) and NOTE in out


@pytest.mark.parametrize('args', [['restart'], []])
def test_a_first_install_is_told_its_wallet_is_new(box, args):
    nothing_yet(box)
    code, out = box.run(*args)
    assert code == 0, out
    assert NOTE in out and win(box.home / '1' / 'wallet') in out
    assert mounted(box)
    assert 'Press any key' not in out
    assert any(c.startswith('exec ') for c in box.calls()) is (not args)


def test_keys_here_need_no_note(box):
    old_install(box)
    box.keys(box.home / '1' / 'wallet', 'vault.yaml')
    nothing_yet(box)
    code, out = box.run('restart')
    assert code == 0, out
    assert NOTE not in out and mounted(box)


def test_a_container_that_will_not_start_is_no_new_install(box):
    old_install(box)
    stopped(box, None)
    box.state('fail-start')
    code, out = box.run()
    assert 'older Satori neuron' not in out


def test_bare_makes_nothing_in_a_folder_cmd_cannot_handle(box):
    home = box.folder('wow! it works!')
    nothing_yet(box)
    code, out = box.run(cwd=home)
    assert code == 1, out
    assert 'exclamation mark' in out and 'Press any key' in out
    box.assert_untouched()


# ---- docker writes UTF-8 ----

@pytest.mark.skipif(WINE, reason="Wine's cmd reads a file as ANSI, whatever chcp says")
def test_a_folder_with_accents_is_read_as_it_is(box):
    home = box.folder('Jos\u00e9 M\u00fcller')
    box.keys(home / '1' / 'wallet')
    box.container(home / '1' / 'wallet')
    code, out = box.run('restart', cwd=home)
    assert code == 0, out
    assert 'no longer exists' not in out and 'rm satori-1' in box.calls()


# ---- a wallet in a folder restart cannot be run from ----

def test_the_old_script_s_cut_path_is_brought_here(box):
    # it set DATA_DIR unquoted: from R&D it mounted and filled R\\wallet
    home = box.folder('R&D')
    there = box.root / 'R' / 'wallet'
    for name in ('wallet.yaml', 'vault.yaml'):
        box.keys(there, name)
    box.container(there)
    code, out = box.run('restart', cwd=home)
    assert code == 1, out
    box.assert_untouched()
    assert_says_cmd(out)
    here = win(home / '1' / 'wallet')
    lines = commands(out)
    assert lines[:3] == ['docker stop satori-1', 'mkdir "%s"' % here,
                         'copy "%s\\*" "%s"' % (win(there), here)]
    assert lines[3].startswith('docker rename satori-1 satori-1-old-')
    assert lines[4:] == [cd(home),
                         again(box, 'restart', script=home / 'satori.bat')]
    assert 'new, empty wallet' not in out
    box.clear()
    code, pasted = box.paste(out, cwd=home)
    assert NOTE not in pasted
    for name in ('wallet.yaml', 'vault.yaml'):
        assert (home / '1' / 'wallet' / name).read_bytes() == (there / name).read_bytes()
    assert '-v %s:%s' % (here, WALLET) in mounted(box)


def test_no_copy_over_other_wallet_files(box):
    there = box.root / 'R' / 'wallet'
    box.keys(there)
    box.keys(box.home / '1' / 'wallet', 'wallet.yaml.bak')
    box.container(there)
    code, out = box.run('restart')
    assert code == 1, out
    assert not any(line.startswith('copy ') for line in commands(out))
    box.assert_untouched()


# ---- one folder written in other ways ----

def forms(path):
    drive, rest = win(path)[0].lower(), win(path)[2:].replace('\\', '/')
    return [prefix + drive + rest for prefix in
            ('/run/desktop/mnt/host/', '/host_mnt/', '/mnt/host/')]


@pytest.mark.parametrize('form', [0, 1, 2])
def test_docker_desktop_s_name_for_this_folder(box, form):
    box.keys(box.home / '1' / 'wallet')
    box.container(forms(box.home / '1' / 'wallet')[form])
    code, out = box.run('restart')
    assert code == 0, out
    assert 'no longer exists' not in out and 'rm satori-1' in box.calls()


@pytest.mark.parametrize('form', [0, 1, 2])
def test_docker_desktop_s_name_for_a_folder_that_is_gone(box, form):
    gone = box.root / 'gone' / '1' / 'wallet'
    stopped(box, forms(gone)[form])
    code, out = box.run('start')
    assert code == 1, out
    assert win(gone).lower() in out.lower()
    assert 'start satori-1' not in box.calls()


def test_a_doubled_backslash_is_the_same_folder(box):
    box.keys(box.home / '1' / 'wallet')
    box.container(win(box.home) + '\\\\1\\wallet')
    code, out = box.run('restart')
    assert code == 0, out
    assert 'no longer exists' not in out and 'rm satori-1' in box.calls()


@pytest.mark.skipif(WINE, reason='Wine runs as root, which may list anything')
def test_a_folder_we_may_not_list_is_not_a_moved_one(box):
    box.keys(box.home / '1' / 'wallet')
    locked = box.root / 'locked'
    locked.mkdir()
    box.container(locked / '1' / 'wallet')
    deny = '%s:(RD)' % os.environ['USERNAME']
    subprocess.run(['icacls', str(locked), '/deny', deny], check=True,
                   capture_output=True)
    try:
        code, out = box.run('restart')
    finally:
        subprocess.run(['icacls', str(locked), '/remove:d',
                        os.environ['USERNAME']], check=True, capture_output=True)
    assert code == 1, out
    box.assert_untouched()


# ---- only the first neuron can be the old one ----

def test_a_neuron_that_has_its_own_folder_is_not_asked_about_the_old_one(box):
    old_install(box)
    box.container(box.home / '1' / 'wallet')
    code, out = box.run('restart')
    assert code == 0, out
    assert 'older Satori neuron' not in out and NOTE in out


@pytest.mark.skipif(WINE, reason="Wine's findstr has no [0-9], so no instance number")
def test_a_second_instance_is_not_asked_about_the_old_one(box):
    old_install(box)
    nothing_yet(box)
    code, out = box.run('2', 'restart')
    assert code == 0, out
    assert 'older Satori neuron' not in out and NOTE in out
