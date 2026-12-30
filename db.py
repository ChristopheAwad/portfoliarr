"""SQLite persistence layer.

Stores six things: the user accounts (multi-user auth), the per-boot
app settings (one row: the session secret), each user's watchlist symbol
list, each user's named portfolios, the transaction ledger (every
BUY/SELL the user records), and the scoped widget tokens (#51) the
Android home-screen widget presents.

The ledger's design rule: store IMMUTABLE FACTS ONLY. Any value that
depends on the live market price (total value, gain $/%) would freeze
stale the moment it was stored, so those are computed at display time
from live quotes instead — never written here.

OWNERSHIP is the schema's spine: every portfolio row carries the user who
owns it (transactions ride along through their portfolio's foreign key),
and every watchlist row is one user's. Every function that touches this
data takes that owner EXPLICITLY — there is no silent default that could
hand somebody else's ledger to a caller.

This module knows nothing about Flask or yfinance — routes decide WHAT the
data means; this file only knows HOW to store and retrieve rows.
Password hashing (werkzeug) is route-layer policy too: this file stores
the finished hash and verifies nothing.

The database file lives in instance/ (gitignored, per Flask convention) so
data survives dev-server restarts — unlike the in-memory quote cache, which
is deliberately disposable.
"""

# pathlib's Path is the modern way to build filesystem paths (no manual
# string joining with "/", no platform-specific separators to worry about).
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

# sqlite3 is part of Python's standard library — no pip install needed.
# It talks to a self-contained database file on disk.
import logging
import secrets
import sqlite3

# json encodes the manual classification weights (#62): a small dict stored
# as text in one column, so the table needs no per-label rows.
import json

# time gives perf_counter(), the monotonic clock the metrics sink wants.
import time

# Pure metrics sink: only the connection cost is recorded here. Individual
# statements are NOT timed — SQLite is local and has never been a plausible
# bottleneck; if /api/perf ever says otherwise, wrap queries at this layer.
import perf

# Resolve the database path relative to THIS file, not the current working
# directory. That way the app finds its data no matter where you launch
# `python app.py` from.
DB_PATH = Path(__file__).resolve().parent / "instance" / "portfolio.db"

logger = logging.getLogger(__name__)


def _connect(*, timeout=5.0):
    """Open a fresh connection to the database file.

    One short-lived connection per operation is the simplest safe pattern:
    SQLite handles file locking for us, and we never share a connection
    across threads (Flask's dev server can serve requests on several).

    The parent directory is created on demand (exist_ok makes this a no-op
    once present). WHY: sqlite3.connect() creates the FILE but not the
    folders leading to it. This machine has instance/ lying around, but a
    fresh checkout — CI, or the Docker image's first boot on a new volume —
    doesn't, and the import-time db.init() crashed on it ("unable to open
    database file"). Self-healing here means the data layer works anywhere,
    with zero setup.
    """
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    conn = sqlite3.connect(DB_PATH, timeout=timeout)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        perf.record("db.connect", (time.perf_counter() - started) * 1000)
        return conn
    except Exception:
        # A connection opened but not handed to a caller must still close.
        conn.close()
        raise


