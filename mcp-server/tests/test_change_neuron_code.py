"""Tool 1, change_neuron_code: it tells the agent it may change the neuron's own code, and how, from what the host
shows of the container (`docker ps`, `docker inspect`). A `docker` shim on PATH stands in for docker: the container
as the wrapper makes it (code baked, four folders mounted), one with code mounted, none, several, no docker, a
docker that errs. The text is asserted per case; so is that nothing but `ps` and `inspect` is ever run."""
import json
import os

import pytest

from conftest import PRODUCTION_MOUNTS, TOKEN, call

CODE = ('/Satori/Neuron', '/Satori/Engine', '/Satori/web', '/Satori/Lib/satorilib')
KEY_FOLDERS = ('/Satori/Neuron/wallet', '/Satori/Neuron/config')


def where(result):
    return {p['path']: p['where'] for p in result.data['facts']['code']}


@pytest.fixture
def running(docker, stub, neuron):
    """The common case: instance 1 at the default address, the wrapper's container, code baked."""
    neuron(url='https://localhost:24601')
    docker.ps('satori-1')
    docker.inspect(PRODUCTION_MOUNTS)
    return docker


# ── The container as the wrapper makes it: the code is baked ────────

def test_a_baked_container_says_every_code_path_is_baked(running):
    result = call('change_neuron_code')
    assert result.ok, result.text
    assert where(result) == {path: 'baked' for path in CODE}


def test_it_names_the_container_the_image_and_the_restart_policy(running):
    facts = call('change_neuron_code').data['facts']
    assert facts['found'] is True
    assert facts['container'] == 'satori-1'
    assert facts['image'] == 'satorinet/satori-lite:latest' and facts['image_id'] == 'sha256:abc123'
    assert facts['restart_policy'] == 'unless-stopped'


def test_the_text_tells_the_agent_it_may_and_where_the_code_is(running):
    text = call('change_neuron_code').data['instructions']
    assert 'may' in text and 'satori-1' in text
    for path in CODE:
        assert path in text
    assert 'baked' in text


def test_the_text_says_how_to_read_edit_and_restart_with_the_containers_name(running):
    text = call('change_neuron_code').data['instructions']
    assert 'docker exec satori-1 cat' in text
    assert 'docker cp' in text
    assert 'docker restart satori-1' in text
    assert 'list_streams' in text                       # the way to see it back


def test_the_text_says_a_restarted_neuron_may_take_up_to_ten_minutes_and_how_to_see_it_waiting(running):
    """A prod neuron waits out 10 minutes since its last connection to the Satori Service before its web page answers
    (neuron-lite/start.py: "Server connected recently, waiting N minutes"); until then list_streams cannot reach it."""
    text = call('change_neuron_code').data['instructions']
    assert 'up to 10 minutes' in text
    wait = text[text.index('up to 10 minutes') - 200:text.index('up to 10 minutes') + 400]
    assert 'docker restart satori-1' in text[:text.index('up to 10 minutes')]      # said after the restart it follows
    assert 'could not reach' in wait.lower() and 'list_streams' in wait             # what the agent will see meanwhile
    assert 'not a break' in wait.lower()                                            # and that it is not one
    assert 'docker logs satori-1' in wait and 'waiting' in wait                     # how to see it wait
    assert 'central' not in text.lower()                                            # the person's word is the Satori Service


def test_the_text_says_exactly_what_lasts_an_edit_to_baked_code_survives_docker_restart_and_not_satori_restart(running):
    text = call('change_neuron_code').data['instructions']
    assert 'docker restart satori-1' in text
    for lost_by in ('satori restart', 'satori stop', 'update'):
        assert lost_by in text
    assert 'lost' in text.lower()
    assert 'tell the person' in text.lower()


def test_the_text_keeps_the_agent_from_the_keys(running):
    text = call('change_neuron_code').data['instructions']
    for folder in KEY_FOLDERS:
        assert folder in text
    assert 'never' in text.lower()
    assert call('change_neuron_code').data['facts']['key_folders'] == list(KEY_FOLDERS)


