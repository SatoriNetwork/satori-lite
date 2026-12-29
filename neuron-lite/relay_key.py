"""The address this neuron's relay is paid at, and the private key that opens it: `satori relay-key`, or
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
    print('Pay address:', evm_address_from_pubkey(key['evr_compressed']))
    print('Private key:', key['secret_hex'])


if __name__ == '__main__':
    main()