@contextmanager
def _connection(*, timeout=5.0):
    """One operation's connection: commit or roll back, then ALWAYS close.

    `with sqlite3.Connection` only commits or rolls back; it does not close
    the file. Leaving close to the garbage collector kept dozens of open
    descriptors alive during request bursts. This wrapper keeps the same
    transaction rules and releases the descriptor deterministically.
    """
    conn = _connect(timeout=timeout)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init():
    """Create every table this app needs, if it doesn't already exist.

    CREATE TABLE IF NOT EXISTS is idempotent — safe to run on every startup.
    Migrations follow the same rule: each asks PRAGMA table_info what the
    table already has and ALTERs only the missing column (or rebuilds the
    table once). Running init() on an already-migrated DB changes nothing.

    The WHOLE thing is one explicit transaction (BEGIN IMMEDIATE at the
    top): in modern Python's sqlite3 the DDL statements (CREATE/ALTER/
    DROP) run in AUTOCOMMIT whenever no transaction is open — and this
    function's DDL all come before its only DML — so without the explicit
    BEGIN, a failed migration would leave HALF-committed schema behind
    (the rebuild's shadow table surviving a failed copy, say). With it,
    a failure anywhere rolls the complete schema back: either the whole
    migration happened, or none of it did.
    """
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # `with conn:` commits the change if the block succeeds and rolls
        # back on error — same idea as a transaction in any database.

        # Key/value table for server-level settings. One value today: the
        # session secret (generated once and persisted, so a container
        # restart doesn't invalidate every signed-in session).
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )

        # The user accounts. Multi-user auth is ownership, not roles: a
        # username + a password hash (the ROUTE layer hashes passwords;
        # this table stores the finished string). The username CHECK is
        # defence in depth behind route validation, in the same spirit as
        # the portfolios name CHECK below: 1-30 characters, no leading or
        # trailing whitespace. UNIQUE + COLLATE NOCASE makes "amy" and
        # "AMY" the same account (case-insensitive uniqueness, case-kept
        # display).
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id            INTEGER PRIMARY KEY,
                username      TEXT NOT NULL COLLATE NOCASE UNIQUE
                    CHECK (length(username) BETWEEN 1 AND 30
                           AND username = trim(username)),
                password_hash TEXT NOT NULL,
                password_version INTEGER NOT NULL DEFAULT 1,
                role          TEXT NOT NULL DEFAULT 'user'
                    CHECK (role IN ('owner', 'user'))
            )
            """
        )
        user_columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(users)").fetchall()
        }
        if "password_version" not in user_columns:
            conn.execute(
                "ALTER TABLE users ADD COLUMN password_version INTEGER"
                " NOT NULL DEFAULT 1"
            )
        # Role was added after the first multi-user release. Only this
        # migration branch may promote ID 1: an existing role column with
        # no owner is ambiguous history and needs local recovery.
        role_added = "role" not in user_columns
        if role_added:
            conn.execute(
                "ALTER TABLE users ADD COLUMN role TEXT NOT NULL"
                " DEFAULT 'user' CHECK (role IN ('owner', 'user'))"
            )
            conn.execute("UPDATE users SET role = 'owner' WHERE id = 1")
            # Legacy servers let any signed-in person flip open sign-up.
            # On upgrade only the owner may do so, so stale opt-ins reset.
            conn.execute("DELETE FROM app_settings WHERE key = 'allow_signup'")
        # Normalize anything a hand-edited database could hold. A single
        # existing owner survives even when it is not ID 1; MULTIPLE owners
        # are ambiguous, so every one of them becomes a regular user.
        conn.execute(
            "UPDATE users SET role = 'user'"
            " WHERE role IS NULL OR role NOT IN ('owner', 'user')"
        )
        owner_count = conn.execute(
            "SELECT COUNT(*) FROM users WHERE role = 'owner'"
        ).fetchone()[0]
        if owner_count > 1:
            conn.execute("UPDATE users SET role = 'user' WHERE role = 'owner'")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS users_single_owner"
            " ON users(role) WHERE role = 'owner'"
        )
        if conn.execute(
            "SELECT 1 FROM users WHERE role = 'owner' LIMIT 1"
        ).fetchone() is None:
            # Ownerless is a recovery state: default sign-up OFF, and keep
            # it off after assign-owner (which never enables it).
            conn.execute("DELETE FROM app_settings WHERE key = 'allow_signup'")

        # The watchlist: one user's symbols to watch, not a global list.
        # (user_id, symbol) is the identity, so two users can watch the
        # same ticker without knowing or caring about each other.
        watchlist_columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(watchlist)").fetchall()
        }
        if not watchlist_columns:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS watchlist (
                    user_id INTEGER REFERENCES users(id),
                    symbol  TEXT NOT NULL,
                    PRIMARY KEY (user_id, symbol)
                )
                """
            )
        elif "user_id" not in watchlist_columns:
            # Migration: the single-user watchlist becomes one user's list.
            # SQLite can't change a table's PRIMARY KEY in place, so
            # rebuild. Legacy rows land with a NULL user — the setup
            # route's claim_unowned_data() assigns them to the first
            # account. NULLs in a composite PRIMARY KEY are distinct, so
            # unclaimed rows can't collide either.
            conn.execute("""CREATE TABLE watchlist_user (
                user_id INTEGER REFERENCES users(id),
                symbol  TEXT NOT NULL,
                PRIMARY KEY (user_id, symbol))""")
            conn.execute(
                "INSERT INTO watchlist_user (user_id, symbol)"
                " SELECT NULL, symbol FROM watchlist"
            )
            conn.execute("DROP TABLE watchlist")
            conn.execute("ALTER TABLE watchlist_user RENAME TO watchlist")

        # The portfolios table: WHICH user each portfolio belongs to is
        # now part of the row. Public rules this preserves:
        #   * per-user "Main" — two people can both have a portfolio
        #     called Main, so the old GLOBAL name index must go;
        #   * at least one portfolio per user — enforced at the db
        #     function layer, not the schema (COUNT check);
        #   * 1-60 characters, trimmed — the CHECK stays.
        conn.execute("""CREATE TABLE IF NOT EXISTS portfolios (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL
                CHECK (length(name) BETWEEN 1 AND 60 AND name = trim(name)),
            sort_order INTEGER NOT NULL,
            user_id INTEGER REFERENCES users(id))""")
        portfolio_columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(portfolios)").fetchall()
        }
        if "user_id" not in portfolio_columns:
            # Adding a NULLable FK column is legal in SQLite (only NOT NULL
            # FK additions are not). Legacy rows stay user-owned... by
            # nobody — user_id NULL — until the setup route claims them,
            # and every read below filters WHERE user_id = ?, so nobody
            # sees unclaimed data through the app.
            conn.execute(
                "ALTER TABLE portfolios ADD COLUMN user_id INTEGER"
                " REFERENCES users(id)"
            )
        conn.execute("DROP INDEX IF EXISTS portfolio_name_unique")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS portfolio_name_unique"
            " ON portfolios(user_id, name COLLATE NOCASE)"
        )

        # The transaction ledger. Stores IMMUTABLE FACTS ONLY — nothing that
        # depends on a live market price (such values would freeze stale the
        # moment they were stored). Ownership is TRANSITIVE: the row belongs
        # to the user who owns its portfolio, so itself carries no user_id
        # column. Each column's type choice:
        #
        #   id               SQLite convention: INTEGER PRIMARY KEY is an
        #                    alias for the hidden rowid, so it auto-numbers
        #                    itself (1, 2, 3, ...) with no extra keyword.
        #   ticker           TEXT — same canonical UPPERCASE form everywhere.
        #   transaction_date SQLite has no DATE type. We store ISO text
        #                    ("2026-08-31"), which sorts lexicographically —
        #                    and for ISO dates that IS chronological order.
        #   price / qty      REAL (floating point). REAL for qty too, so
        #                    fractional shares and crypto amounts work.
        #   fee              Optional commission for the whole trade in its
        #                    native currency. NULL means not recorded.
        #   currency         The security's TRADING currency ("USD", "CAD"),
        #                    auto-filled by the route layer from yfinance.
        #   fx_rate          The USD→CAD conversion rate ON THE
        #                    TRANSACTION'S DATE (the USDCAD=X close that
        #                    day), auto-derived by the route layer from
        #                    yfinance — a historical FACT, stored once
        #                    and never recomputed. CAD rows store 1.0;
        #                    NULL means "rate unknown" (pre-feature rows,
        #                    or Yahoo couldn't answer) and display falls
        #                    back to the live rate. Nullable on purpose:
        #                    a missing fact must not block a real one.
        #   transaction_type The CHECK constraint is a second line of
        #                    defence behind route validation: the database
        #                    itself refuses anything that isn't BUY or SELL.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS transactions (
                id               INTEGER PRIMARY KEY,
                ticker           TEXT NOT NULL,
                transaction_date TEXT NOT NULL,
                price            REAL NOT NULL,
                qty              REAL NOT NULL,
                fee              REAL,
                currency         TEXT NOT NULL,
                fx_rate          REAL,
                transaction_type TEXT NOT NULL CHECK (transaction_type IN ('BUY', 'SELL')),
                portfolio_id INTEGER NOT NULL REFERENCES portfolios(id)
            )
            """
        )

        # Migration for databases created BEFORE fx_rate existed (the
        # feature shipped after the first ledger did). CREATE TABLE IF
        # NOT EXISTS won't add a column to an existing table, so we ask
        # the table what it has (PRAGMA table_info) and ALTER only when
        # the column is missing — which makes this idempotent, like
        # every other part of init(). New databases already have the
        # column and skip the ALTER entirely.
        columns = {
            row[1]  # PRAGMA table_info rows: (cid, name, type, notnull, dflt_value, pk)
            for row in conn.execute(
                "PRAGMA table_info(transactions)"
            ).fetchall()
        }
        if "fx_rate" not in columns:
            conn.execute(
                "ALTER TABLE transactions ADD COLUMN fx_rate REAL"
            )
        if "fee" not in columns:
            conn.execute("ALTER TABLE transactions ADD COLUMN fee REAL")
        if "portfolio_id" not in columns:
            # SQLite cannot add a NOT NULL foreign key to a populated table.
            # Rebuild it in this transaction so a failed copy keeps the old ledger.
            conn.execute("""CREATE TABLE transactions_scoped (
                id INTEGER PRIMARY KEY, ticker TEXT NOT NULL,
                transaction_date TEXT NOT NULL, price REAL NOT NULL,
                qty REAL NOT NULL, fee REAL, currency TEXT NOT NULL,
                fx_rate REAL, transaction_type TEXT NOT NULL
                    CHECK (transaction_type IN ('BUY', 'SELL')),
                portfolio_id INTEGER NOT NULL REFERENCES portfolios(id))""")
            main_row = conn.execute(
                "SELECT id FROM portfolios WHERE name = 'Main'").fetchone()
            if main_row is None:
                # A pre-#23 install had NO portfolios table: create the Main
                # ledger this rebuild copies rows into. No user exists yet,
                # so it starts unclaimed (user_id NULL) and the setup
                # route's claim hands it to the first account.
                main_id = conn.execute(
                    "INSERT INTO portfolios (name, sort_order, user_id)"
                    " VALUES ('Main', 0, NULL)").lastrowid
            else:
                main_id = main_row[0]
            conn.execute("""INSERT INTO transactions_scoped
                (id, ticker, transaction_date, price, qty, fee, currency,
                 fx_rate, transaction_type, portfolio_id)
                SELECT id, ticker, transaction_date, price, qty, fee, currency,
                       fx_rate, transaction_type, ? FROM transactions""", (main_id,))
            conn.execute("DROP TABLE transactions")
            conn.execute("ALTER TABLE transactions_scoped RENAME TO transactions")
        conn.execute("CREATE INDEX IF NOT EXISTS tx_portfolio_date ON transactions(portfolio_id, transaction_date DESC, id DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS tx_portfolio_ticker ON transactions(portfolio_id, ticker)")

        # Backfill what migration CAN know: a CAD row needs no conversion
        # (the rate is exactly 1.0 — a true fact, not a guess). USD rows
        # from before the feature keep NULL: we genuinely don't know what
        # the rate was on their dates, and inventing one now would bake a
        # lie into the facts table. Display falls back to the live rate
        # for them; editing a row backfills its real date-based fact.
        conn.execute(
            "UPDATE transactions SET fx_rate = 1.0"
            " WHERE currency = 'CAD' AND fx_rate IS NULL"
        )

        # Scoped read-only credentials for the Android home-screen widgets
        # (#51 portfolio widget, #59 watchlist widget). ONE row per widget
        # the user connected: the token itself is never stored — only its
        # SHA-256 hash — so a copy of this database cannot be replayed as a
        # widget credential. The row names the owner (who may manage/revoke
        # it) and a `scope`: 'portfolio' rows name ONE portfolio to read (the
        # portfolio widget); 'watchlist' rows have portfolio_id NULL and read
        # the owner's own watchlist. created_at / last_used_at are ISO-8601
        # UTC strings (SQLite has no timestamp type), display-only facts.
        _widget_tokens_schema = """
            CREATE TABLE {name} (
                id           INTEGER PRIMARY KEY,
                user_id      INTEGER NOT NULL REFERENCES users(id),
                portfolio_id INTEGER REFERENCES portfolios(id),
                scope        TEXT NOT NULL DEFAULT 'portfolio',
                token_hash   TEXT NOT NULL UNIQUE,
                created_at   TEXT NOT NULL,
                last_used_at TEXT,
                CONSTRAINT check_scope_pid CHECK (
                    (scope = 'watchlist' AND portfolio_id IS NULL)
                    OR (scope = 'portfolio' AND portfolio_id IS NOT NULL))
            )
            """
        conn.execute(_widget_tokens_schema.format(
            name="IF NOT EXISTS widget_tokens"))
        _widget_token_rows = conn.execute(
            "PRAGMA table_info(widget_tokens)").fetchall()
        widget_token_columns = {row[1] for row in _widget_token_rows}
        _portfolio_id_row = next(
            (row for row in _widget_token_rows if row[1] == "portfolio_id"),
            None)
        _sql_row = conn.execute(
            "SELECT sql FROM sqlite_master"
            " WHERE type = 'table' AND name = 'widget_tokens'").fetchone()
        _table_sql_upper = ((_sql_row[0] or "") if _sql_row else "").upper()
        _needs_rebuild = (
            "scope" not in widget_token_columns
            or (_portfolio_id_row is not None and _portfolio_id_row[3])
            or "CHECK" not in _table_sql_upper
        )
        if _needs_rebuild:
            # Rebuild (pre-scope, NOT NULL pid, or missing scope CHECK).
            # Keep only rows a live user can own: watchlist rows name no
            # portfolio; portfolio rows must name that user's portfolio.
            # A leftover shadow from an interrupted run is dropped first.
            conn.execute("DROP TABLE IF EXISTS widget_tokens_scoped")
            conn.execute(_widget_tokens_schema.format(
                name="widget_tokens_scoped"))
            _has_scope = "scope" in widget_token_columns
            _scope_expr = "scope" if _has_scope else "'portfolio'"
            _valid_owner = (
                "EXISTS (SELECT 1 FROM users"
                " WHERE users.id = widget_tokens.user_id)")
            _valid_portfolio = (
                "EXISTS (SELECT 1 FROM portfolios p"
                " WHERE p.id = widget_tokens.portfolio_id"
                " AND p.user_id = widget_tokens.user_id)")
            if _has_scope:
                _keep = (
                    _valid_owner
                    + " AND ((scope = 'watchlist' AND portfolio_id IS NULL)"
                    + " OR (scope = 'portfolio' AND portfolio_id IS NOT NULL"
                    + f" AND {_valid_portfolio}))")
            else:
                _keep = (
                    _valid_owner
                    + " AND portfolio_id IS NOT NULL"
                    + f" AND {_valid_portfolio}")
            _before = conn.execute(
                "SELECT COUNT(*) FROM widget_tokens").fetchone()[0]
            conn.execute(
                "INSERT INTO widget_tokens_scoped"
                " (id, user_id, portfolio_id, scope, token_hash, created_at,"
                f" last_used_at) SELECT id, user_id, portfolio_id,"
                f" {_scope_expr}, token_hash, created_at, last_used_at"
                f" FROM widget_tokens WHERE {_keep}"
            )
            _after = conn.execute(
                "SELECT COUNT(*) FROM widget_tokens_scoped").fetchone()[0]
            conn.execute("DROP TABLE widget_tokens")
            conn.execute(
                "ALTER TABLE widget_tokens_scoped RENAME TO widget_tokens")
            if _before - _after > 0:
                logger.warning(
                    "event=widget_tokens_migration_dropped dropped=%d"
                    " kept=%d", _before - _after, _after)

        # Install-wide manual classification overrides (#62). When Yahoo has
        # no breakdown for a fund (country/region) or a concept does not apply
        # (crypto's sector), a signed-in person can enter the weights by hand.
        # This is OBJECTIVE REFERENCE DATA about a security — the same global
        # category as the market overview, search, and stock detail — so it is
        # deliberately OWNERLESS: there is no user_id, and every account shares
        # the same rows. (The "every row belongs to one account" rule covers
        # user data, not security metadata; this exception is recorded in
        # project-brief.md.) `weights` is a JSON object of label→fraction
        # (stored normalized to sum 1); `as_of` is an optional display-only ISO
        # date the user typed so stale data is visible.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS classification_overrides (
                symbol     TEXT NOT NULL,
                dimension  TEXT NOT NULL
                    CHECK (dimension IN ('country','sector','asset')),
                weights    TEXT NOT NULL,
                as_of      TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (symbol, dimension)
            )
            """
        )

        # Best-effort persisted market metadata (#134): slow-changing
        # Yahoo facts (names, base profiles, fund mixes) survive a restart.
        # `kind` names the fact, `value_json` is its JSON encoding, and
        # `updated_at` is epoch seconds so TTL checks are plain subtraction.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS market_metadata (
                kind       TEXT NOT NULL,
                symbol     TEXT NOT NULL,
                value_json TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (kind, symbol)
            )
            """
        )

        # Both settings are prepared INSIDE this migration transaction: a
        # user id must never be reused after its row is deleted, and the
        # session secret cutover must happen exactly once.
        _ensure_user_id_high_water(conn)
        _ensure_session_secret(conn)


def _setting_int(conn, key, default=0):
    """Read one app_settings integer, tolerating a missing/garbled value."""
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = ?", (key,)
    ).fetchone()
    if row is None:
        return default
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return default


def _ensure_user_id_high_water(conn):
    """Initialize or raise the user-id high-water mark; never lower it."""
    stored = _setting_int(conn, "user_id_high_water")
    max_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM users").fetchone()[0]
    value = max(stored, int(max_id))
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES ('user_id_high_water', ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(value),),
    )


def _ensure_session_secret(conn):
    """Create a secret on a fresh install or rotate a legacy one ONCE.

    The sentinel row is the durable proof that the cutover already ran:
    without it an old install's persisted secret is replaced (old cookies
    must log in again); with it, restarts keep the same secret. A missing
    secret is bootstrapped even when the sentinel exists.
    """
    sentinel = conn.execute(
        "SELECT 1 FROM app_settings"
        " WHERE key = 'security_session_cutover_v1'"
    ).fetchone()
    secret = conn.execute(
        "SELECT value FROM app_settings WHERE key = 'secret_key'"
    ).fetchone()
    if sentinel is None:
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES ('secret_key', ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (secrets.token_hex(32),),
        )
        conn.execute(
            "INSERT INTO app_settings (key, value)"
            " VALUES ('security_session_cutover_v1', '1')"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
    elif secret is None:
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES ('secret_key', ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (secrets.token_hex(32),),
        )


def rotate_session_secret():
    """Replace the signing key for a stopped-service recovery."""
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES ('secret_key', ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (secrets.token_hex(32),),
        )
        conn.execute(
            "INSERT INTO app_settings (key, value)"
            " VALUES ('security_session_cutover_v1', '1')"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )


# ---------------------------------------------------------------------------
# SERVER SETTINGS — one key/value row today: the session secret. Settings
# live HERE (not Flask config) because they must survive container restarts
# exactly like the ledger, and the route layer reads them at boot.
# ---------------------------------------------------------------------------

def get_setting(key, *, timeout=5.0):
    """Return one setting's value, or None when it was never stored."""
    with _connection(timeout=timeout) as conn:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = ?", (key,)
        ).fetchone()
    return row[0] if row else None


