"""The CLI's masked password prompt reads the terminal a byte at a time; a
character outside ASCII comes as several bytes and must be kept whole."""
import os
import pty
import sys
import tty
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / 'neuron-lite'))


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


# ── The CLI reads balances on Base, and sends nothing ──
# The menus are driven with interactive_menu stubbed, on a throwaway wallet
# manager and a fake BaseClaimer: no key file, no chain.

ALIAS, WALLET, ONCHAIN = ('0x' + c * 40 for c in 'abc')
WEI = 10 ** 18
BALANCES = {  # address: (SATORI wei, ETH wei)
    ALIAS: (0, 1),
    WALLET: (123456789 * WEI + 1, WEI // 2),
    ONCHAIN: (7 * WEI, 0),
}


class Key:
    """A key as the CLI uses one. Nothing of Evrmore: touching its address,
    balances or ElectrumX connection fails the test."""

    def __init__(self, address, decrypted=True):
        self._address, self.isDecrypted = address, decrypted

    @property
    def ethAddress(self):
        assert self.isDecrypted, 'a locked wallet has no Base address'
        return self._address


class Manager:
    def __init__(self, onchain=None):
        self.alias = Key(ALIAS)
        self.wallet = Key(WALLET)
        self.onchainAlias = Key(onchain) if onchain else self.alias

    def openWallet(self, password=None):
        return self.wallet


class Claimer:
    def token_balance(self, address):
        return BALANCES[address][0]

    def eth_balance(self, address):
        return BALANCES[address][1]


@pytest.fixture
def menus(monkeypatch):
    """run(manager, *picks): the CLI's main loop with these menu entries picked
    by label, then Exit. Returns (what was printed, the labels offered)."""
    import cli
    from satorineuron import base_claim
    monkeypatch.setattr(base_claim, 'base_claimer', Claimer, raising=False)
    printed = []
    monkeypatch.setattr(cli, 'console_print', lambda msg='': printed.append(msg))
    monkeypatch.setattr(cli, 'console_write', lambda msg: None)
    monkeypatch.setattr(cli, 'console_readline', lambda: '\n')

    def run(manager, *picks):
        from satorineuron.init import wallet
        monkeypatch.setattr(wallet.WalletManager, 'create', staticmethod(lambda: manager))
        neuron = cli.NeuronCLI()
        monkeypatch.setattr(neuron, 'prompt_wallet_setup_or_unlock', lambda: True)
        picks, offered = list(picks) + ['Exit'], []

        def menu(title, options):
            labels = [option['label'] for option in options]
            offered.extend(labels)
            return labels.index(picks.pop(0))
        monkeypatch.setattr(neuron, 'interactive_menu', menu)
        neuron.run()
        return '\n'.join(printed), offered
    return run


def test_the_cli_offers_no_send(menus):
    _, offered = menus(Manager())
    assert offered == ['Check Balance', 'Wallet Status', 'Clear Screen', 'Exit']


def test_the_wallet_balance_is_read_on_base_exact_from_wei(menus):
    out, _ = menus(Manager(), 'Check Balance', 'Wallet Balance')
    assert f'Address: {WALLET}' in out
    assert 'SATORI:  123456789.000000000000000001\n' in out
    assert 'ETH:     0.5' in out
    assert 'EVR' not in out


def test_the_alias_balance_is_the_neurons(menus):
    out, _ = menus(Manager(), 'Check Balance', 'Alias Balance')
    assert f'Address: {ALIAS}' in out
    assert 'SATORI:  0\n' in out
    assert 'ETH:     0.000000000000000001' in out
    assert "contract's alias" not in out


def test_another_alias_for_the_satori_contract_is_shown_beside_it_both_named(menus):
    out, _ = menus(Manager(onchain=ONCHAIN), 'Check Balance', 'Alias Balance')
    own, contract = out.split("Satori contract's alias:")
    assert "This node's alias:" in own and ALIAS in own
    assert ONCHAIN in contract and 'SATORI:  7\n' in contract


def test_a_node_that_cannot_be_reached_is_a_plain_message(menus, monkeypatch):
    def down(self, address):
        raise ConnectionError('connection refused')
    monkeypatch.setattr(Claimer, 'token_balance', down)
    out, _ = menus(Manager(), 'Check Balance', 'Wallet Balance')
    assert 'Could not read the balance from Base' in out
    assert 'connection refused' in out and 'Goodbye!' in out


def test_wallet_status_shows_the_base_address(menus):
    out, _ = menus(Manager(), 'Wallet Status')
    assert f'Base Address: {WALLET}' in out


def test_wallet_status_of_a_locked_wallet_has_no_address(menus):
    manager = Manager()
    manager.wallet = Key(WALLET, decrypted=False)
    out, _ = menus(manager, 'Wallet Status')
    assert 'unlock the wallet' in out and WALLET not in out
