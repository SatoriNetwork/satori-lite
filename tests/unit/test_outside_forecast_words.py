"""The words for the outside forecasts a stream's model reads (web/my_life.py), with their credit."""

from types import SimpleNamespace

import pytest

from satorineuron import relay_ids
from web import my_life

KEY = 'ab' * 32
STARTUP = SimpleNamespace(_networkPlan={'publisher': 'cd' * 32, 'streams': [
    {'name': 'temp_london', 'sources': [{'name': 'ifs.temp_london.86400', 'key': KEY},
                                        {'name': 'other.temp_london.86400', 'key': KEY}]}, {'name': 'btc'}]})
IFS, OTHER = (relay_ids.relay_uuid(f'{source}.temp_london.86400', KEY) for source in ('ifs', 'other'))


def _model(adapter, *uses):
    return SimpleNamespace(forecastsWith=lambda: adapter, extra=SimpleNamespace(neighbours=list(uses)))


@pytest.mark.parametrize('model, words', [
    (_model('ChronosAdapter', IFS), "ECMWF's weather forecast (from ECMWF open data, CC BY 4.0)"),
    (_model('NeighboursAdapter', 'a stream', OTHER), 'other.temp_london.86400'),
    (_model('ChronosAdapter', 'a stream'), None),
    (_model('XgbAdapter', IFS), None),          # found it, and forecasts without it
    (_model(None, IFS), None),                  # the last value
    (SimpleNamespace(), None),
])
def test_an_outside_forecast_is_named_while_the_model_reads_it(model, words):
    assert my_life.helped_by(model, my_life.sources_by_uuid(STARTUP)) == words


def test_a_neuron_with_no_plan_has_none():
    assert my_life.sources_by_uuid(SimpleNamespace()) == {} == my_life.sources_by_uuid(SimpleNamespace(_networkPlan={}))
