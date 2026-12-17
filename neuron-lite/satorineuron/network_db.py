"""Local SQLite storage for network datastream subscriptions."""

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


def is_private(row: dict) -> bool:
    """Whether a subscription or publication row is private. Fails closed:
    anything but 'public' is private, so a level added later is held back by
    this code too."""
    return row.get('privacy', PUBLIC) != PUBLIC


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
                published INTEGER NOT NULL DEFAULT 0
            )
        """)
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

    def set_meta(self, key: str, value: str) -> None:
        conn = self._get_conn()
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value))
        conn.commit()

    # ── Subscriptions ──────────────────────────────────────────────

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

    def mark_stale(self, stream_name: str, provider_pubkey: str):
        """Mark a subscription as stale (provider not delivering)."""
        conn = self._get_conn()
        conn.execute("""
            UPDATE subscriptions SET stale_since = ?
            WHERE stream_name = ? AND provider_pubkey = ? AND active = 1
        """, (int(time.time()), stream_name, provider_pubkey))
        conn.commit()

    def clear_stale(self, stream_name: str, provider_pubkey: str):
        """Clear stale status (found active source)."""
        conn = self._get_conn()
        conn.execute("""
            UPDATE subscriptions SET stale_since = NULL
            WHERE stream_name = ? AND provider_pubkey = ?
        """, (stream_name, provider_pubkey))
        conn.commit()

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

    def save_observation(self, stream_name: str, provider_pubkey: str,
                         value: str = None, event_id: str = None,
                         seq_num: int = None, observed_at: int = None,
                         round_num: int = None) -> bool:
        """Record a received observation. Skips duplicates by event_id, seq_num
        (unless observed later than the value held under that seq),
        or — for bridge streams, which carry one — the on-chain round.
        Returns True if a new row was inserted, False if skipped as duplicate.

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
        conn.execute("""
            INSERT INTO observations
                (stream_name, provider_pubkey, seq_num, observed_at,
                 received_at, value, event_id, round)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (stream_name, provider_pubkey, seq_num, observed_at,
              int(time.time()), value, event_id, round_num))
        conn.commit()
        return True

    def get_observations(self, stream_name: str, provider_pubkey: str,
                         limit: int = 50) -> list[dict]:
        """Return recent observations for a stream."""
        conn = self._get_conn()
        rows = conn.execute("""
            SELECT * FROM observations
            WHERE stream_name = ? AND provider_pubkey = ?
            ORDER BY received_at DESC LIMIT ?
        """, (stream_name, provider_pubkey, limit)).fetchall()
        return [dict(r) for r in rows]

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

    def delete_relay(self, relay_url: str):
        """Remove a relay from the known list."""
        conn = self._get_conn()
        conn.execute("DELETE FROM relays WHERE relay_url = ?", (relay_url,))
        conn.commit()

    # ── Publications ──────────────────────────────────────────────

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

    def cascade_privacy(self, source_stream_name: str,
                        source_provider_pubkey: str, privacy: str):
        """Give every publication that predicts this stream, soft-deleted
        ones too, the stream's privacy."""
        conn = self._get_conn()
        conn.execute(
            "UPDATE publications SET privacy = ? "
            "WHERE source_stream_name = ? AND source_provider_pubkey = ?",
            (privacy, source_stream_name, source_provider_pubkey))
        conn.commit()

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

    def save_prediction(self, stream_name: str, provider_pubkey: str,
                        value: str, observation_seq: int = None,
                        observed_at: int = None) -> int:
        """Save a prediction. Returns row id."""
        conn = self._get_conn()
        conn.execute("""
            INSERT INTO predictions
                (stream_name, provider_pubkey, observation_seq,
                 value, observed_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            stream_name, provider_pubkey, observation_seq,
            value, observed_at, int(time.time()),
        ))
        conn.commit()
        return conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    def get_predictions(self, stream_name: str,
                        provider_pubkey: str = None,
                        limit: int = 100) -> list[dict]:
        """Return recent predictions for a stream."""
        conn = self._get_conn()
        if provider_pubkey:
            rows = conn.execute("""
                SELECT * FROM predictions
                WHERE stream_name = ? AND provider_pubkey = ?
                ORDER BY created_at DESC LIMIT ?
            """, (stream_name, provider_pubkey, limit)).fetchall()
        else:
            rows = conn.execute("""
                SELECT * FROM predictions
                WHERE stream_name = ?
                ORDER BY created_at DESC LIMIT ?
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

    def mark_prediction_published(self, prediction_id: int):
        """Mark a prediction as published."""
        conn = self._get_conn()
        conn.execute(
            "UPDATE predictions SET published = 1 WHERE id = ?",
            (prediction_id,))
        conn.commit()

    # ── Data Sources ─────────────────────────────────────────────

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

    # ── Derived streams ──────────────────────────────────────────

    def add_derived(self, stream_name, transform, inputs, params, tz_from, pubkey,
                    trigger='day', name='', description=''):
        raise NotImplementedError

    def get_derived(self, stream_name):
        raise NotImplementedError

    def get_active_derived(self):
        raise NotImplementedError

    def get_all_derived(self):
        raise NotImplementedError

    def set_derived_cursor(self, stream_name, cursor):
        raise NotImplementedError

    def set_derived_params(self, stream_name, params, tz_from=None):
        raise NotImplementedError

    def remove_derived(self, stream_name):
        raise NotImplementedError

    def derived_privacy(self, inputs, pubkey):
        raise NotImplementedError

    def has_round(self, stream_name, provider_pubkey, round_num):
        raise NotImplementedError

    def observed_range(self, stream_name, provider_pubkey, lo=None, hi=None,
                       newest_first=False, limit=None):
        raise NotImplementedError

    # ── Access Requests (producer side) ───────────────────────────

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
