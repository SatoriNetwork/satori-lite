"""Local SQLite storage for network datastream subscriptions."""

import functools
import json
import math
import os
import random
import sqlite3
import threading
import time
from typing import Optional
from satorilib.satori_nostr.models import announcedAliasPubkey

SQLITE_BUSY_TIMEOUT_MS = 30000
SQLITE_READ_RETRIES = 3
SQLITE_READ_RETRY_DELAY_SECONDS = 0.2

# A stream's privacy, on its subscription and publication rows. A private
# stream is predicted locally and its values and predictions are never
# published to a relay, announced, or sent to Central.
PUBLIC = 'public'
PRIVATE = 'private'

# A derived stream's output is one value a day: its publication's cadence label
# (the engine reads the real cadence from the values' own times).
DERIVED_CADENCE_SECONDS = 86400

# Per-neuron cap to prevent a single node from overloading itself or the network.
# Active user publications + active subscriptions cannot exceed this combined cap.
# User-created publications exclude auto-generated `_pred` prediction streams.
# The authoritative value comes from central (/api/v1/peer/config). When central
# hasn't been reached yet (or is unreachable), we fall back to MAX_TOTAL_STREAMS.
MAX_TOTAL_STREAMS = 100
_max_total_streams_override: "int | None" = None


def getMaxTotalStreams() -> int:
    """Current cap — server-provided value if known, else local fallback."""
    return _max_total_streams_override if _max_total_streams_override else MAX_TOTAL_STREAMS


def setMaxTotalStreams(value) -> None:
    """Cache a server-provided cap. Silently ignores invalid values."""
    global _max_total_streams_override
    try:
        v = int(value)
        if v > 0:
            _max_total_streams_override = v
    except (TypeError, ValueError):
        pass


def stream_cap_refusal(db: "NetworkDB") -> "str | None":
    """The refusal of one more stream when the combined cap is reached, else None. The one place the sentence lives:
    the routes that add a stream (subscribe, data source, derived) and the agent's log say it through this."""
    cap = getMaxTotalStreams()
    if db.count_active_user_publications() + db.count_active_subscriptions() >= cap:
        return (f'Combined publication+subscription limit reached ({cap}). Remove an existing publication or '
                f'subscription before adding a new one.')
    return None


def foreign_prediction_refusal(db: "NetworkDB", stream_name: str, provider_pubkey: str) -> "str | None":
    """The refusal of predicting `stream_name` of `provider_pubkey` when the neuron's `<name>_pred` already predicts
    a stream of another provider's, else None. One prediction stream per name: taking it over would silently end the
    other's prediction."""
    if db.prediction_source(stream_name + '_pred') not in (provider_pubkey, None):
        return (f'This neuron already predicts a stream named {stream_name} from another provider. '
                f'Stop predicting that one first.')
    return None


def is_private(row: dict) -> bool:
    """Whether a subscription or publication row is private. Fails closed:
    anything but 'public' is private, so a level added later is held back by
    this code too."""
    return row.get('privacy', PUBLIC) != PUBLIC


def stored_value(raw):
    """The value an observation's stored text carries, whichever way it was kept: the whole observation JSON
    ({"stream_name", "value", ...}: a private stream's, a relay's, a derived stream's) gives its `value`; any other JSON
    object or list is itself; a bare number is a number; everything else is the text as it is ('true' is a word, not a
    flag). None is none. The python twin of dashboard.html's readStoredValue: the reader of a stored value for what an
    agent is given."""
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return raw
    if isinstance(parsed, dict):
        return parsed['value'] if 'stream_name' in parsed and 'value' in parsed else parsed
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, (int, float)) and not isinstance(parsed, bool) and math.isfinite(parsed):
        return parsed
    return raw


# What a Wipe of the phone's location deleted is not saved again (a relay's newest point at a reconnect, a phone's
# queue, a forecast or a day's number still being made): nothing dated at or before the wipe's mark, or undated, of a
# provider or a stream the wipe named. Part of the INSERT itself, so a wipe cannot come between the check and the save.
# Lookups by meta's primary key: the mark alone while there is none or the value is newer, two more for an older one.
_NOT_WIPED = """
    WHERE NOT EXISTS (
        SELECT 1 FROM meta WHERE key = 'phone_wiped_at'
          AND (typeof(:observed_at) NOT IN ('integer', 'real') OR :observed_at <= CAST(value AS INTEGER))
          AND EXISTS (SELECT 1 FROM meta WHERE key IN (
              'phone_wiped:' || :provider_pubkey, 'phone_wiped:' || :provider_pubkey || '/' || :stream_name)))
"""


