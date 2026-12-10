"""The CLI's masked password prompt reads the terminal a byte at a time; a
character outside ASCII comes as several bytes and must be kept whole."""
import os
import pty
import sys

import pytest

sys.path.insert(0, '/Satori/Neuron')


@pytest.fixture
def cli(monkeypatch):
    try:
        import cli as module
    except Exception as e:                       # no terminal modules here
        pytest.skip(f'cli does not import here: {e}')
    master, slave = pty.openpty()
    monkeypatch.setattr(module, '_original_stdin_fd', slave)
    monkeypatch.setattr(module, 'console_write', lambda msg: None)
    module.master = master
    yield module
    os.close(master)
    os.close(slave)


def test_a_password_with_characters_outside_ascii_is_read_whole(cli):
    os.write(cli.master, 'pässwörd€1\r'.encode('utf-8'))
    assert cli.console_password_input('Password: ') == 'pässwörd€1'


def test_backspace_removes_one_character_whatever_its_bytes(cli):
    os.write(cli.master, 'abé\x7fc\r'.encode('utf-8'))
    assert cli.console_password_input('Password: ') == 'abc'