def set_setting(key, value, *, timeout=5.0):
    """Insert or replace one setting. REPLACE also updates the rowid,
    which is fine — settings have no meaningful order."""
    with _connection(timeout=timeout) as conn:
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


# ---------------------------------------------------------------------------
# CLASSIFICATION OVERRIDES (#62) — install-wide, ownerless manual weights.
# json is a storage detail: callers pass/receive plain dicts. Weights are
# already normalized to fractions by the route layer before they reach here;
# this layer only stores and retrieves.
# ---------------------------------------------------------------------------

def get_classification_override(symbol, dimension):
    """One override's {weights, as_of, updated_at}, or None."""
    with _connection() as conn:
        row = conn.execute(
            "SELECT weights, as_of, updated_at FROM classification_overrides"
            " WHERE symbol = ? AND dimension = ?",
            (symbol, dimension)).fetchone()
    if not row:
        return None
    return {"weights": json.loads(row[0]), "as_of": row[1],
            "updated_at": row[2]}


def get_classification_overrides(dimension=None, symbol=None):
    """Every override matching the optional filters, as a list of dicts."""
    query = ("SELECT symbol, dimension, weights, as_of, updated_at"
             " FROM classification_overrides")
    clauses, params = [], []
    if dimension is not None:
        clauses.append("dimension = ?")
        params.append(dimension)
    if symbol is not None:
        clauses.append("symbol = ?")
        params.append(symbol)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY symbol, dimension"
    with _connection() as conn:
        rows = conn.execute(query, tuple(params)).fetchall()
    return [
        {"symbol": r[0], "dimension": r[1], "weights": json.loads(r[2]),
         "as_of": r[3], "updated_at": r[4]}
        for r in rows
    ]


