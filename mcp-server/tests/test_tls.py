"""HTTPS by the fingerprint rule. The neuron's certificate is its own (self-signed), so there is no authority to check
it against: with SATORI_NEURON_FINGERPRINT set, the connection holds only if the certificate has that SHA-256 (the
one the neuron logs at start and /remote-access shows), and the token is sent only then. With none set, only a
loopback address is trusted without it; any other address is refused before a byte is sent."""
import pytest

from conftest import TOKEN, call


def test_a_loopback_neuron_on_https_works_with_no_fingerprint_set(tls_stub, neuron):
    neuron(tls_stub)
    result = call('list_streams')
    assert result.ok, result.text
    assert tls_stub.requests[0].headers['Authorization'] == 'Bearer ' + TOKEN


def test_the_fingerprint_as_the_neuron_shows_it_passes(tls_stub, neuron):
    neuron(tls_stub, fingerprint=tls_stub.fingerprint)          # upper case, colons
    assert call('list_streams').ok
    assert len(tls_stub.requests) == 1


@pytest.mark.parametrize('written', [lambda f: f.lower(), lambda f: f.replace(':', ''),
                                     lambda f: f.lower().replace(':', ''), lambda f: ' ' + f + '\n'])
def test_the_same_fingerprint_written_another_way_passes(tls_stub, neuron, written):
    neuron(tls_stub, fingerprint=written(tls_stub.fingerprint))
    assert call('list_streams').ok


def test_a_fingerprint_that_does_not_match_is_refused_and_the_token_is_never_sent(tls_stub, neuron):
    other = ':'.join(['AB'] * 32)
    neuron(tls_stub, fingerprint=other)
    result = call('list_streams')
    assert not result.ok
    assert 'fingerprint' in result.text.lower() and 'does not match' in result.text.lower()
    assert tls_stub.requests == []                  # the handshake ended before any request, so no token went
    assert TOKEN not in result.text


def test_a_mismatch_is_refused_on_loopback_too_a_fingerprint_once_set_is_always_held(tls_stub, neuron):
    neuron(tls_stub, url=tls_stub.url('localhost'), fingerprint=':'.join(['00'] * 32))
    assert not call('list_streams').ok
    assert tls_stub.requests == []


def test_a_mismatch_is_refused_on_every_tool_that_sends_the_token(tls_stub, neuron):
    neuron(tls_stub, fingerprint=':'.join(['CD'] * 32))
    for tool, arguments in (('list_streams', {}), ('stream_history', {'stream': 'x'}),
                            ('stream_predictions', {'stream': 'x'}), ('log_value', {'stream': 'x', 'value': 1})):
        assert not call(tool, **arguments).ok, tool
    assert tls_stub.requests == []


@pytest.mark.parametrize('bad', ['not a fingerprint', 'AB:CD', 'ZZ' * 32, 'AB' * 31])
def test_a_fingerprint_that_is_not_a_sha256_is_said_and_nothing_is_sent(tls_stub, neuron, bad):
    neuron(tls_stub, fingerprint=bad)
    result = call('list_streams')
    assert not result.ok
    assert 'SATORI_NEURON_FINGERPRINT' in result.text and 'SHA-256' in result.text
    assert tls_stub.requests == []


def test_a_neuron_at_another_address_is_refused_with_no_fingerprint_before_any_connection(neuron):
    neuron(None, url='https://192.0.2.1:24601')          # TEST-NET: a connection attempt would hang
    result = call('list_streams')
    assert not result.ok
    assert 'SATORI_NEURON_FINGERPRINT' in result.text
    assert TOKEN not in result.text


def test_a_name_that_is_not_loopback_is_not_trusted_either(neuron):
    neuron(None, url='https://neuron.example.invalid:24601')
    result = call('stream_history', stream='x')
    assert not result.ok and 'SATORI_NEURON_FINGERPRINT' in result.text


@pytest.mark.parametrize('url', ['https://localhost:24601', 'https://127.0.0.1:24601', 'https://127.0.0.2:24601',
                                 'https://[::1]:24601', 'http://localhost:24601', 'http://127.0.0.1:24601'])
def test_the_loopback_addresses_are_the_ones_trusted_with_none_set(url):
    import satori_mcp_server
    assert satori_mcp_server.trusted_without_fingerprint(url)


@pytest.mark.parametrize('url', ['https://192.168.1.5:24601', 'https://10.0.0.2:24601', 'https://example.com',
                                 'https://localhost.evil.example:24601', 'https://127.0.0.1.evil.example:24601',
                                 'http://192.168.1.5:24601', 'https://user@evil.example:24601',
                                 'https://127.0.0.1@evil.example:24601'])
def test_no_other_address_is_trusted_with_none_set(url):
    import satori_mcp_server
    assert not satori_mcp_server.trusted_without_fingerprint(url)


def test_plain_http_to_another_address_is_refused_the_token_would_cross_the_network_in_the_clear(neuron):
    neuron(None, url='http://192.0.2.1:24601', fingerprint=':'.join(['AB'] * 32))
    result = call('list_streams')
    assert not result.ok
    assert 'https' in result.text.lower() and 'clear' in result.text.lower()


def test_a_neuron_at_this_computers_network_address_is_reached_by_its_fingerprint_not_its_name(
        tls_stub_everywhere, neuron):
    s = tls_stub_everywhere
    neuron(s, url=s.url(s.address), fingerprint=s.fingerprint)    # the certificate names localhost, not this address
    result = call('list_streams')
    assert result.ok, result.text
    assert len(s.requests) == 1


def test_the_same_address_with_the_wrong_fingerprint_is_refused(tls_stub_everywhere, neuron):
    s = tls_stub_everywhere
    neuron(s, url=s.url(s.address), fingerprint=':'.join(['EF'] * 32))
    assert not call('list_streams').ok
    assert s.requests == []


def test_the_same_address_with_no_fingerprint_is_refused_the_certificate_is_not_trusted_on_its_say(
        tls_stub_everywhere, neuron):
    s = tls_stub_everywhere
    neuron(s, url=s.url(s.address))
    result = call('list_streams')
    assert not result.ok and 'SATORI_NEURON_FINGERPRINT' in result.text
    assert s.requests == []


def test_a_plain_http_neuron_on_loopback_still_works_for_a_person_who_turned_https_off(stub, neuron):
    neuron(stub)
    assert stub.url().startswith('http://')
    assert call('list_streams').ok
