# AI Prediction Engine — Data Flow

How observation data moves through the node: where it comes from, how a
timestamp/value pair becomes a row in a dataframe, how predictions are made,
and how they get back out for scoring.

> Scope: this documents the code on the `seer` branch after the efficient
> central-path port (2026-05-23). It is the reference for ongoing engine work.

---

## TL;DR — there are two engines, not one

The node runs **two completely separate prediction systems** at the same
time. They share no code, no dataframe, and no model state.

| | Path A — Relay (live) | Path B — Central (batch) |
|---|---|---|
| Engine class | `LiteEngine` | `veda.Engine` / `StreamModel` |
| File | `engine-lite/satoriengine/lite/lite_engine.py` | `engine-lite/engine.py` + `adapters/` |
| Data source | Nostr relay subscriptions | `server.getObservationsBatch()` from central-lite |
| Trigger | Every observation, as it arrives | Poll loop, every 11 hours |
| Method | Simple stats (mean / linear regression) | XGBoost or Starter adapter, with training |
| Uses XGB? | **No** | **Yes**, when a stream has >10 rows |
| Model files / training | None (stateless) | Yes — joblib model files, training queue |
| Prediction out | `{stream}_pred` relay channel | Batched submit back to central |

The mental model of *"XGB for >10 rows, simple predictions below that, fed by
central, submitted back as batches for scoring"* describes **Path B**. The
`LiteEngine` (Path A) is a newer, lighter path that never touches XGB.

---

## Path A — Relay path (`LiteEngine`)

### A.1 Observation arrives

`neuron-lite/start.py`

```
_networkListen(relay_url)
  └─ async for obs in client.observations()     # Nostr subscription stream
       └─ _networkProcessObservation(obs)
```

`_networkProcessObservation`:

1. Serializes the observation to JSON (`obs.observation.to_json()`).
2. `networkDB.save_observation(...)` → SQLite `observations` table.
   Returns `False` if duplicate (dedup by `event_id` or `(stream_name, provider_pubkey, seq_num)`).
3. If the row is **new** and the stream `is_predicting`, calls `_networkRunEngine()`.

### A.2 `observations` table (SQLite)

`neuron-lite/satorineuron/network_db.py`

| Column | Type | Meaning |
|---|---|---|
| `id` | INTEGER PK | autoincrement |
| `stream_name` | TEXT | stream identifier |
| `provider_pubkey` | TEXT | Nostr pubkey of the data provider |
| `seq_num` | INTEGER | provider's sequence number |
| `observed_at` | INTEGER | Unix epoch (seconds) — provider's timestamp |
| `received_at` | INTEGER | Unix epoch (seconds) — when we received it |
| `value` | TEXT | the observation, as a JSON string |
| `event_id` | TEXT | Nostr event id, used for dedup |

### A.3 Prediction — `_networkRunEngine`

```python
observations = networkDB.get_observations(stream_name, provider_pubkey, limit=30)
prediction   = LiteEngine().predict(observations)
```

`get_observations` returns the **last 30** rows ordered `received_at DESC`
(newest-first), as a `list[dict]`.

### A.4 `LiteEngine.predict()`

`engine-lite/satoriengine/lite/lite_engine.py`

Stateless — no dataframe, no model, timestamps not used.

1. Reverse the list → chronological order.
2. Extract numeric values: `float()`, then `json.loads()` fallback.
3. Predict: 1 row → echo; 2–4 rows → mean of last 2; ≥5 rows → `LinearRegression`
   over `X = [0, 1, ..., n-1]`, predict at `X = n`.

### A.5 Persisting and publishing

- `networkDB.save_prediction(...)` → SQLite `predictions` table.
- Publish to `{stream}_pred` channel on every connected relay.

---

## Path B — Central path (`veda.Engine` + XGB/Starter adapters)

### B.1 Engine startup

```
delayedEngine()        # sleeps 6h, then buildEngine()
  └─ buildEngine() → spawnEngine()
       └─ Engine.createFromNeuron(...)   # → self.aiengine
```

### B.2 Polling observations from central

`pollObservationsForever` runs on a daemon thread:

- **First poll**: random 5–30 minute delay after startup (to distribute load across nodes).
- **Subsequent polls**: every 11 hours.
- `observations = server.getObservationsBatch(storage=...)` — one observation per
  stream, the latest snapshot. ~74 streams in a typical batch.
