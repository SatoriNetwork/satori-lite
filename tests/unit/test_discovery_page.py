"""The Marketplace says when its list of streams is not complete.

The page's own functions run in node, as in test_derived_page.py.
"""
import json
import re

import pytest

from tests.unit.test_derived_page import needs_node
from tests.unit.test_long_lists_page import client, run   # noqa: F401


@pytest.fixture
def marketplace(client):   # noqa: F811
    return client.get('/marketplace').get_data(as_text=True)


def fetches(page, *replies):
    """The notice's (text, display) after each of these replies of
    /api/network/streams is fetched."""
    return run(page, ['showCut', 'fetchStreamsOnce'], f'''
        const els = {{}};
        const document = {{getElementById: id => els[id] ||= {{style: {{}}}}}};
        let allStreams, networkSummary, discovering;
        function updateConnState() {{}}
        const replies = {json.dumps(list(replies))};
        const fetch = async () => {{ const r = replies.shift(); return {{json: async () => r}}; }};
        (async () => {{
            const seen = [];
            while (replies.length) {{
                await fetchStreamsOnce();
                seen.push([els.mktCutText.textContent, els.mktCut.style.display]);
            }}
            console.log(JSON.stringify(seen));
        }})();
    ''')


@needs_node
def test_the_notice_names_the_relays_cut_and_goes_with_a_whole_list(marketplace):
    cut = {'streams': [], 'cut': ['wss://a.example', 'ws://b.example:7777']}

    seen = fetches(marketplace, cut, {'streams': [], 'cut': []}, cut,
                   {'error': 'Startup not initialized'})

    said = ('This list is not complete. There is more on a.example, '
            'b.example:7777 than this neuron can read at once, so older '
            'streams there are not shown.')
    assert seen == [[said, 'flex'], ['', 'none'], [said, 'flex'], ['', 'none']]


def test_the_notice_is_hidden_till_told_and_is_announced(marketplace):
    assert ('<div id="mktCut" class="mkt-cut" style="display:none;" '
            'role="status">') in marketplace
    assert '<span id="mktCutText"></span>' in marketplace


def test_a_long_relay_name_wraps_inside_the_notice(marketplace):
    style = re.search(r'\.mkt-cut \{([^}]*)\}', marketplace).group(1)
    assert 'overflow-wrap: anywhere;' in style