def set_classification_override(symbol, dimension, weights, as_of=None):
    """Insert or replace one override, stamping updated_at with now (UTC)."""
    updated_at = _utc_now_iso()
    with _connection() as conn:
        conn.execute(
            "INSERT INTO classification_overrides"
            " (symbol, dimension, weights, as_of, updated_at)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(symbol, dimension) DO UPDATE SET"
            " weights = excluded.weights, as_of = excluded.as_of,"
            " updated_at = excluded.updated_at",
            (symbol, dimension, json.dumps(weights), as_of, updated_at),
        )


def delete_classification_override(symbol, dimension):
    """Delete one override. True when a row was removed."""
    with _connection() as conn:
        cursor = conn.execute(
            "DELETE FROM classification_overrides"
            " WHERE symbol = ? AND dimension = ?",
            (symbol, dimension))
    return cursor.rowcount > 0


def delete_classification_overrides(symbol):
    """Delete every override for one symbol. Returns the count removed."""
    with _connection() as conn:
        cursor = conn.execute(
            "DELETE FROM classification_overrides WHERE symbol = ?",
            (symbol,))
    return cursor.rowcount


def _utc_now_iso():
    """The current UTC time as an ISO-8601 string (SQLite has no type)."""
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# MARKET METADATA (#134) — best-effort disk persistence for slow-changing
# market facts. These helpers NEVER raise: a locked/missing/corrupt DB
# must not break a market request that would otherwise succeed from Yahoo.
# ---------------------------------------------------------------------------

def get_market_metadata(kind, symbol, max_age_seconds):
    """Return the parsed JSON value for (kind, symbol) if fresh, else None.

    Fresh means the row exists and `time.time() - updated_at <=
    max_age_seconds`. Any sqlite3/JSON/OS error is logged and yields None.
    """
    try:
        with _connection() as conn:
            row = conn.execute(
                "SELECT value_json, updated_at FROM market_metadata"
                " WHERE kind = ? AND symbol = ?",
                (kind, symbol),
            ).fetchone()
        if row is None:
            return None
        if time.time() - float(row[1]) > max_age_seconds:
            return None
        return json.loads(row[0])
    except Exception:
        logger.warning(
            "market_metadata_get_failed kind=%s symbol=%s", kind, symbol,
            exc_info=True)
        return None


def set_market_metadata(kind, symbol, value):
    """Persist `value` as JSON for (kind, symbol). True on success.

    Any sqlite3/JSON/OS error is logged and yields False (never raises).
    """
    try:
        payload = json.dumps(value)
        with _connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO market_metadata"
                " (kind, symbol, value_json, updated_at)"
                " VALUES (?, ?, ?, ?)",
                (kind, symbol, payload, time.time()),
            )
        return True
    except Exception:
        logger.warning(
            "market_metadata_set_failed kind=%s symbol=%s", kind, symbol,
            exc_info=True)
        return False


def clear_market_metadata():
    """Delete every market_metadata row (best-effort). True on success."""
    try:
        with _connection() as conn:
            conn.execute("DELETE FROM market_metadata")
        return True
    except Exception:
        logger.warning("market_metadata_clear_failed", exc_info=True)
        return False


# Human-readable labels for Yahoo's quote_type values. Unknown values pass
# through unchanged so the search UI can still display them.
_QUOTE_TYPE_LABELS = {
    "EQUITY": "Equity",
    "ETF": "ETF",
    "INDEX": "Index",
    "CRYPTOCURRENCY": "Cryptocurrency",
    "MUTUALFUND": "Mutual Fund",
    "CURRENCY": "Currency",
    "FUTURE": "Futures",
}


def get_known_tickers(user_id, limit=200, metadata_max_age_seconds=7 * 24 * 3600):
    """Return distinct tickers from a user's watchlist and portfolios'
    transactions, enriched with fresh cached names/types from market_metadata.
    Strictly scoped to `user_id`.
    """
    if not user_id or limit <= 0:
        return []
    cutoff = time.time() - metadata_max_age_seconds
    with _connection() as conn:
        rows = conn.execute(
            """
            WITH user_symbols AS (
                SELECT symbol FROM watchlist WHERE user_id = ?
                UNION
                SELECT t.ticker AS symbol
                FROM transactions t
                JOIN portfolios p ON p.id = t.portfolio_id
                WHERE p.user_id = ?
            )
            SELECT u.symbol,
                   CASE WHEN n.updated_at >= ? THEN n.value_json ELSE NULL END AS name_json,
                   CASE WHEN pr.updated_at >= ? THEN pr.value_json ELSE NULL END AS profile_json
            FROM user_symbols u
            LEFT JOIN market_metadata n
                ON n.kind = 'name' AND n.symbol = u.symbol
            LEFT JOIN market_metadata pr
                ON pr.kind IN ('profile', 'base_profile')
                AND pr.symbol = u.symbol
                AND pr.kind = (
                    SELECT p2.kind FROM market_metadata p2
                    WHERE p2.symbol = u.symbol
                      AND p2.kind IN ('profile', 'base_profile')
                    ORDER BY CASE WHEN p2.updated_at >= ? THEN 0 ELSE 1 END,
                             CASE p2.kind WHEN 'base_profile' THEN 0 ELSE 1 END
                    LIMIT 1
                )
            ORDER BY u.symbol ASC
            LIMIT ?
            """,
            (user_id, user_id, cutoff, cutoff, cutoff, int(limit)),
        ).fetchall()
    results = []
    for symbol, name_json, profile_json in rows:
        name = None
        if name_json:
            try:
                parsed = json.loads(name_json)
                if isinstance(parsed, str) and parsed.strip():
                    name = parsed.strip()
            except Exception:
                pass
        sec_type = None
        if profile_json:
            try:
                profile = json.loads(profile_json)
                raw_type = profile.get("quote_type") if isinstance(profile, dict) else None
                if isinstance(raw_type, str) and raw_type.strip():
                    sec_type = _QUOTE_TYPE_LABELS.get(raw_type.strip().upper(), raw_type.strip())
            except Exception:
                pass
        results.append({
            "symbol": symbol,
            "name": name,
            "exchange": None,
            "type": sec_type,
        })
    return results


