// The filter fixture for tests/unit/test_direct.py: the app's own `select` (src/nostr/filter.js) run on a set of
// events and filters, its answers recorded. direct.py's `select` has to give the same ids in the same order, so the two
// cannot drift: when filter.js changes, regenerate this and the Python test says what no longer matches.
//
// Regenerate (from the neuron's checkout; the argument is the app's checkout):
//   node tests/fixtures/direct_filter_gen.mjs /code/Satori/satori > tests/fixtures/direct_filter.json
import { pathToFileURL } from 'node:url';

const app = process.argv[2];
if (!app) throw new Error('usage: node direct_filter_gen.mjs <the app checkout> > direct_filter.json');
const { select } = await import(pathToFileURL(`${app}/src/nostr/filter.js`).href);

const A = 'pubkey-a'; // the filter reads a pubkey as a string, whatever it is
const B = 'pubkey-b';
const C = 'pubkey-c';
const T = 1_800_000_000;
const ev = (id, pubkey, kind, created_at, tags = []) => ({ id, pubkey, kind, created_at, tags });

// The small pool: kinds, authors, times (two pairs tie), tags (repeated, short, extra elements).
const small = [
  ev('e01', A, 34601, T + 10, [['d', 's1'], ['stream', 's1'], ['seq', '1']]),
  ev('e02', A, 34601, T + 20, [['d', 's1'], ['stream', 's1'], ['seq', '2']]),
  ev('e03', A, 34601, T + 20, [['d', 's2'], ['stream', 's2'], ['seq', '1']]), // ties e02
  ev('e04', B, 34601, T + 30, [['d', 's1'], ['stream', 's1'], ['seq', '3']]),
  ev('e05', B, 34600, T + 5, [['d', 's1'], ['satori', 'datastream'], ['t', 'weather'], ['t', 'air']]),
  ev('e06', A, 34600, T + 6, [['d', 's2'], ['satori', 'datastream']]),
  ev('e07', C, 25050, T + 40, [['p', A]]),
  ev('e08', C, 25050, T + 40, [['p', B]]), // ties e07
  ev('e09', C, 1, T, []),
  ev('e10', A, 1, T + 1, [['d']]), // a tag with no value
  ev('e11', B, 34601, T + 50, [['d', 's3'], ['e', 'x1'], ['e', 'x2'], ['p', A, 'wss://relay.test']]),
  ev('e12', C, 34601, T + 60, [['d', 's1'], ['e', 'x2']]),
  ev('e13', A, 34600, T + 70, [['d', 's1'], ['status', 'deleted']]),
  ev('e14', B, 34601, T - 100, [['d', 's1'], ['seq', '0']]),
  ev('e15', C, 7, T + 80, [['t', 'air'], ['t', 'x']]),
  ev('e16', A, 34601, T + 90, [['d', 's1'], ['d', 's2']]), // two d tags
];

// The big pool: 520 events (more than the default max of 500), times tying in groups.
const big = Array.from({ length: 520 }, (_, i) => ev(`b${String(i).padStart(3, '0')}`, [A, B, C][i % 3], 34601, T + ((i * 7919) % 400), [['d', `s${i % 5}`]]));

