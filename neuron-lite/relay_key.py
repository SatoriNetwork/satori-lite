"""The Base address of this neuron's relay key itself, where relay pay was credited before it came with the
neuron's other rewards, and the private key that opens it: `satori relay-key`, or
`docker exec satori-1 python /Satori/Neuron/relay_key.py`. It is the neuron's Nostr key (nostr.yaml) in the form a
wallet imports."""
import sys

import yaml

from satorineuron import config
from satorineuron.base_predict import evm_address_from_pubkey
from satorineuron.common.nostr_evrmore import normalize_nostr_secret


def main() -> None:
    sys.excepthook = sys.__excepthook__     # an error is the runner's to read, not only the neuron's log file's
    with open(config.keysPath('nostr.yaml')) as f:
        key = normalize_nostr_secret(yaml.safe_load(f)['secret_hex'])
    print("Nothing to set up: your relay's pay comes with your node's other rewards, at the same address.")
    print("Relay pay used to go to the relay key's own address. What is there stays there, and this key claims it.")
    print('Earlier relay pay address:', evm_address_from_pubkey(key['evr_compressed']))
    print('Private key:', key['secret_hex'])


if __name__ == '__main__':
    main()
