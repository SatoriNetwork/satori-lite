"""The Local Predictions page reads what the engine stores: observations go
through storeStreamData into the StreamStore (engine.py, start.py), predictions
through storePrediction into the prediction stream's table. /api/engine/performance
charts both, /api/engine/streams lists the prediction tables no model holds now and
the last observation's time. Real SQLite under tmp_path, the real routes."""
import time
from types import SimpleNamespace
from unittest import mock

import pandas as pd
import pytest

from satoriengine.veda.storage import EngineStorageManager

OBS = '0b5e1c6a-0000-5000-8000-000000000001'
PRED = '0b5e1c6a-0000-5000-8000-000000000002'
OLD_PRED = '0b5e1c6a-0000-5000-8000-000000000003'  # a stream no model predicts now
HOUR = 3600
NOW = float(int(time.time()) // HOUR * HOUR)
OBSERVED = [(NOW - 3 * HOUR, 100.0), (NOW - 2 * HOUR, 110.0), (NOW - HOUR, 120.0)]


@pytest.fixture
def storage(tmp_path):
    s = EngineStorageManager(data_dir=str(tmp_path), dbname='engine.db')
    # as the engine stores them (engine.py: storeStreamData, passPredictionData)
    s.storeStreamData(OBS, pd.DataFrame({
        'epoch': [e for e, _ in OBSERVED],
        'value': [v for _, v in OBSERVED],
        'id': [f'h{int(e)}' for e, _ in OBSERVED]}))
    s.storePrediction(PRED, str(NOW - 2.5 * HOUR), 108.0, 'p1', 'engine')
    s.storePrediction(OLD_PRED, str(NOW - 5 * HOUR), 90.0, 'p2', 'engine')
    yield s
    s.close()
    s.stream_store.close()


@pytest.fixture
def client(storage):
    from web.app import create_app
    import web.routes as routes
    model = SimpleNamespace(
        predictionStreamUuid=PRED, storage=storage, adapter=None,
        subscriptionStream=SimpleNamespace(streamId=SimpleNamespace(
            stream='btc', source='central-lite', author='satori', target='')))
    startup = SimpleNamespace(aiengine=SimpleNamespace(streamModels={OBS: model}, storage=storage))
    app = create_app(testing=True)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['wallet_open'] = True
        sess['session_id'] = 'sid'
    with mock.patch.dict(routes._session_wallets, {'sid': mock.MagicMock()}), \
            mock.patch.object(routes, 'get_startup', return_value=startup):
        yield client


def test_the_chart_has_the_observations_the_engine_stored(client):
    r = client.get(f'/api/engine/performance?stream_uuid={PRED}')
    assert r.status_code == 200
    data = r.get_json()
    assert [(float(o['ts']), o['value']) for o in data['observations']] == OBSERVED
    assert [p['value'] for p in data['predictions']] == [108.0]
    # the prediction made at -2.5h is scored against the observation after it, -2h's
    assert [(a['predicted'], a['actual']) for a in data['accuracy']] == [(108.0, 110.0)]


def test_the_streams_give_the_last_observation_time(client):
    data = client.get('/api/engine/streams').get_json()
    assert data['last_observation_ts'] == pd.Timestamp(NOW - HOUR, unit='s', tz='UTC').isoformat()


def test_the_streams_list_a_prediction_table_no_model_holds(client):
    data = client.get('/api/engine/streams').get_json()
    assert [(s['stream_uuid'], s['stream_type']) for s in data['streams']] == [
        (PRED, 'active_model'), (OLD_PRED, 'stored_prediction')]
    assert data['predictions_24h_total'] == 2


PROVIDER = 'cebb3c01cf27fd3152e279f208e01878cb038e8b11e544cf73099ebce867dd54'


def test_a_relay_streams_prediction_table_no_model_holds_is_named_by_its_stream(storage):
    """After a restart a relay stream has no model till its next value
    (start.py _relayPredict), and its stored predictions were listed as
    'prediction-<uuid>' with no observations: its name and observation
    stream are network.db's subscription, its ids relay_ids'."""
    from satorineuron.relay_ids import relay_stream_ids
    from web.app import create_app
    import web.routes as routes
    sub, pub = relay_stream_ids('dot', PROVIDER)
    storage.storeStreamData(sub.uuid, pd.DataFrame({
        'epoch': [e for e, _ in OBSERVED],
        'value': [v for _, v in OBSERVED],
        'id': [f'r{int(e)}' for e, _ in OBSERVED]}))
    storage.storePrediction(pub.uuid, str(NOW - 2.5 * HOUR), 108.0, 'p3', 'engine')
    startup = SimpleNamespace(
        aiengine=SimpleNamespace(streamModels={}, storage=storage),
        networkDB=SimpleNamespace(get_all=lambda: [
            {'stream_name': 'dot', 'provider_pubkey': PROVIDER}]))
    app = create_app(testing=True)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['wallet_open'] = True
        sess['session_id'] = 'sid'
    with mock.patch.dict(routes._session_wallets, {'sid': mock.MagicMock()}), \
            mock.patch.object(routes, 'get_startup', return_value=startup):
        listed = {s['stream_uuid']: s for s in client.get('/api/engine/streams').get_json()['streams']}
        chart = client.get(f'/api/engine/performance?stream_uuid={pub.uuid}').get_json()
    assert listed[pub.uuid]['stream_name'] == 'dot'
    assert listed[pub.uuid]['observation_stream_uuid'] == sub.uuid
    assert [(float(o['ts']), o['value']) for o in chart['observations']] == OBSERVED


# The route's skill is web/own.py's: against repeating the last value, whatever the stream's level.
WIGGLE = [3, -3, 4, -4, 2, -2, 3, -3]   # a forecast of the centre misses by 3 on average, the last value by 6


@pytest.mark.parametrize('centre', [0.0, -50.0, 5900.0])
def test_the_stats_give_skill_against_the_last_value_at_any_level(tmp_path, centre):
    from web.app import create_app
    import web.routes as routes
    s = EngineStorageManager(data_dir=str(tmp_path), dbname='engine.db')
    times = [NOW - (len(WIGGLE) - i) * HOUR for i in range(len(WIGGLE))]
    s.storeStreamData(OBS, pd.DataFrame({
        'epoch': times, 'value': [centre + w for w in WIGGLE], 'id': [f'h{int(t)}' for t in times]}))
    for i, t in enumerate(times[:-1]):
        s.storePrediction(PRED, str(t + HOUR / 2), centre, f'p{i}', 'engine')
    model = SimpleNamespace(predictionStreamUuid=PRED, storage=s, adapter=None)
    startup = SimpleNamespace(aiengine=SimpleNamespace(streamModels={OBS: model}, storage=s))
    client = create_app(testing=True).test_client()
    with client.session_transaction() as sess:
        sess['wallet_open'] = True
        sess['session_id'] = 'sid'
    try:
        with mock.patch.dict(routes._session_wallets, {'sid': mock.MagicMock()}), \
                mock.patch.object(routes, 'get_startup', return_value=startup):
            stats = client.get(f'/api/engine/performance?stream_uuid={PRED}').get_json()['stats']
    finally:
        s.close()
        s.stream_store.close()
    assert 'accuracy_pct' not in stats
    assert stats['skill'] == pytest.approx(0.5)
    assert stats['scored'] == 7
    assert stats['avg_abs_error'] == pytest.approx(3.0)


def test_the_stats_give_no_skill_on_too_few_scored_pairs(client):
    stats = client.get(f'/api/engine/performance?stream_uuid={PRED}').get_json()['stats']
    assert stats['skill'] is None
    assert stats['scored'] == 1


# with limit=1 the chart shows the last value alone, and the value followed and the answer are read all the same
@pytest.mark.parametrize('horizon, actual, shown', [
    (24 * HOUR, 24.0, ''), (48 * HOUR, 48.0, ''), (None, 1.0, ''), (24 * HOUR, 24.0, '&limit=1')])
def test_the_chart_grades_by_the_models_horizon(tmp_path, horizon, actual, shown):
    """A forecast made after value 0: graded by the first value from the top of
    that value's hour plus the horizon, by the next one without a horizon; one
    whose answer is not in yet is not scored."""
    from web.app import create_app
    import web.routes as routes
    s = EngineStorageManager(data_dir=str(tmp_path), dbname='engine.db')
    start = NOW - 60 * HOUR
    times = [start + i * HOUR + (40 if i == 0 else 35) for i in range(50)]
    s.storeStreamData(OBS, pd.DataFrame({
        'epoch': times, 'value': [float(i) for i in range(50)], 'id': [f'h{int(t)}' for t in times]}))
    s.storePrediction(PRED, str(times[0] + 1), 100.0, 'p0', 'engine')
    if horizon and not shown:
        s.storePrediction(PRED, str(times[48] + 1), 100.0, 'p48', 'engine')     # not answered yet
    model = SimpleNamespace(predictionStreamUuid=PRED, storage=s, adapter=None, horizonSeconds=horizon)
    startup = SimpleNamespace(aiengine=SimpleNamespace(streamModels={OBS: model}, storage=s))
    client = create_app(testing=True).test_client()
    with client.session_transaction() as sess:
        sess['wallet_open'] = True
        sess['session_id'] = 'sid'
    try:
        with mock.patch.dict(routes._session_wallets, {'sid': mock.MagicMock()}), \
                mock.patch.object(routes, 'get_startup', return_value=startup):
            data = client.get(f'/api/engine/performance?stream_uuid={PRED}&days=all{shown}').get_json()
    finally:
        s.close()
        s.stream_store.close()
    assert [(a['predicted'], a['actual']) for a in data['accuracy']] == [(100.0, actual)]
    assert data['stats']['scored'] == 1
