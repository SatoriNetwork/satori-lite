"""The queue of predictions for Central (engine.py queuePrediction,
flushPredictionQueue): the requests a flush makes, in order, what each carries,
and what is queued after. Central is a fake, and in the last test a local HTTP
server that satorilib's own client posts to.
"""

import json
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from satorilib.server import SatoriServerClient
import satoriengine.veda.engine as engine_module
from satoriengine.veda.engine import Engine
from satoriengine.veda.storage import EngineStorageManager
from tests.neuron_start import start


def takesAll(predictions):
    return {
        'total_submitted': len(predictions), 'successful': len(predictions),
        'failed': 0, 'prediction_ids': list(range(len(predictions))), 'errors': None}


def refuses(predictions, error):
    """Central's 200 that took none of them, with its words for why."""
    return {
        'total_submitted': len(predictions), 'successful': 0,
        'failed': len(predictions), 'prediction_ids': [],
        'errors': [error.format(p['stream_uuid']) for p in predictions]}


UNSAVED = 'Failed to save prediction for stream {}: OperationalError: the database is away'


def unknown(predictions):
    return refuses(predictions, 'Stream not found for UUID: {}')


def unsaved(predictions):
    return refuses(predictions, UNSAVED)


class Central:
    """publishPredictionsBatch: each request kept as it was sent, answered by
    `answers` in turn (a function of the request, None for one that failed),
    and by taking all of it once they run out."""

    def __init__(self):
        self.requests = []
        self.answers = []

    def publishPredictionsBatch(self, predictions):
        sent = json.loads(json.dumps(predictions))
        self.requests.append(sent)
        answer = self.answers.pop(0) if self.answers else takesAll
        return answer if answer is None else answer(sent)


@pytest.fixture(autouse=True)
def pauses(monkeypatch):
    """The engine's pauses, noted and not waited."""
    pauses = []
    monkeypatch.setattr(
        engine_module, 'time', types.SimpleNamespace(sleep=pauses.append, time=time.time))
    return pauses


@pytest.fixture
def engine(tmp_path, monkeypatch):
    storage = EngineStorageManager(data_dir=str(tmp_path), dbname='engine.db')
    monkeypatch.setattr(EngineStorageManager, '_instance', storage)
    yield Engine.createFromNeuron(server=Central())
    storage.close()
    storage.stream_store.close()


def queue(engine, count, first=0):
    for i in range(first, first + count):
        engine.queuePrediction(
            stream_uuid=f'00000000-0000-0000-0000-{i:012d}', stream_name=f'stream_{i}',
            value=str(i), observed_at=str(1704067200.0 + i), hash_val=f'{i:016x}')


def numbers(predictions):
    """Which predictions, by the number each was queued with."""
    return [int(p['value']) for p in predictions]


def sizes(engine):
    return [len(r) for r in engine.server.requests]


def test_a_long_queue_goes_oldest_first_a_hundred_a_request(engine):
    queue(engine, 250)
    result = engine.flushPredictionQueue()
    assert sizes(engine) == [100, 100, 50]
    assert numbers(sum(engine.server.requests, [])) == list(range(250))
    assert engine.predictionQueue == []
    assert (result['successful'], result['total_submitted']) == (250, 250)


def test_a_queue_of_a_hundred_goes_in_one_request_as_queued_with_no_pause(engine, pauses):
    queue(engine, 100)
    queued = json.dumps(engine.predictionQueue)
    engine.flushPredictionQueue()
    assert [json.dumps(r) for r in engine.server.requests] == [queued]
    assert pauses == []


def test_the_requests_of_one_flush_are_a_second_apart(engine, pauses):
    at = []

    def seen(predictions):
        at.append(sum(pauses))
        return takesAll(predictions)

    engine.server.answers = [seen] * 35
    queue(engine, 3500)
    engine.flushPredictionQueue()
    assert len(at) == 35
    assert all(later - earlier >= 1 for earlier, later in zip(at, at[1:]))
    assert engine.predictionQueue == []


