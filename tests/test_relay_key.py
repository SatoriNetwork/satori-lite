"""`satori relay-key` and `docker exec satori-1 python /Satori/Neuron/relay_key.py`: the relay key's own address, where
relay pay was credited before it came with the node's rewards, and the private key that opens it."""
import subprocess
import sys

import pytest
import yaml
from eth_keys import keys

import relay_key
from satorineuron import config

ORDER = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141


def _public(secret: int):
    return keys.PrivateKey(secret.to_bytes(32, 'big')).public_key


# a key whose public point has an odd y (the Nostr key alone would open another, empty address) and one with an even y
ODD = next(d for d in range(2, 99) if _public(d).to_compressed_bytes()[0] == 3)
EVEN = next(d for d in range(2, 99) if _public(d).to_compressed_bytes()[0] == 2)


@pytest.mark.parametrize('stored, normal', [(ODD, ORDER - ODD), (EVEN, EVEN)], ids=['odd-y', 'even-y'])
def test_it_prints_the_keys_own_address_and_the_key_that_opens_it(tmp_path, monkeypatch, capsys, stored, normal):
    monkeypatch.setattr(config, 'keysPath', lambda name: str(tmp_path / name))
    (tmp_path / 'nostr.yaml').write_text(yaml.dump({
        'pubkey_hex': _public(stored).to_compressed_bytes()[1:].hex(), 'secret_hex': f'{stored:064x}'}))
    relay_key.main()
    # Central credited the even-y key of the relay's Nostr pubkey
    assert capsys.readouterr().out.splitlines()[-2:] == [
        f'Earlier relay pay address: {_public(normal).to_checksum_address()}', f'Private key: {normal:064x}']


def test_a_failure_is_said_where_the_runner_reads_it():
    """The neuron's logging sends what nothing caught to its log file only: the command then ended without a word."""
    ran = subprocess.run([sys.executable, '-c',
                          'import relay_key\n'
                          'relay_key.config.keysPath = lambda name: "/nowhere/" + name\n'
                          'relay_key.main()\n'], capture_output=True, text=True, timeout=60)
    assert ran.returncode and '/nowhere/nostr.yaml' in ran.stderr