const cases = [
  ['an empty filter takes every event, newest first, a tie in the order the events come', small, [{}]],
  ['no filters, no events', small, []],
  ['kinds', small, [{ kinds: [34601] }]],
  ['kinds, two of them', small, [{ kinds: [34600, 25050] }]],
  ['authors', small, [{ authors: [B] }]],
  ['authors, two of them', small, [{ authors: [A, C] }]],
  ['ids', small, [{ ids: ['e04', 'e01', 'nope'] }]],
  ['kinds and authors are AND-ed', small, [{ kinds: [34601], authors: [A] }]],
  ['since is inclusive', small, [{ since: T + 40 }]],
  ['until is inclusive', small, [{ until: T + 5 }]],
  ['since and until', small, [{ since: T + 6, until: T + 30 }]],
  ['since after everything', small, [{ since: T + 1000 }]],
  ['a tag filter, one value', small, [{ '#d': ['s2'] }]],
  ['a tag filter, two values', small, [{ '#d': ['s2', 's3'] }]],
  ['a tag filter takes any of an event\'s tags of that name', small, [{ '#e': ['x2'] }]],
  ['a tag filter on a tag with extra elements', small, [{ '#p': [A] }]],
  ['a tag filter on t', small, [{ '#t': ['air'] }]],
  ['two tag filters are AND-ed', small, [{ '#d': ['s1'], '#e': ['x2'] }]],
  ['a tag filter and kinds', small, [{ kinds: [34601], '#d': ['s1'] }]],
  ['a tag with no value matches nothing', small, [{ '#d': ['x'], authors: [A], kinds: [1] }]],
  ['an empty list for a tag filter takes nothing', small, [{ '#d': [] }]],
  ['an empty list for kinds takes nothing', small, [{ kinds: [] }]],
  ['kinds as a string is not a list: ignored', small, [{ kinds: '34601' }]],
  ['authors as a string is not a list: ignored', small, [{ authors: A }]],
  ['kind as a string in the list does not match a number', small, [{ kinds: ['34601'] }]],
  ['a tag filter that is not a list is ignored', small, [{ '#d': 's1' }]],
  ['ids null is ignored', small, [{ ids: null }]],
  ['a key of two characters after # is no tag filter', small, [{ '#ab': ['x'] }]],
  ['a lone # is no tag filter', small, [{ '#': ['x'] }]],
  ['an unknown key is ignored', small, [{ search: 'weather', kinds: [34600] }]],
  ['since as a string is ignored', small, [{ since: `${T + 40}` }]],
  ['since null is ignored', small, [{ since: null, kinds: [7] }]],
  ['until as a boolean is ignored', small, [{ until: true, kinds: [7] }]],
  ['limit 0', small, [{ limit: 0 }]],
  ['limit 1 keeps the newest', small, [{ limit: 1 }]],
  ['limit 3 on a kind', small, [{ kinds: [34601], limit: 3 }]],
  ['a limit that cuts a tie keeps the one that came first', small, [{ kinds: [34601], limit: 5 }]],
  ['limit larger than the matches', small, [{ kinds: [7], limit: 50 }]],
  ['a negative limit is ignored', small, [{ kinds: [34601], limit: -1 }]],
  ['a limit with a fraction is ignored', small, [{ kinds: [34601], limit: 1.5 }]],
  ['a limit as a string is ignored', small, [{ kinds: [34601], limit: '2' }]],
  ['a limit null is ignored', small, [{ kinds: [34601], limit: null }]],
  ['two filters are OR-ed, an event once, newest first', small, [{ kinds: [34601], authors: [A] }, { authors: [A, B] }]],
  ['two filters, each its own limit', small, [{ kinds: [34601], limit: 2 }, { authors: [B], limit: 1 }]],
  ['two filters, the second matches nothing', small, [{ kinds: [7] }, { kinds: [99] }]],
  ['a filter that is not an object takes nothing', small, [null, { kinds: [7] }]],
  ['only filters that are not objects', small, [null, [], 'x', 5, true]],
  ['an array as a filter takes nothing', small, [[{ kinds: [7] }]]],
  ['the setup REQ of a link: kind 25050 to one pubkey', small, [{ kinds: [25050], '#p': [A], since: T }]],
  ['the follow REQ of a link: a publisher\'s streams', small, [{ kinds: [34601], authors: [A], '#d': ['s1', 's2'], since: T + 15 }]],
  ['the big pool, no limit: capped at 500', big, [{}]],
  ['the big pool, limit above the cap: capped at 500', big, [{ limit: 600 }]],
  ['the big pool, limit 100', big, [{ limit: 100 }]],
  ['the big pool, a kind and an author', big, [{ kinds: [34601], authors: [B] }]],
  ['the big pool, a tag', big, [{ '#d': ['s3'] }]],
  ['the big pool, two filters', big, [{ authors: [A], limit: 30 }, { '#d': ['s4'], limit: 30 }]],
  ['the big pool, since', big, [{ since: T + 300 }]],
  ['a max of 3 caps a filter without a limit', small, [{ kinds: [34601] }], 3],
  ['a max of 3 caps a larger limit', small, [{ kinds: [34601], limit: 10 }], 3],
  ['a limit under the max is the limit', small, [{ kinds: [34601], limit: 1 }], 3],
  ['a max of 3 caps each filter, not the union', small, [{ authors: [A] }, { authors: [B] }], 3],
  ['a max of 0', small, [{}], 0],
].map(([name, events, filters, max], i) => {
  const pool = events === big ? 'big' : 'small';
  const ids = (max === undefined ? select(filters, events) : select(filters, events, max)).map((e) => e.id);
  return { name, pool, filters, ...(max === undefined ? {} : { max }), ids };
});

const line = (x) => JSON.stringify(x);
process.stdout.write([
  '{',
  `"regenerate": ${line('node tests/fixtures/direct_filter_gen.mjs <the app checkout> > tests/fixtures/direct_filter.json (the answers are src/nostr/filter.js select)')},`,
  '"pools": {',
  `"small": [\n${small.map(line).join(',\n')}\n],`,
  `"big": [\n${big.map(line).join(',\n')}\n]`,
  '},',
  `"cases": [\n${cases.map(line).join(',\n')}\n]`,
  '}',
  '',
].join('\n'));