- **Not while central's streams reach the node over relays** (`_networkCentralsOverRelays`:
  central lists streams for it, names their publisher key, and a held relay of its plan answers).
  The node then predicts its own streams of central's over relays (Path A), and a batch from
  here, all streams at once, would take the places central counts (a peer's first 10 of the day).
  The loop looks at this every hour, so the poll is back within the hour when no held relay
  answers, and it runs as before against a central that lists no streams (an older one).

### B.3 Ingest — normalize + group (`data_helper.py`)

`engine-lite/satoriengine/data_helper.py`

The raw batch is passed to `batch_to_stream_frames(observations)` which:

1. Calls `normalize_central_observation(obs)` for each raw observation:
   - Parses `observed_at` to a **float epoch once** (falls back to `ts`).
   - Parses `value` to `float`.
   - Uses `hash` as id, falling back to the row `id` (hash is always `""` in practice).
   - Returns `{stream_uuid, stream_name, epoch, value, id}`.
2. Groups normalized rows by `stream_uuid`.
3. Returns `{stream_uuid: DataFrame[epoch, value, id]}` — one frame per stream,
   sorted oldest-first.

The timestamp is parsed to a float epoch **exactly once** here. It is never
re-parsed.

### B.4 Raw observation format from central

`getObservationsBatch` returns the JSON body of `/api/v1/observations/batch`
plus a client-added `stream_uuid`. Each observation:

```json
{
  "id": 201570,
  "value": "0.00083",
  "observed_at": "1779426055.9544094",
  "ts": "2026-05-22T05:00:55.955559",
  "hash": "",
  "stream_id": 66,
  "stream_uuid": "b4bf6ce9-64be-49b2-a17c-037cb4a40f9f",
  "stream": { "id": 66, "uuid": "b4bf6ce9-...", "name": "safetrade_xtm", ... }
}
```

| Field | Type | Notes |
|---|---|---|
| `id` | int | Central's row id; used as `id` since `hash` is always empty |
| `value` | **string** | Numeric value as a string — parsed to `float` at ingest |
| `observed_at` | **string** | Unix epoch with fractional seconds — the timestamp used |
| `ts` | string | ISO-8601, no timezone — ignored (observed_at takes precedence) |
| `hash` | string | Always `""` in practice |
| `stream_uuid` | string | Added client-side; copy of `stream.uuid` |

### B.5 Persist — `StreamStore`

`engine-lite/satoriengine/stream_store.py`

One `StreamStore` per db file. Single table:

```sql
CREATE TABLE IF NOT EXISTS observations (
    stream_uuid TEXT NOT NULL,
    epoch       REAL NOT NULL,
    value       REAL NOT NULL,
    id          TEXT,
    PRIMARY KEY (stream_uuid, epoch)
)
```

`store.append(stream_uuid, frame)` — `INSERT OR IGNORE` via `executemany`.
Dedup is free via the composite PK — no SHA hash chain needed.

`store.history(stream_uuid)` — reads all rows for the stream, converts
`epoch → datetime64 UTC` **once** (vectorized), returns `[date_time, value, id]`
sorted oldest-first. This is the single epoch→datetime64 conversion point.

### B.6 Per-stream model and `onDataReceived`

For each stream in the batch (`pollObservationsForever` in `start.py`):

1. **Create `StreamModel`** if it doesn't exist for this `stream_uuid`.
2. **Convert epoch → datetime64 once** per stream:
   ```python
   engine_frame = pd.DataFrame({
       'date_time': pd.to_datetime(frame['epoch'], unit='s', utc=True),
       'value': frame['value'].values,
       'id': frame['id'].values,
   })
   ```
3. Call `model.onDataReceived(engine_frame)` — once per stream per poll.

`onDataReceived` (`engine.py`):

1. **Storage**: extracts epoch from `date_time` (`astype('int64') // 10**9`),
   builds `[epoch, value, id]`, calls `storage.storeStreamData` → `StreamStore.append`.
2. **In-memory**: appends only rows not already in `self.data` (checked on `date_time`).
3. **Adapter check**: `chooseAdapter(inplace=True)` — once per stream per poll.
4. **Predict**: `producePrediction()` if new rows were stored.

### B.7 Adapter selection — the >10-row rule

`chooseAdapter` iterates `preferredAdapters = [XgbAdapter, StarterAdapter]`,
picks first whose `condition()` returns `1.0`.

| Rows in `self.data` | Adapter |
|---|---|
| `<= 10` | `StarterAdapter` (simple stats, no training) |
| `> 10` | `XgbAdapter` (XGBoost, trained) |

`StarterAdapter`: 1 row → echo; 2–4 rows → mean of last 2; >4 rows → linear
regression on index. (Mirrors `LiteEngine`.)

`XgbAdapter`: trains via a shared single-worker queue
(`satoriengine/veda/training/queue_manager.py`).

**A training turn for each new value.** The queue gives every stream a turn
in order, a few seconds apart. A turn does nothing unless something changed
since the stream's last turn that finished: the number of values, the time
of the newest, the horizon, or the adapter (`StreamModel._single_training_iteration`,
`_turnDone`). So a value is predicted at once with the model that is there,
and the model is fitted with that value in it at the stream's next turn. A
fit has no draw in it (XGBoost has one seed, ETS one setting), so the same
values give the same model and a turn with nothing new would only repeat the
last one. A turn that did not finish (the fit failed, the model was not
saved) is tried again.

### B.8 XGB preprocessing — `xgbDataPreprocess`

`engine-lite/adapters/xgboost/preprocess.py`

Called by `XgbAdapter._manageData` on every `fit` / `predict`. Takes the
`[date_time (datetime64), value, id]` frame:

1. Detects datetime64 dtype — skips re-parsing if already converted (fast path).
2. Sets `date_time` as index.
3. Detects sampling frequency (median gap). If noisy (>5% distinct gaps),
   rounds timestamps onto a regular grid.
4. Collapses duplicates: `groupby(level=0).agg({"value":"mean","id":"first"})`.
5. Puts the rows on a grid of that step, filled by the nearest row. The grid
   starts at the oldest row and ends at the step nearest the newest one, and its
   last row holds the newest row itself (value, id, time observed), so a value a
   little early, or after a shift, is not missed.

`_manageData` then adds:
- `_prepareTimeFeatures`: `hour, day, month, year, day_of_week`.
- `addPercentageChange`: `percent{n}` for Fibonacci lags `1,2,3,5,8,13,21,34,55`.
- `clearoutInfinities`: clamps `±inf` to column min/max.
- `tomorrow = value.shift(-1)` — the training target.

### B.9 What a forecast aims at

Central judges a prediction by the rules of the stream's game (`central-lite`
`src/scripts/games.py`): against the stream's **first value at or after the top
of the predicted value's clock hour plus the game's target delay**, whatever the
stream's cadence. The one game today, daily, has a target delay of 24 hours.
`StreamModel.horizonSeconds` says what a model aims at:

| Model | `horizonSeconds` |
|---|---|
| HTTP path | the game's `target_delay_seconds`, set at every poll (24 h when central tells no game) |
| Relay path, central's publisher | the game's `target_delay_seconds` (daily: 24 h) |
| Relay path, another provider | `None`, the next value |

