"""The MCP server's folder (mcp-server/) as the image and the repo treat it: the Dockerfile puts it in the image, so
a person can docker cp it out of the container; the .dockerignore keeps a developer's venv out of the image; and no
compiled cache is tracked. The server's own tests are in mcp-server/tests (they need the mcp package, not the
neuron's): this file reads text and git only."""
import os
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _lines(name):
    with open(os.path.join(ROOT, name)) as f:
        return [line.strip() for line in f]


def test_the_dockerfile_puts_the_mcp_server_in_the_image():
    assert 'COPY mcp-server /Satori/mcp-server' in _lines('Dockerfile')


def test_the_dockerignore_keeps_a_venv_in_the_server_folder_out_of_the_image():
    assert 'mcp-server/.venv/' in _lines('.dockerignore')


def test_nothing_tracked_under_mcp_server_is_a_compiled_cache():
    if shutil.which('git') is None:
        pytest.skip('no git')
    listed = subprocess.run(['git', 'ls-files', 'mcp-server'], cwd=ROOT, capture_output=True, text=True)
    if listed.returncode != 0:
        pytest.skip('not a git checkout')
    tracked = listed.stdout.splitlines()
    assert 'mcp-server/satori_mcp_server.py' in tracked
    assert not [path for path in tracked if '__pycache__' in path or path.endswith(('.pyc', '.pyo'))]
