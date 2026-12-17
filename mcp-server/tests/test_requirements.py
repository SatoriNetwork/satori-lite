"""requirements.txt is what a later install reads: every line an exact version, so no newer mcp (the 2.x line has no
FastMCP, which this server is written on) or requests can come in by itself."""
import os
import re

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def lines():
    with open(os.path.join(HERE, 'requirements.txt')) as f:
        return [l.strip() for l in f if l.strip() and not l.strip().startswith('#')]


def test_each_requirement_is_one_exact_version():
    assert lines()
    for line in lines():
        assert re.fullmatch(r'[A-Za-z0-9_.\-]+==[0-9]+(\.[0-9]+)*', line), line


def test_the_two_the_server_imports_are_there_and_nothing_else():
    assert sorted(l.split('==')[0] for l in lines()) == ['mcp', 'requests']


def test_the_installed_versions_are_the_pinned_ones():
    from importlib.metadata import version
    for line in lines():
        name, pinned = line.split('==')
        assert version(name) == pinned, f'{name}: tests run on {version(name)}, requirements pin {pinned}'