# ---------------------------------------------------------------------------
# USERS — the auth spine. Hashing is ROUTE policy (werkzeug lives there);
# these functions store and look up the finished hash. get_user deliberately
# includes password_hash (the login path needs it), while get_users() — the
# People-list reply — omits it: hashes must never leave the server.
# ---------------------------------------------------------------------------
def get_users():
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(
            "SELECT id, username FROM users ORDER BY id")]


def get_user(user_id):
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id, username, password_hash, password_version, role"
            " FROM users WHERE id = ?",
            (user_id,)).fetchone()
    return dict(row) if row else None


def get_user_by_username(username):
    """Exact-string username lookup — NOCASE comes from the column's
    declared COLLATE, so the caller may pass any casing; what it may NOT
    pass is an untrimmed name (that's route policy, and the CHECK agrees)."""
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id, username, password_hash, password_version, role"
            " FROM users WHERE username = ?", (username,)).fetchone()
    return dict(row) if row else None


def count_users():
    with _connection() as conn:
        return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def owner_exists():
    with _connection() as conn:
        return conn.execute(
            "SELECT 1 FROM users WHERE role = 'owner' LIMIT 1"
        ).fetchone() is not None


def _signup_enabled(conn):
    """Owner present AND the stored switch is exactly the string 'true'."""
    owner = conn.execute(
        "SELECT 1 FROM users WHERE role = 'owner' LIMIT 1").fetchone()
    if owner is None:
        return False
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = 'allow_signup'"
    ).fetchone()
    return row is not None and row[0] == "true"


def signup_enabled():
    with _connection() as conn:
        return _signup_enabled(conn)


def _next_user_id(conn):
    """Reserve the next user id from a durable high-water mark.

    SQLite reuses a deleted highest rowid; an auth cookie for that old id
    must never become valid for a new person, so ids only ever increase.
    The mark lives in app_settings and is written in the SAME transaction
    as the user insert.
    """
    next_id = max(
        _setting_int(conn, "user_id_high_water"),
        int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM users").fetchone()[0]),
    ) + 1
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES ('user_id_high_water', ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(next_id),),
    )
    return next_id


def _claim_unowned(conn, user_id):
    """Adopt owner-less legacy rows and guarantee one portfolio.

    Runs inside a caller's write transaction. Ledger ids and foreign keys
    never change: only the portfolio/watchlist owner columns are stamped.
    """
    conn.execute(
        "UPDATE portfolios SET user_id = ? WHERE user_id IS NULL", (user_id,))
    conn.execute(
        "UPDATE watchlist SET user_id = ? WHERE user_id IS NULL", (user_id,))
    owned = conn.execute(
        "SELECT 1 FROM portfolios WHERE user_id = ? LIMIT 1",
        (user_id,)).fetchone()
    if owned is None:
        conn.execute(
            "INSERT INTO portfolios (name, sort_order, user_id)"
            " VALUES ('Main', 0, ?)", (user_id,))


def create_user(username, password_hash, seed_main=True):
    """Insert one REGULAR account (and, by default, its Main portfolio).

    Every insert path shares `_next_user_id`, so a deleted id is never
    handed out again. The role is set explicitly here — setup uses
    create_first_user for the one owner.
    """
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        user_id = _next_user_id(conn)
        conn.execute(
            "INSERT INTO users (id, username, password_hash, role)"
            " VALUES (?, ?, ?, 'user')",
            (user_id, username, password_hash),
        )
        if seed_main:
            conn.execute(
                "INSERT INTO portfolios (name, sort_order, user_id)"
                " VALUES ('Main', 0, ?)", (user_id,)
            )
        return user_id


def create_first_user(username, password_hash):
    """Create the single owner and claim a legacy install, atomically.

    Returns (id, password_version), or None when another setup already
    won the race. The empty-users check and the insert share one
    BEGIN IMMEDIATE transaction; any failure rolls the whole setup back.
    """
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None:
            return None
        user_id = _next_user_id(conn)
        conn.execute(
            "INSERT INTO users (id, username, password_hash, role)"
            " VALUES (?, ?, ?, 'owner')",
            (user_id, username, password_hash),
        )
        _claim_unowned(conn, user_id)
        password_version = conn.execute(
            "SELECT password_version FROM users WHERE id = ?", (user_id,)
        ).fetchone()[0]
        return user_id, password_version


def create_signup_user_if_allowed(username, password_hash):
    """Self-serve regular account while the OWNER has sign-up on.

    The owner check, the setting check, and the insert are one write
    transaction, so a concurrent toggle-off cannot slip a new account in.
    Returns (id, password_version), or None when sign-up is disabled.
    Duplicate usernames still raise IntegrityError, exactly as before.
    """
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not _signup_enabled(conn):
            return None
        user_id = _next_user_id(conn)
        conn.execute(
            "INSERT INTO users (id, username, password_hash, role)"
            " VALUES (?, ?, ?, 'user')",
            (user_id, username, password_hash),
        )
        conn.execute(
            "INSERT INTO portfolios (name, sort_order, user_id)"
            " VALUES ('Main', 0, ?)", (user_id,))
        password_version = conn.execute(
            "SELECT password_version FROM users WHERE id = ?", (user_id,)
        ).fetchone()[0]
        return user_id, password_version


def assign_owner(username):
    """Local recovery: make one existing account the owner.

    Refuses when an owner already exists — there is no transfer. Never
    creates an account and never enables open sign-up.

    Returns "assigned", "owner-exists", or "missing".
    """
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM users WHERE role = 'owner' LIMIT 1"
        ).fetchone() is not None:
            return "owner-exists"
        row = conn.execute(
            "SELECT id FROM users WHERE username = ?", ((username or "").strip(),)
        ).fetchone()
        if row is None:
            return "missing"
        conn.execute("UPDATE users SET role = 'owner' WHERE id = ?", (row[0],))
        return "assigned"


