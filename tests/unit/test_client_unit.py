"""
Unit tests for SatoriServerClient methods.

Tests client methods in isolation with mocked HTTP requests.
"""
from unittest.mock import patch

import pytest


@pytest.mark.unit
def test_checkin_returns_minimal_data_for_central_lite(client_instance, mock_response):
    """Test checkin() returns minimal data when connecting to central."""
    mock_response.status_code = 200

    with patch('requests.get', return_value=mock_response):
        with patch('requests.post', return_value=mock_response):
            result = client_instance.checkin()

    # Should return dict with expected fields
    assert isinstance(result, dict)
    assert 'key' in result
    assert 'wallet' in result


@pytest.mark.unit
def test_checkin_updates_last_checkin_time(client_instance, mock_response):
    """Test checkin() updates lastCheckin timestamp."""
    mock_response.status_code = 200

    initial_time = client_instance.lastCheckin

    with patch('requests.get', return_value=mock_response):
        with patch('requests.post', return_value=mock_response):
            with patch('time.time', return_value=9999999.0):
                client_instance.checkin()

    # lastCheckin should be updated
    assert client_instance.lastCheckin == 9999999.0
    assert client_instance.lastCheckin != initial_time


@pytest.mark.unit
def test_client_initialization(test_alias, test_server_url):
    """Test SatoriServerClient initializes correctly."""
    from satorilib.server.server import SatoriServerClient

    client = SatoriServerClient(
        alias=test_alias,
        url=test_server_url
    )

    assert client.alias == test_alias
    assert client.url == test_server_url
    assert isinstance(client.topicTime, dict)
    assert client.lastCheckin == 0


@pytest.mark.unit
def test_client_uses_environment_variable_for_url(test_alias):
    """Test client uses SATORI_CENTRAL_URL environment variable."""
    from satorilib.server.server import SatoriServerClient

    with patch.dict('os.environ', {'SATORI_CENTRAL_URL': 'http://custom-server:9000'}):
        client = SatoriServerClient(alias=test_alias)

        assert client.url == 'http://custom-server:9000'


@pytest.mark.unit
def test_client_defaults_to_production(test_alias):
    """Test client defaults to the production server when no env var set, to localhost only in dev."""
    from satorilib.config import DEFAULT_CENTRAL_URL_DEV, DEFAULT_CENTRAL_URL_PROD
    from satorilib.server.server import SatoriServerClient

    with patch.dict('os.environ', {}, clear=True):
        assert SatoriServerClient(alias=test_alias).url == DEFAULT_CENTRAL_URL_PROD

    with patch.dict('os.environ', {'SATORI_ENV': 'dev'}, clear=True):
        assert SatoriServerClient(alias=test_alias).url == DEFAULT_CENTRAL_URL_DEV