def test_a_failed_request_keeps_its_predictions_and_those_behind_for_the_next_flush(engine):
    engine.server.answers = [takesAll, None]
    queue(engine, 250)
    result = engine.flushPredictionQueue()
    assert sizes(engine) == [100, 100]  # nothing after the one that failed
    assert numbers(engine.predictionQueue) == list(range(100, 250))
    assert (result['successful'], result['total_submitted'], result['kept']) == (100, 100, 150)

    engine.server.requests.clear()
    engine.flushPredictionQueue()
    assert [numbers(r) for r in engine.server.requests] == [list(range(100, 200)), list(range(200, 250))]
    assert engine.predictionQueue == []


def test_a_queue_whose_first_request_fails_is_kept_whole(engine):
    engine.server.answers = [None]
    queue(engine, 250)
    assert engine.flushPredictionQueue() is None
    assert sizes(engine) == [100]
    assert numbers(engine.predictionQueue) == list(range(250))


@pytest.mark.parametrize('count, requests', [(3, [3]), (150, [100, 50])])
def test_a_prediction_queued_while_a_request_is_out_waits_for_the_next_flush(engine, count, requests):
    def queuesMeanwhile(predictions):
        other = threading.Thread(target=queue, args=(engine, 1, 999), daemon=True)
        other.start()
        other.join(5)
        assert not other.is_alive(), 'queuing waited for the request'
        return takesAll(predictions)

    engine.server.answers = [queuesMeanwhile]
    queue(engine, count)
    engine.flushPredictionQueue()
    assert numbers(engine.predictionQueue) == [999]
    assert sizes(engine) == requests


def test_predictions_of_streams_central_does_not_know_are_not_sent_again(engine):
    engine.server.answers = [unknown]
    queue(engine, 3)
    engine.flushPredictionQueue()
    assert engine.predictionQueue == []
    assert engine.flushPredictionQueue() is None
    assert sizes(engine) == [3]


def test_a_request_central_took_in_part_goes_whole_and_the_next_one_follows(engine):
    # its answer does not say which one it did not take, and it stores a
    # prediction sent again a second time
    def takesAllButOne(predictions):
        answer = takesAll(predictions)
        answer.update(successful=99, failed=1, errors=[UNSAVED.format('x')])
        return answer

    engine.server.answers = [takesAllButOne]
    queue(engine, 150)
    result = engine.flushPredictionQueue()
    assert sizes(engine) == [100, 50]
    assert engine.predictionQueue == []
    assert (result['successful'], result['total_submitted'], result['kept']) == (149, 150, 0)


def test_an_answer_that_could_save_none_keeps_them_for_the_next_flush(engine):
    engine.server.answers = [unsaved]
    queue(engine, 150)
    assert engine.flushPredictionQueue() is None
    assert sizes(engine) == [100]
    assert numbers(engine.predictionQueue) == list(range(150))

    engine.server.requests.clear()
    engine.flushPredictionQueue()
    assert sizes(engine) == [100, 50]
    assert engine.predictionQueue == []


def test_a_request_saved_none_of_three_times_is_let_go_and_those_behind_follow(engine, monkeypatch):
    warned = []
    monkeypatch.setattr(engine_module, 'warning', lambda message, *a, **k: warned.append(str(message)))

    def neverSavesTheFirstHundred(predictions):
        return (unsaved if numbers(predictions)[0] < 100 else takesAll)(predictions)

    engine.server.answers = [neverSavesTheFirstHundred] * 10
    queue(engine, 150)
    for _ in range(5):
        engine.flushPredictionQueue()
    assert [numbers(r) for r in engine.server.requests] == (
        [list(range(100))] * 3 + [list(range(100, 150))])
    assert engine.predictionQueue == []
    assert 'Central saved none of 100 predictions 3 flushes in a row, letting them go' in warned, warned


def test_the_count_of_three_starts_again_once_a_request_has_gone(engine):
    engine.server.answers = [unsaved, unsaved, takesAll, unsaved, unsaved, unsaved]
    queue(engine, 150)
    for _ in range(4):
        engine.flushPredictionQueue()
    assert numbers(engine.predictionQueue) == list(range(100, 150))
    engine.flushPredictionQueue()
    assert engine.predictionQueue == []


