"""'Show my code' (central ingest/SPEC.md part 6, item 5) through the real routes: the code, the OwnTracks configuration
made of it, its link and its QR. Showing makes no new code (each one retires every older, so showing it for a second
phone would cut off the first); 'New code' is the other route, for a lost phone. The code itself and the minute asks
that follow it are start.py's (tests/test_ingest_e2e.py); here the neuron says what it made.

A stream of Ingest's key is raw points, which the engine cannot predict: its row says so (`ingest`), and the page
shows no Predict button for it.
"""
import base64
import io
import json
import re
import urllib.parse
from types import SimpleNamespace
from unittest import mock

import pytest

from satorineuron import ingest
from satorineuron.network_db import NetworkDB

BASE = 'https://ingest.example.test'
USER = 'ab' * 32
PASSWORD = '1765950000.' + 'cd' * 64
NEW_PASSWORD = '1765950001.' + 'ef' * 64
INGEST_KEY = '1f' * 32


@pytest.fixture
def neuron(tmp_path):
    return SimpleNamespace(
        networkDB=NetworkDB(str(tmp_path / 'network.db')), networkStreams=[],
        ingestUrl=BASE,
        ingestShowCode=mock.Mock(return_value=(USER, PASSWORD)),
        ingestMakeCode=mock.Mock(return_value=(USER, NEW_PASSWORD)))


@pytest.fixture
def client(neuron):
    from web.app import create_app
    import web.routes as routes
    app = create_app(testing=True)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['wallet_open'] = True
        sess['session_id'] = 'sid'
    with mock.patch.dict(routes._session_wallets, {'sid': mock.MagicMock()}), \
            mock.patch.object(routes, 'get_startup', return_value=neuron):
        yield client


def _inline(link):
    """The JSON a link carries, read as OwnTracks' Android reads it (percent-decoded, a + a space, then base64)."""
    assert link.startswith('owntracks:///config?inline=')
    return json.loads(base64.b64decode(urllib.parse.unquote_plus(link.split('?inline=', 1)[1]), validate=True))


# ── Show my code ─────────────────────────────────────────────────────

def test_showing_the_code_shows_the_one_made_and_makes_no_new_one(client, neuron):
    r = client.post('/api/ingest/code')
    assert r.status_code == 200
    body = r.get_json()
    assert (body['username'], body['password']) == (USER, PASSWORD)
    neuron.ingestShowCode.assert_called_once_with()
    neuron.ingestMakeCode.assert_not_called()


def test_the_configuration_is_what_ingest_and_owntracks_want(client):
    config = client.post('/api/ingest/code').get_json()['config']
    assert config == {'_type': 'configuration', 'mode': 3, 'url': BASE + '/owntracks', 'auth': True,
                      'username': USER, 'password': PASSWORD}


def test_the_configuration_follows_the_ingest_url_setting(client, neuron):
    neuron.ingestUrl = 'https://elsewhere.test/'
    assert client.post('/api/ingest/code').get_json()['config']['url'] == 'https://elsewhere.test/owntracks'


def test_the_link_opens_owntracks_with_that_configuration(client):
    body = client.post('/api/ingest/code').get_json()
    assert _inline(body['link']) == body['config']


def test_the_qr_is_a_png_of_the_link(client):
    body = client.post('/api/ingest/code').get_json()
    assert body['qr_code'].startswith('data:image/png;base64,')
    assert base64.b64decode(body['qr_code'].split(',', 1)[1]).startswith(b'\x89PNG\r\n\x1a\n')


def test_a_phone_reads_the_qr_as_the_link(client):
    zxingcpp = pytest.importorskip('zxingcpp')   # a QR decoder; not in the suite's pins
    Image = pytest.importorskip('PIL.Image')
    body = client.post('/api/ingest/code').get_json()
    image = Image.open(io.BytesIO(base64.b64decode(body['qr_code'].split(',', 1)[1])))
    assert [r.text for r in zxingcpp.read_barcodes(image)] == [body['link']]


def test_a_neuron_whose_network_is_not_running_says_so(client, neuron):
    neuron.ingestShowCode.side_effect = RuntimeError('The network is not running yet.')
    r = client.post('/api/ingest/code')
    assert r.status_code == 503 and 'not running' in r.get_json()['error']


def test_no_startup_is_a_503(client):
    import web.routes as routes
    with mock.patch.object(routes, 'get_startup', return_value=None):
        assert client.post('/api/ingest/code').status_code == 503
        assert client.post('/api/ingest/code/new').status_code == 503


def test_nobody_who_has_not_unlocked_the_wallet_is_given_a_code(neuron):
    from web.app import create_app
    import web.routes as routes
    with mock.patch.object(routes, 'get_startup', return_value=neuron):
        client = create_app(testing=True).test_client()
        assert client.post('/api/ingest/code').status_code == 302
        assert client.post('/api/ingest/code/new').status_code == 302
    neuron.ingestShowCode.assert_not_called()
    neuron.ingestMakeCode.assert_not_called()


# ── New code ─────────────────────────────────────────────────────────