def set_password_and_bump(user_id, password_hash, expected_version=None):
    """Store a new hash and invalidate older sessions in ONE write.

    With `expected_version` this is a compare-and-swap for the web path:
    "stale" means another change won first. Without it (the terminal
    reset) the update still refuses an account that vanished:
    "ok", "stale", or "missing".
    """
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if expected_version is None:
            cursor = conn.execute(
                "UPDATE users SET password_hash = ?,"
                " password_version = password_version + 1 WHERE id = ?",
                (password_hash, user_id),
            )
        else:
            cursor = conn.execute(
                "UPDATE users SET password_hash = ?,"
                " password_version = password_version + 1"
                " WHERE id = ? AND password_version = ?",
                (password_hash, user_id, expected_version),
            )
        if cursor.rowcount > 0:
            conn.execute(
                "DELETE FROM widget_tokens WHERE user_id = ?", (user_id,))
            return "ok"
        exists = conn.execute(
            "SELECT 1 FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        return "stale" if exists is not None else "missing"


def delete_user(user_id, confirmation):
    """Delete one account and EVERYTHING it owns, in one transaction:
    its portfolios, those portfolios' transactions, and its watchlist
    rows. Same outcome vocabulary as delete_portfolio:

        "missing"   no such user id
        "mismatch"  typed username != stored username (exact match)
        "owner"     the single owner cannot be deleted
        "last"      refusing to delete the only account (it's the one
                    thing keeping the server reachable at all)
        "deleted"   done

    Deleting the account you're signed in as is the ROUTE layer's rule
    (it knows the session); this layer refuses the OWNER and the LAST user.
    The owner check happens inside the same transaction as the cascade.
    """
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT username, role FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if row is None:
            return "missing"
        if row[1] == "owner":
            return "owner"
        if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1:
            return "last"
        if confirmation != row[0]:
            return "mismatch"
        conn.execute("""DELETE FROM transactions WHERE portfolio_id IN
            (SELECT id FROM portfolios WHERE user_id = ?)""", (user_id,))
        conn.execute("DELETE FROM widget_tokens WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM portfolios WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM watchlist WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        return "deleted"


def claim_unowned_data(user_id):
    """Adopt every owner-less portfolio/watchlist row into one account.

    Only the SETUP route calls this, exactly once, while the users table
    is empty: legacy rows carry user_id NULL from the migration, and this
    UPDATE is what turns 'nobody owns it' into 'the first account does'.
    If the claim finds no portfolio at all (a fresh install), it seeds
    the account's Main — create_user's usual guarantee.
    """
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _claim_unowned(conn, user_id)


def get_portfolios(user_id):
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(
            "SELECT id, name, sort_order FROM portfolios"
            " WHERE user_id = ? ORDER BY sort_order, id", (user_id,))]


def get_portfolio(portfolio_id, user_id):
    """One portfolio, but only when ITS OWNER signs: an id owned by
    somebody else is indistinguishable from a made-up id (None). The
    reply keeps the pre-#26 reply shape (id, name, sort_order) — the
    owner check rides in the WHERE clause, not in the payload."""
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id, name, sort_order FROM portfolios"
            " WHERE id = ? AND user_id = ?",
            (portfolio_id, user_id)).fetchone()
    return dict(row) if row else None


def default_portfolio_id(user_id):
    """The user's first ordered portfolio — the fallback for API requests
    that omit portfolio_id. Returns None when the user owns nothing (the
    route answers 409 rather than guessing another person's ledger)."""
    with _connection() as conn:
        row = conn.execute(
            "SELECT id FROM portfolios WHERE user_id = ?"
            " ORDER BY sort_order, id LIMIT 1", (user_id,)
        ).fetchone()
    return row[0] if row else None


def create_portfolio(name, user_id):
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if any(row[0].casefold() == name.casefold() for row in
               conn.execute("SELECT name FROM portfolios WHERE user_id = ?",
                            (user_id,))):
            raise sqlite3.IntegrityError("portfolio name already exists")
        cursor = conn.execute(
            "INSERT INTO portfolios (name, sort_order, user_id)"
            " VALUES (?, (SELECT COALESCE(MAX(sort_order), -1) + 1"
            " FROM portfolios WHERE user_id = ?), ?)",
            (name, user_id, user_id))
        return cursor.lastrowid


def rename_portfolio(portfolio_id, user_id, name):
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if any(row[0] != portfolio_id and row[1].casefold() == name.casefold()
               for row in conn.execute(
                   "SELECT id, name FROM portfolios"
                   " WHERE id != ? AND user_id = ?",
                   (portfolio_id, user_id))):
            raise sqlite3.IntegrityError("portfolio name already exists")
        return conn.execute(
            "UPDATE portfolios SET name = ? WHERE id = ? AND user_id = ?",
            (name, portfolio_id, user_id)).rowcount > 0


def move_portfolio(portfolio_id, user_id, direction):
    """Swap adjacent display positions in one write transaction."""
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        ids = [row[0] for row in conn.execute(
            "SELECT id FROM portfolios WHERE user_id = ?"
            " ORDER BY sort_order, id", (user_id,))]
        if portfolio_id not in ids:
            return None
        index = ids.index(portfolio_id)
        neighbor = index + (-1 if direction == "up" else 1)
        if not 0 <= neighbor < len(ids):
            return False
        ids[index], ids[neighbor] = ids[neighbor], ids[index]
        conn.executemany(
            "UPDATE portfolios SET sort_order = ? WHERE id = ? AND user_id = ?",
            [(order, pid, user_id) for order, pid in enumerate(ids)])
        return True


def delete_portfolio(portfolio_id, user_id, confirmation):
    """Return deleted, missing, last, or mismatch; never leave orphan trades."""
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT name FROM portfolios WHERE id = ? AND user_id = ?",
                           (portfolio_id, user_id)).fetchone()
        if row is None:
            return "missing"
        if conn.execute("SELECT COUNT(*) FROM portfolios WHERE user_id = ?",
                        (user_id,)).fetchone()[0] == 1:
            return "last"
        if confirmation != row[0]:
            return "mismatch"
        conn.execute("DELETE FROM transactions WHERE portfolio_id = ?", (portfolio_id,))
        # A token can only read its portfolio; the portfolio is going away,
        # so the credential goes with it (latest refresh answers 401).
        conn.execute("DELETE FROM widget_tokens WHERE portfolio_id = ?",
                     (portfolio_id,))
        conn.execute("DELETE FROM portfolios WHERE id = ? AND user_id = ?",
                     (portfolio_id, user_id))
        ids = [r[0] for r in conn.execute("SELECT id FROM portfolios WHERE user_id = ? ORDER BY sort_order, id",
                                          (user_id,))]
        conn.executemany("UPDATE portfolios SET sort_order = ? WHERE id = ? AND user_id = ?",
                         [(order, pid, user_id) for order, pid in enumerate(ids)])
        return "deleted"


def get_symbols(user_id):
    """Return the user's watchlist as a list of symbol strings, in
    insertion order.

    Every SQLite table has a hidden `rowid` that counts up as rows are
    inserted, so ORDER BY rowid = "oldest watchlist entry first" — a stable,
    meaningful order without storing an extra timestamp column.
    """
    with _connection() as conn:
        rows = conn.execute(
            "SELECT symbol FROM watchlist WHERE user_id = ? ORDER BY rowid",
            (user_id,),
        ).fetchall()
    # fetchall() returns a list of one-value tuples: [("AAPL",), ("MSFT",)].
    # Unpack each tuple to get the plain string out.
    return [row[0] for row in rows]


def add_symbol(symbol, user_id):
    """Insert a symbol into the user's watchlist. Raises
    sqlite3.IntegrityError if it already exists (PRIMARY KEY violation;
    the (user_id, symbol) pair is the identity, so two users may watch
    the same ticker) — the route layer turns that into a 409."""
    with _connection() as conn:
        # The ? placeholder passes the value SEPARATELY from the SQL text,
        # so the database engine treats it as data only. Building SQL by
        # string formatting would let a crafted symbol execute extra SQL —
        # the classic "SQL injection" hole. Always parameterize.
        conn.execute(
            "INSERT INTO watchlist (user_id, symbol) VALUES (?, ?)",
            (user_id, symbol),
        )