def test_a_failed_request_neither_counts_to_three_nor_starts_the_count_again(engine):
    engine.server.answers = [unsaved, None, unsaved, None, unsaved]
    queue(engine, 150)
    for _ in range(4):
        engine.flushPredictionQueue()
    assert numbers(engine.predictionQueue) == list(range(150))
    engine.flushPredictionQueue()
    assert sizes(engine) == [100] * 5 + [50]
    assert engine.predictionQueue == []


@pytest.mark.parametrize('answers, said, unsaid', [
    ([], ['✓ Batch predictions submitted: 151/151'], ['kept', 'keeping', 'did not take']),
    ([takesAll, None],
     ['Batch predictions submitted: 100/100, 51 kept for the next flush',
      'keeping 51 predictions'],
     ['✓ Batch predictions submitted', '151/151']),
    ([None],
     ['Failed to submit batch predictions', 'keeping 151 predictions'],
     ['✓']),
    ([unknown, unknown],
     ['Central did not take 151 of them'],
     ['kept', 'keeping']),
])
def test_the_log_says_how_many_went_and_how_many_are_kept(
        engine, monkeypatch, answers, said, unsaid):
    log = []
    for logger in (start.logging, engine_module):
        for level in ('info', 'warning', 'error'):
            monkeypatch.setattr(logger, level, lambda message, *a, **k: log.append(str(message)))
    engine.server.answers = list(answers)
    queue(engine, 150)
    engine.streamModels['one'] = types.SimpleNamespace(sink='central', _pending_prediction={
        'stream_uuid': 'one', 'stream_name': 'one', 'value': '150',
        't1_value': None, 'observed_at': '0', 'hash': 'h'})
    start.StartupDag.collectAndSubmitPredictions(types.SimpleNamespace(aiengine=engine))
    everything = '\n'.join(log)
    assert [s for s in said if s not in everything] == [], everything
    assert [s for s in unsaid if s in everything] == [], everything


class LocalCentral(BaseHTTPRequestHandler):
    """Central's login and batch routes: each batch body kept as it arrived and
    answered with the next of `statuses`, in the shapes the routes give."""

    statuses: list
    bodies: list

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        if self.path == '/api/v1/auth/login':
            return self.answer(200, {'access_token': 'a', 'refresh_token': 'r', 'expires_in': 3600})
        if self.path != '/api/v1/predictions/batch':
            return self.answer(404, {'detail': 'Not Found'})
        self.bodies.append(body)
        status = self.statuses.pop(0)
        if status == 500:
            return self.answer(500, {'detail': 'Failed to save batch predictions: OperationalError'})
        if status == 413:
            return self.answer(413, '<html><h1>413 Request Entity Too Large</h1></html>')
        return self.answer(200, takesAll(json.loads(body)['predictions']))

    def answer(self, status, content):
        data = (content if isinstance(content, str) else json.dumps(content)).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'text/html' if isinstance(content, str) else 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@pytest.fixture
def localCentral():
    handler = type('Handler', (LocalCentral,), {'statuses': [], 'bodies': []})
    server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    handler.url = f'http://127.0.0.1:{server.server_address[1]}'
    yield handler
    server.shutdown()
    server.server_close()


def test_the_queue_goes_through_satorilibs_client_in_parts(engine, localCentral, test_alias):
    engine.server = SatoriServerClient(alias=test_alias, url=localCentral.url)
    queue(engine, 250)
    queued = list(engine.predictionQueue)
    body = lambda first, end: json.dumps({'predictions': queued[first:end]}).encode()

    localCentral.statuses[:] = [200, 500]
    engine.flushPredictionQueue()
    assert localCentral.bodies == [body(0, 100), body(100, 200)]
    assert numbers(engine.predictionQueue) == list(range(100, 250))

    localCentral.statuses[:] = [413]
    assert engine.flushPredictionQueue() is None
    assert localCentral.bodies[2:] == [body(100, 200)]
    assert numbers(engine.predictionQueue) == list(range(100, 250))

    localCentral.statuses[:] = [200, 200]
    engine.flushPredictionQueue()
    assert localCentral.bodies[3:] == [body(100, 200), body(200, 250)]
    assert engine.predictionQueue == []