def test_a_new_code_is_made_by_its_own_route_and_shaped_as_the_shown_one(client, neuron):
    r = client.post('/api/ingest/code/new')
    assert r.status_code == 200
    body = r.get_json()
    assert (body['username'], body['password']) == (USER, NEW_PASSWORD)
    assert body['config']['password'] == NEW_PASSWORD and _inline(body['link']) == body['config']
    assert body['qr_code'].startswith('data:image/png;base64,')
    neuron.ingestMakeCode.assert_called_once_with()
    neuron.ingestShowCode.assert_not_called()


def test_a_new_code_the_network_cannot_make_says_so(client, neuron):
    neuron.ingestMakeCode.side_effect = RuntimeError('The network is not running yet.')
    assert client.post('/api/ingest/code/new').status_code == 503


# ── The QR, one way for both ─────────────────────────────────────────

def test_the_wallets_qr_is_still_made(client):
    r = client.get('/api/wallet/qr/0x' + '12' * 20)
    assert r.status_code == 200 and r.get_json()['qr_code'].startswith('data:image/png;base64,')


# ── No Predict on Ingest's streams ───────────────────────────────────

def test_a_subscription_of_ingests_key_is_marked_so_the_page_shows_no_predict_button(client, neuron):
    db = neuron.networkDB
    db.set_meta(ingest.META_PUBKEY, INGEST_KEY)
    db.subscribe({'stream_name': 'owntracks-ab-location', 'nostr_pubkey': INGEST_KEY,
                  'name': 'owntracks-ab-location', 'privacy': 'private'}, 'wss://relay.example')
    db.subscribe({'stream_name': 'gold', 'nostr_pubkey': 'pub_a', 'name': 'Gold'}, 'wss://relay.example')
    rows = {s['stream_name']: s for s in client.get('/api/network/subscriptions').get_json()['subscriptions']}
    assert rows['owntracks-ab-location']['ingest'] is True
    assert rows['gold']['ingest'] is False


def test_with_no_answer_from_ingest_yet_no_subscription_is_ingests(client, neuron):
    neuron.networkDB.subscribe({'stream_name': 'gold', 'nostr_pubkey': 'pub_a', 'name': 'Gold'}, 'wss://r')
    rows = client.get('/api/network/subscriptions').get_json()['subscriptions']
    assert [s['ingest'] for s in rows] == [False]


# ── The screen ───────────────────────────────────────────────────────

def test_the_pub_sub_page_has_the_screen_by_the_data_sources(client):
    page = client.get('/p2p').get_data(as_text=True)
    assert 'id="ingestPanel"' in page and "showIngestCode('/api/ingest/code')" in page   # opened, it shows
    assert page.index('id="ingestPanel"') < page.index('id="dataSourceForm"')   # in the Publications card, by the form
    for part in ('ingestQr', 'ingestOpenLink', 'ingestUsername', 'ingestPassword'):
        assert f'id="{part}"' in page
    assert 'Show my code' in page


APP_STORE = 'https://apps.apple.com/app/id692424691'                          # OwnTracks, where owntracks.org links it
GOOGLE_PLAY = 'https://play.google.com/store/apps/details?id=org.owntracks.android'


@pytest.fixture
def panel(client):
    """The 'Show my code' panel of the Pub/Sub page, as served."""
    page = client.get('/p2p').get_data(as_text=True)
    return page[page.index('id="ingestPanel"'):page.index('<!-- /ingestPanel -->')]


def _anchors(html):
    """Each <a> of `html`: (its attributes as a dict, its text)."""
    from html.parser import HTMLParser

    class Anchors(HTMLParser):
        found, open_ = [], None

        def handle_starttag(self, tag, attrs):
            if tag == 'a':
                self.open_ = (dict(attrs), [])
                self.found.append(self.open_)

        def handle_data(self, data):
            if self.open_:
                self.open_[1].append(data)

        def handle_endtag(self, tag):
            if tag == 'a':
                self.open_ = None

    parser = Anchors()
    parser.found = []
    parser.feed(html)
    return [(attrs, ''.join(text).strip()) for attrs, text in parser.found]


def test_the_panel_says_where_to_get_owntracks_with_a_link_to_each_store(panel):
    links = {attrs['href']: (attrs, text) for attrs, text in _anchors(panel) if attrs.get('href', '').startswith('http')}
    assert set(links) == {APP_STORE, GOOGLE_PLAY}
    assert links[APP_STORE][1] == 'App Store' and links[GOOGLE_PLAY][1] == 'Google Play'


def test_a_store_link_opens_beside_the_page_and_hands_it_nothing(panel):
    """The page holds the code, in a window the person is in the middle of: a link away must not take it, nor reach it."""
    stores = [attrs for attrs, _ in _anchors(panel) if attrs.get('href', '').startswith('http')]
    assert len(stores) == 2
    for attrs in stores:
        assert attrs.get('target') == '_blank' and 'noopener' in attrs.get('rel', '').split()