def is_watched(symbol, user_id):
    """Membership check FOR ONE USER: is this exact symbol on their
    watchlist?

    Deliberately an EXACT match (no strip/upper here) — normalizing is the
    route layer's job (it does it for add/remove too), and a silent
    normalization here would let a sloppy caller keep passing unnormalized
    symbols that only *happen* to work for uppercase input. The stock page
    route calls this at render time to stamp the watch button's initial
    state, so the page knows it's watched before any JavaScript runs.
    """
    with _connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM watchlist WHERE symbol = ? AND user_id = ?"
            " LIMIT 1", (symbol, user_id),
        ).fetchone()
    return row is not None


def remove_symbol(symbol, user_id):
    """Delete the user's row for one symbol. Returns True if a row was
    actually removed, False if it wasn't on THIS user's watchlist (route
    turns that into 404 — the same symbol watched by someone else is a
    different row that this statement never touches).

    cursor.rowcount reports how many rows the last statement touched.
    """
    with _connection() as conn:
        cursor = conn.execute(
            "DELETE FROM watchlist WHERE symbol = ? AND user_id = ?",
            (symbol, user_id),
        )
        return cursor.rowcount > 0


# ---------------------------------------------------------------------------
# TRANSACTION LEDGER — the facts table. add stores what happened; get
# returns those facts untouched; update corrects the user-typed facts plus
# the date-derived fx_rate (ticker/currency excluded from its SET list by
# design); delete removes a row for good. Any price-dependent value (gain,
# current value) is computed elsewhere, from live quotes — never stored.
# ---------------------------------------------------------------------------

def add_transaction(ticker, transaction_date, price, qty, currency,
                    transaction_type, fx_rate, fee=None, *, portfolio_id):
    """Insert one BUY or SELL row. Returns the new row's auto-numbered id.

    Validation has already happened in the route layer (fields checked,
    ticker proven real, currency + fx_rate fetched from Yahoo) — this
    function is the dumb, trusted writer. fx_rate arrives EXPLICITLY
    (no default): it is an immutable fact like the price itself, and a
    silent default could only ever invent one. CAD rows carry 1.0; USD
    rows carry the transaction date's USDCAD close (or None when Yahoo
    couldn't answer — the display layer's cue to fall back). If the route
    slipped a bad transaction_type past its checks, the table's CHECK
    constraint raises IntegrityError here: defence in depth means BOTH
    layers would have to fail.

    portfolio_id is REQUIRED and KEYWORD-ONLY: ownership is never
    guessed. The route layer always has it (the portfolio-resolution
    hook verified it against the signed-in user first).

    Same ? placeholder rule as add_symbol: values travel separately from
    SQL text, so even hostile input is inert data, never executable SQL.
    """
    with _connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO transactions
                (ticker, transaction_date, price, qty, currency, fx_rate,
                  transaction_type, fee, portfolio_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ticker, transaction_date, price, qty, currency, fx_rate,
              transaction_type, fee, portfolio_id),
        )
        # lastrowid: the id SQLite just assigned to THIS insert. Telling the
        # caller which row was created makes the route's 201 response more
        # useful (and makes future edit/delete routes possible).
        return cursor.lastrowid


def get_transactions(portfolio_id):
    """Return every transaction of ONE portfolio, newest first, as a list
    of plain dicts.

    Newest first because a ledger is read like a bank statement: the most
    recent event is what you check first. Two keys sort it — transaction_date
    first (the day it happened), then id (the order rows were inserted that
    day, since later ids were inserted later).

    sqlite3.Row is a row wrapper that behaves like a tuple BUT remembers its
    column names. dict(row) then turns each row into {"ticker": "AAPL", ...}
    — exactly the shape jsonify needs. Setting row_factory on the connection
    switches every fetch from that connection to Row objects.

    portfolio_id is required (no fallback): the hook that verified
    ownership always supplies it, and a silent default here could only
    ever leak the wrong person's ledger.
    """
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT id, ticker, transaction_date, price, qty, currency,
                    fx_rate, transaction_type, fee, portfolio_id
            FROM transactions
            WHERE portfolio_id = ?
            ORDER BY transaction_date DESC, id DESC
            """, (portfolio_id,)
        ).fetchall()
    return [dict(row) for row in rows]


def get_transactions_for_ticker(portfolio_id, ticker):
    """Return ONE portfolio's transactions for ONE ticker, newest first.

    The stock detail page's position card needs a single symbol; loading
    the whole ledger and filtering in Python scaled with every unrelated
    row. This uses the shipped (portfolio_id, ticker) index and keeps the
    ledger's exact ordering rule: transaction_date DESC, then id DESC, so
    same-day rows replay in insertion order once the caller reverses them.

    portfolio_id is required for the same ownership reason as
    get_transactions: the caller supplies the already-verified scope.
    """
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT id, ticker, transaction_date, price, qty, currency,
                    fx_rate, transaction_type, fee, portfolio_id
            FROM transactions INDEXED BY tx_portfolio_ticker
            WHERE portfolio_id = ? AND ticker = ?
            ORDER BY transaction_date DESC, id DESC
            """, (portfolio_id, ticker)
        ).fetchall()
    return [dict(row) for row in rows]


def get_unrated_usd_transactions(portfolio_id):
    """Return the USD rows of ONE portfolio whose stored fx_rate is NULL —
    the rows the maintenance backfill (`python app.py backfill-fx`) can
    repair. Only USD matters: CAD rows store exactly 1.0 and other
    currencies were never supported, so neither is ever "missing".

    Ordered oldest-first because the backfill re-derives each row's rate
    from its own date; order changes nothing but keeps the read natural.
    """
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT id, ticker, transaction_date
            FROM transactions
            WHERE portfolio_id = ? AND currency = 'USD' AND fx_rate IS NULL
            ORDER BY transaction_date, id
            """, (portfolio_id,)
        ).fetchall()
    return [dict(row) for row in rows]


def get_transaction(tx_id, portfolio_id):
    """Return ONE transaction as a dict, or None if that id doesn't exist
    IN THAT PORTFOLIO (an id owned by another portfolio — or another
    user — reads exactly as 'not found').

    Routes use this for the 404-before-validation check: when a PUT/DELETE
    names an id, "no transaction with that id" is the most useful error —
    far better than validating fields for a row that was never there.
    Same SELECT shape as get_transactions, narrowed to one id.
    """
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT id, ticker, transaction_date, price, qty, currency,
                    fx_rate, transaction_type, fee, portfolio_id
            FROM transactions
            WHERE id = ? AND portfolio_id = ?
            """,
            (tx_id, portfolio_id),
        ).fetchone()
    return dict(row) if row else None


def update_transaction(tx_id, transaction_date, price, qty, transaction_type,
                       fx_rate, fee=None, *, portfolio_id):
    """Correct the user-editable facts of one transaction.

    The SET list names SIX columns — date, price, qty, type, fx_rate, fee.
    Ticker and currency are deliberately ABSENT: the ticker is the row's
    identity, and currency is the yfinance fact derived from it at insert
    time. fx_rate IS yfinance-derived too, but it derives from the DATE —
    so when the user corrects the date, a stale rate would be a wrong
    fact, and fx_rate travels with the date (the one documented
    exception). Excluding ticker/currency from the SQL itself (not just
    the route) means no future caller of this function can accidentally
    rewrite either.

    Validation has already happened in the route layer (same rules as
    logging a new transaction — they share one helper). Returns True if a
    row was actually updated, False if the id doesn't exist in this
    portfolio (rowcount 0), which the route turns into a 404.
    """
    with _connection() as conn:
        cursor = conn.execute(
            """
            UPDATE transactions
            SET transaction_date = ?, price = ?, qty = ?, transaction_type = ?,
                fx_rate = ?, fee = ?
            WHERE id = ? AND portfolio_id = ?
            """,
            (transaction_date, price, qty, transaction_type, fx_rate, fee, tx_id,
             portfolio_id),
        )
        return cursor.rowcount > 0


