"""Files a death midway can leave empty or half written that need no mend: the
next start reads one as none, and makes it again where it is needed. (Green
before and after the whole writes: they show which files may stay written in
place.)"""
from types import SimpleNamespace

import joblib
import pytest

from satorilib.wallet.evrmore.identity import EvrmoreIdentity
from satorilib.wallet.evrmore.wallet import EvrmoreWallet
from satorineuron.init.wallet import readWalletLink
from satorineuron.relay_manager import LocalRelayManager
from satoriengine.veda.adapters.ets.ets_model import ETSAdapter
from satoriengine.veda.adapters.neighbours import NeighboursAdapter
from satoriengine.veda.adapters.xgboost.xgb import XgbAdapter
from satoriengine.veda.adapters.xgboost.xgb_improved import XgbImprovedAdapter
from web import tls

TORN = ['empty', 'half']


def _tear(path, how):
    body = path.read_bytes()
    path.write_bytes(b'' if how == 'empty' else body[:len(body) // 2])


@pytest.mark.parametrize('how', TORN)
@pytest.mark.parametrize('adapter', [
    ETSAdapter, NeighboursAdapter, XgbAdapter, XgbImprovedAdapter])
def test_a_torn_model_file_is_no_model(tmp_path, adapter, how):
    path = tmp_path / f'{adapter.__name__}.joblib'
    joblib.dump({'stableModel': list(range(1000)), 'modelError': 1.0}, path)
    _tear(path, how)
    model = adapter(uid='stream')
    assert model.load(str(path)) is None  # fitted anew


@pytest.mark.parametrize('how', TORN)
def test_a_torn_wallet_link_is_no_link(tmp_path, how):
    path = tmp_path / 'wallet-link.yaml'
    path.write_text('message: a link this long\nsignature: 0xabc\n')
    _tear(path, how)
    assert readWalletLink(str(path)) is None  # made again at unlock


@pytest.mark.parametrize('how', TORN)
def test_a_torn_wallet_cache_is_removed(tmp_path, how):
    wallet = EvrmoreWallet(
        identity=EvrmoreIdentity(str(tmp_path / 'alias.yaml')), persistent=False)
    cache = tmp_path / 'alias.cache.joblib'
    joblib.dump({'status': list(range(1000))}, cache)
    _tear(cache, how)
    assert wallet.loadCache() is False
    assert not cache.exists()


@pytest.mark.parametrize('how', TORN)
def test_a_torn_certificate_is_made_anew(tmp_path, how):
    cert, key = tls.certificate(str(tmp_path))
    for path in (tmp_path / 'ui-cert.pem', tmp_path / 'ui-key.pem'):
        _tear(path, how)
    assert tls.certificate(str(tmp_path)) == (cert, key)
    assert tls._usable(cert, key)


def test_an_empty_relay_pid_file_names_no_process(tmp_path):
    path = tmp_path / 'strfry.pid'
    path.write_text('')
    assert LocalRelayManager._read_pid(SimpleNamespace(_pid_path=lambda mode: path), 'public') is None