def _ensureAliasPubkeyColumn(conn, table: str, role: str) -> None:
    """Give `table` its <role>_alias_pubkey column. A database from before the
    rename holds the same keys as <role>_wallet_pubkey: that column is renamed
    in place; one with neither gets the column added."""
    columns = {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
    current, older = f'{role}_alias_pubkey', f'{role}_wallet_pubkey'
    if current in columns:
        return
    if older in columns:
        conn.execute(f'ALTER TABLE {table} RENAME COLUMN {older} TO {current}')
    else:
        conn.execute(f'ALTER TABLE {table} ADD COLUMN {current} TEXT')


def _writes(method):
    """A public method of NetworkDB that writes: when it raises, its thread's
    connection is rolled back. Left in a transaction, the connection keeps the
    database locked against this thread's later writes and everyone else's."""
    @functools.wraps(method)
    def write(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except BaseException:
            conn = getattr(self._local, 'conn', None)
            if conn is not None and conn.in_transaction:
                conn.rollback()
            raise
    return write


class NetworkDB:
    """Thread-safe SQLite database for tracking subscribed datastreams."""

    def __init__(self, db_path: str):
        self._db_path = db_path
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self._local = threading.local()
        self._init_schema()

    def _get_conn(self) -> sqlite3.Connection:
        if not hasattr(self._local, 'conn') or self._local.conn is None:
            self._local.conn = sqlite3.connect(
                self._db_path,
                timeout=SQLITE_BUSY_TIMEOUT_MS / 1000,
            )
            self._local.conn.row_factory = sqlite3.Row
            self._local.conn.execute(
                f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
            self._local.conn.execute("PRAGMA journal_mode = WAL")
            self._local.conn.execute("PRAGMA synchronous = NORMAL")
        return self._local.conn

    def _fetchall_with_retry(self, query: str, params: tuple = ()) -> list[sqlite3.Row]:
        conn = self._get_conn()
        for attempt in range(SQLITE_READ_RETRIES):
            try:
                return conn.execute(query, params).fetchall()
            except sqlite3.OperationalError as exc:
                if 'database is locked' not in str(exc).lower():
                    raise
                if attempt == SQLITE_READ_RETRIES - 1:
                    raise
                time.sleep(SQLITE_READ_RETRY_DELAY_SECONDS)
        return []

    def _init_schema(self):
        conn = self._get_conn()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_name          TEXT NOT NULL,
                relay_url            TEXT NOT NULL,
                provider_pubkey      TEXT NOT NULL,
                provider_alias_pubkey TEXT,
                name                 TEXT,
                description          TEXT,
                cadence_seconds      INTEGER,
                price_per_obs        INTEGER DEFAULT 0,
                encrypted            INTEGER DEFAULT 0,
                tags                 TEXT,
                active               INTEGER DEFAULT 1,
                subscribed_at        INTEGER NOT NULL,
                unsubscribed_at      INTEGER,
                stale_since          INTEGER,
                UNIQUE(stream_name, provider_pubkey)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_name TEXT NOT NULL,
                provider_pubkey TEXT NOT NULL,
                seq_num INTEGER,
                observed_at INTEGER,
                received_at INTEGER NOT NULL,
                value TEXT,
                event_id TEXT,
                round INTEGER
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_obs_stream
            ON observations(stream_name, provider_pubkey, received_at DESC)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS relays (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                relay_url TEXT NOT NULL UNIQUE,
                first_seen INTEGER NOT NULL,
                last_active INTEGER NOT NULL,
                user_added INTEGER NOT NULL DEFAULT 0
            )
        """)
        # Migration: subscriptions taken from central's list (existing DBs)
        try:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN assigned "
                "INTEGER NOT NULL DEFAULT 0")
        except Exception:
            pass  # column already exists
        # Migration: the user's Stop Predicting, kept so central's list does not undo it
        try:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN stopped_predicting "
                "INTEGER NOT NULL DEFAULT 0")
        except Exception:
            pass  # column already exists
        # Migration: add user_added column if missing (existing DBs)
        try:
            conn.execute(
                "ALTER TABLE relays ADD COLUMN user_added "
                "INTEGER NOT NULL DEFAULT 0")
        except Exception:
            pass  # column already exists
        # Migration: remove invalid relay URLs stored before validation was added
        conn.execute(
            "DELETE FROM relays WHERE relay_url = '' "
            "OR (relay_url NOT LIKE 'ws://%' AND relay_url NOT LIKE 'wss://%')"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS publications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_name TEXT NOT NULL UNIQUE,
                source_stream_name TEXT,
                source_provider_pubkey TEXT,
                name TEXT,
                description TEXT,
                cadence_seconds INTEGER,
                price_per_obs INTEGER NOT NULL DEFAULT 0,
                encrypted INTEGER NOT NULL DEFAULT 0,
                tags TEXT,
                active INTEGER DEFAULT 1,
                created_at INTEGER NOT NULL,
                last_published_at INTEGER,
                last_seq_num INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS predictions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_name TEXT NOT NULL,
                provider_pubkey TEXT NOT NULL,
                observation_seq INTEGER,
                value TEXT NOT NULL,
                observed_at INTEGER,
                created_at INTEGER NOT NULL,
                published INTEGER NOT NULL DEFAULT 0,
                low REAL,
                high REAL,
                horizon_seconds INTEGER
            )
        """)
        # Migration: the range sent with a prediction (existing DBs)
        try:
            conn.execute("SELECT low FROM predictions LIMIT 1")
        except sqlite3.OperationalError:
            conn.execute("ALTER TABLE predictions ADD COLUMN low REAL")
            conn.execute("ALTER TABLE predictions ADD COLUMN high REAL")
        # Migration: how far ahead a prediction aimed (existing DBs)
        try:
            conn.execute("SELECT horizon_seconds FROM predictions LIMIT 1")
        except sqlite3.OperationalError:
            conn.execute("ALTER TABLE predictions ADD COLUMN horizon_seconds INTEGER")
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_pred_stream
            ON predictions(stream_name, provider_pubkey, created_at DESC)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS data_sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_name TEXT NOT NULL UNIQUE,
                name TEXT,
                description TEXT,
                url TEXT NOT NULL,
                method TEXT NOT NULL DEFAULT 'GET',
                headers TEXT,
                cadence_seconds INTEGER NOT NULL,
                offset_seconds INTEGER,
                parser_type TEXT NOT NULL DEFAULT 'json_path',
                parser_config TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at INTEGER NOT NULL
            )
        """)
        # Migration: add stale_since if missing (existing DBs)
        try:
            conn.execute("SELECT stale_since FROM subscriptions LIMIT 1")
        except sqlite3.OperationalError:
            conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN stale_since INTEGER")
        _ensureAliasPubkeyColumn(conn, 'subscriptions', 'provider')
        # Migration: add last_seq_num if missing (existing DBs)
        try:
            conn.execute("SELECT last_seq_num FROM publications LIMIT 1")
        except sqlite3.OperationalError:
            conn.execute(
                "ALTER TABLE publications "
                "ADD COLUMN last_seq_num INTEGER NOT NULL DEFAULT 0")
        # Migration: add price_per_obs, encrypted to publications
        try:
            conn.execute("SELECT price_per_obs FROM publications LIMIT 1")
        except sqlite3.OperationalError:
            conn.execute(
                "ALTER TABLE publications "
                "ADD COLUMN price_per_obs INTEGER NOT NULL DEFAULT 0")
            conn.execute(
                "ALTER TABLE publications "
                "ADD COLUMN encrypted INTEGER NOT NULL DEFAULT 0")
        # Migration: add source fields to publications
        try:
            conn.execute(
                "SELECT source_stream_name FROM publications LIMIT 1")
        except sqlite3.OperationalError:
            conn.execute(
                "ALTER TABLE publications "
                "ADD COLUMN source_stream_name TEXT")
            conn.execute(
                "ALTER TABLE publications "
                "ADD COLUMN source_provider_pubkey TEXT")
        # Migration: add seq_num, observed_at to observations
        try:
            conn.execute("SELECT seq_num FROM observations LIMIT 1")
        except sqlite3.OperationalError:
            conn.execute(
                "ALTER TABLE observations ADD COLUMN seq_num INTEGER")
            conn.execute(
                "ALTER TABLE observations ADD COLUMN observed_at INTEGER")
        # A derived stream reads its inputs by a range of observed_at (a day's
        # points, the newest before it, the first after it): without this a
        # backfill of N days scans the stream N times. It comes after the
        # migration above, which adds the column to an older database.
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_obs_observed
            ON observations(stream_name, provider_pubkey, observed_at)
        """)
        # Migration: add round to observations (existing DBs). Only bridge
        # streams populate it: one on-chain write is one round, and the round
        # is the protocol's clock, so it is the natural idempotency key. Event
        # ids and seq_nums are publisher-side bookkeeping — a bridge restart
        # can republish the same round under a fresh event id and a bumped
        # seq, which slips both existing guards. Stays NULL for ordinary
        # streams, which are unaffected.
        try:
            conn.execute("SELECT round FROM observations LIMIT 1")
        except sqlite3.OperationalError:
            conn.execute("ALTER TABLE observations ADD COLUMN round INTEGER")
        # Migration: add offset_seconds to data_sources (existing DBs)
        # Backfill existing rows with random offsets so sources don't all
        # fire at offset 0 simultaneously.
        try:
            conn.execute("SELECT offset_seconds FROM data_sources LIMIT 1")
        except sqlite3.OperationalError:
            conn.execute(
                "ALTER TABLE data_sources ADD COLUMN offset_seconds INTEGER")
            rows = conn.execute(
                "SELECT id, cadence_seconds FROM data_sources"
            ).fetchall()
            for row in rows:
                cap = min(row[1], 86400) if row[1] else 86400
                conn.execute(
                    "UPDATE data_sources SET offset_seconds = ? WHERE id = ?",
                    (random.randint(0, max(cap - 1, 0)), row[0]))
        conn.execute("""
            CREATE TABLE IF NOT EXISTS access_requests (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_name         TEXT NOT NULL,
                requester_pubkey    TEXT NOT NULL,
                message             TEXT DEFAULT '',
                status              TEXT NOT NULL DEFAULT 'pending',
                requested_at        INTEGER NOT NULL,
                resolved_at         INTEGER,
                UNIQUE(stream_name, requester_pubkey)
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_access_req_stream
            ON access_requests(stream_name, status)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS approved_subscribers (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_name         TEXT NOT NULL,
                subscriber_pubkey   TEXT NOT NULL,
                approved_at         INTEGER NOT NULL,
                UNIQUE(stream_name, subscriber_pubkey)
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_approved_sub_stream
            ON approved_subscribers(stream_name)
        """)
        # Migration: add approval_required to publications if missing
        try:
            conn.execute(
                "SELECT approval_required FROM publications LIMIT 1")
        except sqlite3.OperationalError:
            conn.execute(
                "ALTER TABLE publications "
                "ADD COLUMN approval_required INTEGER NOT NULL DEFAULT 0")
        # Migration: add privacy to subscriptions and publications (existing
        # rows are public)
        for table in ('subscriptions', 'publications'):
            try:
                conn.execute(f"SELECT privacy FROM {table} LIMIT 1")
            except sqlite3.OperationalError:
                conn.execute(
                    f"ALTER TABLE {table} "
                    f"ADD COLUMN privacy TEXT NOT NULL DEFAULT '{PUBLIC}'")
        # A stream computed from other streams (satorineuron/derived,
        # docs/derived-streams.md). Its output is an ordinary publication; this
        # is only how it is derived. Inputs are a child table so "which derived
        # streams read this stream" is one query.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS derived_streams (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_name     TEXT NOT NULL UNIQUE,
                provider_pubkey TEXT NOT NULL,
                transform       TEXT NOT NULL,
                params          TEXT NOT NULL,
                tz_from         TEXT NOT NULL,
                "trigger"       TEXT NOT NULL,
                cursor          INTEGER,
                active          INTEGER NOT NULL DEFAULT 1,
                created_at      INTEGER NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS derived_inputs (
                derived_id      INTEGER NOT NULL REFERENCES derived_streams(id),
                position        INTEGER NOT NULL,
                stream_name     TEXT NOT NULL,
                provider_pubkey TEXT NOT NULL,
                PRIMARY KEY (derived_id, position)
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_derived_inputs_stream
            ON derived_inputs(stream_name, provider_pubkey)
        """)
        # Small JSON blobs by key (the paid-stream market's state: 'market').
        conn.execute("""
            CREATE TABLE IF NOT EXISTS meta (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        conn.commit()

    # ── Meta ───────────────────────────────────────────────────────

    def get_meta(self, key: str) -> Optional[str]:
        row = self._get_conn().execute(
            "SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    @_writes
    def set_meta(self, key: str, value: str) -> None:
        conn = self._get_conn()
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value))
        conn.commit()

    # ── Subscriptions ──────────────────────────────────────────────

    @_writes
    def subscribe(self, stream: dict, relay_url: str,
                  assigned: bool = False) -> int:
        """Subscribe to a stream. Returns row id.

        assigned: one of the streams central rewards, taken from its list
        (`streams` in /peer/relay-config). Such a subscription comes and goes
        with central's list and does not count against the neuron's stream
        cap. Subscribing by hand makes it the user's own.

        stream['privacy']: the stream's privacy. None (absent) keeps a
        resubscribed row's value, and a new row is public. A value given is
        also the privacy of the publications that predict the stream."""
        conn = self._get_conn()
        tags = ','.join(stream.get('tags', []))
        alias_pubkey = announcedAliasPubkey(stream.get('metadata'))
        privacy = stream.get('privacy')
        conn.execute("""
            INSERT INTO subscriptions
                (stream_name, relay_url, provider_pubkey, provider_alias_pubkey,
                 name, description, cadence_seconds, price_per_obs, encrypted,
                 tags, active, subscribed_at, stale_since, assigned, privacy)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, NULL, ?, COALESCE(?, ?))
            ON CONFLICT(stream_name, provider_pubkey) DO UPDATE SET
                active = 1,
                assigned = excluded.assigned,
                relay_url = excluded.relay_url,
                provider_alias_pubkey = COALESCE(excluded.provider_alias_pubkey,
                                                   provider_alias_pubkey),
                name = excluded.name,
                description = excluded.description,
                cadence_seconds = excluded.cadence_seconds,
                price_per_obs = excluded.price_per_obs,
                encrypted = excluded.encrypted,
                tags = excluded.tags,
                subscribed_at = excluded.subscribed_at,
                unsubscribed_at = NULL,
                stale_since = NULL,
                privacy = COALESCE(?, privacy)
        """, (
            stream['stream_name'],
            relay_url,
            stream['nostr_pubkey'],
            alias_pubkey,
            stream.get('name', ''),
            stream.get('description', ''),
            stream.get('cadence_seconds'),
            stream.get('price_per_obs', 0),
            1 if stream.get('encrypted') else 0,
            tags,
            int(time.time()),
            1 if assigned else 0,
            privacy, PUBLIC,
            privacy,
        ))
        if privacy is not None:
            self.cascade_privacy(
                stream['stream_name'], stream['nostr_pubkey'], privacy)
        conn.commit()
        self.upsert_relay(relay_url)
        return conn.execute(
            "SELECT id FROM subscriptions WHERE stream_name=? AND provider_pubkey=?",
            (stream['stream_name'], stream['nostr_pubkey'])
        ).fetchone()[0]

    @_writes
    def unsubscribe(self, stream_name: str, provider_pubkey: str,
                    assigned: bool = False):
        """Soft-delete a subscription.

        assigned: the stream left central's list, which takes it up again if
        it lists it again. Unsubscribing by hand (the default) is the user's
        choice: the row stays, no longer central's, and central's list leaves
        it alone."""
        conn = self._get_conn()
        conn.execute("""
            UPDATE subscriptions SET active = 0, unsubscribed_at = ?, assigned = ?
            WHERE stream_name = ? AND provider_pubkey = ?
        """, (int(time.time()), 1 if assigned else 0, stream_name, provider_pubkey))
        conn.commit()

    @_writes
    def set_stopped_predicting(self, stream_name: str, stopped: bool,
                               provider_pubkey: str = None):
        """The user's Stop Predicting (True) or Start Predicting (False) on a
        subscribed stream: central's list does not predict a stopped one.
        Given the provider, only that provider's stream of the name: another
        provider may publish one with the same name."""
        conn = self._get_conn()
        if provider_pubkey:
            conn.execute(
                "UPDATE subscriptions SET stopped_predicting = ? "
                "WHERE stream_name = ? AND provider_pubkey = ?",
                (1 if stopped else 0, stream_name, provider_pubkey))
        else:
            conn.execute(
                "UPDATE subscriptions SET stopped_predicting = ? WHERE stream_name = ?",
                (1 if stopped else 0, stream_name))
        conn.commit()

    def predicted_since(self, stream_name: str, provider_pubkey: str,
                        since: int) -> bool:
        """Whether this neuron predicted a value of the stream observed at or after `since`
        (epoch): the value's own time, as central dates a contest by its value."""
        conn = self._get_conn()
        return conn.execute(
            "SELECT 1 FROM predictions WHERE stream_name = ? AND provider_pubkey = ? "
            "AND observed_at >= ? LIMIT 1", (stream_name, provider_pubkey, int(since))).fetchone() is not None

    def get_active(self) -> list[dict]:
        """Return all active subscriptions."""
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM subscriptions WHERE active = 1 ORDER BY subscribed_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def count_active_subscriptions(self) -> int:
        """Active subscriptions the user made; those taken from central's list
        do not count against the stream cap."""
        conn = self._get_conn()
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM subscriptions "
            "WHERE active = 1 AND assigned = 0"
        ).fetchone()
        return row['c']

    def get_all(self) -> list[dict]:
        """Return all subscriptions including soft-deleted."""
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM subscriptions ORDER BY active DESC, subscribed_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def is_subscribed(self, stream_name: str, provider_pubkey: str) -> bool:
        """Check if actively subscribed to a stream."""
        conn = self._get_conn()
        row = conn.execute(
            "SELECT active FROM subscriptions WHERE stream_name=? AND provider_pubkey=?",
            (stream_name, provider_pubkey)
        ).fetchone()
        return row is not None and row['active'] == 1

    @_writes
    def mark_stale(self, stream_name: str, provider_pubkey: str):
        """Mark a subscription as stale (provider not delivering)."""
        conn = self._get_conn()
        conn.execute("""
            UPDATE subscriptions SET stale_since = ?
            WHERE stream_name = ? AND provider_pubkey = ? AND active = 1
        """, (int(time.time()), stream_name, provider_pubkey))
        conn.commit()

    @_writes
    def clear_stale(self, stream_name: str, provider_pubkey: str):
        """Clear stale status (found active source)."""
        conn = self._get_conn()
        conn.execute("""
            UPDATE subscriptions SET stale_since = NULL
            WHERE stream_name = ? AND provider_pubkey = ?
        """, (stream_name, provider_pubkey))
        conn.commit()

    @_writes
    def update_relay(self, stream_name: str, provider_pubkey: str,
                     relay_url: str):
        """Switch a subscription to a different relay."""
        conn = self._get_conn()
        conn.execute("""
            UPDATE subscriptions SET relay_url = ?, stale_since = NULL
            WHERE stream_name = ? AND provider_pubkey = ? AND active = 1
        """, (relay_url, stream_name, provider_pubkey))
        conn.commit()
        self.upsert_relay(relay_url)

    @_writes
    def update_subscription_price(self, stream_name: str,
                                  provider_pubkey: str,
                                  price_per_obs: int):
        """Update the price for an active subscription."""
        conn = self._get_conn()
        conn.execute("""
            UPDATE subscriptions SET price_per_obs = ?
            WHERE stream_name = ? AND provider_pubkey = ? AND active = 1
        """, (price_per_obs, stream_name, provider_pubkey))
        conn.commit()

    def should_recheck_stale(self, stale_since: int,
                             interval: int = 86400) -> bool:
        """Check if enough time has passed to recheck a stale stream."""
        if stale_since is None:
            return True
        return (int(time.time()) - stale_since) >= interval

    # ── Observations ───────────────────────────────────────────────

    @_writes
    def save_observation(self, stream_name: str, provider_pubkey: str,
                         value: str = None, event_id: str = None,
                         seq_num: int = None, observed_at: int = None,
                         round_num: int = None) -> bool:
        """Record a received observation. Skips duplicates by event_id, seq_num
        (unless observed later than the value held under that seq),
        or — for bridge streams, which carry one — the on-chain round.
        Returns True if a new row was inserted, False if skipped as duplicate,
        or as one a Wipe deleted (_NOT_WIPED).

        Round is checked FIRST because it is the only one of the three that is
        a property of the data rather than of the delivery: a bridge restart
        republishes the same round under a fresh event id and a bumped seq_num,
        which passes both other guards and would reach the engine as a genuine
        new observation. Ordinary streams pass no round and behave as before.
        """
        conn = self._get_conn()
        if round_num is not None:
            existing = conn.execute(
                "SELECT 1 FROM observations WHERE stream_name = ? AND provider_pubkey = ? AND round = ?",
                (stream_name, provider_pubkey, round_num)).fetchone()
            if existing:
                return False
        if event_id:
            existing = conn.execute(
                "SELECT 1 FROM observations WHERE event_id = ?",
                (event_id,)).fetchone()
            if existing:
                return False
        if seq_num is not None:
            held, latest = conn.execute(
                "SELECT COUNT(*), MAX(observed_at) FROM observations "
                "WHERE stream_name = ? AND provider_pubkey = ? AND seq_num = ?",
                (stream_name, provider_pubkey, seq_num)).fetchone()
            # A seq already held is a duplicate, unless this one was observed
            # later: then the publisher's count began again (it lost its
            # database and kept its key), and its values must not be ignored
            # until the count passes the old one.
            restarted = (
                isinstance(observed_at, (int, float))
                and isinstance(latest, (int, float))
                and observed_at > latest)
            if held and not restarted:
                return False
        saved = conn.execute("""
            INSERT INTO observations
                (stream_name, provider_pubkey, seq_num, observed_at,
                 received_at, value, event_id, round)
            SELECT :stream_name, :provider_pubkey, :seq_num, :observed_at,
                   :received_at, :value, :event_id, :round
        """ + _NOT_WIPED, {
            'stream_name': stream_name, 'provider_pubkey': provider_pubkey, 'seq_num': seq_num,
            'observed_at': observed_at, 'received_at': int(time.time()), 'value': value, 'event_id': event_id,
            'round': round_num}).rowcount
        conn.commit()
        return saved == 1

    def get_observations(self, stream_name: str, provider_pubkey: str,
                         limit: int = 50) -> list[dict]:
        """Return recent observations for a stream, the newest first: by when each
        was received, and a batch saved in one second (a derived stream's
        backfill, a relay's history on connecting) shares that second, so it is
        ordered by the values' own time, observed_at, then by the order stored.
        observed_at, not seq_num (a publisher that lost its database counts again
        from 1) and not round (only bridge streams carry one). Base predict reads
        the first as the stream's current value."""
        conn = self._get_conn()
        rows = conn.execute("""
            SELECT * FROM observations
            WHERE stream_name = ? AND provider_pubkey = ?
            ORDER BY received_at DESC, observed_at DESC, id DESC LIMIT ?
        """, (stream_name, provider_pubkey, limit)).fetchall()
        return [dict(r) for r in rows]

    def observation_pages(self, streams, size: int):
        """(stream, rows) for every observation of `streams` [(stream_name, provider_pubkey)], one stream after the other
        and each oldest first by observed_at (the undated before all), at most `size` rows at a time: a Download at any
        size. All of it is read as the database was at the first page, through a connection of its own, so what a Wipe
        deletes while it is being sent is still in it, and that Wipe says it did not finish (scrub)."""
        conn = sqlite3.connect(self._db_path, timeout=SQLITE_BUSY_TIMEOUT_MS / 1000)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('BEGIN')
            for stream in streams:
                found = conn.execute(
                    "SELECT observed_at, received_at, value FROM observations "
                    "WHERE stream_name = ? AND provider_pubkey = ? ORDER BY observed_at, id", stream)
                while rows := found.fetchmany(size):        # off idx_obs_observed: never all of them in memory
                    yield stream, rows
        finally:
            conn.close()

    def last_observation_time(self, stream_name: str,
                              provider_pubkey: str) -> int | None:
        """Get the timestamp of the last received observation for a stream."""
        conn = self._get_conn()
        row = conn.execute("""
            SELECT received_at FROM observations
            WHERE stream_name = ? AND provider_pubkey = ?
            ORDER BY received_at DESC LIMIT 1
        """, (stream_name, provider_pubkey)).fetchone()
        return row['received_at'] if row else None

    def observation_count(self, stream_name: str, provider_pubkey: str) -> int:
        """How many observations are held for a stream."""
        row = self._get_conn().execute(
            "SELECT COUNT(*) FROM observations WHERE stream_name = ? AND provider_pubkey = ?",
            (stream_name, provider_pubkey)).fetchone()
        return row[0]

    def prediction_count(self, stream_name: str, provider_pubkey: str) -> int:
        """How many predictions are held for a stream."""
        row = self._get_conn().execute(
            "SELECT COUNT(*) FROM predictions WHERE stream_name = ? AND provider_pubkey = ?",
            (stream_name, provider_pubkey)).fetchone()
        return row[0]

    def is_locally_stale(self, stream_name: str, provider_pubkey: str,
                         cadence_seconds: int,
                         multiplier: float = 1.5) -> bool:
        """Check if a subscribed stream is stale based on local observations.

        Compares last received observation time against the stream's cadence.
        Returns True if we haven't received an observation within
        cadence * multiplier seconds, or if we've never received one.
        """
        last = self.last_observation_time(stream_name, provider_pubkey)
        if last is None:
            return True  # never received — stale
        elapsed = int(time.time()) - last
        if cadence_seconds is None or cadence_seconds <= 0:
            return False  # no cadence = always considered live
        return elapsed > (cadence_seconds * multiplier)

    # ── Relays ────────────────────────────────────────────────────

    @_writes
    def upsert_relay(self, relay_url: str, user_added: bool = False):
        """Record a relay, updating last_active if it already exists."""
        if not relay_url or not relay_url.startswith(('ws://', 'wss://')):
            return
        now = int(time.time())
        conn = self._get_conn()
        conn.execute("""
            INSERT INTO relays (relay_url, first_seen, last_active, user_added)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(relay_url) DO UPDATE SET
                last_active = ?,
                user_added = MAX(relays.user_added, ?)
        """, (relay_url, now, now, int(user_added), now, int(user_added)))
        conn.commit()

    def get_relays(self) -> list[dict]:
        """Return all known relays."""
        rows = self._fetchall_with_retry(
            "SELECT * FROM relays ORDER BY last_active DESC"
        )
        return [dict(r) for r in rows]

    def get_user_added_relays(self) -> list[dict]:
        """Return relays manually added by the user."""
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM relays WHERE user_added = 1 "
            "ORDER BY last_active DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    @_writes
    def delete_relay(self, relay_url: str):
        """Remove a relay from the known list."""
        conn = self._get_conn()
        conn.execute("DELETE FROM relays WHERE relay_url = ?", (relay_url,))
        conn.commit()

    # ── Publications ──────────────────────────────────────────────

    @_writes
    def add_publication(self, stream_name: str, name: str = '',
                        description: str = '',
                        cadence_seconds: int = None,
                        price_per_obs: int = 0,
                        encrypted: bool = False,
                        tags: list[str] = None,
                        source_stream_name: str = None,
                        source_provider_pubkey: str = None,
                        privacy: str = None) -> int:
        """Register a stream we intend to publish. Returns row id.

        privacy: with none given, a stream that predicts a subscription takes
        that subscription's privacy, and otherwise a new row is public and a
        saved one keeps its own."""
        conn = self._get_conn()
        if privacy is None and source_stream_name and source_provider_pubkey:
            sub = conn.execute(
                "SELECT privacy FROM subscriptions "
                "WHERE stream_name = ? AND provider_pubkey = ?",
                (source_stream_name, source_provider_pubkey)).fetchone()
            if sub:
                privacy = sub[0]
        conn.execute("""
            INSERT INTO publications
                (stream_name, source_stream_name, source_provider_pubkey,
                 name, description, cadence_seconds, price_per_obs,
                 encrypted, tags, active, created_at, privacy)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, COALESCE(?, ?))
            ON CONFLICT(stream_name) DO UPDATE SET
                active = 1,
                source_stream_name = excluded.source_stream_name,
                source_provider_pubkey = excluded.source_provider_pubkey,
                name = excluded.name,
                description = excluded.description,
                cadence_seconds = excluded.cadence_seconds,
                price_per_obs = excluded.price_per_obs,
                encrypted = excluded.encrypted,
                tags = excluded.tags,
                privacy = COALESCE(?, privacy)
        """, (
            stream_name, source_stream_name, source_provider_pubkey,
            name, description,
            cadence_seconds, price_per_obs,
            1 if encrypted else 0,
            ','.join(tags or []),
            int(time.time()),
            privacy, PUBLIC,
            privacy,
        ))
        conn.commit()
        return conn.execute(
            "SELECT id FROM publications WHERE stream_name=?",
            (stream_name,)
        ).fetchone()[0]

    @_writes
    def remove_publication(self, stream_name: str,
                           source_provider_pubkey: str = None):
        """Soft-delete a publication. Given a source provider, only when the
        publication predicts that provider's stream: `X_pred` is one row,
        whichever provider's `X` it predicts."""
        conn = self._get_conn()
        if source_provider_pubkey:
            conn.execute(
                "UPDATE publications SET active = 0 "
                "WHERE stream_name = ? AND source_provider_pubkey = ?",
                (stream_name, source_provider_pubkey))
        else:
            conn.execute(
                "UPDATE publications SET active = 0 WHERE stream_name = ?",
                (stream_name,))
        conn.commit()

    def _set_publications_privacy(self, where: str, params: tuple,
                                  privacy: str, turned: list) -> None:
        """Give the publications matching `where` (soft-deleted ones too) this
        privacy; the names of those that were public and no longer are go to
        `turned`."""
        conn = self._get_conn()
        turned_now = [] if privacy == PUBLIC else [r[0] for r in conn.execute(
            f"SELECT stream_name FROM publications WHERE ({where}) "
            f"AND privacy = ?", (*params, PUBLIC))]
        conn.execute(
            f"UPDATE publications SET privacy = ? WHERE {where}",
            (privacy, *params))
        turned.extend(turned_now)

    @_writes
    def cascade_privacy(self, source_stream_name: str,
                        source_provider_pubkey: str, privacy: str) -> list[str]:
        """Give every publication that predicts this stream, soft-deleted
        ones too, the stream's privacy.

        A stream turning private also makes private every derived stream that
        reads it, its prediction stream, and what reads those in turn. That
        goes one way only: a stream turning public changes no derived stream,
        for only the user's own act on a person's derived stream makes it
        public. A level this code does not know is private, as everywhere.

        Returns the names of the publications that were public and are now
        private, so a caller can bring down what they put on the relays."""
        conn = self._get_conn()
        turned: list[str] = []
        self._set_publications_privacy(
            "source_stream_name = ? AND source_provider_pubkey = ?",
            (source_stream_name, source_provider_pubkey), privacy, turned)
        if privacy != PUBLIC:
            seen = {(source_stream_name, source_provider_pubkey)}
            reading = [(source_stream_name, source_provider_pubkey)]
            while reading:
                name, provider = reading.pop()
                for out_name, out_provider in conn.execute(
                        "SELECT d.stream_name, d.provider_pubkey "
                        "FROM derived_streams d JOIN derived_inputs i "
                        "ON i.derived_id = d.id "
                        "WHERE i.stream_name = ? AND i.provider_pubkey = ?",
                        (name, provider)).fetchall():
                    if (out_name, out_provider) in seen:
                        continue
                    seen.add((out_name, out_provider))
                    reading.append((out_name, out_provider))
                    self._set_publications_privacy(
                        "stream_name = ?", (out_name,), PRIVATE, turned)
                    self._set_publications_privacy(
                        "source_stream_name = ? AND source_provider_pubkey = ?",
                        (out_name, out_provider), PRIVATE, turned)
        conn.commit()
        return turned

    def is_private_publication(self, stream_name: str) -> bool:
        """Whether the publication is private. Soft-deleted rows count: a
        delete deactivates the row before it reaches anything that asks."""
        row = self._get_conn().execute(
            "SELECT privacy FROM publications WHERE stream_name = ?",
            (stream_name,)).fetchone()
        return row is not None and is_private(dict(row))

    def is_private_subscription(self, stream_name: str,
                                provider_pubkey: str) -> bool:
        """Whether this provider's stream is subscribed to privately, an
        unsubscribed row included."""
        row = self._get_conn().execute(
            "SELECT privacy FROM subscriptions "
            "WHERE stream_name = ? AND provider_pubkey = ?",
            (stream_name, provider_pubkey)).fetchone()
        return row is not None and is_private(dict(row))

    def prediction_source(self, pred_stream_name: str):
        """The provider whose stream an active prediction publication
        predicts, or None when there is no such publication."""
        row = self._get_conn().execute(
            "SELECT source_provider_pubkey FROM publications "
            "WHERE stream_name = ? AND active = 1",
            (pred_stream_name,)).fetchone()
        return row[0] if row else None

    def is_predicting(self, source_stream_name: str,
                      source_provider_pubkey: str) -> bool:
        """Check if we have an active prediction publication for a source stream."""
        conn = self._get_conn()
        row = conn.execute(
            "SELECT active FROM publications "
            "WHERE source_stream_name = ? AND source_provider_pubkey = ? "
            "AND active = 1",
            (source_stream_name, source_provider_pubkey)).fetchone()
        return row is not None

    def get_active_publications(self) -> list[dict]:
        """Return all active publications."""
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM publications WHERE active = 1 ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def count_active_user_publications(self) -> int:
        """Active publications excluding auto-generated `_pred` streams."""
        conn = self._get_conn()
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM publications "
            "WHERE active = 1 AND stream_name NOT LIKE '%\\_pred' ESCAPE '\\'"
        ).fetchone()
        return row['c']

    def get_all_publications(self) -> list[dict]:
        """Return all publications including soft-deleted."""
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM publications ORDER BY active DESC, created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    @_writes
    def mark_published(self, stream_name: str) -> int:
        """Bump seq_num and update last_published_at. Returns new seq_num."""
        conn = self._get_conn()
        conn.execute(
            "UPDATE publications SET last_published_at = ?, "
            "last_seq_num = last_seq_num + 1 WHERE stream_name = ?",
            (int(time.time()), stream_name))
        conn.commit()
        row = conn.execute(
            "SELECT last_seq_num FROM publications WHERE stream_name = ?",
            (stream_name,)).fetchone()
        return row['last_seq_num'] if row else 0

    # ── Predictions ──────────────────────────────────────────────

    @_writes
    def save_prediction(self, stream_name: str, provider_pubkey: str,
                        value: str, observation_seq: int = None,
                        observed_at: int = None,
                        range_: tuple = None,
                        horizon_seconds: int = None) -> int:
        """Save a prediction, with the range (low, high) sent beside it if
        any, and how far ahead it aimed: 0 is the next value, None is not
        known (as on a row from before it was kept). Returns row id, 0 for
        one a Wipe deleted (_NOT_WIPED)."""
        low, high = range_ or (None, None)
        conn = self._get_conn()
        saved = conn.execute("""
            INSERT INTO predictions
                (stream_name, provider_pubkey, observation_seq,
                 value, observed_at, created_at, low, high, horizon_seconds)
            SELECT :stream_name, :provider_pubkey, :seq, :value,
                   :observed_at, :created_at, :low, :high, :horizon_seconds
        """ + _NOT_WIPED, {
            'stream_name': stream_name, 'provider_pubkey': provider_pubkey, 'seq': observation_seq, 'value': value,
            'observed_at': observed_at, 'created_at': int(time.time()), 'low': low, 'high': high,
            'horizon_seconds': horizon_seconds})
        conn.commit()
        return saved.lastrowid if saved.rowcount == 1 else 0

    def get_predictions(self, stream_name: str,
                        provider_pubkey: str = None,
                        limit: int = 100) -> list[dict]:
        """Return recent predictions for a stream, the newest first (the last stored, of many saved in one second)."""
        conn = self._get_conn()
        if provider_pubkey:
            rows = conn.execute("""
                SELECT * FROM predictions
                WHERE stream_name = ? AND provider_pubkey = ?
                ORDER BY created_at DESC, id DESC LIMIT ?
            """, (stream_name, provider_pubkey, limit)).fetchall()
        else:
            rows = conn.execute("""
                SELECT * FROM predictions
                WHERE stream_name = ?
                ORDER BY created_at DESC, id DESC LIMIT ?
            """, (stream_name, limit)).fetchall()
        return [dict(r) for r in rows]

    def get_unpublished_predictions(self) -> list[dict]:
        """Return predictions not yet published."""
        conn = self._get_conn()
        rows = conn.execute("""
            SELECT * FROM predictions
            WHERE published = 0
            ORDER BY created_at ASC
        """).fetchall()
        return [dict(r) for r in rows]

    @_writes
    def mark_prediction_published(self, prediction_id: int):
        """Mark a prediction as published."""
        conn = self._get_conn()
        conn.execute(
            "UPDATE predictions SET published = 1 WHERE id = ?",
            (prediction_id,))
        conn.commit()

    # ── Data Sources ─────────────────────────────────────────────

    @_writes
    def add_data_source(self, stream_name: str, url: str = '',
                        cadence_seconds: int = 0, parser_type: str = '',
                        parser_config: str = '', name: str = '',
                        description: str = '', method: str = 'GET',
                        headers: str = None,
                        offset_seconds: int = None) -> int:
        """Register an external data source. Returns row id.

        offset_seconds is the position within each cadence cycle relative
        to UTC 0.  If not provided a random offset is generated (up to
        min(cadence_seconds, 86400), capped at 24 h).
        """
        if offset_seconds is None:
            cap = min(cadence_seconds, 86400) if cadence_seconds else 86400
            offset_seconds = random.randint(0, max(cap - 1, 0))
        conn = self._get_conn()
        conn.execute("""
            INSERT INTO data_sources
                (stream_name, name, description, url, method, headers,
                 cadence_seconds, offset_seconds, parser_type, parser_config,
                 active, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(stream_name) DO UPDATE SET
                active = 1,
                name = excluded.name,
                description = excluded.description,
                url = excluded.url,
                method = excluded.method,
                headers = excluded.headers,
                cadence_seconds = excluded.cadence_seconds,
                offset_seconds = excluded.offset_seconds,
                parser_type = excluded.parser_type,
                parser_config = excluded.parser_config
        """, (
            stream_name, name, description, url, method, headers,
            cadence_seconds, offset_seconds, parser_type, parser_config,
            int(time.time()),
        ))
        conn.commit()
        return conn.execute(
            "SELECT id FROM data_sources WHERE stream_name=?",
            (stream_name,)).fetchone()[0]

    @_writes
    def remove_data_source(self, stream_name: str):
        """Soft-delete a data source."""
        conn = self._get_conn()
        conn.execute(
            "UPDATE data_sources SET active = 0 WHERE stream_name = ?",
            (stream_name,))
        conn.commit()

    def get_active_data_sources(self) -> list[dict]:
        """Return all active data sources."""
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM data_sources WHERE active = 1 "
            "ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_all_data_sources(self) -> list[dict]:
        """Return all data sources including soft-deleted."""
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM data_sources "
            "ORDER BY active DESC, created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_data_source(self, stream_name: str) -> dict | None:
        """Return a single data source by stream_name."""
        conn = self._get_conn()
        row = conn.execute(
            "SELECT * FROM data_sources WHERE stream_name = ?",
            (stream_name,)).fetchone()
        return dict(row) if row else None

    # ── The Wipe of a phone's location (satorineuron.places.holding) ──

    WIPED_AT = 'phone_wiped_at'     # meta: the mark (_NOT_WIPED)

    def newest_observed(self, providers) -> float | None:
        """The newest time of a value held of any of these providers."""
        times = [self._get_conn().execute(
            "SELECT MAX(observed_at) FROM observations WHERE provider_pubkey = ? "
            "AND typeof(observed_at) IN ('integer', 'real')", (p,)).fetchone()[0] for p in providers]
        return max((t for t in times if t is not None), default=None)

    @_writes
    def wipe_streams(self, providers, streams, mark: int, cursors=(), forget_meta=()):
        """In one transaction: the mark and what it covers (_NOT_WIPED), every value and forecast of `providers` and
        of `streams` [(stream, provider)], the meta keys `forget_meta`, and the derived cursors [(cursor, stream)]."""
        conn = self._get_conn()
        conn.execute('BEGIN IMMEDIATE')
        covered = [*providers, *(f'{provider}/{stream}' for stream, provider in streams)]
        conn.executemany('INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)',
                         [(self.WIPED_AT, str(mark)), *((f'phone_wiped:{c}', '') for c in covered)])
        for table in ('observations', 'predictions'):
            conn.executemany(f'DELETE FROM {table} WHERE provider_pubkey = ?', [(p,) for p in providers])
            conn.executemany(f'DELETE FROM {table} WHERE stream_name = ? AND provider_pubkey = ?', list(streams))
        conn.executemany('DELETE FROM meta WHERE key = ?', [(k,) for k in forget_meta])
        conn.executemany('UPDATE derived_streams SET cursor = ? WHERE stream_name = ?', cursors)
        conn.commit()

    def scrub(self):
        """Rewrite the database without the bytes of what was deleted and empty its WAL, so neither file holds them.
        Raises when another connection keeps the WAL from being emptied."""
        conn = self._get_conn()
        conn.execute('VACUUM')
        if conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]:
            raise sqlite3.OperationalError('the database is in use')

    # ── Derived streams ──────────────────────────────────────────

    @_writes
    def add_derived(self, stream_name, transform, inputs, params, tz_from,
                    pubkey, trigger='day', name='', description=''):
        """Register a stream computed from other streams. Returns row id.

        inputs: [{'stream_name', 'provider_pubkey'}, ...], in position order.
        params: only what differs from the transform's defaults (the caller,
        derived.create, validates). tz_from: 'set' when the zone in params (or
        the transform's own) is the person's, 'default' when it never was
        known. pubkey is this neuron's key, the provider of the output.

        The output is an ordinary publication, written first, then its `_pred`,
        then the row: a crash between leaves only a publication nothing
        derives, which is harmless. The output is private if any input is
        private or unknown, and one that was private stays private whatever
        its inputs are now: only the user's own act makes it public. The
        `_pred` is always private. A name that was removed is reactivated with
        its cursor, so its windows go on with no gap and no repeat."""
        privacy = self.derived_privacy(inputs, pubkey)
        if self.is_private_publication(stream_name):
            privacy = PRIVATE
        self.add_publication(
            stream_name, name=name, description=description,
            cadence_seconds=DERIVED_CADENCE_SECONDS, privacy=privacy)
        self.add_publication(
            stream_name + '_pred',
            name=f"Predictions for {name or stream_name}",
            cadence_seconds=DERIVED_CADENCE_SECONDS,
            source_stream_name=stream_name, source_provider_pubkey=pubkey,
            privacy=PRIVATE)
        conn = self._get_conn()
        conn.execute("""
            INSERT INTO derived_streams
                (stream_name, provider_pubkey, transform, params, tz_from,
                 "trigger", active, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(stream_name) DO UPDATE SET
                active = 1,
                provider_pubkey = excluded.provider_pubkey,
                transform = excluded.transform,
                params = excluded.params,
                tz_from = excluded.tz_from,
                "trigger" = excluded."trigger"
        """, (stream_name, pubkey, transform,
              json.dumps(params, sort_keys=True), tz_from, trigger,
              int(time.time())))
        derived_id = conn.execute(
            "SELECT id FROM derived_streams WHERE stream_name = ?",
            (stream_name,)).fetchone()[0]
        conn.execute(
            "DELETE FROM derived_inputs WHERE derived_id = ?", (derived_id,))
        conn.executemany(
            "INSERT INTO derived_inputs "
            "(derived_id, position, stream_name, provider_pubkey) "
            "VALUES (?, ?, ?, ?)",
            [(derived_id, position, i['stream_name'], i['provider_pubkey'])
             for position, i in enumerate(inputs)])
        conn.commit()
        return derived_id

    def _derived_rows(self, where: str = '1', params: tuple = ()) -> list[dict]:
        """Derived rows with their params parsed and their inputs in position
        order, by id."""
        conn = self._get_conn()
        rows = []
        for r in conn.execute(
                f"SELECT * FROM derived_streams WHERE {where} ORDER BY id",
                params).fetchall():
            row = dict(r)
            row['params'] = json.loads(row['params'])
            row['inputs'] = [
                dict(i) for i in conn.execute(
                    "SELECT stream_name, provider_pubkey FROM derived_inputs "
                    "WHERE derived_id = ? ORDER BY position", (row['id'],))]
            rows.append(row)
        return rows

    def get_derived(self, stream_name: str) -> dict | None:
        """A derived stream by its output's name, deleted ones too, or None."""
        rows = self._derived_rows("stream_name = ?", (stream_name,))
        return rows[0] if rows else None

    def get_active_derived(self) -> list[dict]:
        return self._derived_rows("active = 1")

    def get_all_derived(self) -> list[dict]:
        """Every derived stream, soft-deleted ones too."""
        return self._derived_rows()

    @_writes
    def set_derived_cursor(self, stream_name: str, cursor: int):
        """The UTC end of the last window looked at."""
        conn = self._get_conn()
        conn.execute(
            "UPDATE derived_streams SET cursor = ? WHERE stream_name = ?",
            (cursor, stream_name))
        conn.commit()

    @_writes
    def set_derived_params(self, stream_name: str, params: dict,
                           tz_from: str = None):
        """Replace the params (the cursor stays, so a new zone starts at the
        next window); tz_from only when given."""
        conn = self._get_conn()
        conn.execute(
            "UPDATE derived_streams SET params = ?, "
            "tz_from = COALESCE(?, tz_from) WHERE stream_name = ?",
            (json.dumps(params, sort_keys=True), tz_from, stream_name))
        conn.commit()

    @_writes
    def remove_derived(self, stream_name: str):
        """Soft-delete a derived stream; its cursor stays."""
        conn = self._get_conn()
        conn.execute(
            "UPDATE derived_streams SET active = 0 WHERE stream_name = ?",
            (stream_name,))
        conn.commit()

    def derived_privacy(self, inputs: list[dict], pubkey: str) -> str:
        """The privacy of a stream derived from `inputs`: private if any input
        is private, if one is unknown, if there is none or if a level is not
        one this code knows (fail closed). An input is known by a subscription
        row (an unsubscribed one keeps its privacy) or, when its provider is
        this neuron (`pubkey`), a publication row."""
        if not inputs:
            return PRIVATE
        conn = self._get_conn()
        for i in inputs:
            levels = [r[0] for r in conn.execute(
                "SELECT privacy FROM subscriptions "
                "WHERE stream_name = ? AND provider_pubkey = ?",
                (i['stream_name'], i['provider_pubkey']))]
            if i['provider_pubkey'] == pubkey:
                levels += [r[0] for r in conn.execute(
                    "SELECT privacy FROM publications WHERE stream_name = ?",
                    (i['stream_name'],))]
            if not levels or any(level != PUBLIC for level in levels):
                return PRIVATE
        return PUBLIC

    def has_round(self, stream_name: str, provider_pubkey: str,
                  round_num: int) -> bool:
        """Whether a value saved under this round is held."""
        return self._get_conn().execute(
            "SELECT 1 FROM observations WHERE stream_name = ? "
            "AND provider_pubkey = ? AND round = ? LIMIT 1",
            (stream_name, provider_pubkey, round_num)).fetchone() is not None

    def observed_extent(self, stream_name: str,
                        provider_pubkey: str) -> tuple:
        """(how many observations the stream holds, the newest observed_at or
        None). Read from idx_obs_observed, never the rows."""
        row = self._get_conn().execute(
            "SELECT COUNT(*), MAX(observed_at) FROM observations "
            "WHERE stream_name = ? AND provider_pubkey = ?",
            (stream_name, provider_pubkey)).fetchone()
        return row[0], row[1]

    def observed_range(self, stream_name: str, provider_pubkey: str,
                       lo: int = None, hi: int = None,
                       newest_first: bool = False,
                       limit: int = None) -> list[tuple]:
        """(observed_at, value) of the stream's points with `lo` <= observed_at
        < `hi` (either may be left out), oldest first or newest first, at most
        `limit`. A point with no observed_at is not read. Two points in one
        second come in the order they were stored. Goes through
        idx_obs_observed: a read never scans the stream."""
        sql = ("SELECT observed_at, value FROM observations "
               "WHERE stream_name = ? AND provider_pubkey = ?")
        args = [stream_name, provider_pubkey]
        if lo is not None:
            sql += " AND observed_at >= ?"
            args.append(lo)
        if hi is not None:
            sql += " AND observed_at < ?"
            args.append(hi)
        if lo is None and hi is None:
            sql += " AND observed_at IS NOT NULL"
        sql += (" ORDER BY observed_at DESC, id DESC" if newest_first
                else " ORDER BY observed_at, id")
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit)
        return [(r[0], r[1])
                for r in self._get_conn().execute(sql, args).fetchall()]

    def observed_page(self, stream_name: str, provider_pubkey: str,
                      before: int = None, limit: int = 100) -> list[tuple]:
        """(observed_at, received_at, seq_num, value) of the stream's points, newest observed_at first (two in one
        second, the later stored first), those with observed_at < `before` when it is given, at most `limit`. A point
        with no observed_at is not read. The same index as observed_range: a read never scans the stream."""
        sql = ("SELECT observed_at, received_at, seq_num, value FROM observations "
               "WHERE stream_name = ? AND provider_pubkey = ?")
        args = [stream_name, provider_pubkey]
        if before is None:
            sql += " AND observed_at IS NOT NULL"
        else:
            sql += " AND observed_at < ?"
            args.append(before)
        sql += " ORDER BY observed_at DESC, id DESC LIMIT ?"
        args.append(limit)
        return [tuple(r) for r in self._get_conn().execute(sql, args).fetchall()]

    # ── Access Requests (producer side) ───────────────────────────

    @_writes
    def add_access_request(
        self,
        stream_name: str,
        requester_pubkey: str,
        message: str = '',
        requested_at: int = 0,
    ) -> None:
        """Record an incoming access request. Re-requesting resets to pending."""
        conn = self._get_conn()
        conn.execute("""
            INSERT INTO access_requests
                (stream_name, requester_pubkey, message, status, requested_at)
            VALUES (?, ?, ?, 'pending', ?)
            ON CONFLICT(stream_name, requester_pubkey) DO UPDATE SET
                message      = excluded.message,
                status       = 'pending',
                requested_at = excluded.requested_at,
                resolved_at  = NULL
        """, (stream_name, requester_pubkey, message,
              requested_at or int(time.time())))
        conn.commit()

    def get_access_requests(
        self,
        stream_name: str,
        status: str | None = None,
    ) -> list[dict]:
        """Return access requests for a stream, optionally filtered by status."""
        conn = self._get_conn()
        if status:
            rows = conn.execute("""
                SELECT * FROM access_requests
                WHERE stream_name = ? AND status = ?
                ORDER BY requested_at DESC
            """, (stream_name, status)).fetchall()
        else:
            rows = conn.execute("""
                SELECT * FROM access_requests
                WHERE stream_name = ?
                ORDER BY requested_at DESC
            """, (stream_name,)).fetchall()
        return [dict(r) for r in rows]

    def get_all_pending_access_requests(self) -> list[dict]:
        """Return all pending access requests across all streams."""
        conn = self._get_conn()
        rows = conn.execute("""
            SELECT * FROM access_requests
            WHERE status = 'pending'
            ORDER BY requested_at DESC
        """).fetchall()
        return [dict(r) for r in rows]

    @_writes
    def approve_access_request(
        self,
        stream_name: str,
        requester_pubkey: str,
    ) -> None:
        """Approve a request and add to approved subscribers list."""
        conn = self._get_conn()
        now = int(time.time())
        conn.execute("""
            UPDATE access_requests SET status = 'approved', resolved_at = ?
            WHERE stream_name = ? AND requester_pubkey = ?
        """, (now, stream_name, requester_pubkey))
        conn.execute("""
            INSERT OR IGNORE INTO approved_subscribers
                (stream_name, subscriber_pubkey, approved_at)
            VALUES (?, ?, ?)
        """, (stream_name, requester_pubkey, now))
        conn.commit()

    @_writes
    def reject_access_request(
        self,
        stream_name: str,
        requester_pubkey: str,
    ) -> None:
        """Reject an access request."""
        conn = self._get_conn()
        conn.execute("""
            UPDATE access_requests SET status = 'rejected', resolved_at = ?
            WHERE stream_name = ? AND requester_pubkey = ?
        """, (int(time.time()), stream_name, requester_pubkey))
        conn.commit()

    @_writes
    def revoke_subscriber(
        self,
        stream_name: str,
        subscriber_pubkey: str,
    ) -> None:
        """Revoke a previously approved subscriber's access."""
        conn = self._get_conn()
        conn.execute("""
            DELETE FROM approved_subscribers
            WHERE stream_name = ? AND subscriber_pubkey = ?
        """, (stream_name, subscriber_pubkey))
        conn.execute("""
            UPDATE access_requests SET status = 'revoked', resolved_at = ?
            WHERE stream_name = ? AND requester_pubkey = ?
        """, (int(time.time()), stream_name, subscriber_pubkey))
        conn.commit()

    def is_subscriber_approved(
        self,
        stream_name: str,
        subscriber_pubkey: str,
    ) -> bool:
        """Check if a subscriber is on the approved list for a stream."""
        conn = self._get_conn()
        row = conn.execute("""
            SELECT 1 FROM approved_subscribers
            WHERE stream_name = ? AND subscriber_pubkey = ?
        """, (stream_name, subscriber_pubkey)).fetchone()
        return row is not None

    def get_approved_subscribers(self, stream_name: str) -> list[dict]:
        """Return all approved subscribers for a stream."""
        conn = self._get_conn()
        rows = conn.execute("""
            SELECT * FROM approved_subscribers
            WHERE stream_name = ?
            ORDER BY approved_at DESC
        """, (stream_name,)).fetchall()
        return [dict(r) for r in rows]

    def is_stream_approval_required(self, stream_name: str) -> bool:
        """Check if a published stream requires approval for access."""
        conn = self._get_conn()
        row = conn.execute("""
            SELECT approval_required FROM publications
            WHERE stream_name = ? AND active = 1
        """, (stream_name,)).fetchone()
        return bool(row and row['approval_required'])