def set_fx_rate(tx_id, fx_rate):
    """Write a transaction's conversion FACT directly.

    ONLY the maintenance backfill (`python app.py backfill-fx`) calls
    this. The normal write paths — `add_transaction` and
    `update_transaction` — still derive fx_rate from the date through
    `_derive_fx_rate`; nothing else may invent or overwrite the rate.
    The caller selected tx_id from a portfolio it already resolved, so
    there is no ownership check here.

    The `AND fx_rate IS NULL` guard enforces NULL-only at the SQL itself:
    a row that already holds a rate is never rewritten, even if another
    process rates it between the caller's read and this write. Returns
    True if a row changed, False for an unknown id or an already-rated
    row.
    """
    with _connection() as conn:
        cursor = conn.execute(
            "UPDATE transactions SET fx_rate = ?"
            " WHERE id = ? AND fx_rate IS NULL",
            (fx_rate, tx_id),
        )
        return cursor.rowcount > 0


def delete_transaction(tx_id, portfolio_id):
    """Remove one transaction permanently. Returns True if a row was
    actually deleted, False if the id doesn't exist in this portfolio
    (route turns that into a 404 — e.g. a second DELETE after the first
    one succeeded).

    Deletion is IMMEDIATE and unrecoverable: this is the immutable-facts
    table's one destructive verb, which is exactly why the UI gates it
    behind a confirm() dialog.
    """
    with _connection() as conn:
        cursor = conn.execute(
            "DELETE FROM transactions WHERE id = ? AND portfolio_id = ?",
            (tx_id, portfolio_id),
        )
        return cursor.rowcount > 0


def delete_transactions_for_ticker(ticker, portfolio_id):
    """Delete EVERY transaction of one ticker IN ONE PORTFOLIO — the
    ledger's one BULK verb, sitting next to delete_transaction's
    single-row verb. Returns the number of rows actually deleted: 0 means
    no row carried this ticker (the route turns that into a 404 — "no
    such group", which is also what an empty ledger looks like).

    The WHERE clause is an exact match on the canonical UPPERCASE ticker,
    on purpose: "AAPL" (NYSE, USD) and "AAPL.TO" (TSX, CAD) are different
    securities that must never wipe each other. Parameterized like every
    query here — the ticker travels as data, never as SQL text.
    """
    with _connection() as conn:
        cursor = conn.execute(
            "DELETE FROM transactions WHERE ticker = ? AND portfolio_id = ?",
            (ticker, portfolio_id),
        )
        return cursor.rowcount


# ---------------------------------------------------------------------------
# WIDGET TOKENS — the scoped read-only credentials the Android home-screen
# widget presents (#51). Hashing is ROUTE policy (the route layer owns
# `secrets` and `hashlib`); these functions store and look up the finished
# hash and know nothing about token generation. Every function takes the
# owner EXPLICITLY, matching the ownership spine above: a token is never
# readable or revocable by anyone but its user.
# ---------------------------------------------------------------------------

MAX_WIDGET_TOKENS_PER_USER = 20


def create_widget_token(user_id, portfolio_id, token_hash, created_at,
                        scope="portfolio", replace_token_id=None):
    """Insert one scoped credential. Returns the new row's id.

    The route has already proven the portfolio belongs to the user (for a
    'portfolio' token) or that the caller owns the watchlist (for a
    'watchlist' token, where portfolio_id is None). `token_hash` is the
    SHA-256 hex of the plaintext token, which is never stored.

    With `replace_token_id`, that owned row is deleted in the SAME
    transaction first, so a reconfigure at the cap still fits. Raises
    ValueError("replace_not_owned") for a missing/other-user row, or
    ValueError("widget_token_cap") at MAX_WIDGET_TOKENS_PER_USER rows —
    the route maps both to HTTP errors; neither writes anything.
    """
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if replace_token_id is not None:
            # The replaced row must be owned AND of the same scope: a
            # portfolio token can never be replaced by a watchlist one
            # (or vice versa).
            owned = conn.execute(
                "SELECT 1 FROM widget_tokens WHERE id = ? AND user_id = ?"
                " AND scope = ?",
                (replace_token_id, user_id, scope),
            ).fetchone()
            if owned is None:
                raise ValueError("replace_not_owned")
            conn.execute(
                "DELETE FROM widget_tokens WHERE id = ? AND user_id = ?"
                " AND scope = ?",
                (replace_token_id, user_id, scope),
            )
        count = conn.execute(
            "SELECT COUNT(*) FROM widget_tokens WHERE user_id = ?",
            (user_id,),
        ).fetchone()[0]
        if count >= MAX_WIDGET_TOKENS_PER_USER:
            raise ValueError("widget_token_cap")
        cursor = conn.execute(
            "INSERT INTO widget_tokens"
            " (user_id, portfolio_id, scope, token_hash, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (user_id, portfolio_id, scope, token_hash, created_at),
        )
        return cursor.lastrowid


def get_widget_token(token_hash):
    """Resolve one bearer token hash to its row, or None.

    The LEFT JOIN carries the portfolio's current name so a portfolio
    widget can label which portfolio it shows (a rename shows through),
    while a watchlist token (portfolio_id NULL) still resolves with
    portfolio_name None. A token whose portfolio row is gone cannot be
    returned: the portfolio-delete path removes its tokens in the same
    transaction. Returns id, user_id, portfolio_id, scope, created_at,
    last_used_at, portfolio_name.
    """
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT t.id, t.user_id, t.portfolio_id, t.scope, t.created_at,
                   t.last_used_at, p.name AS portfolio_name
            FROM widget_tokens t
            JOIN users u ON u.id = t.user_id
            LEFT JOIN portfolios p ON p.id = t.portfolio_id
                AND p.user_id = t.user_id
            WHERE t.token_hash = ?
            """,
            (token_hash,),
        ).fetchone()
    return dict(row) if row else None


def touch_widget_token(token_id, used_at):
    """Record that a token just served a request. Display-only (the
    Preferences list shows "last used"); a failure here is not the
    fetcher's business, so nothing is returned."""
    with _connection() as conn:
        conn.execute(
            "UPDATE widget_tokens SET last_used_at = ? WHERE id = ?",
            (used_at, token_id),
        )


def list_widget_tokens(user_id):
    """Every credential one user owns, oldest first, WITHOUT the hash.

    The Preferences list renders these rows; the plaintext token exists
    only in the one creation reply, so there is nothing secret to return
    here. The portfolio name comes through the LEFT JOIN so renamed
    portfolios stay honest and a watchlist token (portfolio_id NULL) shows
    a null name.
    """
    with _connection() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT t.id, t.portfolio_id, t.scope, t.created_at,
                   t.last_used_at, p.name AS portfolio_name
            FROM widget_tokens t
            LEFT JOIN portfolios p ON p.id = t.portfolio_id
                AND p.user_id = t.user_id
            WHERE t.user_id = ?
            ORDER BY t.id
            """,
            (user_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def delete_widget_token(token_id, user_id):
    """Revoke one credential. Returns True when a row was actually
    deleted, False for an unknown id OR a token owned by somebody else —
    the route turns both into the same 404, exactly like portfolio
    ownership (another person's row is indistinguishable from a made-up
    one)."""
    with _connection() as conn:
        cursor = conn.execute(
            "DELETE FROM widget_tokens WHERE id = ? AND user_id = ?",
            (token_id, user_id),
        )
        return cursor.rowcount > 0
