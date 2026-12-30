"""A file that matters is written whole: a death midway (a `docker stop`, the
daily restart, a power cut) leaves the old file or none, never half of one, and
the next start goes on. A full disk stops no start over a spare. config.yaml and the yaml satorilib writes are tested
there; a restore of the key files in test_web.py."""
import errno
import os
import stat

import pytest

from satorineuron import config
from satorineuron.init import onchain_alias as oa
from satorineuron.init.wallet import WalletManager
from tests.dies import dies
from tests.neuron_start import start

pytestmark = pytest.mark.unit


@pytest.fixture
def keys(tmp_path, monkeypatch):
    """A keys folder for config to use."""
    monkeypatch.setattr(config, 'path', lambda of='data': str(tmp_path))
    return tmp_path


def test_the_alias_made_at_the_first_start_is_whole_or_not_there(keys):
    dies(WalletManager.create)
    assert not (keys / 'alias.yaml').exists()
    assert WalletManager.create().alias.address  # a torn one stopped every start


def test_the_spare_copy_of_a_key_file_is_whole_or_not_there(keys):
    key = keys / 'alias.yaml'
    key.write_text('privateKey: the-only-one\n')
    key.chmod(0o600)
    dies(lambda: WalletManager.performMigrationBackup(str(key)))
    assert not (keys / 'alias.yaml.bak').exists()
    WalletManager.performMigrationBackup(str(key))  # the next start makes it
    assert (keys / 'alias.yaml.bak').read_text() == 'privateKey: the-only-one\n'
    assert stat.S_IMODE((keys / 'alias.yaml.bak').stat().st_mode) == 0o600


def test_a_disk_too_full_for_the_spare_copy_stops_no_start(keys, monkeypatch):
    alias = WalletManager.create().alias.address

    def full(fd):
        raise OSError(errno.ENOSPC, 'No space left on device')
    with monkeypatch.context() as disk:
        disk.setattr(os, 'fsync', full)
        assert WalletManager.create().alias.address == alias
    assert sorted(f.name for f in keys.iterdir()) == ['alias.yaml']
    WalletManager.create()  # room again: the spare is made
    assert (keys / 'alias.yaml.bak').read_bytes() == (keys / 'alias.yaml').read_bytes()


def test_the_nostr_key_is_whole_or_not_there(keys):
    def nostr_keys():
        return start.StartupDag._initNostrKeys(None)
    dies(nostr_keys)
    assert not (keys / 'nostr.yaml').exists()
    public, secret = nostr_keys()  # the next start makes one, and keeps it
    assert secret and nostr_keys() == (public, secret)


def test_the_on_chain_alias_is_whole_or_not_there(tmp_path):
    path = str(tmp_path / 'onchain-alias.yaml')

    def set_one():
        return oa.setOnchainAlias('0x' + '33' * 32, own_alias='0x' + '55' * 20, path=path)
    dies(set_one)
    assert oa.readOnchainAlias(path) is None
    assert set_one()  # it can be set again
    assert stat.S_IMODE((tmp_path / 'onchain-alias.yaml').stat().st_mode) == 0o600