def test_the_hosts_key_folders_are_not_named_only_the_containers(running):
    result = call('change_neuron_code')
    assert '/home/p/satori/1/wallet' not in result.text
    assert '/home/p/satori/1/config' not in result.text


def test_the_text_is_short_enough_for_an_agents_context(running):
    assert len(call('change_neuron_code').data['instructions']) < 3000


# ── Code that is mounted ────────────────────────────────────────────

def test_mounted_code_is_said_mounted_with_where_it_is_on_the_host(running):
    running.inspect(PRODUCTION_MOUNTS + (('/home/p/src/neuron-lite', '/Satori/Neuron'),
                                         ('/home/p/src/web', '/Satori/web')))
    result = call('change_neuron_code')
    assert where(result) == {'/Satori/Neuron': 'mounted', '/Satori/Engine': 'baked', '/Satori/web': 'mounted',
                             '/Satori/Lib/satorilib': 'baked'}
    sources = {p['path']: p.get('host_source') for p in result.data['facts']['code']}
    assert sources['/Satori/web'] == '/home/p/src/web' and sources['/Satori/Neuron'] == '/home/p/src/neuron-lite'
    assert 'host_source' not in [p for p in result.data['facts']['code'] if p['path'] == '/Satori/Engine'][0]
    assert '/home/p/src/web' in result.data['instructions']


def test_a_mount_above_a_code_path_covers_it(running):
    running.inspect(PRODUCTION_MOUNTS + (('/home/p/lib', '/Satori/Lib'),))
    assert where(call('change_neuron_code'))['/Satori/Lib/satorilib'] == 'mounted'


def test_a_mount_inside_a_code_path_does_not_make_it_mounted(running):
    # the wrapper mounts config and wallet inside /Satori/Neuron; the neuron's code there stays baked
    assert where(call('change_neuron_code'))['/Satori/Neuron'] == 'baked'


def test_a_path_that_only_starts_with_a_mounts_name_is_not_under_it(running):
    running.inspect(PRODUCTION_MOUNTS + (('/home/p/x', '/Satori/webextra'),))
    assert where(call('change_neuron_code'))['/Satori/web'] == 'baked'


def test_mounted_code_is_said_to_last_and_baked_to_be_lost_by_satori_restart(running):
    running.inspect(PRODUCTION_MOUNTS + (('/home/p/src/web', '/Satori/web'),))
    text = call('change_neuron_code').data['instructions']
    assert 'mounted' in text and 'satori restart' in text


def test_all_code_mounted_leaves_nothing_to_be_lost(running):
    running.inspect(PRODUCTION_MOUNTS + (('/h/n', '/Satori/Neuron'), ('/h/e', '/Satori/Engine'),
                                         ('/h/w', '/Satori/web'), ('/h/l', '/Satori/Lib/satorilib')))
    result = call('change_neuron_code')
    assert set(where(result).values()) == {'mounted'}
    assert 'lost' not in result.data['instructions'].lower()      # an edit to mounted code lasts


# ── Which container ─────────────────────────────────────────────────

def test_the_container_is_found_by_the_port_of_the_neurons_address(docker, stub, neuron):
    neuron(url='https://localhost:24603')
    docker.ps('satori-3')
    docker.inspect(PRODUCTION_MOUNTS, name='satori-3')
    result = call('change_neuron_code')
    assert result.data['facts']['container'] == 'satori-3'
    assert docker.calls() == ['ps --filter publish=24603 --format {{.Names}}', 'inspect satori-3']


def test_with_no_address_set_the_port_is_the_neurons_default(docker, stub, neuron):
    neuron(None)                 # nothing set: https://localhost:24601
    docker.ps('satori-1')
    docker.inspect(PRODUCTION_MOUNTS)
    call('change_neuron_code')
    assert docker.calls()[0] == 'ps --filter publish=24601 --format {{.Names}}'


def test_an_address_with_no_port_has_the_schemes_default_port(docker, stub, neuron):
    neuron(url='https://localhost')
    call('change_neuron_code')
    assert docker.calls()[0] == 'ps --filter publish=443 --format {{.Names}}'