**The game's rules come from central** (`/peer/relay-config`: `game_types`, the
rules of each game type in seconds; `default_game`; and on each stream its
`games`, the default one first). The node keeps them in its plan and predicts
a stream by its first game (`_networkGameRules` in `neuron-lite/start.py`):

- `target_delay_seconds` is the model's horizon (`_networkHorizon`).
- `period_seconds` is how often it predicts: once a period, on the first value
  at or after the node's own place in it (`_networkPredictionDue`; the daily
  game on an hourly stream: once a UTC day, from its hour). A place is as long
  as `prediction_window_seconds`, or the stream's cadence when that is longer,
  so a stream slower than an hour is predicted too.
- With no rules it can use (an older central), the daily game's stand.
- A prediction published to the relays names the game it was made by (`game`
  in the event's content, `_networkGame`), so central counts it in that game's
  contests. Made by the daily game's rules as known here, it names none, and
  central counts it in the stream's default game.

A model trained for one horizon is not used for another: when a game's rule
changes, the last value stands in until the next training turn.

`_runForecast` asks the adapter once, on the observed values alone:
`model.predict(data, horizonSeconds=...)`; training passes the same to `fit`. A
model with a horizon stays on `StarterAdapter` until its history spans three of
them (`MIN_HORIZONS_FOR_TRAINED_MODEL`).

**The default model** (`XgbAdapter`, the choice "Automatic") trains on central's
rule (`XgbAdapter._setTarget`), not on a number of rows. Each value's target is
looked up by the time it was observed:

| Stream | Target of a value |
|---|---|
| Hourly | 24 rows later |
| 10 minutes | the first value of the same clock hour the next day |
| Daily, the weekend repeats Friday's value | the next day's: no change on Friday and Saturday |
| Daily, no values on the weekend | Friday's is Monday's |

- Rows that only fill a gap have no target. They are features, never trained on.
- Its inputs are differences alone (no raw value, date or percentage), and its
  target is the change over the horizon divided by its usual size. So a stream
  at zero, below zero, tiny or huge is handled the same way.
- The model is "same time" (`_SameTime`): the change is one learned number times
  how far the value is from the average of the same clock time on up to 7 days
  before. It suits a stream with a daily cycle. The XGBoost model is kept in the
  code and off by default (`XgbAdapter.kinds`): measured, it added no gain.
- The dataset is built anew from the observations on every call.
- A model file holds its horizon, scale, kind and verdict (schema version 4). An
  older file is refused and the model trained again. Until then the forecast is
  the last value.

**The check against the last value.** At a day's distance many streams hold
little to predict, and a model can lose to repeating the last value. So a
model's forecast comes into use on a stream only where it beat the last value on that
stream's own past. One rule for every adapter (`adapters/interface.py`):

- at least 400 values whose answer is known (`CHECK_MIN_ROWS`);
- over the newest half of them, in 5 periods (`CHECK_PERIODS`), the model's
  error is at most 0.90 of the last value's (`CHECK_MAX_ERROR`) and lower in at
  least 4 of the 5 (`CHECK_MIN_WINS`).

Otherwise the forecast is the last value, or a model in force is kept (below). The margin is there because answers
a day apart overlap, so a model can look better by luck. It is a safety check:
it keeps a model from making a stream worse, it does not make a model better.

| Adapter | How it is checked |
|---|---|
| `XgbAdapter`, `XgbTreesAdapter` | In `fit` (`_check`): each period is forecast by a model trained only on rows answered before it. The verdict (`belowFloor`) is saved with the model |
| `NeighboursAdapter` | In `fit` (`_checked`), the same way: each period is forecast by a search and a fit of only the rows answered before it, so choosing the other streams is inside the check |
| `StarterAdapter` | It is the last value |
| Chronos, ETS, TimesFM, any other (`checksItself` is False) | By the engine after each training turn (`StreamModel._checkStable`, `beatsLastValue`): 40 forecasts from the past, each from only the values up to its own (the last 5000 of them). It runs on a copy and outside the stream's lock, so a prediction never waits for it. The verdict (`_passedCheck`) is kept over a restart by a file beside the model (`<Adapter>.passed`) |

**Chronos is asked once more, by a record of its past forecasts**
(`adapters/record.py`, `StreamModel._byRecord`). The check above comes first.
Chronos is trained beforehand, so a forecast it made of the past never changes:
each one is kept, and a check can rest on up to 400 of them instead of 40 made
anew. It is asked on "Automatic" only, and only where the stream would be given
the last value: the default model gives it, neither Chronos (with inputs or
without) nor any of `AUTO_EXTRAS` passed, and no model in force is kept (below,
which gives the order). While one of `AUTO_EXTRAS` is still loading it is not
asked where a verdict in force at this horizon stands. The record
reads the stream alone, with no inputs. It is made only where it is asked, so
another stream makes no forecasts for it. A Chronos named by `SATORI_ADAPTER` is
checked by the check above alone.

- **Which rows.** Every row, where the horizon is at most 4 median gaps of the
  stream's newest 200 values (how often it comes now) or there is none; else the first row of each quarter of the horizon,
  by the clock (UTC), so the rows stay the same as values come. So there are
  k = 1 to 4 rows a horizon. A row needs at least 200 values up to and with it
  (`RECORD_MIN_VALUES`): a forecast from a handful says nothing of the live one,
  made from 450 or more. Rows with fewer are neither made nor judged.
- **Making.** A check makes every forecast the record lacks, up to 400, the
  newest first, in one `predictMany`, each from the values up to its row (the
  last 5000). One whose times or values have changed since (a late value, a
  correction, older history that arrives) is made again. Times are whole
  seconds, as the store keeps them, so an entry still fits after a restart.
  Nothing is made while the model is not loaded.
- **Verdict.** Judged are the newest max(200, 100 x k) answered rows. The error
  there must be at most this share of the last value's:

  | Forecasts | Horizons they cover | Error at most |
  |---|---|---|
  | 200 or more | 100 or more | 0.97 |
  | 100 or more | 50 or more | 0.95 |
  | 40 or more | 20 or more | 0.90 |

  The horizons covered are forecasts / k, and no more than the time from the
  first judged row to the last plus one horizon, in horizons (with no horizon,
  the number of forecasts). Under the table's last line, or where the last
  value made no error or a forecast is not a number, it is not used. No periods are counted. Horizons
  count because answers that overlap let a model through by luck. The range and
  `checkError` come from the same forecasts.
- **Only while the stream moves** (`record.moves`). The record says nothing of
  a stream that has come to stand still, so at every forecast a pass by it is
  held against the data the forecast is made from. Of the rows judged (the same
  ones as above), a row's change is its answer less its own value, without the
  sign. The stream moves where the mean change of the newest 3 x k of them
  (`STILL_HORIZONS`) is at least 0.5 (`STILL_SHARE`) of the mean change of them
  all, and that mean is above 0. While it does not move, with no such rows, or
  where this cannot be told, the last value is given. It takes a few
  milliseconds on 5000 hourly rows. A pass by the check above is not held to it.
- **The file.** `ChronosAdapter.record` beside the model, written whole or not
  at all, with the horizon and the weights' hash inside: another of either
  empties it, and so does a file that cannot be read. It also says whether
  Chronos passed by it, and its range then.
- **The pass** has its own place (`StreamModel.recordPass`), apart from the
  extra in force and its files. It speaks only where the extra does not, the
  default model gives the last value, at the horizon it passed at, and while
  the stream moves (`_usesRecord`), after a restart too. A turn that finds
  another model, or whose record does not pass, takes it away; one that could
  not ask Chronos (still loading, or too little memory) leaves it.

Where such an adapter has not passed, the stream's forecast is the default
model's (`StreamModel.fallback`, `_forecaster`): an `XgbAdapter` trained in the
same turn and saved as the stream's `XgbAdapter.joblib`. It gives the last value
unless it passed its own check. So no choice is worse than "Automatic" by more
than luck.

**What "Automatic" tries beside its own model.** In each training turn
(`StreamModel._tryExtras`, outside the stream's lock) a stream on "Automatic"
tries, in this order, each newly fitted on the same values, until one beats the
last value on the stream's past (its own check, or `beatsLastValue` on a copy):

1. `AUTO_FIRST` (`engine.py`): Chronos 3 mini, tried whatever the default model
   says, on a stream of 450 values whose horizon is at most 48 of its steps, on
   a machine that can hold it. Added on 2026-12-26 after it was compared with
   the engine without it (`tasks/research-2026-12-24`). Where the streams a
   search finds do better still, it is used with them (below).
2. `AUTO_EXTRAS`, only where the default model gives the last value: ETS, then
   `NeighboursAdapter` where the stream has a horizon and the node holds other
   streams, then TimesFM where the stream has 350 values and the machine can
   hold the model. `XgbTreesAdapter` was tried there on 2026-12-05 and left out:
   where it forecast on the real streams its error was 1.12 of the last value's.

The one that passes forecasts (`StreamModel.extra`, `_forecaster`), at the
horizon it passed at only: one of `AUTO_FIRST` over a default model that passed
too, once its model is loaded. With none, the default model's forecast stands
(the last value where it did not pass, or Chronos where it passed by its record,
above). The order is fixed and it is the first
that passes, not the lowest error: the adapters' errors are measured on
different forecasts. It is kept over a restart by its own model file and its
`<Adapter>.passed` file, which holds the horizon. A stream with an adapter named
by `SATORI_ADAPTER` tries none. One whose `condition` the stream or the machine
does not meet is passed over. While Chronos is still loading (`readiness()` is
None) the others are tried as without it, and the stream has one more turn once
it is loaded (`_awaitedIsIn`), with no new value. A kept Chronos verdict that
could not be asked (still loading, or too little memory) stays only while no
other extra passes: one that does takes its place. It does not speak before the
model is loaded. While one of `AUTO_EXTRAS` is loading the turn is tried again
at the stream's next turn and nothing is changed, except that a Chronos verdict
that just failed is dropped, or what may stay of it (below) takes its place; the check of a chosen adapter waits the same way.
An extra that raises while it forecasts gives way to the default model for that
forecast.

**A model in force is kept** (2026-12-27, `StreamModel._mayStay`). The check
looks at 40 past forecasts, and each new value moves which 40, so the error of a
model near 0.90 goes over and under it from turn to turn. Where a turn would end
with the last value (the default model gives it and nothing passed), Chronos, ETS
or TimesFM stays if it was in force at this horizon and its new error is under
the last value's (`CHECK_KEEP_ERROR`, 1.00). To get in it must pass the check as
before, and any model that passes takes its place. With inputs only the same
inputs are kept, and they are then checked at each turn, not once a day.
So a turn that would end with the last value takes, in this order: what passed
the check, else what is kept, else Chronos by its record (above). A pass by the
record is not a model in force, so it is never kept without its record. The
record changes only forecasts that would have been the last value.
Measured with Chronos alone, on the later half of the values, beside the check
alone: on 55 daily streams the error over the last value's went from 0.690 to
0.670 and on 160 others from 0.685 to 0.658, with 80% and 64% fewer changes of
model; on 96 random walks and 20 currencies it was level. With ETS on the newest
220 values of the same streams, the check of a short stream: 0.975 to 0.951 and
0.974 to 0.968, and level on the walks and currencies.

**No choice of adapter.** Every stream is on "Automatic" (`auto`, the default model above and what it tries beside it).
The page's choice was taken out on 2026-12-20: a chosen adapter left the node without the other models, the inputs
and the exploring. One once saved (`engine.preferred_adapter`) is not read. For development, `SATORI_ADAPTER` in the
environment names one of `ADAPTER_REGISTRY`, among them `xgboost` (`XgbTreesAdapter`: the
XGBoost model beside the default one, the lower error of those that pass), ETS,
TimesFM and `chronos`. `StreamModel.forecastsWith` tells the page which adapter's model
gives a stream's forecasts, or that they are the last value.

**The other adapters.** `StarterAdapter` gives the last value at any horizon.
ETS and TimesFM count steps (the horizon over the median time between values),
so they are inexact on a stream with gaps. ETS has one setting, no trend (a
trend runs on for the whole horizon), and keeps its fitted state over a
restart; its `modelError` is still a one step error. TimesFM does not train: it is in the training queue only for
its check. A copy of the TimesFM adapter shares the one loaded model, and so does
one of Chronos, which does not train either (`adapters/pretrained.py`).

**Other streams as inputs** (`adapters/neighbours/neighbours.py`, `NeighboursAdapter`).
For a stream with a horizon: a ridge with no constant on the stream's own 12
changes (the default model's) and on the changes over the last 1, 2, 3 and 24
hours of up to 3 other streams the node holds. `Engine.otherStreams` hands
it the values of the other models in `streamModels` (`NeighboursAdapter.others`;
`ChronosAdapter.others` is the same).
A neighbour's value counts only if it is at least 30 minutes older than the row
it is used on, and no more than 3 hours older than that: the values of an hour
arrive in any order, so a model trained on same hour values would be given
older ones when it forecasts. A stream slower than hourly is read in its own
steps (`_unit`): its changes over its last 1, 2 and 3 steps and over 24 hours,
fresh for 3 of its steps, so a stream with a value a day can be an input.
Beside those 4 newest changes each stream gives one more column, its change
at a lead (`_withLeads`, 2026-12-20): over one span (the horizon, or the
stream's step where that is longer) at the one lead, 1 to 7 spans back, that
goes most with what the stream's own past leaves, picked on the rows a search
may read and kept with the model (`leads`). The newest changes alone could not
find a move that another stream repeats a week later. Measured before it was
built (`forecast-data/results/rank-istreams/wider`, limits fixed before the
run): on made streams with such a lead the error fell from 0.955 to 0.663 of
the last value's, on 55 pulse streams from 0.814 to 0.809, on 34 weather
streams it went from 0.964 to 0.965, and with nothing to find it stayed
unused. A search costs more for it: 11.9 s in place of 7.6 among 115 other
streams, 28.9 s in place of 11.4 among 1,000; a prediction made during one is
as fast as before (`forecast-data/results/rank-istreams/prediction-first`).
The lead is a try and takes nothing away (2026-12-20): `fit` makes the search
twice, without the lead (the 4 newest changes alone) and with it, and of
those that pass the check with a model, the one with the lower error in it is
kept; level, the one without. A model kept without the lead has `leads` None
and is saved and read as one from before the lead. The lead alone had a
cost that its first measurement did not look for: one more column a stream
made a model near the check's limit fail it, and on made hourly streams that
take up a daily input the error rose from 0.876 to 0.918. Measured before it
was built (`forecast-data/results/rank-istreams/wider/weekly/x3`, limits
fixed before the run, made streams no run had seen): with the try that kind
is at 0.879, the made streams with a lead keep 0.662, weather goes from
0.965 to 0.961, pulse stays at 0.809, and no kind is worse by more than
0.001. The two searches take 15.6 s among 115 other streams and 39.5 s among
1,000; a prediction made during them is as fast as before.
Measured there and not built, as each missed a limit or gained too little:
all 7 leads as columns, a slower stream's age, proportional changes, no
screen with 6 inputs, and inputs on a stream whose default model passes.
Also measured and not built (`wider/weekly`): two columns of the stream's own
weekly cycle. Alone they took the real daily streams from 0.869 to 0.814 of
the last value's error, but each of three rules with them missed one or two
of its limits, and the real streams were the same in all three runs.
Which streams: each round tries every other
stream as one more input and keeps the one with the lowest error over 5
stretches of the past (each forecast from the others), while that is at least
1% lower than the best so far. With more than 100 other streams, only the 100
that alone explain most of what the stream's own inputs leave go through the
rounds (`_screen`), and the check covers that choice too. Both were measured on
2026-12-10 (`tasks/todo.md`, `forecast-data/results/inputs-search-3`).
Nothing in it is random. It reads the newest
5,000 answered rows. A neighbour with no fresh value at a forecast adds
nothing. Tested offline before it was built (`tasks/todo.md`, 2026-12-06): on
streams with nothing to find it was used in under 0.5% of the weeks; on crypto
it almost never passes; on 10 temperature stations the error fell from 0.987
to 0.969 of the last value's. It is made anew at each training turn of the
stream, as the other extras are.

**Where the other streams come from** (`neuron-lite/satorineuron/explore.py`,
`StartupDag._networkExploreOnce`). The streams a node predicts have models, and
their values are handed over as they are. The rest of central's list the node
gets to know by reading their past from the relays it holds, one stream every
10 minutes, and the past of the streams it predicts the same way. Central is
not asked: the streams' publisher keeps each stream's past on the relays of
central's plan as events it signs (satorilib `KIND_STREAM_HISTORY`, 34610;
central-lite `stream_publisher/history.py`), an index (`d` = the stream's name,
its pieces and how many values each holds) and pieces (a window of 500
cadences, packed), the newest 5,500 cadences of a stream. A look
(`_networkExploreLook`, `_networkStreamHistory`) reads the stream's index from
the first relay held that has it, then in one request the pieces that do not
hold what they held when last taken, and keeps the values that are not within
30 s of one already held: so a value that came live is not kept twice, and a
hole (hours the node was off) is filled. A stream is due again after a
week, or after a day when no relay held had its history or not all of it came.
At a step with no stream due, the stream looked at longest ago is looked at
again once that is a day ago (the index and the piece that grew): where the
list is short what is held is about a day fresh, where it is long the reading
goes on as before, and the pace stays one look every 10 minutes. An input a
model starts to use is looked at once more at the next step, which fills the
hours between its last look and its first value over a relay.
The values are kept in the engine's store and on the engine's hands with no
model (`Engine.holdInput`, `Engine.inputs`). A stream that a model in use takes
as an input is followed on the relays as an input alone (`_networkInputs`,
`_networkTakeInput`): no subscription row, no prediction, outside the stream
cap, and for a week after a model last used it. Only a node on central's
relay plan with the engine on "Automatic" explores.

**Outside forecasts** (`explore.sources`). A stream on central's list may carry
`sources`, each `{name, key}`: an outside forecast of that stream, published as
an ordinary stream under a key of its own (central-lite `source_publisher/`;
`ifs.temp_london.86400` is what ECMWF's weather model says `temp_london` will
be 86,400 s after the number's hour). For a stream the node predicts, its
sources are inputs like the others: read right after the streams it predicts
and the inputs in use, held for the engine's search, followed while a model
uses them. Only the key central names is believed (`_networkInputKey`). A node
does not predict a source, nor tell central of it, and with one among a
model's inputs it leaves `error` out, as the gain is not the others' to claim.
The engine has no rule of its own for them: one that does not help on the
stream's past is not used, one that stops coming is stale after 3 hours, and
one central takes off its list is off the engine's hands at the next step
after the node's hourly pass.

**What nodes tell each other through central** (`_networkReportInputs`,
`explore.inUse`, `explore.toReport`). A node tells central which inputs the
models of the streams it predicts forecast with (`POST /api/v1/inputs/report`,
with its login): when that changes, and again each week while in use, never
at every step. A restart takes nothing back: a report is taken back only by a
model that is there and takes no input, or when the node no longer predicts
the stream. With the inputs goes what the node measured (satorilib
`reportInputs(uses, more)`; an older central is told the inputs alone):
`error`, the model's check with its inputs over its check without them
(`NeighboursAdapter.adds`: the same ridge on the stream's own past alone, or
the last value where that does better; `ChronosAdapter.adds`: the same with
Chronos alone as what is beaten, so an input that only rides beside a
predictable stream claims nothing), and `profile`, what goes with the stream
by the engine's correlation profile (`StreamModel.inputsProfile`: for each
other stream held its strength, lead, sign and steadiness, the 13 strongest
that pass the chance level, by name). A stream with a profile is told though
its model takes no input, once and again each week.

Central makes a score of each pair (central-lite `src/utils/inputs.py`): what
the reports claim, the nodes paid at one address counted as one voice, and
central's own record of how the nodes that use the input did on the
contests since (`input_proofs`), which counts for more with each target and
can take a score under 0. It hands back, on a stream of its list, `inputs`
(the names with a score above 0) and `input_scores` (each one's score, lead
and sign). A node uses them for one thing, the order of its reading
(`explore.hints`, `explore.scores`, `explore.nextLook`): after the streams it
predicts and the inputs its models use come the hinted inputs of the streams
it predicts, the highest score first, then the streams one step further (the
inputs hinted for those inputs, and the streams hinted to take one of its
streams as an input), then the rest, those with a score under 0 last. A
stream with a minus score is still read and still searched: a hint may add a
try, it never removes one. Whether a model takes a hinted stream is still
decided by its own check on the node's own data.

**When TimesFM loads** (`adapters/timesfm/timesfm_adapter.py`). Building the
adapter loads nothing, and until the model is there its forecast is the last
value. The model loads in a thread of its own the first time a stream asks
`TimesFmAdapter.readiness()`: a stream of 350 values on "Automatic" whose
default model and ETS both gave the last value, or one with TimesFM chosen.
The machine needs 4 GB of free memory, swap not counted, the less of the
machine's and of what the container's limit leaves (`freeMemoryGigs`); it is
looked at again after a random wait of up to 60 s, as nodes on one machine
all see the same free memory. Loading takes about 2.1 GB at its peak and holds
1.3 GB. A trial check right after loading (40 forecasts in one call) must take
at most 15 s, else TimesFM is off until the next start. A load that failed is
not tried again for an hour. The weights are pinned to one revision
(`TIMESFM_REVISION`), an 800 MB download the first time. The numeric threads of
the process are then held to half the usable cores, at most 4 (`usableCores`
counts the container's limit): a check takes 5.4 s on one core, 1.5 s on four
and 1.2 s on twelve. The 40 forecasts of a check go to the model in one call
(`predictMany`), which gives the same numbers as one by one in a fraction of
the time, and no forecast waits for another: the model keeps nothing between
calls.

**What Chronos is given and when it loads** (`adapters/chronos/chronos_adapter.py`).
The stream on an even grid that ends at its newest value: the step is the median
gap to the nearest minute, a step holds its newest value, a hole is filled by a
straight line, at most 1,024 steps, padded on the left. The model reads float32:
a series whose moves that cannot hold (the gap between two float32 numbers at
its size over 1% of its standard deviation) is given less its newest value,
which the forecast gets back. The forecast is the
median at the step of the horizon. It is the last value beyond 48 steps, on a
flat series and where the model's answer is not a number. A batch holds 8
series in whole groups, a stream and its inputs, and none sees another group.
The model is one ONNX
file (`OpenSTEF/chronos-3-onnx`, Apache 2.0, pinned to one revision, 148 MB),
checked by its sha256 before it is loaded (a file with another one is deleted),
kept in `HF_HOME` and run by onnxruntime 1.23.2 on the processor with half the
usable cores, at most 4. It loads in a thread of its own the first time a stream
asks `ChronosAdapter.readiness()`, after a random wait of up to 60 s, on a
machine with 1 GB of free memory, counted as for TimesFM. A load adds about
330 MB, 3 s on one core; a forecast takes 80 ms and a check (40 forecasts)
2.4 s on one core. A trial check over 15 s turns it off until the next start,
and a load that failed is not tried again for an hour. A record that is asked
makes only what it lacks: the first time up to 400 forecasts (about 24 s on one
core at the rate of the 40), after that one for each new record row. No lock is
held meanwhile, and it steps aside for predictions between batches.

**Chronos with other streams** (chronos-with-inputs, 2026-12-26,
`StreamModel._withInputs`). On "Automatic", a stream with a horizon on a node
that holds other streams is searched with `NeighboursAdapter.fit` at most once
in 24 h (`CHRONOS_INPUTS_EVERY`), whatever the search gives; it was measured at
once a week. Where the search is in use, Chronos is checked again with the up to
3 streams it found in one group, and that is used where it beats the last value
and its error is under that of Chronos alone (or Chronos alone did not pass).
While such a verdict is fresh (and it passed: one that was only kept is checked
at each turn) the turn does not check Chronos again; without one
Chronos alone is checked each turn. Inputs that did better are checked again the
same day, with no new search, where another model took Chronos' place meanwhile.
For 30 minutes after a start (`CHRONOS_INPUTS_WAIT`) no search is made and a kept
verdict stays, as the other streams come on hand one by one; a stream whose
search waited has one more turn then. Each input is read on the stream's own grid:
at each step its newest value at least 30 minutes older, none where that is
older than 3 of its units past that, and no value later than the stream's
newest. An input with 10 values or fewer on the grid, or with none at the newest
step (it went quiet), is left out. With some
inputs gone the forecast is made with those left; with none left, by Chronos
alone where it had passed alone, else by the default model. The verdict file
(`ChronosAdapter.joblib`) keeps the inputs, whether Chronos alone passed, the
time and horizon of the search and the two errors beside the range; one with
only the range still loads. An adapter named by `SATORI_ADAPTER` reads the
stream alone. The node follows these inputs and tells central of them as it
does for `NeighboursAdapter`. Measured on 9 weather streams the error over the
last value's went from 0.908 to 0.768 where the search finds streams; on 40
daily streams it was level (0.555 alone, 0.564), so the stream's own check
decides.

**History.** One of central's streams with under 200 values
(`StartupDag.BACKFILL_BELOW`) gets up to 1000 from central's
`/api/v1/observations/history` when its relay model is made: only those older
than the node's own, as central's row of an hour and the published value can be
seconds apart. A relay model joins the training queue as it is made.

### B.10 Predictions — storage and submission

After `producePrediction`:

- **Local SQLite**: `storage.storePrediction(predictionStreamUuid, ...)` → written
  to `EngineSqliteDatabase` (per-stream table, `provider='engine'`). Audit log only;
  not read back by the core prediction flow.
- **In-memory**: stored as `model._pending_prediction = {stream_uuid, stream_name, value, observed_at, hash}`
  (`engine.py:1032`).

`collectAndSubmitPredictions` (`start.py:4188`) runs once per poll cycle after
all streams are processed:

1. Walks `aiengine.streamModels`, drains each `_pending_prediction` into the
   engine queue via `aiengine.queuePrediction(...)` (`engine.py:411`).
2. `aiengine.flushPredictionQueue()` (`engine.py:423`) → batch submits of at most 100.
3. `server.publishPredictionsBatch(predictions)` (`satorilib/src/satorilib/server/server.py:1248`)
   POSTs to `/api/v1/predictions/batch`.

**Submission payload — `POST /api/v1/predictions/batch`:**

```json
{
  "predictions": [
    {
      "stream_uuid": "b4bf6ce9-64be-49b2-a17c-037cb4a40f9f",
      "stream_name": "safetrade_xtm",
      "value": "0.00084",
      "observed_at": "1779426055.9544094",
      "hash": "<observation hash>"
    }
  ]
}
```

| Field | Source |
|---|---|
| `stream_uuid` | `StreamModel.streamUuid` |
| `stream_name` | Pulled from `subscriptionStream.streamId.stream` |
| `value` | The forecast at the model's horizon (B.9) as a string |
| `observed_at` | When the prediction was made |
| `hash` | The triggering observation's hash |

Response:

```json
{ "total_submitted": N, "successful": K, "failed": N-K, "prediction_ids": [...], "errors": [...] }
```

What leaves the queue and what stays for the next flush is in the docstring of
`Engine.flushPredictionQueue`. Predictions can stack up across poll cycles if
central is unreachable.

---

## Storage layout

### Observation store — `StreamStore` (new, efficient)

`engine-lite/satoriengine/stream_store.py` → `engine-lite/db/engine.db`

Single `observations` table: `(stream_uuid, epoch, value, id)` with composite PK.
Used for all Path B observation history.

**Auto-migration**: on first startup, `StreamStore.__init__` detects legacy
per-stream tables (written by old code) and migrates them into `observations`.
Completion is recorded in `_satori_migrations` so subsequent startups skip.
Prediction tables (identified by `provider='engine'`) are skipped — they stay
in `EngineSqliteDatabase`.

### Prediction store — `EngineSqliteDatabase` (legacy, retained)

`engine-lite/storage/sqlite_manager.py` → `engine-lite/db/engine.db`

Per-stream tables (`provider='engine'`). Used for prediction audit log only.
Not performance-critical (one write per stream per 11h poll).

### Relay-path stores

`neuron-lite/satorineuron/network_db.py` — separate SQLite file.
`observations` and `predictions` tables for Path A only. Unrelated to
`EngineSqliteDatabase`.

---

## Quick reference — column names per stage

| Stage | Object | Columns |
|---|---|---|
| Raw central batch | JSON array | `id, value, observed_at, ts, hash, stream_id, stream_uuid, stream{}` |
| After `normalize_central_observation` | dict | `stream_uuid, stream_name, epoch (float), value (float), id` |
| After `batch_to_stream_frames` | `DataFrame` | `epoch, value, id` |
| `pollObservationsForever` → engine | `DataFrame` | `date_time (datetime64 UTC), value, id` |
| `StreamStore` on disk | SQLite row | `stream_uuid, epoch (REAL), value, id` |
| `StreamStore.history()` → engine | `DataFrame` | `date_time (datetime64 UTC), value, id` |
| `StreamModel.data` in memory | `DataFrame` | `date_time (datetime64 UTC), value, id` |
| XGB after `xgbDataPreprocess` | `XgbProcessedData.dataset` | `value, id` (datetime index) |
| XGB after `_manageData` | training frame | `value, hour, day, month, year, day_of_week, percent{1..55}, tomorrow` |

---

## What was optimised (2026-05-23, `seer` branch)

The old central path called `onDataReceived` 74× per poll (one per observation),
each time doing 2 DataFrame copies, a per-row SHA hash chain DB query, a
`pd.concat + drop_duplicates` over the full history, and a `psutil` RAM check.

The port replaced this with:

| Before | After |
|---|---|
| 74 single-row DataFrames | `batch_to_stream_frames` → 1 frame per stream |
| Per-row `_getLastHashLocked` + SHA | `INSERT OR IGNORE` on composite PK, no hashing |
| Timestamp parsed 3–4× | Parsed to float epoch once in `data_helper`; epoch→datetime64 once in poll loop |
| Per-stream UUID tables | Single `observations` table |
| `pd.concat + drop_duplicates` 74× | Append-only diff on `date_time` once per stream |
| `chooseAdapter` + psutil 74× | Once per stream per poll |
| `producePrediction` 74× before batch | Once per stream, still before batch collect |

Playground (`./playground`) proves the design end-to-end. Auto-migration runs
once on first startup per node; subsequent restarts hit the sentinel and skip.

---

## Open issues

1. **Two parallel engines.** `LiteEngine` (relay) and `veda.Engine` (central)
   both publish to `{stream}_pred`. It is unclear which is the intended
   production path.
2. **`LiteEngine` ignores time.** Regression uses observation index, not
   timestamps — irregular cadence is invisible to it.
3. **`asfreq` introduces NaN rows.** For sparse streams, XGB resampling fills
   gaps with NaN; the last feature row can be NaN-heavy.
4. **30-observation window** in Path A. Hard cap on `LiteEngine` history.
5. **XGB underperforms naive last-value.** Benchmarked ~4× worse on real Satori
   streams. Documented in `tasks/prediction-engine-upgrade.md`.
6. **`_manageData` reprocesses full history** on every `fit`/`predict` call.
   Fine at low row counts; will slow as history grows past ~400 rows.
7. ~~**ETS refits from scratch on every predict.**~~ Fixed: `ETSAdapter` now
   caches `(α, β, φ, level_n, trend_n)` after `fit()` and propagates new
   observations through the Holt-Winters update equations instead of refitting.
   Cold refits (when structural params change or the cache is too stale) are
   warm-started via `start_params`. Bench `./playground-ets` shows ~2x speedup
   with numerically equal predictions (first call bit-identical; autoregressive
   second call diverges by < 1e-4 due to frozen smoothing params, which is the
   intended semantic of `refit=False`).

---

## Key files

| File | Role |
|---|---|
| `neuron-lite/start.py` | Orchestration — both paths (`pollObservationsForever`, `collectAndSubmitPredictions`, `_networkRunEngine`) |
| `engine-lite/satoriengine/data_helper.py` | `normalize_central_observation`, `batch_to_stream_frames` — single ingest point |
| `engine-lite/satoriengine/stream_store.py` | `StreamStore` — efficient observation storage + auto-migration |
| `engine-lite/storage/manager.py` | `EngineStorageManager` — wires `StreamStore` for observations, `EngineSqliteDatabase` for predictions |
| `engine-lite/storage/sqlite_manager.py` | `EngineSqliteDatabase` — legacy per-stream tables (predictions only) |
| `engine-lite/engine.py` | `veda.Engine` / `StreamModel` — `onDataReceived`, `producePrediction`, `chooseAdapter` |
| `engine-lite/adapters/xgboost/xgb.py` | `XgbAdapter` — XGBoost model |
| `engine-lite/adapters/xgboost/preprocess.py` | `xgbDataPreprocess` — XGB DataFrame preprocessing |
| `engine-lite/adapters/starter/starter_model.py` | `StarterAdapter` — simple-stats fallback (≤10 rows) |
| `engine-lite/adapters/ets/ets_model.py` | `ETSAdapter` — Holt-Winters (statsmodels), refits on every predict |
| `engine-lite/adapters/neighbours/neighbours.py` | `NeighboursAdapter`: other streams the node holds as inputs, found by a search |
| `engine-lite/satoriengine/veda/training/queue_manager.py` | Shared single-worker training queue |
| `engine-lite/testground/engine_testground.py` | End-to-end playground: ingest → normalize → persist → engine → predict |
| `engine-lite/testground/central_batch_sample.json` | Captured 74-observation batch for offline testing |
