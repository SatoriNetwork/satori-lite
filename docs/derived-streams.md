# Derived streams: raw data into what the engine predicts

A stream computed from other streams, its output an ordinary publication of the neuron's. The first transform is
`km_moved`: the kilometres a phone moved in a day, from its OwnTracks location points.

Status: windows, `km_moved`, the registry, the storage, the runner, the wiring into the neuron (the publish path, the
loop, the auto-creation for Ingest) are built and tested (`satorineuron/derived/`, `NetworkDB`, `start.py`,
`tests/test_derived_*.py`), and run live (below, "Run live"). The routes are built and tested (sitting 4a:
`web/routes.py`, `tests/unit/test_derived_routes.py`), and so is the Pub/Sub page (sitting 4b:
`web/templates/dashboard.html`, `tests/unit/test_derived_page.py`; seen in a browser on seeded data).

## The need

A person who runs a neuron has streams that are not numbers (a phone's raw OwnTracks points). The engine predicts only
numbers, one per time step. The neuron needs one structured way to turn the values of one or more streams into a
number per time step, as a new stream of its own that then saves, predicts and stays private as every stream already
does. Not a parser per source.

## What shaped it

1. A publication's `source_stream_name`/`source_provider_pubkey` means "this publication PREDICTS that stream".
   `is_predicting`, `cascade_privacy`, `prediction_source`, the `_pred` announce metadata and the Pub/Sub "Original"
   badge all read it. A derived stream must not use those columns: `is_predicting(raw_points, ...)` would turn true and
   the engine would be fed raw JSON objects (it echoes them). Derivation gets its own tables.
2. The private publish path (`_networkPublishObservation`, private branch) already does what a derived value needs:
   `mark_published` for seq, `_networkProcessObservation` to save and predict, no relay. But it stamps the value
   `timestamp=int(time.time())`. A backfilled value must carry its window's end, or the engine sees 200 values at one
   instant. So three small parameters are added to existing functions (see Wiring).
3. `observations.round` already exists as an idempotency key that `save_observation` checks first (made for the
   bridge's on-chain rounds). A window is exactly that kind of key. No new idempotency mechanism.
4. `observations` was indexed on `received_at`, not `observed_at` (a point's `tst`). A window is a range of
   `observed_at`, so a backfill of N days would scan the stream N times. `idx_obs_observed` fixes it.
5. Ingest's point: stream `owntracks-<device>-location`, value the whole OwnTracks object (`lat`, `lon`, `tst`, `acc`,
   `batt`, ...), `seq_num = tst`, `observed_at = tst`. The relay keeps only the newest event per stream, so a neuron
   that was down has lost those points for good (Ingest SPEC 3). A point lacks nothing else we need.

## Tables

```
derived_streams
  id              INTEGER PRIMARY KEY
  stream_name     TEXT NOT NULL UNIQUE   -- the output publication's name
  provider_pubkey TEXT NOT NULL          -- this neuron's key, the output's provider (see below)
  transform       TEXT NOT NULL          -- registry name, 'km_moved'
  params          TEXT NOT NULL          -- JSON, only what differs from the transform's defaults
  tz_from         TEXT NOT NULL          -- 'set' (the zone is the person's) or 'default' (never known: UTC)
  "trigger"       TEXT NOT NULL          -- 'day' now; 'value' and 'week' name the others
  cursor          INTEGER                -- UTC end of the last window looked at; NULL before the first
  active          INTEGER NOT NULL DEFAULT 1   -- soft delete, as publications and data_sources
  created_at      INTEGER NOT NULL

derived_inputs
  derived_id      INTEGER NOT NULL REFERENCES derived_streams(id)
  position        INTEGER NOT NULL       -- a transform may care which input is which
  stream_name     TEXT NOT NULL
  provider_pubkey TEXT NOT NULL
  PRIMARY KEY (derived_id, position);  INDEX (stream_name, provider_pubkey)

observations: + INDEX idx_obs_observed (stream_name, provider_pubkey, observed_at)
```

- `tz_from` is a column and not a param: params are validated against the transform's defaults, and "was this zone
  ever the person's" is not one of them.
- `provider_pubkey` is the key the output is published under. A derived stream can read another's output (an input is
  a stream and a provider), so the privacy cascade needs to know which `(stream, provider)` an output is.
- The index is made after the migration that adds `observed_at`, so a database from before that column opens.
- The output also has a row in `publications` (no source columns, `cadence_seconds` 86400 as its label) and its `X_pred`
  publication (source = the output, provider = this neuron's key, always private), as the data-source route makes one
  for a private stream. So saving, `_pred`, `_networkRunEngine` and the private gates are the existing ones.
- Inputs are a child table, not JSON, so "which derived streams read this stream" and the privacy rule are one query.

Window state is only `cursor`. Nothing about an open window is kept anywhere, so a restart loses nothing.

### NetworkDB

`add_derived` (the output publication, then its `_pred`, then the row and its inputs: a crash in between leaves only
a publication nothing derives; a removed name is reactivated with its cursor, so its windows go on with no gap and no
repeat), `get_derived`, `get_active_derived`, `get_all_derived` (rows with `params` parsed and `inputs` in position
order), `set_derived_cursor`, `set_derived_params(name, params, tz_from=None)` (the cursor stays), `remove_derived`
(soft), `derived_privacy`, `has_round`, `observed_range(stream, provider, lo, hi, newest_first, limit)`,
`observed_extent(stream, provider)` (how many observations, and the newest `observed_at`: the list route's `values` and
`last_window_end`).

`observed_range` is the one read of points, `(observed_at, value)` with `lo <= observed_at < hi`: `DbSeries.points`,
`before` and `after` are it with different arguments. A point with no `observed_at` is not read; two points in one
second come in the order they were stored. Every shape of it goes through `idx_obs_observed` (a test reads the query
plan of each).

## The transform registry

`satorineuron/derived/`: `base.py` (`Window`, `WAIT`, `Series`, `Transform` with its `validate`), `windows.py`
(`check_tz`, `next_boundary`: the zone's day boundaries), `__init__.py` (the registry), `series.py` (`DbSeries`),
`create.py`, `runner.py`, `km_moved.py`. Plain dict, no plugin machinery.

```python
@dataclass(frozen=True)
class Window:            # half open [start, end), UTC epoch seconds
    start: int; end: int; tz: str
    known_until: int     # stored points up to here are final (the runner: now - grace); a silent day needs it

class Series:            # what a transform may read; DbSeries backs it with networkDB
    def points(self, start, end) -> list[tuple[int, Any]]   # (observed_at, value), by observed_at
    def before(self, t, n=20)    -> list[tuple[int, Any]]   # newest n strictly before t, newest first
    def after(self, t, n=1)      -> list[tuple[int, Any]]   # oldest n at or after t

class Transform:
    name: str; arity: int | None      # number of inputs; None: any
    trigger: str                      # 'day'
    defaults: dict                    # every param and its default
    def validate(self, params: dict) -> dict          # ValueError on a bad one; returns the params whole
    def window(self, win: Window, inputs: list[Series], params: dict) -> float | None | WAIT
```

A transform is a pure function of stored points and params: no clock, no DB, no network, so a recompute gives the same
number, and a test is a list of tuples. `None` means no value for this window; `WAIT` means not decidable yet (later
points could change it), the runner holds the cursor. The runner owns windows, the cursor, backfill, publishing and
privacy. A transform owns only its number. Adding a transform = one file and one `register` line. A transform whose
trigger is 'day' has a `tz` param.

`DbSeries` returns the `value` of the envelope the neuron saved (`{"stream_name", "timestamp", "value", "seq_num"}`).
A point that cannot be read (not JSON, no `value`, a NULL value) is still a point, with the value `None`: a page of
the series stays a page, and a transform ignores it.

## km_moved (the first)

Input: one location stream. Param defaults: `tz` (see below), `acc_max_m` 100, `quiet_days` 3, `min_move_m` 20.

For a window, take its points ordered by `tst`, preceded by the newest earlier point with a usable fix as the anchor.
Usable: has `lat`/`lon` (finite, in range), and `acc` absent or a number from 0 to `acc_max_m` inclusive. Walk the
usable points keeping an anchor and `last_seen`, the time of the newest usable fix, jitter included:

- A point whose distance from the anchor is at most `max(anchor acc, its acc, min_move_m)` is jitter: it moves
  nothing, the anchor stays (so a slow drift never sums up), and `last_seen` moves to it.
- Otherwise, if the silence (its time minus `last_seen`) is at most `quiet_days` add the haversine distance (textbook,
  mean radius 6371.0088 km); if longer the movement is unknown, add nothing. Either way it is the new anchor.
- A segment belongs to the window of its later point, so a day's number needs no splitting at midnight, and a day with
  one point has one segment (from the earlier day's last point).
- The window's value is the sum of its segments, if at least one was known (jitter, or counted); a window with usable
  points but no known segment (one point and no anchor, or only unknown movement) has no value, `None`: a day that
  cannot be known is missing and not a 0.0. Rounded once, to 3 decimals.

## What a silence is (the overnight case)

Found in OwnTracks' own source and booklet (2026-12-17). Both apps' default mode is Significant changes, and in it a
resting phone posts nothing new:

- iOS: `monitoring_preference` is 1 (Significant) in the app's MQTT.plist. The booklet: reports on "significant
  location changes only (>500m and at most once every 5 minutes)", and "if you don't move, no new location is
  published - even if you don't move for hours". The one exception is the `p` ping, which the app's background refresh
  task fires when iOS decides (`BGAppRefreshTaskRequest` with no `earliestBeginDate`; the booklet: "once in a while",
  "issued randomly"). It is not a schedule: some nights give none.
- Android: `DefaultsProvider` sets `monitoring` Significant, `locatorInterval` 60 s, `locatorDisplacement` 500 m, `ping`
  15 min (WorkManager's floor). The ping worker re-publishes the last published location unchanged: its `tst` is the
  old fix's time (`created_at` is the new one). Ingest keys a point by `tst`, so these repeats are dropped and a
  resting Android stores nothing new either.

So the silence is the normal signature of a phone at rest, and the move appears in the first point after it. A bound
on how long a phone reports (the earlier `gap_seconds`, 12 h) is wrong for a phone that never reports at rest. What the
bound must be is the longest silence that rest explains, past which "the phone was off or its data lost" is the likelier
reading. That is `quiet_days`, the bound the silent-day rule also uses; two bounds for one belief would disagree. It is
one constant, 3 days (259200 s): a quiet weekend in is Friday evening to Monday morning, about 60 h, and a long
weekend still passes the next silent-day check; a week dark does not.

The rule: a segment whose silence is at most `quiet_days` is a move that happened and counts (the 21:30 at home to
10:00 at work 6 km away is 6 km); a longer silence makes the segment unknown, adds nothing and becomes the new anchor (a
phone off for a week and on 3000 km away gives no spike). Edges are inclusive: exactly `quiet_days` counts, one second
more does not. The silence is measured from the last usable fix, jitter included, not from the anchor: a phone that
keeps posting from one place for five days is not "silent for five days", and its first real move counts. Unusable
fixes (bad accuracy) do not break a silence: they are ignored whole.

Silent days follow from the same belief and use the same bound. A window with no point: no usable fix before it means
no value; with a later usable fix, 0.0 if the silence (that fix's time minus the last one before the window) is at most
`quiet_days`, else no value; with no later fix known: no value once the silence known so far already exceeds
`quiet_days` (`Window.known_until`, set by the runner to now minus grace), else `WAIT`. A window with points of which
none is usable has no value. How many points a stationary day gives on a real phone, and whether `acc_max_m` 100 keeps
them (significant-mode fixes are often cell or Wi-Fi based, with accuracies of hundreds of metres), is the one thing
real data must set: both are constants. `acc_max_m` stays 100 (decided 2026-12-17: a dropped coarse fix loses no
distance, since the anchor carries over it, while a kept one adds false km); it is set from the first week of real
points, in the end-to-end task.

## Time zone

A param `tz` of the derived row, an IANA name, so a day is the person's calendar day. It comes from the person's
browser (decided 2026-12-17): the "Show my code" page sends Intl's `timeZone` as `tz` (the page: 4b; the route:
4a), and the neuron keeps it as its owner's zone: `derived.set_owner_tz(db, tz)` (ValueError for a name that is no
zone, nothing changed) in the `meta` table under `owner_tz`, read by `derived.owner_tz(db)` (None until it is set). No
`timezonefinder`: nothing is looked up from a point.

`derived.create` picks the zone: a `tz` given in the params wins; else the owner's zone; else `UTC` and `tz_from`
`'default'`. A given or an owner's zone is `tz_from` `'set'`, even when it is `UTC`. The owner's zone is copied at
creation: a later change of it does not move a stream already made (the update route does, from the next window).
The one exception is a stream that never knew a zone (`tz_from` `'default'`, UTC): `set_owner_tz` moves each such
active stream with `derived.update(db, name, {'tz': tz})`, so its next window is cut in the person's zone and from then
on the zone is the person's (`'set'`; a later zone does not move it). It returns the names it moved; one that fails is
logged and left, and the rest go on.
Only the params that differ from the transform's defaults are stored, so a zone of `UTC` is not stored and `tz_from`
says whether it was chosen.

No stored point carries a zone. OwnTracks' booklet lists no `tzname` on a location, and neither app's source writes
one (iOS `waypointAsJSON`, Android `MessageLocation`); the OwnTracks Recorder adds that field to its own records, and
Ingest takes the phone's message, not the Recorder's. The neuron's own zone is not used (a container is UTC; the box
may be elsewhere).

It is the home zone, not followed while travelling: a flight does not recut days. Boundaries are "the next local
midnight after the previous boundary in zone `tz`", so a changed `tz` takes effect from the next window, which is
longer than 0 and at most 25 hours (the next midnight in the new zone is under a day away, a DST day adds an hour),
with no gap and no overlap (the cursor is the previous boundary). A DST day is a 23 or 25 hour window the same way. A
zone whose midnight does not exist that day (Havana, Beirut) uses the first instant of the local date; a midnight that
happens twice (Havana's November) uses the first; a test pins each.

## When it runs, and what a value costs

`derived.run_pass(db, stream_name, now, publish, pubkey, grace=GRACE)` is one pass over one stream, and returns how
many windows it went past (looked at and final). It re-reads the row, so a delete or a zone update that happens
meanwhile is seen, and does nothing for a name that is not an active derived stream.

1. The windows. From the cursor (NULL: from the next local midnight after the earliest stored point of any input),
   each window is due when `end + grace <= now` (`GRACE` 3 h, so a phone's queued points that post on landing are in).
   The transform is asked for each in order; `WAIT` stops the list.
2. Computed first. All due windows are computed before one is published: only the last valued window is predicted, so
   the pass has to know which that is, and a transform that raises then changes nothing (no value, no cursor move).
3. Published in order. A window with a value goes through `publish(stream_name, value, *, timestamp, round_num,
   predict)`, a sync callable (the neuron's private publish path: `mark_published`, save, ingest, forecast). Every
   window but the last valued one has `predict=False` (the engine ingests it for training with no forecast), so a week
   back costs one forecast.
4. The cursor moves per window, so a failure keeps what was done. A window with no value (`None`) publishes nothing,
   is final and moves the cursor. `WAIT` holds the cursor before it.
5. The saved round is the proof. After each publish the runner asks `has_round`; if the round was not saved (the
   real publish returns 0 for a private stream and for "not registered" alike) the pass stops with the cursor where
   it was. A publish that raises propagates, cursor unmoved.
6. The round guard. A window whose round is already saved (a crash between the save and the cursor) is skipped without
   publishing, so seq is not bumped and nothing is forecast twice; the cursor moves past it.

A stream held by `WAIT` or by a publish that saved nothing stays "due now": its cursor is still behind
`next_boundary(cursor) + grace <= now` after the pass. The loop does not spin on it (below).

Cost of one value: one indexed range read of the window's points (a day of OwnTracks is 100 to 2000 rows), the
transform, one `mark_published`, one save, one engine ingest and forecast through the private path. Once a day per
stream, in `asyncio.to_thread`, no LLM, no network.

### The loop

`derived.next_due(db, stream_name, grace=GRACE)` (runner.py) is when the next window of a stream is due: the end of
the window after the cursor (NULL cursor: after the first whole day following the first stored point) plus `grace`, the
very test `run_pass` makes, so at `now == next_due` a pass goes past a window and a second before it does not. None for
a stream with no points yet, a removed one and an unknown one.

`derived.rules(db, stream_name)` (runner.py) is how a stream's windows are made, for a page that tells a person: `{'unit':
the transform's trigger ('day'), 'tz': the zone its windows are cut in, 'grace': GRACE read when asked}`. None for a
stream that is not derived; a removed stream has them too, for its values stay. `derived.day_of(end, tz)` (windows.py)
is the local date (ISO) of the window ending at `end`: the date of its last second, `end - 1`, for `end` is the next
window's first.

One task, `_networkDerivedLoop` (start.py), created in `_networkReconcileLoop` next to `explore_task` (`if
derived_task is None or done()`) and cancelled in its `finally`. It is event-driven, not polling:

- It makes `self._derivedWake = asyncio.Event()` when it starts (the reconcile loop sets it to None when it starts, so a
  wake never reaches an event of a dead loop). Each turn it clears the event, awaits `_networkDerivedOnce()`, then
  `wait_for(wake.wait(), delay)`. Cleared before the pass, so a wake that comes during one (a stream made while it
  works) is not lost. A pass that raises is logged and counts as an hour, so it cannot spin.
- `derivedWakeSync()` wakes it from any thread (`call_soon_threadsafe(wake.set)`; nothing when the loop or the event
  does not exist yet: the loop's first pass finds the stream). `_networkIngestAsk` calls it when it made a stream;
  the routes call it on a stream created, updated or deleted, and when "Show my code" moved a stream to the zone.
- `_networkDerivedOnce()` returns the seconds to sleep. In one worker thread (`asyncio.to_thread`: the transform's
  reads and the forecast must not hold the loop) it asks each active stream for `next_due`, runs `run_pass` for those
  due by the neuron's clock (`_utcNow()`, the seam the prediction timing already uses), and the pass's `publish` is
  `run_coroutine_threadsafe(_networkPublishObservation(...), loop).result(timeout=600)`. A stream that raises is logged
  and the others still run.
- The spin rule. After the pass it asks `next_due` again and ignores every stream still due (held by `WAIT`, a publish
  that saved nothing, one that raised): it sleeps `min(3600, soonest future due - now)`, an hour when there is none.
  Such a stream is asked again at the next wake or the next hour, never in a tight loop.

Nothing runs per point: the raw path (`_networkProcessObservation`) has no hook and no lookup of derived streams. The
"each new value" trigger is a name in the `trigger` column and an interface slot, not built: none of the planned
transforms (hours at home, left and back, km, sleep, spending, steps) needs it, they are all per day.

## Timing and numbering

- `timestamp` = `observed_at` = the window's END (UTC epoch). The value is dated when it became knowable, so the
  engine's time order is the order it was learned; the value computed at 03:00 on the 17th for the 16th is dated 00:00
  on the 17th (local). The forecast it returns is for the next value, the 17th. Spacing is 24 h (23 or 25 across DST),
  so the engine's cadence comes from the data; the publication's `cadence_seconds` 86400 is the label only. Pinned by
  `tests/test_derived_wiring.py` (`TestCadencePin`): ten daily values through the real `_relayPredict` and a real
  StreamModel, all but the last with `predict=False` as a pass sends them, give a forecast, also across London's 25 h
  day (2026-10-25); a value on each is a forecast as well.
- `seq` = the publication's own counter (`mark_published`), contiguous, as every publication. Windows are written only
  in order and the cursor never goes back, so seq is monotonic with time.
- Identity of a window = `round` column = the window end. `save_observation` already refuses a second row with the
  same round, so a crash between the save and the cursor update re-computes that window and the save is a no-op; the
  runner checks the round first so seq is not bumped for it.

## Backfill

Same code as the live pass. Cursor NULL: the first window starts at the next local midnight after the stream's FIRST
stored point (the first, partial day is skipped: its number would be wrong, a window cannot be amended, and a wrong
first value trains the model). Then every window whose `end + grace <= now` in order, from stored points. On
creation, after the neuron was down, after a restart and after a long silence it is the same loop, so "missing" means
after the cursor. A window looked at and found without a value (silent beyond `quiet_days`, unusable fixes) is final:
points arriving later than its grace are not counted for it. The raw points stay whole. Counting starts at what the
neuron stored: it cannot reach for points the relay already replaced.

## Privacy

The output publication is private if any input is private, or unknown (no subscription row for it, or for this
neuron's own streams no publication row): fail closed. `NetworkDB.derived_privacy(inputs, pubkey)` returns `'public'`
or `'private'`: private for any private input, any unknown input, no inputs, or a level it does not recognise. An
input counts only with its own provider: a stream of another provider with a known name is unknown. An unsubscribed
stream keeps the privacy it had.

`add_derived` applies it at creation, and an output that was private never becomes public by a create: a delete then a
create with public inputs keeps it private (only the user's own act on the output makes it public). The `_pred` is
always private.

Cascade. `cascade_privacy` is already called from `subscribe` and the data-source route. When a stream turns private
(any level but `public`) it makes private every derived output reading it, soft-deleted ones included, and its `_pred`,
and then what reads those, to any depth. It goes one way only: a stream turning public changes no derived output, for a
person's km a day does not become public because a stream did; only the existing mirror (what predicts the stream
takes its privacy) is as it always was. It returns the names it turned from public to private, so a caller can
tombstone what a public output put on the relays: the routes do, once each ("Routes").

A private output is never announced, sent to a relay or Central, and never priced (the data-source route's rules,
unchanged, since no new publish path is added).

## Auto-creation for Ingest

`_networkIngestAsk` holds Ingest's key after every ask (hourly, and each minute after a new code). Right after it (before
it connects to the relays, in `asyncio.to_thread`, in a try/except so a failure never fails the ask) it calls
`derived.ensure(db, ingest_key, pubkey, cap)` (`derived/create.py`; `cap` is `getMaxTotalStreams()`), which makes
`owntracks-<device>-km-per-day` (the Ingest naming family, with its `_pred`, private) for each active subscription of
Ingest's key named `owntracks-<device>-location` (a device name may hold hyphens), and returns the names it made; if
any, the ask wakes the loop. The rules:

- Once per input, ever. An input that has any `derived_streams` row for the transform, active or deleted, is left: a
  deleted one stays deleted ("deletable as any publication"), also when its input is subscribed again.
- A name already taken is never taken over: a publication of that name by hand (no derived row), or a derived row of
  another input. (A publication left by a crash inside `add_derived`, the output written and the row not, holds its
  name the same way, and is not repaired: rare, and harmless, as the design of `add_derived` said.)
- The cap, counted as the routes count it: `count_active_user_publications() + count_active_subscriptions() >= cap` ends
  the run (logged), what is left waiting for room; at most 32 Ingest streams, so at most 32 of these. A stream made
  counts at once, so room is checked before each.
- One that cannot be made is logged and the others go on. No key for Ingest yet: none made.
- The owner's zone is taken as `create` takes it (`tz_from` 'set' when it was ever reported, else 'default': UTC).

Run on every ask rather than only when the stream is new: it is a few reads, it repairs a crash between subscribing and
deriving, and `apply_answer`'s "changed" also names moved streams. It needs no tap and no key.

## Routes (login_required, JSON, like the data-source ones)

All in `web/routes.py`; `tests/unit/test_derived_routes.py` runs them through the real routes on a real NetworkDB. A
route that refuses writes nothing and wakes nothing.

- `GET /api/network/derived` (`?all=1` adds deleted): `{'derived': [...]}`, the rows with `inputs`, `params`,
  `tz_from`, `cursor`, `values` (how many observations the stream holds) and `last_window_end` (the end of the window
  of its newest value, which is not the cursor when later windows had none). Both come from
  `NetworkDB.observed_extent`.
- `POST /api/network/derived` `{transform, inputs:[{stream_name, nostr_pubkey}], params?, name?, stream_name?}` (an
  input may name its provider `provider_pubkey`, as the storage does): `derived.create`, which validates through the
  registry (arity, params, zone), after the checks below; wakes the loop and returns `{'success', 'derived': row}`. The
  auto-creation calls the same `create`. With no `stream_name` it is `<first input>-<transform, '_' as '-'>`. A delete
  then a create of the same name reactivates the row with its cursor. A 400 for:
  - no body, a transform that is no name, inputs that do not validate (`derived.check_inputs`), an empty input list, a
    `stream_name` or `name` of the wrong type, a transform or params the registry refuses;
  - this neuron has no network key yet;
  - a `stream_name` ending `_pred` (the prediction stream of a stream is no stream to derive);
  - an active derived stream of the name (the message points at the update route);
  - a publication of the name that is no derived stream's, deleted or not (never taken over), and the publication of a
    deleted derived stream that a person took by hand since (it is active while its derivation is deleted);
  - `X_pred` held (active) by anything but `(X, this neuron's key)`: one prediction stream per name, and a `_pred` made
    by hand is not taken over;
  - no room: `count_active_user_publications() + count_active_subscriptions() >= cap`, the data-source route's
    message. A deleted one made again counts as a new one.
- `POST /api/network/derived/update` `{stream_name, params}`: `derived.update`, for the windows to come. `params` is
  a non-empty object, laid over the stored ones and validated as at creation, only what differs from the defaults
  stored; a `tz` given (also `UTC`) makes `tz_from` `'set'`, any other param leaves it. The cursor stays and what was
  published stays. 404 for a stream that is no derived stream or was deleted, 400 for no body, a stream or params of the
  wrong shape, or params that do not validate; a success wakes the loop and returns `{'success', 'derived': row}`.
- Delete: the existing `POST /api/network/publication/remove` gets `remove_derived(stream_name)` next to
  `remove_data_source`; the `_pred` and the tombstones it already handles. It wakes the loop only if an active derived
  stream went. Observations and predictions stay, as for any publication.
- `GET /api/network/publications` annotates each row that has a derived row with `derived: {transform, inputs, tz,
  tz_from, cursor}` (as the subscriptions route annotates `ingest`), so the page needs no second call; `tz_from` and
  `cursor` are for the drawer's line. A deleted one is annotated too (with `?all=1`), but not a name a person took by
  hand since (an active publication over a deleted derivation).
- A stream turning private takes down what it put on the relays: `_tombstone_turned(startup, names, done)` tombstones
  each name that is an active publication and not in `done`, forced (its row is private by then), once each.
  `subscribe` takes the active public publications before the subscribe and passes those that are private after it
  (what predicts the stream, the outputs derived from it, and what reads those); the data-source route passes what
  `cascade_privacy` returns, with the two it tombstones itself (the stream and its `_pred`) as `done`. Other paths that
  flip a stream's privacy: none (`ingest.py` subscribes only streams that are already private).
- `POST /api/ingest/code` takes the person's zone: the body's `tz` (`get_json(silent=True)`; none sent, or a body that
  is no object, changes nothing). `derived.set_owner_tz` keeps it and moves the streams that never knew a zone (above);
  the loop is woken if any moved; the answer carries `tz_taken: true`. A value that is no zone never refuses the code,
  for a browser on an old system can send a name this neuron's tzdata lacks and that person would never get their
  code: the code is made as always, the zone is ignored and logged, nothing is changed, and the answer says
  `tz_taken: false`. With no `tz` sent the answer has no `tz_taken`. `POST /api/ingest/code/new` takes no zone.

## Pub/Sub page (as built, sitting 4b; no new page)

All in `web/templates/dashboard.html`, over what the routes give: a publication's `derived` annotation (`transform`,
`inputs`, `tz`, `tz_from`, `cursor`) and the `privacy` both lists already carry. Its helpers are small functions
(`pubSourceCell`, `privateMark`, `pubDerivedLine`, `syncPubDrawerHead`, `browserZone`) that `tests/unit/test_derived_page.py`
cuts out of the rendered page and runs in node.

- **Source.** A derived row shows `km_moved of owntracks-ab-location` (the transform, then its inputs' stream names,
  comma-separated) in the muted small text a `_pred` row's source has, where a data source has the blue "Original" badge.
  A `_pred` still shows the stream it predicts. Its "+ Add" class link is not drawn, and the drawer's Edit button is
  hidden (both are for data sources); Delete works as it is.
- **The drawer's line**, under the title, for a derived row only: `Days in Europe/London, through 16 Dec.` The day is the
  one before the cursor (the cursor is the end of the last window looked at), in the stream's zone, written by the browser
  (`en-GB`); `none done yet` while the cursor is NULL; no date where the browser lacks the zone's name. While the zone
  was never known (`tz_from` `default`, so UTC) the line goes on: `Your time zone was never given: opening Show my code in
  this browser sets it.` Opened for a row that is no derived stream, the Edit button is back and the line is gone. The line
  is read from the list the page holds, so a reload of the list (after Show my code) rewrites it with the drawer open.
- **Private.** A small lock (Material icon `lock`, its title says what it means: publications "Private: kept on this
  neuron, never published.", subscriptions "Private: its data stays on this neuron, and nothing made from it is
  published.") beside the name of every private row, publications and subscriptions alike. Private is any level but
  `public`, as the data source form reads it, so a row with none counts as public (the column's default).
- **The nag** ("N of your publication is missing a classification") counts no private row, for classifying is for
  discovery and a private stream is never announced, and no derived row either: its class link is not drawn and the
  nag's button opens the data source form, which a derived stream has none of.
- **Show my code** sends `{tz}` (Intl's `timeZone`, `Content-Type: application/json`) with its POST to
  `/api/ingest/code`; the new-code POST sends none. Where the browser gives none, nothing is sent and the neuron
  changes nothing. The answer's `tz_taken: true` reloads the publications (a stream that was on UTC is on the person's
  zone now and its line says so); `false` shows `This neuron does not know your browser's time zone (X), so your days
  stay as they were.` in the panel, beside the code, which is shown as always.
  The panel's text names where to get OwnTracks (links to the App Store and Google Play, opened in a new tab with
  `rel="noopener"`), says its points show in about a minute (the neuron asks for a new code's points each minute), and
  links to My life, where they then are.

Its values table is the existing one (its Published At is the window end, for a derived stream). My life
(`/my-life`) does not date a derived stream's latest value by that stamp, which reads as the next day: the stream's entry
in `/api/my-life` has `latest.day` (`derived.day_of` of the stamp, in the zone of `derived.rules`), and the page says
`For 17 Dec` (the drawer's style, the day shown at UTC so no browser zone moves it). A stream that is not derived has no
`day` and is dated by its time. A derived stream with no value yet has
`waiting` in its entry, and the page says it under "No value yet": `The first number is for the first whole day. It comes
3 hours after that day ends.` The first day is partial and has no number (it cannot be amended), and a day is made
`GRACE` after it ends, so a person who sets up on day 1 sees their first number in the morning of day 3. The words are
made from `derived.rules` (its `unit` and `grace`, in whole hours or else minutes), never a number kept in the page.

## Edges

| Case | What happens |
|---|---|
| No points in a day | The silent rule (What a silence is): with a later fix, 0.0 if the silence is at most `quiet_days`, else no value; with none yet, no value once the silence known so far exceeds `quiet_days`, else WAIT. |
| One point in a day | One segment, from the last usable point before the day: counted if its silence is at most `quiet_days` and it is beyond jitter. |
| A resting night (the overnight case) | Last point at home 21:30, next at 10:00 at work 6 km away: 12.5 h of silence, at most `quiet_days`, so the 6 km count on the day of the 10:00 point. |
| Phone off for a week | Seven silent windows: no values (over `quiet_days`). The first point after: its silence is longer than `quiet_days`, so the segment is unknown, adds nothing and the point becomes the anchor; the day has a value only if it holds a known segment too, else none. No spike of thousands of km. |
| Neuron down | Windows after the cursor are computed on the next pass from what was stored. Points the relay replaced while it was down are gone, so a half-down day undercounts. Not detectable from the points, accepted. |
| Time zone change | Travel: nothing. A move: the update route, from the next window, which is up to 25 h; no gap, no overlap. A window that waited (WAIT) is cut again from the cursor in the zone it has now. |
| DST day | A 23 or 25 hour window; the next local midnight rule. |
| Two phones | Two location streams (`owntracks-<device>-...`, Ingest never interleaves them), two km streams, two predictions. A person's total is a later transform with two inputs; the registry's `arity` and `derived_inputs.position` already allow it. |
| Duplicates | A repeated `tst` is dropped by `save_observation` already (seq = tst). Two points in one second keep one (the SPEC's known loss). A repeated position is jitter, 0 km. A window written twice: the `round` guard. |
| Restart mid-window | Nothing is held for an open window; the cursor is on disk. A crash between save and cursor: the same window is recomputed and its save is refused by the round. |
| Points arrive late | Within `grace` (3 h): counted. After: not counted for a window already looked at; the raw stream keeps them. |
| A point with a bad time or fix | `_safeEpoch`'s bounds; no `lat`/`lon` or `acc` over `acc_max_m`: ignored by the transform. A stored value that is not readable is a point with no value. |
| An input unsubscribed | The loop finds no new points, the silent rule holds the cursor then moves it: no new values. The derived row, its history and `_pred` stay until deleted. |
| A deleted stream | Does not run. Created again with the same name, it goes on from its cursor: no gap, no repeat. |
| Raw JSON in `_pred` | Not possible: `_pred` of a derived stream is made from the derived output, which is a float. |

## Wiring (the only edits to existing code)

1. `_networkPublishObservation(stream, value, game=None, *, timestamp=None, round_num=None, predict=True)`: the value is
   dated `timestamp` or now. The private branch passes `round_num` and `predict` on to `_networkProcessObservation`.
   The public branch uses the same timestamp for its saved row and for the observation it sends, and also passes
   `round_num` to `save_observation` (beyond the first design: without the round, `run_pass`'s `has_round` stops a
   public derived stream after its first value; it matters from sitting 4, where an output may be made public). Today's
   callers pass none: unchanged. `run_pass`'s `publish` is this, made sync by `_networkDerivedOnce`.
2. `_networkProcessObservation(obs, *, round_num=None, predict=True)`: `round_num` wins over the one it reads from a
   dict value; `predict=False` takes the branch that ingests with no forecast (the one a central stream takes after it
   predicted today).
3. `_networkIngestAsk`: the `ensure` call. `_networkReconcileLoop`: the task. New in start.py: `derivedWakeSync`,
   `_networkDerivedLoop`, `_networkDerivedOnce`.
4. `NetworkDB`: done (see Tables).
5. `requirements.txt`: `tzdata` (done; zoneinfo needs a zone database, the slim images may not have one).

6. Sitting 4a, `web/routes.py` (the routes above): `subscribe` and the data-source route tombstone what a stream turning
   private takes down; `publication/remove` calls `remove_derived`; `publications` annotates; `ingest/code` takes `tz`.
   `NetworkDB.observed_extent`.

Everything else is in `satorineuron/derived/`: start.py gets about 125 added lines, almost all of them comments and the loop.
`tests/test_ingest_e2e.py`'s two `get_all_publications() == []` now name the km stream and its `_pred`, since the ask
makes them: the point of each, that the raw stream has no prediction stream of its own, still holds.

## Departures from the first decision, and why

- **Not in `publications.source_*`** (finding 1): own tables. The decision said "an ordinary publication"; the output
  still is one, only its derivation is kept apart.
- **Only the day trigger is built.** The "each new value" trigger stays a name and an interface slot until a transform
  needs it; every planned one is per day, and an unused hook on the hot raw path is debt.
- **One-way privacy.** The decision said the existing cascade where it fits. It mirrors (an input turning public makes
  the output public). For a derived value (a person's km a day) that never happens by a cascade: it ratchets private,
  and only the user's own act on the output makes it public.
- **"Every missing window" means after the cursor.** A window looked at without a value, or already written, is final;
  a point later than its grace is not counted. Re-deriving old windows needs a recompute the user asks for, which is
  not built.
- **First partial day skipped, silent days by the rule above.** Both exist so a day that cannot be known is missing and
  not a wrong number.
- **Auto-creation on every ingest ask,** not only on a new stream (repairs itself).
- **The loop sleeps till the soonest future due and ignores a stream that is due after its pass** (the first design
  said "the earliest instant any stream is due", which for a held stream is now, and would spin).

### Where the build differs from the design it began with

- `derived_streams` has `tz_from` and `provider_pubkey` columns; the design's table list had neither.
- There is no `derived_inputs_of`: `get_derived` carries the inputs. `observed_range` is one parameterized read behind
  `points`, `before` and `after`.
- The runner is `run_pass(db, stream_name, now, publish, pubkey, grace=GRACE)`, not `run_pass(db, row, now,
  publish)`: it re-reads the row, and returns the number of windows it passed.
- `cascade_privacy` returns the names it turned from public to private (it returned nothing).
- The routes' departures from the design above: the annotation carries `tz_from` and `cursor` as well; a stream that
  never knew a zone follows the owner's zone when it is first reported (the design said a later change moves none); the
  create route refuses a `_pred` name, one held by anything but this neuron's own prediction, and a name taken by hand
  (deleted or not); `check_inputs` is public so the route and `create` have one validator; `derived.update` is the one
  place that changes params.
- The owner's zone lives in `derived/create.py` (`set_owner_tz`, `owner_tz`), over `meta`, so `network_db.py` still
  loads on its own (`test_network_db.py` needs that).

## Run live

A neuron started from the worktree by `scripts/users-neuron.sh` (neuron-lite, worker mode, its own config, data and
wallet; the engine's database and models in its own `data` and `models`; live Central and the two live relays; Ingest's
directory unreachable on purpose, so the rows were seeded: a made-up Ingest key, its `owntracks-ab-location`
subscription, 82 OwnTracks points over a partial first day, 12 whole days of which one silent, and today's morning). On
its first reconcile it made `owntracks-ab-km-per-day` and its `_pred` (private) through `_networkIngestAsk`, the loop's
first pass published 12 values, one per whole day, each dated and rounded by its window end, the first partial day
skipped, the silent day 0.0, and made one forecast: the engine's (log `prediction #8 for owntracks-ab-km-per-day
(engine)`; the stable model was the StarterAdapter, which is the last value, while the pilot, upgraded to XgbAdapter,
waited in the training queue), 14.09, the last window's value, kept in the predictions table and unpublished. The 12 stored values equal a second computation
of the same days made apart from the transform (consecutive-fix distances, haversine and equirectangular).

Stopped and started again on the same data: still 12 values (seq 1 to 12), the same single forecast, the same cursor;
no value, no prediction line, nothing published but the neuron's relay list (`next_due` is 2026-12-18 03:00 UTC, so
nothing was due). The loop logs only a skip or a failure, so a pass that finds nothing due leaves no line; no Derived
warning or error was logged in either run.

From the relays' side (`REQ {"authors": [the neuron's key], "limit": 500}` to both, since the start of the run and from
the beginning of time, the secret read in code and not printed): each holds 11 events by the neuron's key, ten kind
34601 (the `<name>_pred` of Central's ten predicted streams, seq 1, the engine's forecasts) and one kind 10002 (its
relay list). The raw JSON of each of the 22 holds none of `owntracks`, `km-per-day`, `km_per_day`, `Km per day`, the
plain names of the phone's two streams and their `_pred`s, the labels `ingest.label` gives for the four, or the Ingest
key; the control, `temp_beijing` (a Central stream it does publish a `_pred` of), is found in one event of each relay.
The log agrees: 22 `published` lines over both runs (ten `_pred`s and the relay list, each to two relays), none names
the phone's streams. The first launch of this worktree, which ran with no engine, had published echo forecasts of those
ten under the same key; they are no longer on either relay (the key's events from the beginning of time are these 11).

The Pub/Sub page (`/p2p`) lists `Km per day of ab` (Original, 24h, Free, seq 12, Active) and `Predictions for Km per day
of ab`. It does not say private: no publication row draws its privacy, and `GET /api/network/publications` says
`"privacy": "private"` for both. Sitting 4b's page shows it (a lock) and the stream's source.

## Not verified, and why it is safe to build anyway

- A real phone's points: how many a stationary day gives, and a real day's gaps against `quiet_days`. The seeded points
  are made up (about seven a day).
- The engine's forecast once it has trained on more days: the live stream had 12 values, so the forecast was the
  StarterAdapter's (the last value); the cadence from the timestamps is pinned by test (ten daily values through the real
  `_relayPredict`, also across a 25 h day) and showed a forecast live, nothing more.
- Not run live, only tested (`tests/test_derived_wiring.py`): a pass at a later window (the next, 12-18 03:00 UTC), the
  loop's wake from an ask answered by a real Ingest, a time-zone update, a DST day.
- The page's own pieces against a real neuron: it was looked at in a browser on the routes of this branch with a copy of the
  seeded database (no Central, no relay), and its functions are tested in node.

None changes a table: each is a constant or a test.