# ── When the container is not found ─────────────────────────────────

def test_no_container_on_the_port_says_so_and_what_to_set(running):
    running.ps()
    result = call('change_neuron_code')
    assert result.ok
    facts = result.data['facts']
    assert facts['found'] is False and facts['reason'] == 'no_container'
    text = result.data['instructions']
    assert '24601' in text and 'SATORI_NEURON_URL' in text
    assert 'docker restart' not in text                 # nothing is offered on a container that is not there
    assert running.calls() == ['ps --filter publish=24601 --format {{.Names}}']     # no inspect of nothing


def test_several_containers_on_the_port_are_listed_and_none_is_chosen(running):
    running.ps('satori-1', 'satori-old')
    result = call('change_neuron_code')
    facts = result.data['facts']
    assert facts['found'] is False and facts['reason'] == 'several'
    assert 'satori-1' in result.data['instructions'] and 'satori-old' in result.data['instructions']
    assert running.calls() == ['ps --filter publish=24601 --format {{.Names}}']


def test_no_docker_on_the_computer_says_so_and_what_to_do(stub, neuron, tmp_path, monkeypatch):
    empty = tmp_path / 'nothing-here'
    empty.mkdir()
    monkeypatch.setenv('PATH', str(empty))
    neuron(url='https://localhost:24601')
    result = call('change_neuron_code')
    assert result.ok
    assert result.data['facts']['found'] is False and result.data['facts']['reason'] == 'no_docker'
    text = result.data['instructions']
    assert 'docker' in text.lower() and 'PATH' in text and 'SATORI_NEURON_URL' in text


def test_a_docker_that_cannot_reach_its_daemon_says_what_docker_said(running):
    running.ps(rc=1, err='Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?')
    result = call('change_neuron_code')
    assert result.data['facts']['found'] is False and result.data['facts']['reason'] == 'docker_error'
    assert 'Cannot connect to the Docker daemon' in result.data['instructions']


def test_an_inspect_that_fails_or_is_not_json_is_a_docker_error_not_a_crash(running):
    running.inspect(raw='this is not json')
    result = call('change_neuron_code')
    assert result.ok and result.data['facts']['reason'] == 'docker_error'
    running.inspect(raw='[]')
    assert call('change_neuron_code').data['facts']['reason'] == 'docker_error'
    running.inspect(raw='{"not": "a list"}')
    assert call('change_neuron_code').data['facts']['reason'] == 'docker_error'


# ── What it does and does not do ────────────────────────────────────

def test_it_runs_only_ps_and_inspect_on_the_host(running):
    running.inspect(PRODUCTION_MOUNTS + (('/home/p/src/web', '/Satori/web'),))
    call('change_neuron_code')
    running.ps()
    call('change_neuron_code')
    running.ps(rc=1, err='boom')
    call('change_neuron_code')
    assert {c.split()[0] for c in running.calls()} == {'ps', 'inspect'}


def test_it_needs_no_token_and_asks_the_neuron_nothing(running, stub, neuron):
    neuron(url=stub.url(), token=None)
    call('change_neuron_code')
    assert stub.requests == []
    assert TOKEN not in json.dumps(call('change_neuron_code').data)


def test_it_takes_no_arguments_and_ignores_any_it_is_given(running):
    result = call('change_neuron_code', container='satori-9', command='rm -rf /')
    assert result.data['facts']['container'] == 'satori-1'
    assert {c.split()[0] for c in running.calls()} == {'ps', 'inspect'}


def test_it_reports_the_servers_own_version_so_a_stale_copy_shows(running):
    import satori_mcp_server
    assert call('change_neuron_code').data['facts']['server_version'] == satori_mcp_server.__version__


def test_the_container_name_is_never_run_by_a_shell(running, tmp_path):
    name = f'satori-1; touch {tmp_path}/pwned'
    running.ps(name)
    running.inspect(PRODUCTION_MOUNTS, name=name)
    call('change_neuron_code')
    assert not os.path.exists(tmp_path / 'pwned')
    assert running.calls()[1] == 'inspect ' + name      # one argument, not a command line