def test_the_panel_says_the_points_show_in_about_a_minute_and_then_in_my_life(panel):
    text = ' '.join(re.sub(r'<[^>]+>', ' ', panel).split())
    assert 'about a minute' in text
    assert text.index('about a minute') < text.index('My life')
    mine = [attrs for attrs, words in _anchors(panel) if words == 'My life']
    assert len(mine) == 1 and mine[0]['href'] == '/my-life'


def test_a_new_code_is_a_separate_button_that_says_it_cuts_off_every_phone_set_up_before(client):
    page = client.get('/p2p').get_data(as_text=True)
    assert 'New code' in page and "showIngestCode('/api/ingest/code/new', btn)" in page
    assert 'cuts off every phone set up before' in page
    assert page.index('onclick="toggleIngestPanel()"') != page.index('onclick="newIngestCode(this)"')   # not the Show button


def test_no_predict_button_is_made_for_a_stream_of_ingests(client):
    page = client.get('/p2p').get_data(as_text=True)
    assert 'inactive || s.ingest ? ' in page   # the row's predictBtn


# ── Which phones have streamed ───────────────────────────────────────

def _phone_stream(db, name, key=INGEST_KEY):
    db.set_meta(ingest.META_PUBKEY, INGEST_KEY)
    db.subscribe({'stream_name': name, 'nostr_pubkey': key, 'name': name, 'privacy': 'private'},
                 'wss://relay.example')


def test_phones_with_no_stream_yet_is_an_empty_list(client):
    r = client.get('/api/ingest/phones')
    assert r.status_code == 200 and r.get_json() == {'phones': []}


def test_a_phone_stream_with_no_point_is_listed_with_none(client, neuron):
    _phone_stream(neuron.networkDB, 'owntracks-ab-location')
    assert client.get('/api/ingest/phones').get_json()['phones'] == [
        {'stream_name': 'owntracks-ab-location', 'phone': 'ab', 'points': 0, 'newest': None}]


def test_a_phone_stream_with_points_says_how_many_and_when_the_newest(client, neuron):
    db = neuron.networkDB
    _phone_stream(db, 'owntracks-my-phone-location')
    for n in (1, 2, 3):
        db.save_observation('owntracks-my-phone-location', INGEST_KEY, value='{}', event_id=f'e{n}', seq_num=n)
    phone = client.get('/api/ingest/phones').get_json()['phones'][0]
    assert phone['phone'] == 'my-phone' and phone['points'] == 3
    assert phone['newest'] == db.last_observation_time('owntracks-my-phone-location', INGEST_KEY)
    assert isinstance(phone['newest'], int)


def test_a_name_not_shaped_as_owntracks_is_its_own_phone_name(client, neuron):
    _phone_stream(neuron.networkDB, 'somewhere')
    assert client.get('/api/ingest/phones').get_json()['phones'][0]['phone'] == 'somewhere'


def test_a_stream_of_another_provider_is_not_a_phone(client, neuron):
    db = neuron.networkDB
    _phone_stream(db, 'owntracks-ab-location')
    db.subscribe({'stream_name': 'gold', 'nostr_pubkey': 'pub_a', 'name': 'Gold'}, 'wss://relay.example')
    db.subscribe({'stream_name': 'owntracks-cd-location', 'nostr_pubkey': 'pub_a', 'name': 'x'}, 'wss://relay.example')
    assert [p['stream_name'] for p in client.get('/api/ingest/phones').get_json()['phones']] == ['owntracks-ab-location']


def test_with_no_answer_from_ingest_yet_no_phone_is_listed(client, neuron):
    neuron.networkDB.subscribe({'stream_name': 'owntracks-ab-location', 'nostr_pubkey': INGEST_KEY,
                                'name': 'x'}, 'wss://r')
    assert client.get('/api/ingest/phones').get_json() == {'phones': []}


def test_phones_of_nobody_who_has_not_unlocked_the_wallet_are_refused(neuron):
    from web.app import create_app
    import web.routes as routes
    with mock.patch.object(routes, 'get_startup', return_value=neuron):
        assert create_app(testing=True).test_client().get('/api/ingest/phones').status_code == 302


def test_phones_with_no_startup_is_a_503(client):
    import web.routes as routes
    with mock.patch.object(routes, 'get_startup', return_value=None):
        assert client.get('/api/ingest/phones').status_code == 503


def test_the_panel_holds_the_android_step_and_the_waiting_line(panel):
    text = ' '.join(re.sub(r'<[^>]+>', ' ', panel).split())
    assert 'Remote Control' in text and 'Allow external configuration' in text
    assert 'Remote commands' in text and 'Remote configuration' in text
    assert 'Android' in text and 'iPhone' in text
    assert 'Waiting for your phone\'s first point...' in text
    assert 'id="ingestUrl"' in panel and 'id="ingestWaiting"' in panel


def test_the_page_checks_the_phones_while_the_panel_is_open_only(client):
    page = client.get('/p2p').get_data(as_text=True)
    assert "/api/ingest/phones" in page and 'clearInterval(ingestPoll)' in page and 'stopIngestWatch();' in page
