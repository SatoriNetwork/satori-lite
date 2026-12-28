"""build.sh as a release: it builds :latest from the one Dockerfile, and every
push of :latest points :slim and the satorineuron names at it, so a container
that follows any of them updates with each release. A fake docker logs the
calls and a fake git answers the release guard; nothing is built or pushed."""
import os
import subprocess

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FAKE_DOCKER = '#!/bin/bash\necho "$*" >> "$DOCKER_LOG"\n'

# The guard asks for the branch, a clean tree, and HEAD equal to origin/main.
FAKE_GIT = r'''#!/bin/bash
case "$*" in
    *"--abbrev-ref HEAD"*) echo "${FAKE_BRANCH:-main}";;
    *"rev-parse HEAD"*|*"rev-parse origin/main"*) echo abc123;;
esac
exit 0
'''

COPIES = ['satorinet/satori-lite:slim', 'satorinet/satorineuron:latest',
          'satorinet/satorineuron:p2p']


def _build(tmp_path, *args, **env):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    for name, text in (('docker', FAKE_DOCKER), ('git', FAKE_GIT)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    log = tmp_path / 'docker.log'
    proc = subprocess.run(
        ['bash', os.path.join(REPO, 'build.sh'), *args], cwd=REPO,
        env={**os.environ, 'PATH': f'{bin_dir}:{os.environ["PATH"]}',
             'DOCKER_LOG': str(log), **env},
        capture_output=True, text=True, timeout=30)
    calls = log.read_text().splitlines() if log.exists() else []
    builds = [c for c in calls if c.startswith('buildx build')]
    copies = [c for c in calls if c.startswith('buildx imagetools create')]
    return proc, builds, copies


@pytest.mark.parametrize('args', [('push',), ('push', 'all')])
def test_a_release_builds_latest_once_and_copies_it_to_the_other_names(tmp_path, args):
    proc, builds, copies = _build(tmp_path, *args)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    (build,) = builds
    assert '-t satorinet/satori-lite:latest' in build and '--push' in build
    assert ' -f ' not in build
    assert copies == [f'buildx imagetools create -t {name} satorinet/satori-lite:latest'
                      for name in COPIES]


def test_another_tag_is_pushed_alone(tmp_path):
    proc, builds, copies = _build(tmp_path, 'push', 'dev')
    assert proc.returncode == 0, proc.stdout + proc.stderr
    (build,) = builds
    assert '-t satorinet/satori-lite:dev' in build and 'latest' not in build
    assert copies == []


def test_no_release_and_no_copies_off_main(tmp_path):
    proc, builds, copies = _build(tmp_path, 'push', FAKE_BRANCH='krish')
    assert proc.returncode != 0
    assert "not main" in proc.stderr
    assert builds == [] and copies == []


def test_there_is_one_dockerfile():
    assert os.path.exists(os.path.join(REPO, 'Dockerfile'))
    assert not os.path.exists(os.path.join(REPO, 'Dockerfile.slim'))


@pytest.mark.parametrize('package', ['timesfm', 'onnxruntime'])
def test_the_image_installs_what_an_adapter_would_hide_without(package):
    """The engine hides TimesFM or Chronos without a word where its package is missing."""
    with open(os.path.join(REPO, 'Dockerfile')) as f:
        lines = [line for line in f if not line.lstrip().startswith('#')]
    assert any('pip install' in line and f'{package}==' in line for line in lines)
