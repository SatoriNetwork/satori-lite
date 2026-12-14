"""The CLI's masked password prompt reads the terminal a byte at a time; a
character outside ASCII comes as several bytes and must be kept whole."""
import os
import pty
import sys
import tty
import types

import pytest

sys.path.insert(0, '/Satori/Neuron')


@pytest.fixture
def typed(monkeypatch):
    """The prompt on a terminal of its own, the keys typed once it has made
    the terminal raw, as a person types after the prompt shows: tty.setraw
    drops the input that came before it (TCSAFLUSH), so keys written first
    left the read waiting forever."""
    try:
        import cli
    except Exception as e:                       # no terminal modules here
        pytest.skip(f'cli does not import here: {e}')
    master, slave = pty.openpty()
    keys = []

    def setraw(fd):
        tty.setraw(fd)
        os.write(master, keys.pop().encode('utf-8'))

    monkeypatch.setattr(cli, '_original_stdin_fd', slave)
    monkeypatch.setattr(cli, 'console_write', lambda msg: None)
    monkeypatch.setattr(cli, 'tty', types.SimpleNamespace(setraw=setraw))

    def password(text):
        keys.append(text)
        return cli.console_password_input('Password: ')
    yield password
    os.close(master)
    os.close(slave)


def test_a_password_with_characters_outside_ascii_is_read_whole(typed):
    assert typed('pässwörd€1\r') == 'pässwörd€1'


def test_backspace_removes_one_character_whatever_its_bytes(typed):
    assert typed('abé\x7fc\r') == 'abc'
