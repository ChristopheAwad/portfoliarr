import contextvars
import getpass
import gzip
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
# threading guards the perf-summary interval check against two concurrent
# requests both crossing the threshold.
import threading
# time gives us perf_counter(), a monotonic high-resolution clock — used
# by the request-timing hook in the LOGGING section below.
import time
import uuid
from datetime import date, timedelta, timezone
from logging.config import dictConfig

# ThreadPoolExecutor runs one callable across MANY OS threads and
# collects their results — the portfolio-history route uses it to fetch
# every ticker's Yahoo history at the same time instead of one after
# another (I/O waits overlap; CPU work wouldn't).
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from contextlib import contextmanager

# Import the Flask class (used to create the app), render_template (serves
# Jinja2 HTML templates to the browser), jsonify (converts Python
# dicts/lists into a proper JSON HTTP response, including the
# Content-Type: application/json header), request (gives access to the
# incoming HTTP request's data — we need its JSON body for the add route),
# and g (per-request scratch storage — the timing hook stashes its start
# time there).
from flask import Flask, g, has_request_context, jsonify, redirect, \
    render_template, request, session, url_for

# HTTPException is the base class of Flask/werkzeug's OWN errors (404,
# 405...). The top-level error handler below must let these pass through
# untouched — it exists to catch genuine bugs, not Flask's normal replies.
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge
# Password hashing is AUTH policy, so it lives in the route layer — db.py
# stores whatever hash string it is handed and verifies nothing.
# generate_password_hash: scrypt by default in Werkzeug 3, salted and
# self-describing ("scrypt:N:r:p:salt$hash"), so no extra dependency and
# no crypto code here.
from werkzeug.security import check_password_hash, generate_password_hash

# Import our data layers. This file is the "route layer": it decides WHICH
# symbols the page needs and HOW answers map to HTTP; market_data.py handles
# the HOW of fetching from Yahoo, db.py the HOW of persisting the watchlist
# and the transaction ledger.
from market_data import (
    get_quote, get_name, get_stats, get_financials, get_events, get_profile, get_history,
    search_tickers, resolve_ws_ticker,
    get_fx_rate, get_fx_rate_on, get_price_on, PERIOD_MAP, get_volume_leaders
)
import db
import market_data
# Pure, thread-safe metrics sink. The route layer OWNS logging; market_data
# and db only record durations into this store (see perf.py).
import perf
import telemetry


# The portfolio chart's leading trim may only wait for a holiday-sized gap.
# A CAD/USD market holiday cannot hide a price for longer than a long
# weekend; a ticker whose data starts weeks later is a data gap, not a
# holiday, and must fall back to the old "contributes 0" behavior.
LEADING_TRIM_GRACE_DAYS = 7

SLOW_REQUEST_MS = 2000
# Overall wall-clock deadline for one upstream fan-out (portfolio summary /
# watchlist quotes). Strictly below the Android widget's 15s socket timeout
# so a stalled Yahoo fetch degrades per-symbol instead of timing out the
# whole widget refresh.
_UPSTREAM_DEADLINE_SECONDS = 12.0
# One durable perf_summary block every N completed non-static requests.
PERF_SUMMARY_EVERY = 200
# The browser beacon is small by design: JSON object, <= 8 KB, <= 30 fetches.
CLIENT_PERF_MAX_BYTES = 8192
CLIENT_PERF_MAX_FETCHES = 30
CLIENT_PERF_PAGES = frozenset(
    {"dashboard", "ledger", "stock", "preferences", "other"})
LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


def _load_app_version(path=None):
    """Read the shared web/Android release version and reject drift."""
    version_path = path or Path(__file__).with_name("VERSION")
    version = version_path.read_text().strip()
    if re.fullmatch(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?", version) is None:
        raise ValueError(f"Invalid app version in {version_path}")
    return version


APP_VERSION = _load_app_version()


def _resolve_log_level(configured_level):
    """Return a safe level and preserve a rejected value for one warning."""
    if configured_level is None or not configured_level.strip():
        return "INFO", None
    normalized = configured_level.strip().upper()
    if normalized in LOG_LEVELS:
        return normalized, None
    return "INFO", configured_level


LOG_LEVEL, INVALID_LOG_LEVEL = _resolve_log_level(os.getenv("LOG_LEVEL"))
dictConfig({
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "console": {
            "format": "%(asctime)s %(levelname)s %(name)s %(message)s",
            "datefmt": "%Y-%m-%dT%H:%M:%S%z",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "console",
            "level": LOG_LEVEL,
            "stream": "ext://sys.stderr",
        },
    },
    "root": {"handlers": ["console"], "level": LOG_LEVEL},
})
# yfinance uses INFO for internal cache diagnostics. Those lines are not
# actionable application events and otherwise obscure our production logs.
logging.getLogger("yfinance").setLevel(logging.WARNING)

# One flat-position tolerance for every cost-pool replay in this file:
# fractional quantities (the importer's 6-decimal input) leave binary
# residue — 0.1 + 0.2 − 0.3 is 5.55e-17 — so "flat" is abs(qty) within
# this epsilon, never == 0. The frontend mirrors the same 1e-9 for its
# net-qty checks (static/js/ledger.js).
FLAT_QTY_TOL = 1e-9

# datetime's date/datetime classes know how to both VALIDATE and NORMALIZE
# dates: date.fromisoformat("2026-08-31") raises ValueError on garbage, and
# its .isoformat() hands back the same canonical "YYYY-MM-DD" text we store.
# datetime.strptime is the importer's counterpart: it reads the paste's
# "16 Mar 2026" format into a real datetime object, raising ValueError on
# anything that isn't one.
from datetime import date, datetime

# Create the Flask application instance named "app". This object holds the
# routes, config, and is what runs our web server.
app = Flask(__name__)

if INVALID_LOG_LEVEL is not None:
    app.logger.warning(
        "event=logging_level_invalid configured_level=%r", INVALID_LOG_LEVEL
    )

# Make sure the database schema exists before the first request arrives.
# init() is idempotent (CREATE TABLE IF NOT EXISTS), so running it at import
# time is safe on every startup.
try:
    db.init()
except Exception:
    app.logger.critical("event=database_initialization_failed", exc_info=True)
    raise
app.logger.info(
    "event=application_started log_level=%s database=initialized", LOG_LEVEL
)


# ---------------------------------------------------------------------------
# Phase 1/2/3 helpers: submit-in-context, stale scope, hashed static assets.
# These live in the route layer so they work even if market_data's own
# helpers have not landed yet; when they exist they are preferred.
# ---------------------------------------------------------------------------

_stale_scope_var = contextvars.ContextVar(
    "portfoliarr_stale_scope", default=None)


def _submit(pool, fn, *args, **kwargs):
    """Submit fn to pool with copied contextvars (fallback pool.submit)."""
    helper = getattr(market_data, "submit_in_context", None)
    if callable(helper):
        try:
            return helper(pool, fn, *args, **kwargs)
        except TypeError:
            pass
    ctx = contextvars.copy_context()
    return pool.submit(ctx.run, fn, *args, **kwargs)


def _result_before_deadline(future, deadline):
    """future.result() bounded by an absolute monotonic deadline.

    A future that already finished (e.g. a fast symbol collected after a
    slow one consumed the budget) returns its result regardless.
    """
    if future.done():
        return future.result()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FuturesTimeoutError("upstream deadline exceeded")
    return future.result(timeout=remaining)


def _fetch_live_fx():
    """Return (rate, error_type). Never raises; caller logs in main thread."""
    try:
        return get_fx_rate("USD", "CAD"), None
    except Exception as exc:  # noqa: BLE001 - degraded, not fatal
        return None, type(exc).__name__


def _log_fx_degraded(operation, request_id, error_type):
    if error_type:
        app.logger.warning(
            "event=market_fx_degraded request_id=%s operation=%s "
            "pair=USDCAD error_type=%s",
            request_id, operation, error_type,
        )


def _compute_static_hashes():
    hashes = {}
    folder = getattr(app, "static_folder", None)
    if not folder:
        return hashes
    root = Path(folder)
    if not root.is_dir():
        return hashes
    for path in sorted(root.rglob("*")):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            hashes[rel] = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    return hashes


_STATIC_HASHES = _compute_static_hashes()


@app.url_defaults
def _add_static_version(endpoint, values):
    if endpoint == "static" and "filename" in values and "v" not in values:
        version = _STATIC_HASHES.get(values["filename"])
        if version:
            values["v"] = version


@app.context_processor
def _inject_user_context():
    user = getattr(g, "user", None) if has_request_context() else None
    if user is None:
        return {"current_user_id": None, "initial_portfolios": None}
    user_id = user.get("id") if isinstance(user, dict) else getattr(user, "id", None)
    if user_id is None:
        return {"current_user_id": None, "initial_portfolios": None}
    try:
        portfolios = db.get_portfolios(user_id)
    except Exception:  # noqa: BLE001 - signed-in page must still render
        portfolios = []
    return {"current_user_id": user_id, "initial_portfolios": portfolios}


@app.before_request
def _open_stale_serving_scope():
    # Widget routes allow stale too (bounded SWR, H9): a soft-stale cached
    # quote serves immediately and refreshes in the background instead of
    # blocking past the Android widget's 15s socket timeout.
    allow_stale = True
    scope = None
    cm = None
    factory = getattr(market_data, "stale_serving_scope", None)
    if callable(factory):
        try:
            cm = factory(allow_stale=allow_stale)
            scope = cm.__enter__()
        except Exception:  # noqa: BLE001 - fall back to local scope
            cm = None
            scope = None
    if not isinstance(scope, dict):
        scope = {"allow_stale": allow_stale, "served_stale": False}
        cm = None
    scope.setdefault("allow_stale", allow_stale)
    scope.setdefault("served_stale", False)
    g._stale_scope = scope
    g._stale_cm = cm
    g._stale_token = _stale_scope_var.set(scope)


@app.teardown_request
def _close_stale_serving_scope(exc=None):
    token = getattr(g, "_stale_token", None)
    if token is not None:
        g._stale_token = None
        try:
            _stale_scope_var.reset(token)
        except Exception:  # noqa: BLE001
            pass
    cm = getattr(g, "_stale_cm", None)
    if cm is not None:
        g._stale_cm = None
        try:
            cm.__exit__(type(exc), exc, exc.__traceback__ if exc else None)
        except Exception:  # noqa: BLE001
            pass


_GZIP_MIMETYPES = frozenset({
    "text/html", "text/css", "application/javascript", "text/javascript",
    "application/json", "image/svg+xml", "text/plain",
})


def _accepts_gzip():
    header = request.headers.get("Accept-Encoding", "") or ""
    if not header:
        return False
    for part in header.split(","):
        bits = [b.strip() for b in part.split(";")]
        if not bits or bits[0].lower() != "gzip":
            continue
        for param in bits[1:]:
            if param.lower().startswith("q="):
                try:
                    if float(param[2:].strip()) <= 0:
                        return False
                except ValueError:
                    pass
        return True
    return False


def _apply_static_immutable(response):
    if request.endpoint != "static" or response.status_code != 200:
        return response
    filename = request.view_args.get("filename") if request.view_args else None
    version = request.args.get("v")
    if filename and version and _STATIC_HASHES.get(filename) == version:
        response.headers["Cache-Control"] = (
            "public, max-age=31536000, immutable")
    return response


def _apply_stale_header(response):
    scope = getattr(g, "_stale_scope", None) or _stale_scope_var.get()
    if isinstance(scope, dict) and scope.get("served_stale"):
        response.headers["X-Portfoliarr-Stale"] = "1"
    return response


def _apply_gzip(response):
    if request.method == "HEAD" or response.status_code in (204, 304, 206):
        return response
    if response.status_code < 200 or response.status_code >= 500:
        return response
    if response.headers.get("Content-Encoding"):
        return response
    # Passthrough is only disabled AFTER the compressible-type and
    # Accept-Encoding checks below (just before get_data), so fonts,
    # images and non-gzip clients keep sendfile passthrough.
    if getattr(response, "is_streamed", False):
        # Flask static files are a file wrapper, not a generator stream:
        # reading them is safe once passthrough is off. Detect that case
        # by falling through to get_data() below for direct_passthrough
        # responses; genuinely streamed generators are skipped there.
        _streamed_gen = getattr(response, "response", None)
        if _streamed_gen is not None and not hasattr(_streamed_gen, "read") \
                and not isinstance(_streamed_gen, (list, tuple)):
            # file-wrapper objects expose read/seek; generators do not
            try:
                _is_file_like = hasattr(_streamed_gen, "seek")
            except Exception:  # noqa: BLE001
                _is_file_like = False
            if not _is_file_like:
                # Could still be a wrapped iterator over a file; only
                # skip when it is a true generator/iterator without read.
                if hasattr(_streamed_gen, "__next__"):
                    return response
    if (response.mimetype or "").lower() not in _GZIP_MIMETYPES:
        return response
    if not _accepts_gzip():
        return response
    if getattr(response, "direct_passthrough", False):
        response.direct_passthrough = False
    try:
        data = response.get_data()
    except Exception:  # noqa: BLE001
        try:
            data = response.get_data(cache=True)  # newer Werkzeug
        except Exception:  # noqa: BLE001
            return response
    if not data or len(data) < 1024:
        return response
    compressed = gzip.compress(data, compresslevel=6)
    if len(compressed) >= len(data):
        return response
    etag_info = None
    try:
        etag_info = response.get_etag()
    except Exception:  # noqa: BLE001
        etag_info = None
    response.set_data(compressed)
    response.headers["Content-Encoding"] = "gzip"
    response.headers["Content-Length"] = str(len(compressed))
    try:
        response.vary.add("Accept-Encoding")
    except Exception:  # noqa: BLE001
        existing = response.headers.get("Vary", "")
        if "Accept-Encoding" not in existing:
            response.headers["Vary"] = (
                f"{existing}, Accept-Encoding" if existing else "Accept-Encoding")
    if etag_info and etag_info[0]:
        response.set_etag(f"{etag_info[0]}-gzip", etag_info[1])
    return response


def _bootstrap_session_secret():
    """Get-or-create the key that signs auth session cookies.

    The key must live across restarts (the ledger volume's job: it is
    stored in the app_settings table): if it regenerates on every boot,
    every signed-in browser's cookie is rejected and everyone must log
    in again after each PM/update. Generated exactly once with
    secrets.token_hex(32) — 256 bits, no human-chosen weakness possible.
    """
    secret = db.get_setting("secret_key")
    if secret is None:
        secret = secrets.token_hex(32)
        db.set_setting("secret_key", secret)
    return secret


app.secret_key = _bootstrap_session_secret()
# SameSite=Lax + JSON-only bodies on the mutating API routes = the CSRF
# stance for this home-LAN server (a cross-site form cannot send JSON, and
# Lax cookies don't ride cross-site navigations). 30-day sessions: the
# cookie outlives app restarts on the phone and needs a re-login about
# monthly — a deliberate trade against fat-fingering credentials again.
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)
app.config["SESSION_COOKIE_HTTPONLY"] = True
# Plain HTTP LAN: Secure must stay off or login breaks.
app.config["SESSION_COOKIE_SECURE"] = False

# The dashboard's market overview is TABBED: one category on screen at a
# time, so /api/indices fetches only that category. This is a product
# decision (which markets each tab tracks), so it lives in the route
# layer, not in the generic data module. Insertion order here IS the
# display order of tabs and instruments. The template renders tabs,
# panels, labels and links straight from this dict (one source of truth);
# INDEX_SYMBOLS below is a DERIVED flat list kept only for code that
# needs "every supported symbol" (the comparison tests).
MARKET_CATEGORIES = {
    "north-america": {
        "label": "North America",
        "instruments": [
            {"symbol": "^GSPC", "label": "S&P 500"},
            {"symbol": "^IXIC", "label": "Nasdaq"},
            {"symbol": "^GSPTSE", "label": "TSX"},
            {"symbol": "^RUT", "label": "Russell 2000"},
        ],
    },
    "europe": {
        "label": "Europe",
        "instruments": [
            {"symbol": "^STOXX", "label": "STOXX Europe 600"},
            {"symbol": "^FTSE", "label": "FTSE 100"},
            {"symbol": "^GDAXI", "label": "DAX"},
            {"symbol": "^FCHI", "label": "CAC 40"},
        ],
    },
    "asia-pacific": {
        "label": "Asia-Pacific",
        "instruments": [
            {"symbol": "^N225", "label": "Nikkei 225"},
            {"symbol": "^HSI", "label": "Hang Seng"},
            {"symbol": "000001.SS", "label": "Shanghai Composite"},
            {"symbol": "^NSEI", "label": "Nifty 50"},
            {"symbol": "^AXJO", "label": "ASX 200"},
        ],
    },
    "crypto": {
        "label": "Crypto",
        "instruments": [
            {"symbol": "BTC-USD", "label": "Bitcoin"},
            {"symbol": "ETH-USD", "label": "Ethereum"},
            {"symbol": "SOL-USD", "label": "Solana"},
            {"symbol": "XRP-USD", "label": "XRP"},
        ],
    },
    "commodities": {
        "label": "Commodities",
        "instruments": [
            {"symbol": "GC=F", "label": "Gold"},
            {"symbol": "CL=F", "label": "WTI Oil"},
            {"symbol": "HG=F", "label": "Copper"},
            {"symbol": "NG=F", "label": "Natural Gas"},
        ],
    },
    "currencies": {
        "label": "Currencies",
        "instruments": [
            {"symbol": "USDCAD=X", "label": "USD/CAD"},
            {"symbol": "EURCAD=X", "label": "EUR/CAD"},
            {"symbol": "GBPCAD=X", "label": "GBP/CAD"},
            {"symbol": "JPYCAD=X", "label": "JPY/CAD"},
        ],
    },
}

# Flat, ordered list of every configured symbol (category order preserved).
# DERIVED — never edit this by hand; add symbols in MARKET_CATEGORIES above.
INDEX_SYMBOLS = [
    inst["symbol"]
    for cat in MARKET_CATEGORIES.values()
    for inst in cat["instruments"]
]

# The category served when ?category= is missing or empty: the live-smoke
# URL /api/indices (no query) must keep returning a real payload.
DEFAULT_MARKET_CATEGORY = "north-america"

# Product decision: which allocation dimensions the donut carousel offers.
# Each key maps to a human-readable label (frontend reads, never re-derives)
# and the profile field it groups by. "ticker" is deliberately excluded —
# that view is served by the summary's holdings slice; two sources for one
# view would drift. By Industry and By Exchange were CUT from the product
# (Industry restates By Ticker with noisier labels at small-portfolio scale;
# Exchange shows raw Yahoo codes — cryptic and near-duplicates
# Currency/Country). Keys must match the frontend's ALLOCATION_VIEWS array
# (locked by test_allocation_ui.py::test_js_dimension_keys_match_backend_whitelist).
ALLOCATION_DIMENSIONS = {
    "sector":      {"label": "By Sector",      "field": "sector"},
    "country":     {"label": "By Country",     "field": "country"},
    "type":        {"label": "By Type",        "field": "quote_type"},
    "asset_class": {"label": "By Asset Class", "field": "asset_mix"},
    "cap":         {"label": "By Company Size", "field": "market_cap"},
    "currency":    {"label": "By Trading Currency", "field": None},  # from quote
}

# Dimensions a person can classify by hand (#62). The key is the carousel/API
# key; the value is the DB `classification_overrides.dimension` value. These
# are the dimensions where a fund's look-through can be missing (country) or
# not applicable (sector/asset of a non-equity instrument), so an override can
# replace the n/a/Unknown wedge. `type`, `cap`, and `currency` stay derived.
_OVERRIDE_DIM = {
    "country": "country",
    "sector": "sector",
    "asset_class": "asset",
}

# Friendly display labels for Yahoo's quoteType codes (the By Type view).
_QUOTE_TYPE_LABELS = {
    "EQUITY": "Stock",
    "ETF": "ETF",
    "MUTUALFUND": "Mutual Fund",
    "CRYPTOCURRENCY": "Crypto",
    "FUTURE": "Future",
    "CURRENCY": "Currency",
    "INDEX": "Index",
    "BOND": "Bond",
}


def _quote_type_label(quote_type):
    """A human label for a Yahoo quoteType; Unknown when absent, else raw."""
    if quote_type is None:
        return "Unknown"
    return _QUOTE_TYPE_LABELS.get(quote_type, quote_type)


# ---------------------------------------------------------------------------
# LOGGING — stable key=value events, console-only. The module configures
# stderr before Flask is constructed, so development and Gunicorn use the
# same searchable format and LOG_LEVEL policy.
#
# WHY ALL LOGGING LIVES HERE, IN THE ROUTE LAYER: market_data.py and db.py
# are pure layers whose contract is "raise and let the route decide" — they
# know nothing about Flask, and app.logger IS Flask. Exceptions get caught
# in exactly one place (here), so they get logged in exactly one place.
#
# The level vocabulary used throughout this file:
#   debug   — too chatty to matter by default (timing lines, missing names)
#   info    — normal client behavior worth recording (a 404 a typo caused)
#   warning — degraded but recovered (one dead symbol; the rest still served)
#   error   — a real bug (unhandled exception, below)
# ---------------------------------------------------------------------------

# TIER 2 — the safety net. Any exception NO route caught lands here: we log
# the full traceback (exc_info=True) and answer JSON, matching the API's
# error convention instead of Flask's default HTML error page.
#
# Two subtleties worth knowing:
#  1. HTTP errors (404, 405...) are Exceptions too! Without the isinstance
#     guard, a typo'd URL would reach this handler and be mislabelled
#     "internal server error". We pass them through untouched — Flask
#     already has correct responses for those.
#  2. With debug=True, Werkzeug's interactive debugger re-raises the
#     exception BEFORE this handler runs — in dev you see the debugger
#     page instead. This handler is the PRODUCTION path; the tests
#     exercise it by pinning PROPAGATE_EXCEPTIONS = False.
@app.errorhandler(Exception)
def handle_unexpected_error(error):
    if isinstance(error, HTTPException):
        # Flask's own errors: the correct response already exists.
        return error
    app.logger.error(
        "event=unhandled_error request_id=%s method=%s path=%r",
        _request_id(), request.method, request.path,
        exc_info=True,
    )
    return jsonify({"error": "internal server error"}), 500


# TIER 3 — one timing line per request. Normal requests stay at DEBUG and
# appear when LOG_LEVEL=DEBUG; requests over the threshold become WARNING.
#
# g is Flask's per-request scratch storage: every concurrent request gets
# its own `g`, so stashing the start time here needs no locks or shared
# dicts — requests can never see each other's values.
@app.before_request
def start_request_timer():
    # perf_counter() over time.time(): it is MONOTONIC (immune to the
    # system clock jumping around for NTP sync) and high-resolution —
    # the right tool for measuring durations.
    g.request_id = uuid.uuid4().hex
    g.request_started_at = time.perf_counter()


# ---------------------------------------------------------------------------
# AUTH — the one gate in front of everything, plus the login/logout/setup
# routes and the People management API.
#
# The shape of the design: a signed session cookie identifies the user; a
# before_request hook resolves it ONCE per request into g.user, and the
# permission decision is binary — either the request belongs to a signed-in
# user, or it is answered with a redirect (pages) / 401 JSON (API). There is
# no per-route permission list to forget: ownership is enforced at exactly
# two places, the resolve_portfolio_request hook (portfolio IDs, verified
# against g.user below) and the watchlist/stock routes (always the session
# user's own rows).
#
# Exempt endpoints...: the three auth pages themselves + static files. A
# page render never leaks data; g.user is None for every signed-out
# request and something only a real, existing user can name otherwise.
# ---------------------------------------------------------------------------

# Endpoint names (Flask derives them from the route functions) that a
# signed-out request may still reach. `static` is exempt so the login
# page can load its stylesheet, fonts, and favicon.
#
# `widget_summary` and `widget_watchlist` are the two exempt DATA
# endpoints, and they do not leak anything: a gadget has no session (it is a
# home-screen widget), so it presents its own scoped bearer token, and each
# ROUTE validates it and answers 401 itself. The exemption only lets the
# request reach that check. Every other /api/ route still needs a signed-in
# session.
#
# `perf_client` is the browser beacon: it ACCEPTS untrusted timing numbers
# and RETURNS no data (204), so there is nothing to leak to a signed-out
# caller. Its route caps the body, allowlists page/field names, and drops
# invalid parts; that strictness is what makes the exemption safe.
AUTH_EXEMPT_ENDPOINTS = frozenset(
    {"auth_login", "auth_setup", "auth_signup", "static", "widget_summary",
     "widget_watchlist", "perf_client"})


@app.before_request
def require_authentication():
    """Resolve the session's user once, before ANY data work.

    Ordering contract: this hook MUST be registered before
    resolve_portfolio_request (same file order), because that hook already
    treats "a portfolio id owned by whom?" as a per-request question
    g.user answers.

    Three-way decision for a request without a valid user:
      * setup mode (zero users exist — the very first boot of a fresh
        server, or the first boot after upgrading): only the setup page
        and static files are reachable; everything else is redirected
        there (pages) or 401 (API).
      * normal mode: only login/static are reachable; pages redirect with
        ?next= so the browser ends up back where it was aiming; /api/*
        answers JSON 401 (a fetch() redirect would hand HTML to the
        browser's JSON parser).
    A bad or stale cookie (logout elsewhere, deleted account) lands in the
    same three-way branch: session.get() gives None or an id that
    db.get_user cannot find — g.user, and the gate decides again.
    """
    user_id = session.get("user_id")
    session_pv = session.get("pv")
    # Both values must be integers. A missing/invalid/stale pair is not
    # upgraded or trusted: it is cleared, so an old cookie must log in
    # again. The role always comes from the database row below.
    valid = (type(user_id) is int and type(session_pv) is int)
    g.user = db.get_user(user_id) if valid else None
    if g.user is not None and session_pv == g.user.get("password_version"):
        return
    g.user = None
    if user_id is not None or session_pv is not None:
        session.clear()

    endpoint = request.endpoint
    if endpoint in AUTH_EXEMPT_ENDPOINTS:
        if endpoint == "auth_setup" and db.count_users() != 0:
            # Setup exists only while empty: once an owner exists, the
            # page must never claim more data.
            return redirect(url_for("auth_login"))
        return

    if request.path.startswith("/api/"):
        return jsonify({"error": "authentication required"}), 401
    return redirect(url_for("auth_login", next=request.path))


@app.before_request
def resolve_portfolio_request():
    """Validate ownership before any portfolio route fetches prices or writes.

    The portfolio id is SELF-OFFERED by the browser (the query string),
    so trusting it directly would let any signed-in user read any other
    user's ledger. This hook re-resolves it through ownership instead:
    `db.get_portfolio(id, g.user["id"])` answers None for a missing id
    AND for somebody else's id — both are simply 404 "portfolio not
    found", with no fallback and no information leak. Omitted ids resolve
    inside the CALLER's own portfolios (the compatibility rule from #23).
    """
    if not (request.path.startswith("/api/portfolio/") or
            request.path.startswith("/api/transactions")):
        return
    raw = request.args.get("portfolio_id")
    if raw is None:
        # Older API clients use the caller's first displayed portfolio. New
        # browser requests always provide an ID; an explicit bad ID never
        # falls back.
        g.portfolio_id = db.default_portfolio_id(g.user["id"])
        if g.portfolio_id is None:
            # Unreachable through the app (every user always owns one
            # portfolio), so this is a corrupted-database report, not
            # client behavior: log it where it can be found.
            app.logger.warning(
                "event=user_without_portfolio request_id=%s user_id=%r",
                g.request_id, g.user["id"],
            )
            return jsonify({"error": "no portfolio for user"}), 409
    elif not raw.isdecimal() or int(raw) < 1:
        return jsonify({"error": "portfolio_id must be a positive integer"}), 400
    elif not db.get_portfolio(int(raw), g.user["id"]):
        return jsonify({"error": "portfolio not found"}), 404
    else:
        g.portfolio_id = int(raw)


# ---------------------------------------------------------------------------
# AUTH ROUTES — setup (first run), login, logout, and the People API.
#
# The pages are PLAIN server-rendered FORMS (templates/login.html,
# templates/setup.html, templates/signup.html): no JavaScript, no fetch,
# no common. Failure re-renders the same page with a message and a 400
# status. The browser's password manager owns the credentials' UX; server
# side, one comparison decides everything.
#
# CSRF stance (see the session config at the top): SameSite=Lax plus
# JSON-only bodies on the mutating API routes. The three FORM routes
# (setup, login, signup) accept form bodies by design — a cross-site
# login-form post is a nuisance, not a data risk, on a home server whose
# only open registration is the owner's opt-in sign-up toggle.
# ---------------------------------------------------------------------------

USERNAME_MAX = 30
PASSWORD_MAX = 128
PASSWORD_MIN = 8

# Login throttle: home-LAN brute-force brake. In-memory only; a restart
# clears it. 10 fails per IP per 10 minutes, then 429.
_LOGIN_MAX_FAILS = 10
_LOGIN_WINDOW_S = 600
_LOGIN_FAILS = {}


def _login_throttled(ip):
    now = time.perf_counter()
    window = _LOGIN_WINDOW_S
    # perf_counter is monotonic; store perf_counter stamps, not wall time.
    recent = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < window]
    _LOGIN_FAILS[ip] = recent
    return len(recent) >= _LOGIN_MAX_FAILS


def _login_failed(ip):
    _LOGIN_FAILS.setdefault(ip, []).append(time.perf_counter())


def _login_ok(ip):
    _LOGIN_FAILS.pop(ip, None)


def _safe_next(next_value):
    """The login redirect target — ONLY when it is a local path.

    A ?next= from an attacker could otherwise send the freshly-registered
    session somewhere hostile. The rule: a string that starts with "/"
    and not "//" (protocol-relative URLs are NOT local). Everything else
    — None, whitespace, "http://evil.com" — lands safely on the dashboard.
    """
    if isinstance(next_value, str) and next_value.startswith("/") \
            and not next_value.startswith("//"):
        return next_value
    return "/"


def _require_owner():
    """Return a JSON error response when the caller is not the owner.

    The role is read from g.user, which the gate filled from SQLite — never
    from the cookie. Call this BEFORE parsing a body or looking anything up.
    """
    if g.user is None:
        return jsonify({"error": "authentication required"}), 401
    if g.user.get("role") != "owner":
        return jsonify({"error": "owner access required"}), 403
    return None


def _stamp_session(user_id, password_version):
    """Install a fresh signed-in session from an ALREADY-VERIFIED row.

    The caller passes the password_version it just read/committed, so this
    never re-reads the database (a reread could stamp a version different
    from the one the login actually verified). session.clear() FIRST: an
    attacker-supplied cookie's other keys never survive a privilege change.
    permanent=True extends the cookie's own expiry (30 days).
    """
    session.clear()
    session.permanent = True
    session["user_id"] = user_id
    session["pv"] = password_version


@app.route("/auth/setup", methods=["GET", "POST"])
def auth_setup():
    """First-run page: create the server's first account.

    Reachable only while the users table is EMPTY — signed-in or once
    someone exists, the gate redirects a GET to login, and this route
    adds its own re-check so a directly-forged POST is answered 409.

    Success does THREE things in ONE transaction (db.create_first_user):
    rechecks the empty users table, creates the single OWNER, and claims
    every owner-less legacy row (seeding Main itself when nothing
    legitimately owned exists). The committed (id, password_version) is
    stamped into the session — the person who installs the server is
    signed in at the dashboard immediately. A competing setup POST gets
    409, and any persistence failure rolls back to a generic 500.
    """
    if db.count_users() != 0:
        if request.method == "POST":
            return jsonify({"error": "setup already complete"}), 409
        return redirect(url_for("auth_login"))

    error = None
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm_password") or ""
        if not 1 <= len(username) <= USERNAME_MAX:
            error = "Usernames are 1 to 30 characters."
        elif not PASSWORD_MIN <= len(password) <= PASSWORD_MAX:
            error = "Passwords are 8 to 128 characters."
        elif password != confirm:
            error = "Passwords do not match."
        else:
            try:
                created = db.create_first_user(
                    username, generate_password_hash(password))
            except Exception:
                app.logger.error(
                    "event=setup_failed request_id=%s", g.request_id,
                    exc_info=True)
                return jsonify({"error": "internal server error"}), 500
            if created is None:
                # Another setup request committed between our check and
                # this one's BEGIN IMMEDIATE.
                return jsonify({"error": "setup already complete"}), 409
            user_id, password_version = created
            _stamp_session(user_id, password_version)
            app.logger.info(
                "event=user_created request_id=%s user_id=%d username=%r",
                g.request_id, user_id, username,
            )
            return redirect(_safe_next(url_for("index")))
    return render_template("setup.html", error=error), (400 if error else 200)


@app.route("/auth/login", methods=["GET", "POST"])
def auth_login():
    """The login page (plain form; zero JavaScript required).

    zero users → setup exists FIRST, so this page redirects there (both
    verbs). A signed-IN user has no business on this page either — to the
    dashboard. Failure is DELIBERATELY UNIFORM ("Wrong username or
    password.", 400): whether the username or the password was wrong is
    information the retrying user already knows and an attacker does not.
    Success redirects to ?next= when that is safe, otherwise the
    dashboard.
    """
    if db.count_users() == 0:
        return redirect(url_for("auth_setup"))
    if request.method == "GET" and g.user is not None:
        return redirect(_safe_next(url_for("index")))

    error = None
    if request.method == "POST":
        ip = request.remote_addr or "unknown"
        if _login_throttled(ip):
            app.logger.warning(
                "event=login_throttled request_id=%s ip=%r",
                g.request_id, ip,
            )
            error = "Too many tries. Wait 10 minutes."
            return render_template("login.html", error=error,
                                   signup_allowed=signup_allowed()), 429
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        user = db.get_user_by_username(username)
        if user is None or not check_password_hash(
                user["password_hash"], password):
            _login_failed(ip)
            app.logger.warning(
                "event=login_failed request_id=%s username=%r",
                g.request_id, username,
            )
            error = "Wrong username or password."
        else:
            _login_ok(ip)
            _stamp_session(user["id"], user.get("password_version", 1))
            app.logger.info(
                "event=login_success request_id=%s user_id=%d username=%r",
                g.request_id, user["id"], username,
            )
            return redirect(_safe_next(request.args.get("next")))
    return render_template("login.html", error=error,
                           signup_allowed=signup_allowed()), (
        400 if error else 200)


# ── Owner-controlled open sign-up ─────────────────────────────────────
#
# A home server has no open registration by default (#26): a signed-in
# person adds people one at a time. This toggle makes ONLY that case
# optional — the owner flips it on, and while it is on the login page
# carries a Create-an-account link and the signup page accepts new
# people. The setting lives in app_settings (SQLite), so it survives
# restarts alongside the session secret.

SIGNUP_KEY = "allow_signup"


def signup_allowed():
    """The EFFECTIVE state: an owner exists AND opted in. Anything but the
    stored string "true" is off — absence, None, or a tampered value all
    read as disabled, and an ownerless recovery state is always off."""
    return db.signup_enabled()


@app.route("/auth/signup", methods=["GET", "POST"])
def auth_signup():
    """Self-serve account creation, reachable ONLY while BOTH hold: some
    user already exists (setup mode wins otherwise) and the owner's
    toggle is on. The page re-checks what the gate cannot know — the
    exempt-list inclusion only lets signed-out requests REACH the
    decision. Success creates the person WITH their Main portfolio
    (there is no legacy data to claim)
    and signs the new session in, exactly like setup does.
    """
    if db.count_users() == 0:
        return redirect(url_for("auth_setup"))
    if request.method == "GET" and g.user is not None:
        return redirect(_safe_next(url_for("index")))
    if not signup_allowed():
        if request.method == "POST":
            return jsonify({"error": "sign-up is disabled"}), 409
        return redirect(url_for("auth_login"))

    error = None
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm_password") or ""
        if not 1 <= len(username) <= USERNAME_MAX:
            error = "Usernames are 1 to 30 characters."
        elif not PASSWORD_MIN <= len(password) <= PASSWORD_MAX:
            error = "Passwords are 8 to 128 characters."
        elif password != confirm:
            error = "Passwords do not match."
        else:
            try:
                created = db.create_signup_user_if_allowed(
                    username, generate_password_hash(password))
            except sqlite3.IntegrityError:
                error = "That username is taken."
            else:
                if created is None:
                    # The owner just turned sign-up off (or the owner row
                    # vanished) before this write transaction began.
                    return jsonify({"error": "sign-up is disabled"}), 409
                user_id, password_version = created
                _stamp_session(user_id, password_version)
                app.logger.info(
                    "event=user_created source=signup request_id=%s "
                    "user_id=%d username=%r", g.request_id, user_id,
                    username,
                )
                return redirect(_safe_next(url_for("index")))
    return render_template("signup.html", error=error), (
        400 if error else 200)


@app.route("/api/auth/signup-toggle", methods=["GET", "POST"])
def signup_toggle_api():
    """Read/flip the open sign-up switch.

    GET is a shared read (every signed-in account may see the effective
    state). POST is OWNER ONLY, checked before the body is parsed. The
    switch is stored in app_settings (SQLite) and survives restarts.
    """
    if request.method == "GET":
        return jsonify({"allow": signup_allowed()})
    denied = _require_owner()
    if denied is not None:
        return denied
    body = request.get_json(silent=True)
    if not (isinstance(body, dict) and isinstance(body.get("allow"), bool)):
        return jsonify(
            {"error": "body must carry a boolean 'allow'"}), 400
    db.set_setting(SIGNUP_KEY, "true" if body["allow"] else "false")
    app.logger.info("event=signup_toggled allow=%r user_id=%d",
                    body["allow"], g.user["id"])
    return "", 204


@app.route("/auth/logout", methods=["POST"])
def auth_logout():
    """End the server's opinion of this browser: forget the session. A
    POST (not a GET link) so no prefetch/web accelerator can log someone
    out by following a URL. The cookie stays in the browser's jar but its
    contents are cleared, so the next request hits the gate's redirect."""
    app.logger.info(
        "event=logout request_id=%s user_id=%d", g.request_id, g.user["id"]
    )
    session.clear()
    return redirect(url_for("auth_login"))


@app.route("/api/users", methods=["GET"])
def list_users_api():
    """People list for the Preferences card — id + username ONLY (never
    a password hash, enforced at the db boundary by get_users itself).
    OWNER ONLY, including HEAD (Flask serves HEAD through GET)."""
    denied = _require_owner()
    if denied is not None:
        return denied
    return jsonify(db.get_users())


@app.route("/api/users", methods=["POST"])
def create_user_api():
    """Create another regular person (Preferences People card). OWNER ONLY,
    checked before the body is parsed: regular accounts read the People
    list, but only the owner adds or removes people."""
    denied = _require_owner()
    if denied is not None:
        return denied
    body = request.get_json(silent=True)
    if not (isinstance(body, dict)
            and isinstance(body.get("username"), str)
            and isinstance(body.get("password"), str)):
        return jsonify(
            {"error": "expected JSON body with username and password"}), 400
    username = body["username"].strip()
    password = body["password"]
    if not 1 <= len(username) <= USERNAME_MAX:
        return jsonify(
            {"error": "username must contain 1 to 30 characters"}), 400
    if not PASSWORD_MIN <= len(password) <= PASSWORD_MAX:
        return jsonify(
            {"error": "password must contain 8 to 128 characters"}), 400
    try:
        user_id = db.create_user(username, generate_password_hash(password))
    except sqlite3.IntegrityError:
        # The case-insensitive UNIQUE constraint: "TESTER" vs "tester".
        return jsonify({"error": "username is already taken"}), 409
    app.logger.info(
        "event=user_created request_id=%s new_user_id=%d username=%r",
        g.request_id, user_id, username,
    )
    return jsonify({"id": user_id, "username": username}), 201


@app.route("/api/users/<int:user_id>", methods=["DELETE"])
def delete_user_api(user_id):
    """Delete ANOTHER person and all their data (one transaction). The
    rules enforced here and in db.delete_user:

      * OWNER ONLY, checked before the body is parsed;
      * self-delete is 400 — the session its own boot relies on must not
        vanish under it (the db layer can't know the session);
      * typed-username confirmation, EXACT match, like portfolio delete;
      * the owner and the last user are refused (each 409).
    """
    denied = _require_owner()
    if denied is not None:
        return denied
    if user_id == g.user["id"]:
        return jsonify(
            {"error": "you cannot delete the account you are signed in as"}
        ), 400
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("username"), str):
        return jsonify({"error": "type the username to confirm"}), 400
    # The username comes from BEFORE the delete: after the cascade the
    # row is gone, and the audit line must still name who left.
    deleted_user = db.get_user(user_id)
    outcome = db.delete_user(user_id, body["username"])
    if outcome == "missing":
        return jsonify({"error": "user not found"}), 404
    if outcome == "mismatch":
        return jsonify({"error": "typed username does not match"}), 409
    if outcome == "owner":
        return jsonify({"error": "cannot delete the owner account"}), 409
    if outcome == "last":
        return jsonify({"error": "cannot delete the last user"}), 409
    app.logger.info(
        "event=user_deleted request_id=%s deleted_user_id=%d username=%r",
        g.request_id, user_id,
        deleted_user["username"] if deleted_user else None,
    )
    return "", 204


@app.route("/api/auth/password", methods=["POST"])
def change_own_password_api():
    """Change the SIGNED-IN user's password, only theirs.

    Verifying the CURRENT password is required even on a home server:
    a bystander at an unlocked desk shouldn't own the account in two
    keystrokes. Other sessions of the same user ARE invalidated via
    password_version; the calling session is re-stamped so it stays in.
    """
    body = request.get_json(silent=True)
    if not (isinstance(body, dict)
            and isinstance(body.get("current_password"), str)
            and isinstance(body.get("new_password"), str)):
        return jsonify(
            {"error": "expected JSON body with current_password and"
                      " new_password"}), 400
    current = body["current_password"]
    new_password = body["new_password"]
    if not check_password_hash(g.user["password_hash"], current):
        app.logger.info(
            "event=password_change_failed request_id=%s user_id=%d",
            g.request_id, g.user["id"],
        )
        return jsonify({"error": "current password does not match"}), 400
    if not PASSWORD_MIN <= len(new_password) <= PASSWORD_MAX:
        return jsonify(
            {"error": "password must contain 8 to 128 characters"}), 400
    outcome = db.set_password_and_bump(
        g.user["id"], generate_password_hash(new_password),
        g.user["password_version"])
    if outcome != "ok":
        # Another change or a deletion won the race: this cookie is
        # no longer authoritative, so answer like a stale session.
        session.clear()
        return jsonify({"error": "session expired"}), 401
    _stamp_session(g.user["id"], g.user["password_version"] + 1)
    app.logger.info(
        "event=password_changed request_id=%s user_id=%d",
        g.request_id, g.user["id"],
    )
    return "", 204


@app.after_request
def log_request_duration(response):
    now = time.perf_counter()
    duration_ms = (now - getattr(g, "request_started_at", now)) * 1000
    request_id = getattr(g, "request_id", uuid.uuid4().hex)
    endpoint = request.endpoint or "unknown"
    response.headers["X-Request-ID"] = request_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.path.startswith("/api/telemetry/") or endpoint in (
            "preferences_page", "widget_tokens_api", "widget_token_api",
            "widget_summary", "widget_watchlist"):
        response.headers["Cache-Control"] = "no-store"
    bytes_sent = "-"
    if endpoint != "static":
        # Server-Timing is the W3C header browser DevTools shows beside the
        # network waterfall; the same duration feeds the perf aggregate.
        response.headers["Server-Timing"] = f"app;dur={duration_ms:.1f}"
        perf.record(f"http.{endpoint}", duration_ms,
                    method=request.method, status=response.status_code)
        # Content-Length is set for every current reply (pages and JSON);
        # a response without it logs "-" instead of buffering the body.
        bytes_sent = response.content_length
        if bytes_sent is None:
            bytes_sent = "-"
        _note_completed_request()
    log = app.logger.warning if duration_ms >= SLOW_REQUEST_MS \
        else app.logger.debug
    log(
        "event=request_complete request_id=%s method=%s path=%r "
        "status=%d duration_ms=%.1f endpoint=%s bytes=%s",
        request_id, request.method, request.path,
        response.status_code, duration_ms, endpoint, bytes_sent,
    )
    _finish_telemetry_action(response.status_code)
    response = _apply_stale_header(response)
    _close_stale_serving_scope()
    response = _apply_static_immutable(response)
    response = _apply_gzip(response)
    # An after_request hook MUST return the response (modified or not) —
    # forgetting this breaks every route at once.
    return response


def _log_aggregate_degradation(event, operation, attempted, succeeded,
                               failures, **context):
    """Write one deterministic warning for a recovered multi-fetch failure."""
    if not failures:
        return
    context_text = "".join(
        f" {key}={value!r}" for key, value in context.items()
    )
    app.logger.warning(
        "event=%s request_id=%s operation=%s%s attempted=%d succeeded=%d "
        "failed=%d symbols=%r error_types=%r",
        event, _request_id(), operation, context_text, attempted, succeeded,
        len(failures), [symbol for symbol, _ in failures],
        sorted({error_type for _, error_type in failures}),
    )


def _request_id():
    """Return request correlation when present; pure helper calls have none."""
    if has_request_context():
        return getattr(g, "request_id", "none")
    return "none"


_perf_last_summary_total = 0
_perf_summary_lock = threading.Lock()

# The beacon is untrusted, so its endpoint strings are mapped to a bounded
# allowlist before they become metric tags. Unknown paths are dropped: a
# hand-rolled beacon must not be able to grow the aggregate per-symbol.
_CLIENT_STATIC_ENDPOINTS = frozenset({
    "/api/portfolios", "/api/auth/signup-toggle", "/api/auth/password",
    "/api/users", "/api/widget/tokens", "/api/indices", "/api/watchlist",
    "/api/market/volume-leaders", "/api/portfolio/summary",
    "/api/portfolio/history", "/api/portfolio/allocation",
    "/api/portfolio/realized", "/api/portfolio/position",
    "/api/transactions", "/api/search", "/api/perf", "/api/perf/client",
    "/api/transactions/import/preview", "/api/transactions/import/commit",
})
_CLIENT_DYNAMIC_ENDPOINTS = (
    (re.compile(r"/api/quote/[^/]+"), "/api/quote/:symbol"),
    (re.compile(r"/api/fund-classification/[^/]+$"),
     "/api/fund-classification/:symbol"),
    (re.compile(r"/api/stock/[^/]+$"), "/api/stock/:symbol"),
    (re.compile(r"/api/stock/[^/]+/stats$"), "/api/stock/:symbol/stats"),
    (re.compile(r"/api/stock/[^/]+/history$"), "/api/stock/:symbol/history"),
    (re.compile(r"/api/stock/[^/]+/financials$"),
     "/api/stock/:symbol/financials"),
    (re.compile(r"/api/stock/[^/]+/events$"), "/api/stock/:symbol/events"),
    (re.compile(r"/api/transactions/ticker/[^/]+$"),
     "/api/transactions/ticker/:symbol"),
    (re.compile(r"/api/transactions/\d+$"), "/api/transactions/:id"),
    (re.compile(r"/api/watchlist/[^/]+$"), "/api/watchlist/:symbol"),
    (re.compile(r"/api/portfolios/\d+/move$"), "/api/portfolios/:id/move"),
    (re.compile(r"/api/portfolios/\d+$"), "/api/portfolios/:id"),
    (re.compile(r"/api/widget/tokens/\d+$"), "/api/widget/tokens/:id"),
    (re.compile(r"/api/users/\d+$"), "/api/users/:id"),
)


def _client_endpoint(path):
    """Normalize a beacon path to a bounded template, or None if unknown.

    Query strings and fragments are stripped first, so even a hand-rolled
    beacon cannot smuggle them into a tag or break the path match.
    """
    clean = path.split("?", 1)[0].split("#", 1)[0]
    if clean in _CLIENT_STATIC_ENDPOINTS:
        return clean
    for pattern, template in _CLIENT_DYNAMIC_ENDPOINTS:
        if pattern.fullmatch(clean):
            return template
    return None


_telemetry_lock = threading.Lock()
_telemetry_warning_lock = threading.Lock()
_telemetry_last_warning = -math.inf


@contextmanager
def _telemetry_guard():
    """Acquire at the outer boundary only; no application work inside."""
    if not _telemetry_lock.acquire(timeout=telemetry.TIMEOUT):
        raise TimeoutError("Telemetry is busy")
    try:
        yield
    finally:
        _telemetry_lock.release()


def _telemetry_generation_locked():
    value = db.get_setting(telemetry.SETTING, timeout=telemetry.TIMEOUT)
    return value if telemetry.is_generation(value) else None


def _telemetry_warning():
    global _telemetry_last_warning
    with _telemetry_warning_lock:
        now = time.monotonic()
        if now - _telemetry_last_warning < 60:
            return
        _telemetry_last_warning = now
    app.logger.warning("event=local_telemetry_unavailable")


def _telemetry_snapshot():
    with _telemetry_guard():
        return _telemetry_generation_locked()


def _telemetry_path():
    return db.DB_PATH.with_name("telemetry.db")


def _telemetry_write(generation, events):
    with _telemetry_guard():
        if generation == _telemetry_generation_locked():
            telemetry.record(_telemetry_path(), events)


def _telemetry_page_state():
    try:
        generation = _telemetry_snapshot()
        return generation, generation is not None
    except (OSError, sqlite3.Error):
        _telemetry_warning()
        return None, None


def _start_telemetry_action(metric):
    try:
        generation = _telemetry_snapshot()
        if generation is not None:
            g.telemetry_action = (generation, metric)
    except Exception:
        _telemetry_warning()


def _finish_telemetry_action(status):
    try:
        action = g.get("telemetry_action")
        if action is None:
            return
        generation, metric = action
        outcome, reason = g.get("telemetry_outcome", (None, None))
        if status >= 500:
            outcome, reason = "failed", "internal"
        elif outcome is None:
            if 200 <= status < 300:
                outcome = "success"
            else:
                outcome = "failed"
                reason = {400: "validation", 404: "not_found"}.get(status, "rejected")
        _telemetry_write(generation, [(metric, outcome, reason, None, None)])
    except Exception:
        # A committed transaction must never fail in the client's eyes
        # because this optional measurement could not be written.
        _telemetry_warning()


def _record_import_outcome(accepted, reasons):
    if not reasons and accepted:
        g.telemetry_outcome = ("success", None)
        return
    reason = next((value for value in ("write", "unquotable", "format")
                   if value in reasons), "no_eligible_rows")
    g.telemetry_outcome = ("partial" if accepted else "failed", reason)


def _note_completed_request():
    """Count one request and emit a durable perf_summary at the interval."""
    global _perf_last_summary_total
    total = perf.request_completed()
    with _perf_summary_lock:
        if total - _perf_last_summary_total < PERF_SUMMARY_EVERY:
            return
        _perf_last_summary_total = total
    _log_perf_summary(total)


def _log_perf_summary(total):
    """Log the slowest endpoints and cache hit rates as INFO key=value lines.

    This is the durable record: the aggregate itself dies with the
    process, so `docker logs` is where trends over time live.
    """
    snapshot = perf.snapshot()
    app.logger.info(
        "event=perf_summary requests=%d uptime_s=%.0f",
        total, snapshot["uptime_s"],
    )
    http_by_name = {}
    for row in snapshot["metrics"]:
        if not row["name"].startswith("http.") or row["count"] == 0:
            continue
        name = row["name"][len("http."):]
        existing = http_by_name.get(name)
        if existing is None:
            http_by_name[name] = {
                "name": name, "count": row["count"],
                "p50_ms": row["p50_ms"], "p95_ms": row["p95_ms"],
                "max_ms": row["max_ms"],
            }
            continue
        existing["count"] += row["count"]
        existing["p50_ms"] = max(existing["p50_ms"], row["p50_ms"])
        existing["p95_ms"] = max(existing["p95_ms"], row["p95_ms"])
        existing["max_ms"] = max(existing["max_ms"], row["max_ms"])
    http_rows = sorted(http_by_name.values(),
                       key=lambda row: row["p95_ms"], reverse=True)
    for row in http_rows[:3]:
        app.logger.info(
            "event=perf_summary endpoint=%s count=%d p50_ms=%.1f "
            "p95_ms=%.1f max_ms=%.1f",
            row["name"], row["count"],
            row["p50_ms"], row["p95_ms"], row["max_ms"],
        )
    by_name = {}
    for row in snapshot["metrics"]:
        by_name.setdefault(row["name"], []).append(row)
    for name in ("market.get_quote", "market.get_history",
                 "market.get_name", "market.get_profile",
                 "market.get_financials", "market.get_events",
                 "market.get_volume_leaders"):
        rows = by_name.get(name)
        if not rows:
            continue
        counts = {"hit": 0, "miss": 0, "wait": 0, "stale": 0}
        miss_p95 = 0.0
        for row in rows:
            outcome = row["tags"].get("cache")
            if outcome in counts:
                counts[outcome] += row["count"]
            if outcome == "miss":
                miss_p95 = max(miss_p95, row["p95_ms"])
        calls = (counts["hit"] + counts["miss"] + counts["wait"]
                 + counts["stale"])
        cached = counts["hit"] + counts["stale"]
        hit_rate = cached / calls if calls else 0.0
        app.logger.info(
            "event=perf_summary cache=%s hit=%d miss=%d wait=%d stale=%d "
            "hit_rate=%.2f miss_p95_ms=%.1f",
            name, counts["hit"], counts["miss"], counts["wait"],
            counts["stale"], hit_rate, miss_p95,
        )


# The @app.route decorator registers this function as the handler for the
# root URL "/" (e.g. http://localhost:5000/).
@app.route("/")
def index():
    # The dashboard renders the market overview's tabs/panels/links from
    # MARKET_CATEGORIES, so the config rides into the template — the same
    # dict /api/indices validates against (one source of truth).
    generation, _ = _telemetry_page_state()
    return render_template("index.html", market_categories=MARKET_CATEGORIES,
                           telemetry_generation=generation)


@app.route("/preferences")
def preferences_page():
    """Render browser preferences and the installation's telemetry status."""
    _, enabled = _telemetry_page_state()
    return render_template("preferences.html", app_version=APP_VERSION,
                           telemetry_enabled=enabled)


def _read_telemetry_json(limit):
    origin = request.headers.get("Origin")
    fetch_site = request.headers.get("Sec-Fetch-Site")
    if ((origin is not None and origin != request.host_url.rstrip("/"))
            or (fetch_site is not None and fetch_site != "same-origin")):
        return None, (jsonify(error="same-origin request required"), 403)
    if request.mimetype != "application/json":
        return None, (jsonify(error="application/json required"), 415)
    request.max_content_length = limit if request.content_length is not None else limit + 1
    try:
        raw = request.get_data(cache=False)
    except RequestEntityTooLarge:
        raw = None
    if raw is None or len(raw) > limit:
        return None, (jsonify(error="payload too large"), 413)

    def unique_object(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate JSON key")
        return obj

    try:
        return json.loads(raw, object_pairs_hook=unique_object), None
    except (ValueError, RecursionError):
        return None, (jsonify(error="invalid JSON"), 400)


@app.route("/api/telemetry/settings", methods=["GET", "PUT"])
def telemetry_settings():
    denied = _require_owner()
    if denied:
        return denied
    desired = None
    if request.method == "PUT":
        body, error = _read_telemetry_json(256)
        if error:
            return error
        if not isinstance(body, dict) or set(body) != {"enabled"} or type(body["enabled"]) is not bool:
            return jsonify(error="expected an enabled boolean"), 400
        desired = body["enabled"]
    try:
        with _telemetry_guard():
            enabled = _telemetry_generation_locked() is not None
            if desired is not None and desired != enabled:
                db.set_setting(telemetry.SETTING, secrets.token_hex(16) if desired else "off",
                               timeout=telemetry.TIMEOUT)
                enabled = desired
    except (OSError, sqlite3.Error):
        _telemetry_warning()
        return jsonify(error="telemetry settings unavailable"), 503
    return jsonify(enabled=enabled)


@app.get("/api/telemetry/report")
def telemetry_report():
    denied = _require_owner()
    if denied:
        return denied
    try:
        generation = _telemetry_snapshot()
        if generation is None:
            return jsonify(error="local telemetry is off"), 404
        data = telemetry.report(_telemetry_path())
        current = _telemetry_snapshot()
        if current is None:
            return jsonify(error="local telemetry is off"), 404
        if current != generation:
            return jsonify(error="telemetry setting changed; try again"), 503
    except (OSError, sqlite3.Error, KeyError):
        _telemetry_warning()
        return jsonify(error="weekly report unavailable"), 503
    return jsonify(data)


@app.post("/api/telemetry/client")
def telemetry_client():
    body, error = _read_telemetry_json(2048)
    if error:
        return error
    batch = telemetry.parse_batch(body)
    if batch is None:
        return jsonify(error="invalid telemetry batch"), 400
    try:
        _telemetry_write(*batch)
    except (OSError, sqlite3.Error):
        _telemetry_warning()
    return "", 204


@app.route("/api/perf")
def perf_api():
    """Return the process-memory performance snapshot (signed in).

    Keys are bounded operation/endpoint names — never per-symbol — so the
    payload stays small no matter how many tickers the ledger holds.
    """
    return jsonify(perf.snapshot())


def _client_ms(value):
    """A beacon duration as a clean float in [0, 600000], else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if math.isnan(value) or math.isinf(value):
        return None
    if value < 0 or value > 600000:
        return None
    return round(float(value), 1)


@app.route("/api/perf/client", methods=["POST"])
def perf_client():
    """Accept one browser performance beacon (auth-exempt, strictly capped).

    The payload is UNTRUSTED: size-capped, JSON-object-only, allowlisted
    page names, bounded numbers, capped fetch list. Invalid parts are
    DROPPED, never rejected — a malformed beacon must not cost the page
    anything. No query strings, symbols, or financial data are ever
    logged from here (paths are not logged at all; only the count).
    """
    request.max_content_length = (
        CLIENT_PERF_MAX_BYTES
        if request.content_length is not None
        else CLIENT_PERF_MAX_BYTES + 1
    )
    try:
        raw = request.get_data(cache=False)
    except RequestEntityTooLarge:
        return jsonify({"error": "payload too large"}), 413
    if len(raw) > CLIENT_PERF_MAX_BYTES:
        return jsonify({"error": "payload too large"}), 413
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return jsonify({"error": "invalid json"}), 400
    if not isinstance(payload, dict):
        return jsonify({"error": "invalid json"}), 400

    page = payload.get("page")
    if not isinstance(page, str) or page.lower() not in CLIENT_PERF_PAGES:
        page = "other"

    ttfb = _client_ms(payload.get("ttfb_ms"))
    dom = _client_ms(payload.get("dom_ms"))
    load = _client_ms(payload.get("load_ms"))
    lcp = _client_ms(payload.get("lcp_ms"))
    for phase, value in (("ttfb", ttfb), ("dom", dom),
                         ("load", load), ("lcp", lcp)):
        if value is not None:
            perf.record("client.page_phase", value, page=page, phase=phase)
    if load is not None:
        perf.record("client.page_load", load, page=page)

    fetches = payload.get("fetches")
    accepted = 0
    if isinstance(fetches, list):
        for item in fetches[:CLIENT_PERF_MAX_FETCHES]:
            if not isinstance(item, dict):
                continue
            raw_endpoint = item.get("endpoint")
            endpoint = _client_endpoint(raw_endpoint) \
                if isinstance(raw_endpoint, str) else None
            if endpoint is None:
                continue
            ms = _client_ms(item.get("ms"))
            if ms is None:
                continue
            perf.record("client.fetch", ms, endpoint=endpoint)
            server_ms = _client_ms(item.get("server_ms"))
            if server_ms is not None:
                perf.record("client.server", server_ms, endpoint=endpoint)
            accepted += 1

    app.logger.info(
        "event=client_perf request_id=%s page=%s ttfb_ms=%s load_ms=%s "
        "lcp_ms=%s fetches=%d",
        _request_id(), page, ttfb if ttfb is not None else "-",
        load if load is not None else "-",
        lcp if lcp is not None else "-", accepted,
    )
    return "", 204


@app.route("/ledger")
def ledger_page():
    """Render the ledger page — the transaction ledger (table, log/edit
    form, import panel, privacy eye) plus the Closed sales table. All
    three used to live on the dashboard; the ledger is a records/history
    surface, not a live-glance surface, so it moved here and the
    dashboard kept the live view. Rendering only: every number comes
    from /api/transactions and /api/portfolio/realized, fetched and
    painted by static/js/ledger.js (the same no-server-render rule as
    the dashboard)."""
    generation, _ = _telemetry_page_state()
    return render_template("ledger.html", telemetry_generation=generation)


def _portfolio_name(body):
    if not isinstance(body, dict) or not isinstance(body.get("name"), str):
        return None
    name = body["name"].strip()
    return name if 1 <= len(name) <= 60 else None


@app.route("/api/portfolios", methods=["GET", "POST"])
def portfolios_api():
    if request.method == "GET":
        # ONLY the signed-in user's own list — the base of the whole
        # ownership model: the browser's selection UI must never even
        # see another person's portfolio names, let alone ids.
        return jsonify(db.get_portfolios(g.user["id"]))
    name = _portfolio_name(request.get_json(silent=True))
    if name is None:
        return jsonify({"error": "name must contain 1 to 60 characters"}), 400
    try:
        pid = db.create_portfolio(name, g.user["id"])
    except sqlite3.IntegrityError:
        return jsonify({"error": "portfolio name already exists"}), 409
    app.logger.info("event=portfolio_created request_id=%s portfolio_id=%d",
                    g.request_id, pid)
    return jsonify(db.get_portfolio(pid, g.user["id"])), 201


@app.route("/api/portfolios/<int:portfolio_id>", methods=["PATCH", "DELETE"])
def portfolio_api(portfolio_id):
    if request.method == "PATCH":
        name = _portfolio_name(request.get_json(silent=True))
        if name is None:
            return jsonify({"error": "name must contain 1 to 60 characters"}), 400
        try:
            changed = db.rename_portfolio(portfolio_id, g.user["id"], name)
        except sqlite3.IntegrityError:
            return jsonify({"error": "portfolio name already exists"}), 409
        if not changed:
            return jsonify({"error": "portfolio not found"}), 404
        app.logger.info("event=portfolio_renamed request_id=%s portfolio_id=%d",
                        g.request_id, portfolio_id)
        return jsonify(db.get_portfolio(portfolio_id, g.user["id"]))
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("name"), str):
        return jsonify({"error": "type the portfolio name to confirm"}), 400
    outcome = db.delete_portfolio(portfolio_id, g.user["id"], body["name"])
    if outcome == "missing":
        return jsonify({"error": "portfolio not found"}), 404
    if outcome != "deleted":
        return jsonify({"error": "cannot delete the last portfolio" if outcome == "last"
                        else "portfolio name does not match"}), 409
    app.logger.info("event=portfolio_deleted request_id=%s portfolio_id=%d",
                    g.request_id, portfolio_id)
    return "", 204


@app.route("/api/portfolios/<int:portfolio_id>/move", methods=["PATCH"])
def move_portfolio_api(portfolio_id):
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or body.get("direction") not in ("up", "down"):
        return jsonify({"error": "direction must be up or down"}), 400
    outcome = db.move_portfolio(portfolio_id, g.user["id"], body["direction"])
    if outcome is None:
        return jsonify({"error": "portfolio not found"}), 404
    if outcome is False:
        return jsonify({"error": "portfolio is already at the edge"}), 409
    app.logger.info("event=portfolio_moved request_id=%s portfolio_id=%d",
                    g.request_id, portfolio_id)
    return jsonify(db.get_portfolio(portfolio_id, g.user["id"]))


# JSON endpoint that powers the dashboard's tabbed market overview. The
# browser's JavaScript fetches this URL for the ACTIVE category only.
# Returns a JSON *list* of quote dicts (successes only).
@app.route("/api/indices")
def index_quotes():
    """Return live quotes for ONE market category (the active tab).

    ?category= selects the tab; missing/empty = North America, so the
    no-query live-smoke URL keeps returning a real payload. An unknown
    category is a 400 BEFORE any quote call. Per-symbol resilience: one
    dead symbol is skipped (its cell shows "—") and only an ALL-dead
    category earns a 503.
    """
    category = request.args.get("category", "").strip() or DEFAULT_MARKET_CATEGORY
    if category not in MARKET_CATEGORIES:
        # Client error before any quote call — no Yahoo traffic for a
        # request the server will refuse.
        return jsonify({"error": "invalid market category"}), 400

    symbols = [inst["symbol"] for inst in MARKET_CATEGORIES[category]["instruments"]]

    # Fetch the category's quotes in parallel — each is an independent
    # yfinance call, so threading cuts wall time from N×sequential to
    # ~1×slowest. Same pattern as portfolio_history's history fetch.
    def fetch_index_quote(symbol):
        try:
            return symbol, get_quote(symbol), None
        except Exception as exc:
            # Boundary rule: catch WIDE at the edge of the system (yfinance
            # can fail in many ways) and degrade gracefully, per symbol.
            # On screen the cell just shows "—" — this log line IS the
            # reason, and it names the CATEGORY so a panel-wide blank is
            # diagnosable from server output alone.
            return symbol, None, type(exc).__name__

    quotes_map = {}
    failures = []
    with ThreadPoolExecutor(max_workers=min(len(symbols), 8)) as pool:
        # _submit futures (not pool.map) so contextvars — the stale scope —
        # propagates into workers and SWR stale serves set the header.
        _index_futs = [_submit(pool, fetch_index_quote, s) for s in symbols]
        for symbol, quote, error_type in [f.result() for f in _index_futs]:
            if quote is not None:
                quotes_map[symbol] = quote
            else:
                failures.append((symbol, error_type))

    if failures:
        _log_aggregate_degradation(
            "market_quotes_degraded", "indices", len(symbols),
            len(quotes_map), failures, category=category,
        )

    # Only when EVERY symbol in this category fails is the endpoint sick:
    # 503 = "Service Unavailable — it's me, not you, try again later."
    if len(quotes_map) == 0:
        return jsonify({"error": "quote service unavailable"}), 503

    # Successes only in configured order: failed symbols are absent. The
    # frontend infers which cells to mark unavailable ("—").
    quotes = [quotes_map[s] for s in symbols if s in quotes_map]
    return jsonify(quotes)


# ---------------------------------------------------------------------------
# PORTFOLIO VALUE CHART — the dashboard's line chart, computed from the
# transaction ledger + historical prices.
#
# This is the chart that started life as hardcoded placeholder data in
# main.js (a learning exercise). Now that the ledger exists, we can plot
# REAL numbers: for every point in the selected timeframe, the portfolio
# is worth the sum of each held quantity times that ticker's close price
# that day.
#
# The timeframe buttons (1D..MAX) each map to a Yahoo period/interval via
# PERIOD_MAP in market_data.py — this route validates the client's key
# against the same dict, keeping the label-to-fetch mapping in one place.
# ---------------------------------------------------------------------------

def _time_weighted_return(values, flows):
    """Chain per-bar returns into a growth-of-$100 TWR index.

    THE two portfolio questions, one line apart:
      * VALUE line (money-weighted cost basis) — "all the money I ever put
        in vs. what it's worth now". A deposit grows it; a deposit after a
        good run DILUTES the cost-basis % it headlines.
      * THIS index (time-weighted) — "how well did the picks do?" Cash
        flows are removed so deposits can neither fake nor dilute a gain.

    The method is the fund industry's "daily valuation" chaining: each
    bar's return is measured against the PREVIOUS bar's value, then the
    bars multiply together (compounding), the way real money grows.

        r_i    = (V_i − F_i − V_{i−1}) / V_{i−1}     (flows at bar close)
        index  = 100 × Π(1 + r_i);  twrr_pct = chained − 1, as a %.

    `flows` is the net cash CONTRIBUTION absorbed at each bar (buys minus
    sells) — portfoliarr has no separate cash account, so transactions ARE
    the cash movements. The BASE bar's flow is DELIBERATELY ignored: it
    was already inside that base value (the route trims the axis to the
    first logged investment, so the first buy is normally bar 0, and its
    flow is part of V_0 — removing it again would double-report the first
    bar's return). The base bar is bar 0, or the first bar with a positive
    value when leading bars are $0 (see below).

    Honest degradation — never a confident-looking fake:
      * Fewer than two bars → (None, None): nothing to compare.
      * Leading bars priced at $0 are SKIPPED. The first held ticker can
        print no bar on the chart's first date (a cross-market holiday:
        the date came from the other market), so V_0 is 0 with no base to
        measure against. The chain starts at the first bar with a positive
        value; that bar's own flow is part of its base, exactly like bar 0,
        and any flow recorded before it is likewise ignored (it belongs to
        a base that never entered the series). Those skipped bars stay in
        the returned list as `None`, so the index aligns 1:1 with the
        labels/values arrays the chart draws.
      * A bar whose BASE (the previous value) is ≤ 0 ends the chain:
        that is the ledger's oversell fold gone net-short, a fully
        withdrawn portfolio, or nothing priced. The index is TRUNCATED to
        the bars that had a real, positive base — performance is reported
        while the portfolio was worth measuring.
      * A bar whose value-minus-flow is ≤ 0 (the position turned short
        THAT bar) also ends it — 1 + r would flip the index's sign and
        report a gain as a loss.
      * If not one pair survives → (None, None), never a 0/0 NaN.
    """
    if len(values) < 2:
        return None, None
    # Skip leading $0 bars: the first positive value is the base.
    start = next((i for i, value in enumerate(values) if value > 0), None)
    if start is None or start == len(values) - 1:
        return None, None
    chained = [100.0]
    for i in range(start + 1, len(values)):
        prev = values[i - 1]
        post_flow_value = values[i] - flows[i]
        if prev <= 0 or post_flow_value <= 0:
            break
        r = (post_flow_value - prev) / prev
        chained.append(chained[-1] * (1 + r))
    # The length guard runs BEFORE padding: a shifted base whose next bar
    # breaks the chain has nothing to report and stays (None, None), not
    # a fake [None, ..., 100.0] / 0.0%.
    if len(chained) < 2:
        return None, None
    return (
        [None] * start + chained,
        (chained[-1] / 100.0 - 1.0) * 100.0,
    )


def _parse_compare_symbols(raw):
    """Normalize an ordered, comma-separated comparison list."""
    symbols = []
    for part in raw.split(","):
        symbol = part.strip().upper()
        if symbol and symbol not in symbols:
            symbols.append(symbol)
    if len(symbols) > 3:
        raise ValueError("at most 3 benchmark symbols")
    return symbols


def _usable_fx_rate(rate):
    """True when a live USD→CAD rate can honestly convert a USD close.

    None (the lookup failed) is unusable, and so is a non-finite or
    non-positive number — the same "no honest CAD number" rule the walk
    applies when it skips an unconvertible holding.
    """
    return rate is not None and math.isfinite(rate) and rate > 0


def _rebase_series(labels, closes):
    """Forward-fill closes onto labels and rebase the first close to 100."""
    values = []
    base = None
    last = None
    for label in labels:
        close = closes.get(label)
        if close is not None and math.isfinite(close) and close > 0:
            last = close
        if last is None:
            values.append(None)
            continue
        if base is None:
            base = last
        values.append(100.0 * last / base)
    return values


@app.route("/api/portfolio/history")
def portfolio_history():
    """Return the portfolio's value over time as
    {labels, values, costs, index_values, twrr_pct}.

    Query param `period` is a PERIOD_MAP key ("5D", "1M"...); defaults
    to "5D" (the chart's default view, matching the 5D button's `active`
    class in index.html). Anything else gets a 400.

    The first three keys: labels/values (the CAD value line) and costs
    (the netted cost basis) — see the section comment in this module.
    The last two power the TWR "Performance" chart view:
      index_values — a growth-of-$100 index aligned 1:1 with labels,
        chained from per-bar returns with cash flows removed (see
        _time_weighted_return). Leading bars before the first positive
        base are `None` (never counted as $0 growth); the chain may be
        TRUNCATED at the END when a base turns non-positive, so the list
        can be SHORTER than labels. null when nothing is computable.
      twrr_pct     — the time-weighted % over the SAME span the index
        covers (= index end as a %). null when the index is null.

    Availability: a 200 reply can still be an INCOMPLETE chart. When a
    held position cannot be priced at a retained point (missing history,
    no CAD conversion), the payload also carries `valuation_status`:
      "partial"     — at least one relevant position still priced
      "unavailable" — no relevant position priced anywhere in the window
    The key is ABSENT for a complete chart and for a genuinely empty one
    (empty ledger, future-only ledger). A degraded reply WITH a label axis
    also lists the tickers that could not be priced as `unpriced_symbols`
    (sorted), so the UI can name the holding instead of saying "some
    holdings"; the empty-axis unavailable reply omits the list. Degraded
    replies are sent with Cache-Control: no-store so a transient gap is
    never cached.

    Algorithm: walk every trading day in the range forward, keeping a
    running "net quantity held" per ticker (buys add, sells subtract),
    and at each day multiply that quantity by the ticker's close price
    that day. Sum across tickers = portfolio value that day. The daily
    axis STARTS at the earliest logged transaction: Yahoo's "max" period
    reaches back to each ticker's IPO (an index to 1973...), and the flat
    zero before your first buy is pre-history — not your portfolio — so
    those labels are dropped. Before a ticker's first buy its quantity
    is 0, so it contributes nothing until you own it. A day where a held
    ticker printed no bar (a holiday on its market, Yahoo's unfinalized
    current-day bar) prices the position at its last KNOWN close —
    carried forward, never at zero, because a holding doesn't evaporate
    between closes.
    """
    # Validate the timeframe key BEFORE doing any work. get_history()
    # indexes PERIOD_MAP directly, so a bad key would KeyError mid-loop;
    # catching it here (and returning the valid options) is friendlier.
    period = request.args.get("period", "5D").upper()
    if period not in PERIOD_MAP:
        options = ", ".join(sorted(PERIOD_MAP))
        return jsonify({"error": f"period must be one of: {options}"}), 400

    try:
        benchmark_symbols = _parse_compare_symbols(
            request.args.get("benchmark", "")
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    def empty_history_response(benchmark_errors=None, valuation_status=None):
        """Return the empty portfolio shape plus requested comparisons.

        Comparisons cannot create a portfolio axis. A successfully fetched
        benchmark therefore gets an empty values list; a known failure keeps
        its error and null values so the frontend can explain the difference.

        `valuation_status` is passed ONLY when the empty chart is not
        trustworthy (no market axis even though a transaction exists), so
        a genuine empty ledger keeps exactly its old shape and headers.
        """
        errors = benchmark_errors or {}
        payload = {"labels": [], "values": [], "costs": [],
                   "index_values": None, "twrr_pct": None}
        if valuation_status:
            payload["valuation_status"] = valuation_status
        if benchmark_symbols:
            payload["benchmarks"] = [
                {
                    "symbol": symbol,
                    "values": None if symbol in errors else [],
                    "error": errors.get(symbol),
                }
                for symbol in benchmark_symbols
            ]
        response = jsonify(payload)
        if valuation_status:
            response.headers["Cache-Control"] = "no-store"
        return response

    def load_benchmark_histories(held_histories):
        """Fetch comparisons separately from the portfolio's held histories."""
        benchmark_histories = {}
        benchmark_errors = {}
        missing_benchmarks = [
            symbol for symbol in benchmark_symbols
            if symbol not in held_histories
        ]

        def fetch_benchmark_history(symbol):
            try:
                return symbol, get_history(symbol, period), None
            except Exception as exc:
                return symbol, None, type(exc).__name__

        failures = []
        if missing_benchmarks:
            with ThreadPoolExecutor(
                max_workers=min(len(missing_benchmarks), 8)
            ) as pool:
                _futures = [_submit(pool, fetch_benchmark_history, s)
                            for s in missing_benchmarks]
                for _fut in _futures:
                    symbol, history, error_type = _fut.result()
                    if not history:
                        benchmark_errors[symbol] = (
                            f"no history available for {symbol}"
                        )
                        failures.append((symbol,
                                         error_type or "EmptyHistory"))
                    else:
                        benchmark_histories[symbol] = history

        _log_aggregate_degradation(
            "market_history_degraded", "comparison_history",
            len(missing_benchmarks),
            len(benchmark_histories), failures, period=period,
        )

        for symbol in benchmark_symbols:
            if symbol in held_histories:
                if held_histories[symbol]:
                    benchmark_histories[symbol] = held_histories[symbol]
                else:
                    benchmark_errors[symbol] = (
                        f"no history available for {symbol}"
                    )
        return benchmark_histories, benchmark_errors

    # The ledger's default sort is newest-first; we need the opposite to
    # walk history forward, so sort ascending here.
    transactions = sorted(
        db.get_transactions(g.portfolio_id),
        key=lambda tx: (tx["transaction_date"], tx["id"]),
    )

    # Empty-chart triage needs "has anything happened yet?" against the
    # wall clock, not against the fetched axis: a provider gap is only
    # untrustworthy when a real transaction is on/before today.
    today_iso = date.today().isoformat()

    # An empty ledger is a normal state, not an error — the frontend
    # shows "No transactions yet" and leaves the chart blank.
    if not transactions:
        _, benchmark_errors = load_benchmark_histories({})
        return empty_history_response(benchmark_errors)

    # Fetch each ticker's price history once — but IN PARALLEL. The
    # serial version paid "sum of every Yahoo call" before the chart
    # could draw (six tickers ≈ six seconds); a thread pool pays only
    # the SLOWEST single call, because fetching is network WAIT, not CPU
    # work — while a thread sits blocked on Yahoo's response it holds no
    # CPU, so eight threads overlap eight waits almost for free.
    #
    # UNIQUE symbols first (a dict-as-set would work, but a list keeps
    # the ledgers' first-appearance order): the old loop's `if symbol in
    # histories: continue` dedupe moves here, so two AAPL transactions
    # still cost ONE fetch.
    unique_symbols = []
    seen = set()
    for tx in transactions:
        if tx["ticker"] not in seen:
            seen.add(tx["ticker"])
            unique_symbols.append(tx["ticker"])

    def fetch_history(symbol):
        """One worker's job: fetch one ticker, or report it dead.

        Per-ticker resilience, the same rule as the market overview: a
        dead/delisted ticker is skipped, its contribution is 0 for the
        whole period — never a 503 for the whole chart. The try/except
        lives INSIDE the worker (not around the pool) so one ticker's
        failure degrades only that ticker; returning a (symbol, {})
        pair instead of raising keeps the pool.map walk below uniform.
        Logging from a worker thread is safe — the logging module is
        thread-safe by design, and app.logger needs no request context.
        """
        try:
            return symbol, get_history(symbol, period), None
        except Exception as exc:
            # TIER 1: without a record, a dead ticker is indistinguishable
            # from "the user never traded it" — both contribute 0 and
            # flatten the line. The log separates the two.
            return symbol, {}, type(exc).__name__

    currency_by_symbol = {}
    for tx in transactions:
        currency_by_symbol.setdefault(tx["ticker"], tx["currency"])
    _fx_needed_hist = any(c == "USD" for c in currency_by_symbol.values())
    histories = {}
    history_failures = []
    live_rate = None
    _fx_error_hist = None
    _fx_prefetched_hist = False
    _hist_workers = min(8, len(unique_symbols) + (1 if _fx_needed_hist else 0))
    with ThreadPoolExecutor(max_workers=max(1, _hist_workers)) as pool:
        _fx_fut_hist = _submit(pool, _fetch_live_fx) if _fx_needed_hist else None
        if _fx_needed_hist:
            _fx_prefetched_hist = True
        _futures = [_submit(pool, fetch_history, s) for s in unique_symbols]
        for _fut in _futures:
            symbol, history, error_type = _fut.result()
            histories[symbol] = history
            if error_type is not None:
                history_failures.append((symbol, error_type))
        if _fx_fut_hist is not None:
            live_rate, _fx_error_hist = _fx_fut_hist.result()
    if _fx_prefetched_hist:
        _log_fx_degraded("portfolio_history", g.request_id, _fx_error_hist)

    _log_aggregate_degradation(
        "market_history_degraded", "portfolio_history", len(unique_symbols),
        len(unique_symbols) - len(history_failures), history_failures,
        period=period,
    )

    # Keep comparisons separate from the portfolio histories. Adding a
    # benchmark must not add labels and therefore change the portfolio line.
    benchmark_histories, benchmark_errors = load_benchmark_histories(histories)

    # DISPLAY CURRENCY — the chart is ALWAYS CAD (the dashboard's ledger
    # toggle never touches it: this line IS the portfolio total). Each
    # ticker's currency comes from the LEDGER FACTS (stored at insert
    # time) — no quotes needed here, this route deliberately prices from
    # historical closes alone.
    # live_rate was prefetched alongside histories above (USD rows only);
    # a failed prefetched call is never retried.
    usd_tickers = sorted(
        symbol for symbol, currency in currency_by_symbol.items()
        if currency == "USD"
    )

    # The x-axis = the union of every ticker's trading days, ascending.
    # Build a set first (O(1) membership), then sort once.
    all_labels = set()
    for history in histories.values():
        all_labels.update(history)
    labels = sorted(all_labels)
    if not labels:
        # No market axis at all: every history fetch failed or returned
        # empty. If a transaction has already happened, we cannot judge
        # the window — say so. A future-only ledger is genuinely empty.
        has_recent_tx = any(
            tx["transaction_date"] <= today_iso for tx in transactions
        )
        return empty_history_response(
            benchmark_errors,
            "unavailable" if has_recent_tx else None,
        )

    # Every label now carries a DATE: intraday series (1D's 5-minute, 5D's
    # 30-minute bars) use "YYYY-MM-DD HH:MM", daily/weekly/monthly use
    # "YYYY-MM-DD" (see get_history). So "which label applies which
    # transaction" is ONE rule for every period: a transaction applies at
    # the FIRST bar whose date is on-or-before... i.e. at its own day's
    # bar. A date-only ledger can't know the minute of a trade, so a
    # same-day trade prices into that day's first intraday bar, and a
    # weekend/holiday trade lands on the next trading bar (the pointer
    # below). Lexicographic compare IS date compare, because a date string
    # is a prefix of a datetime string ("2026-09-03" <= "2026-09-03 09:30").
    # The old code treated 1D specially — it applied every transaction
    # "on-or-before today" at the fetched session's first bar. That broke
    # whenever the fetched session was NOT today (pre-open, weekends,
    # holidays: Yahoo returns the previous session), stamping today's and
    # the weekend's trades onto a day they did not happen. The dated
    # labels removed the need for that branch entirely.

    # START THE AXIS AT THE FIRST LOGGED INVESTMENT — not at the far edge
    # of the fetch. Yahoo's "max" period reaches back to each ticker's IPO
    # (an index bar to 1973...), and before the first buy the portfolio is
    # genuinely worth 0 — plotting that pre-history stretched the MAX
    # chart into decades of flat nothing before the real story begins.
    # Every label is date-bearing and the transaction list is sorted
    # ascending (its first element carries the earliest date), so the
    # lexicographic keep is a date keep. A first transaction dated in the
    # FUTURE drops every bar and yields the empty "200" shape (nothing has
    # happened yet), the same as the empty ledger above.
    first_tx_date = transactions[0]["transaction_date"]
    labels = [label for label in labels if label >= first_tx_date]
    if not labels:
        # Healthy bars exist but every one predates the first investment.
        # That is genuinely empty UNLESS a MISSING history belongs to a
        # ticker with a transaction on/before today: then we cannot tell
        # whether the missing bars would have covered the window.
        missing_has_recent_tx = any(
            tx["transaction_date"] <= today_iso
            and not histories.get(tx["ticker"])
            for tx in transactions
        )
        return empty_history_response(
            benchmark_errors,
            "unavailable" if missing_has_recent_tx else None,
        )

    # A held ticker's first bar can be LATER than the axis start when its
    # market was closed on an earlier label's date (a cross-market holiday:
    # the date came from another exchange), or when an intraday series
    # simply begins after the first bar another ticker printed that day.
    # Forward-fill has no earlier close to carry at the window's leading
    # edge, so pricing that label would value the position at 0 and
    # understate the whole portfolio — the visible leading drop. Record
    # each ticker's first BAR inside the trimmed window; the walk below
    # skips leading labels until every held ticker with in-window data has
    # reached it. The full label (not just its date) matters for intraday
    # series: a 10:30 first bar must not be compared as "same day" and
    # silently kept unpriced at 09:30.
    first_bar_label = {}
    first_bar_date = {}
    for symbol, history in histories.items():
        in_range = [label for label in history if label >= first_tx_date]
        if in_range:
            first_bar_label[symbol] = min(in_range)
            first_bar_date[symbol] = first_bar_label[symbol][:10]
    # Each ticker's first logged DATE. A position bought BEFORE the label
    # was already carried into it, so it must have an earlier close to
    # forward-fill; a position bought ON the label enters at its first bar
    # (its flow is deferred), so it only blocks when nothing prices yet.
    first_tx_by_symbol = {}
    for tx in transactions:       # already sorted ascending
        first_tx_by_symbol.setdefault(tx["ticker"], tx["transaction_date"])

    def same_day_deferral(symbol, label):
        """True when an unpriced position is only DEFERRED, not degraded.

        A position first bought ON this label's date may price at a later
        bar on that SAME date (the intraday case). That is the walk's
        intentional new-position deferral, so the availability check must
        not flag it — provided the later same-date bar exists and its
        currency can be converted.
        """
        if first_tx_by_symbol.get(symbol, "")[:10] != label[:10]:
            return False
        currency = currency_by_symbol.get(symbol)
        if currency == "USD":
            if not _usable_fx_rate(live_rate):
                return False
        elif currency != "CAD":
            return False
        return any(
            bar > label and bar[:10] == label[:10]
            and close is not None and math.isfinite(close)
            for bar, close in histories.get(symbol, {}).items()
        )

    # Applying transactions is date-driven, and a transaction's date may
    # NOT be a trading-day label (it was a weekend/holiday — e.g. the
    # user logs a "Saturday" buy). So we use a POINTER into the
    # sorted-by-date transaction list: at each label we apply every
    # transaction whose date is on-or-before it that we haven't applied
    # yet. A Saturday buy therefore lands on the NEXT trading day's bar,
    # which is the honest approximation available to us.
    #
    # Walk each label forward, maintaining quantity per ticker. This is
    # the heart of the chart: buying shares must push the line up from
    # that point on; selling must pull it down. We only add/sell, never
    # average cost — the history chart uses net cash paid, not open basis.
    #
    # Alongside quantity we fold a COST accumulator — the chart's hover
    # shows what was PAID at each point (netted cost basis), not just
    # what it's worth. The rule mirrors /api/portfolio/summary (app.py):
    # a buy adds what was paid, a sell subtracts what was recouped, and
    # the per-transaction rate is the one true divergence from the value
    # side by design:
    #   VALUE side  → the FLAT LIVE rate (a potential sell today).
    #   COST side   → each transaction's STORED fx_rate (a frozen fact,
    #                 captured at its own date; USD rows with a NULL rate
    #                 — pre-feature rows — fall back to the live rate, 0
    #                 when even that is unavailable, never a fake 1:1).
    #   Dead/delisted tickers: their VALUE freezes at the last close or
    #   contributes 0 (above), but their COST stays a ledger fact — money
    #   genuinely paid is real regardless of pricing. The gap the tooltip
    #   shows is therefore the honest, blended gain-to-date.
    # The cost side includes trade fees; the price-only TWR flow below
    # stays gross. With no cash account, TWR cannot model fee drag.
    # The cost side needs no network — it is all stored facts, so it
    # rides this existing walk for free.
    def tx_cad_cost(tx):
        """This transaction's CAD cost contribution (negative for a sell
        = money recouped). CAD rows carry rate 1.0; unsupported
        currencies contribute 0, the same exclusion the value side
        applies, so the line never mints a currency that doesn't exist."""
        if tx["currency"] == "CAD":
            rate = 1.0
        elif tx["currency"] == "USD":
            rate = tx["fx_rate"] if tx["fx_rate"] is not None else live_rate
            if not _usable_fx_rate(rate):
                return 0.0   # unconvertible — contributes 0 (see above)
        else:
            return 0.0       # unsupported currency — contributes 0
        sign = 1 if tx["transaction_type"] == "BUY" else -1
        # Fees change the money paid or recovered, but not the shares or
        # the price-only performance flow below.
        return (sign * tx["price"] * tx["qty"] + (tx["fee"] or 0)) * rate

    # THE TWR FLOW — the walk's third accumulator. The cost side answers
    # "what did I pay"; the flow side removes the CASH that moved in/out,
    # turning the value line into a PERFORMANCE line (see
    # _time_weighted_return). A BUY injects (positive flow), a SELL
    # withdraws (negative) — there is no separate cash account, so
    # transactions ARE the cash movements.
    #
    # THE MIRROR RULE: a transaction's flow is removed ONLY at a bar where
    # its symbol's value is actually measured. A dead ticker (get_history
    # raised → empty dict) contributes 0 to values, so removing its buy
    # would "return" money that never arrived — that would fake a LOSS.
    # Same for a USD row with no live rate, or an unsupported currency.
    #
    # The mirror is PER-BAR, not per-symbol (roadmap #14). A ticker's
    # first bar inside the window can land AFTER its transaction's
    # absorption label (a Yahoo data gap, or a MAX window whose history
    # starts later than a logged buy). On those gap bars the ticker still
    # contributes 0: removing its flow anyway would fake a one-bar loss
    # (and, when the flow is large, truncate the whole index). So each
    # symbol's flows wait in `pending_flows` and flush at the FIRST label
    # where that symbol has a measured price — the exact bar its value
    # enters the series. A symbol that never prices in the window keeps
    # its flows pending forever, so they are never removed (no value, no
    # flow). The set below gates CURRENCY only; the pending/flush walk
    # gates timing.
    flow_eligible_symbols = {
        symbol for symbol, currency in currency_by_symbol.items()
        if currency == "CAD"
        or (currency == "USD" and _usable_fx_rate(live_rate))
    }

    def tx_flow(tx):
        """This transaction's cash contribution to TWR (BUY positive,
        SELL negative), in the series' OWN units — the flat live rate
        for USD, 1.0 for CAD. DELIBERATELY not the stored fx_rate: a
        flow must be measured in the same units as the value it's
        removed from, or a USD buy would leave a phantom FX gain on its
        own bar. (The COST side above keeps the stored rate — that's a
        frozen fact about the past; this is a removal amount in today's
        units, and the two must match or the books don't close.)"""
        if tx["ticker"] not in flow_eligible_symbols:
            return 0.0   # mirror rule — no value in the series, no flow
        if tx["currency"] == "USD":
            # The flowable gate already proves live_rate exists for a
            # USD-CLASSIFIED ticker — but a first-seen-CAD symbol can
            # still carry a stray USD row (classification is per first
            # tx, app-created data never mixes). Degrade to 0 like the
            # cost side above rather than multiply by None.
            rate = live_rate
            if not _usable_fx_rate(rate):
                return 0.0   # unconvertible — contributes no flow
        else:
            rate = 1.0
        sign = 1 if tx["transaction_type"] == "BUY" else -1
        return sign * tx["price"] * tx["qty"] * rate

    net_qty = {}
    net_cost = {}  # symbol → netted CAD cost, folded with net_qty below
    last_closes = {}  # symbol → its most recent known close (forward-fill)
    values = []
    costs = []
    flows_by_label = {}  # label → net CAD cash contribution absorbed there
    pending_flows = {}   # symbol → flows absorbed BEFORE it first prices
    tx_index = 0        # next un-applied transaction (advances through
                        # the date-sorted list)
    series_labels = []  # labels actually plotted (leading partials dropped)
    started = False     # has the first fully-priced bar been found?
    any_position_priced = False   # any relevant position priced at a kept bar?
    valuation_degraded = False    # any relevant position stayed unpriced?
    valuation_unpriced = set()    # the tickers that caused the degradation
    for label_index, label in enumerate(labels):
        # Choose which transactions this label should absorb, then apply
        # them BEFORE pricing (a trade dated this bar's day prices at this
        # bar). The list is sorted by date and every label carries a date,
        # so the pointer applies each transaction at the first bar whose
        # date is on-or-before it and never looks back: a Saturday buy
        # lands on the next trading bar, a future-dated trade is never
        # reached, and same-day trades apply at that day's first intraday
        # bar. Order within a day does not matter (quantities and costs are
        # netted before any bar is priced).
        while tx_index < len(transactions) \
                and transactions[tx_index]["transaction_date"] <= label:
            tx = transactions[tx_index]
            tx_index += 1
            net_qty[tx["ticker"]] = net_qty.get(tx["ticker"], 0) + (
                tx["qty"] if tx["transaction_type"] == "BUY" else -tx["qty"]
            )
            net_cost[tx["ticker"]] = (
                net_cost.get(tx["ticker"], 0.0) + tx_cad_cost(tx)
            )
            pending_flows[tx["ticker"]] = (
                pending_flows.get(tx["ticker"], 0.0) + tx_flow(tx)
            )

        # Snap fractional residue to an exact flat. 0.1 + 0.2 − 0.3 is
        # 5.55e-17 shares, not a holding: left alone it would price as a
        # phantom position (a donut wedge, a bogus gain, a crushed TWR
        # base). Snap ONLY the quantity — net_cost keeps the realized
        # cost basis of the closed trade.
        for symbol in net_qty:
            if abs(net_qty[symbol]) <= FLAT_QTY_TOL:
                net_qty[symbol] = 0.0

        # Sum each ticker's held quantity × its close price at this label
        # (× the live rate for USD tickers — one CAD line). Non-USD/CAD
        # ledger currencies are treated like an unavailable rate: their
        # holdings contribute 0 rather than a wrong currency's number.
        total = 0.0
        label_priced = False
        label_unpriced = []   # relevant symbols this label could not price
        for symbol, held in net_qty.items():
            if held == 0:
                continue
            # FORWARD-FILL for days the ticker printed no bar: a holiday
            # on its market, or the unfinalized current-day bar (whose
            # NaN close get_history already drops). A position you still
            # hold is worth its last known close — pricing the gap at 0
            # painted a cliff at the chart's end (and dipped every
            # one-market holiday), implying the holding lost its whole
            # value when the truth is "no fresh price printed yet".
            # Labels walk forward, so last_closes always holds THIS
            # label's most recent known close. A ticker with NO bar at
            # all (dead/delisted — get_history raised) has nothing to
            # carry and contributes 0 as before; one that delists
            # mid-period freezes at its last price — the ledger stays
            # the truth for what is held.
            close = histories[symbol].get(label)
            if close is not None:
                last_closes[symbol] = close
            else:
                close = last_closes.get(symbol)
                if close is None:
                    label_unpriced.append(symbol)
                    continue   # never traded in range → contributes 0
            # A real, finite close (fresh or carried) plus a supported
            # currency is a PRICED input. Anything else is recorded as
            # unpriced AND contributes nothing to the total, so a
            # non-finite or unconvertible value can never reach `values`.
            close_priced = math.isfinite(close)
            currency = currency_by_symbol.get(symbol)
            if currency == "USD":
                # An unusable live rate (None, non-finite, or <= 0) cannot
                # honestly convert a USD close. Leave the holding unpriced
                # and contribute 0 — never multiply by 0/NaN/Inf and add
                # that as if it were a CAD value.
                if not _usable_fx_rate(live_rate):
                    label_unpriced.append(symbol)
                    continue
                close *= live_rate
            elif currency != "CAD":
                label_unpriced.append(symbol)
                continue       # unsupported currency — contributes 0
            if not close_priced:
                label_unpriced.append(symbol)
                continue
            label_priced = True
            total += held * close

        # Never START the line on a partial total. A position carried into
        # the window has no earlier close to forward-fill, so if its first
        # bar is on a later label (its market was closed, or its intraday
        # series simply starts later that day), this label cannot price it.
        # Skip leading labels until every carried-in ticker with in-window
        # data has started trading. A ticker bought ON this label is a new
        # position (its flow waits for its first price), so it blocks only
        # while nothing else prices — that keeps a new same-day buy from
        # hiding the morning line. The comparison uses the FULL label, not
        # just its date, so a 10:30 intraday first bar also trims the
        # earlier same-day bars instead of keeping them unpriced; a ticker
        # with no bars at all (dead/delisted) still contributes 0 and never
        # blocks the start.
        #
        # BOUND the wait twice, so a DATA gap can never be mistaken for a
        # market holiday:
        #   * only wait while the missing bar is within LEADING_TRIM_GRACE_DAYS
        #     — a CAD/USD holiday cannot hide a price for longer than a long
        #     weekend, so a ticker whose history starts weeks later (a
        #     stale/renamed symbol, a thin-data provider gap) must fall
        #     back to the old "contributes 0" behavior instead of trimming
        #     the whole chart away.
        #   * keep at least two plotted points — a one-point daily series
        #     reads as a blank chart and makes TWR null.
        if not started:
            label_date = label[:10]
            grace_end = (
                date.fromisoformat(label_date)
                + timedelta(days=LEADING_TRIM_GRACE_DAYS)
            ).isoformat()
            labels_after = len(labels) - 1 - label_index
            priced_anything = any(
                held != 0 and symbol in last_closes
                for symbol, held in net_qty.items()
            )
            if labels_after >= 2 and any(
                held != 0
                and symbol not in last_closes
                and label < first_bar_label.get(symbol, "")
                and first_bar_date.get(symbol, "") <= grace_end
                and (
                    not priced_anything
                    or first_tx_by_symbol.get(symbol, "") < label_date
                )
                for symbol, held in net_qty.items()
            ):
                # This label is discarded, so nothing here can be priced or
                # flushed. Forget a flat symbol's stale close and trapped
                # flows now: a round-trip or close on a trimmed bar must
                # not leak into a later reopen (neither a months-old close
                # to price against nor a net flow dumped onto a future
                # bar).
                for symbol in net_qty:
                    if net_qty.get(symbol, 0.0) == 0.0:
                        last_closes.pop(symbol, None)
                        pending_flows.pop(symbol, None)
                continue
            started = True

        # This label is KEPT, so its pricing inputs now count toward the
        # response's availability. Discarded leading labels (above) never
        # reach here — their gaps are the existing leading trim, not a
        # degraded valuation. A same-day new position whose later bar on
        # that date resolves is deferred, not degraded.
        if label_priced:
            any_position_priced = True
        for symbol in label_unpriced:
            if not same_day_deferral(symbol, label):
                valuation_degraded = True
                # Keep every culprit, not just the first: the notice names
                # them so the user knows which holding to fix.
                valuation_unpriced.add(symbol)
        series_labels.append(label)
        values.append(total)

        # Netted cost basis at this LABEL = the sum of every ticker's
        # fold so far. Flat between transactions, steps at each buy/sell
        # — a buy pushes it up, a sell pulls it down. A short's cost can
        # go negative (recouped more than paid); that's honest, matching
        # the summary strip's own negative-cost-basis semantics.
        costs.append(sum(net_cost.values()))

        # Flush every held symbol's pending flows at the first label where
        # that symbol has a measured price (a bar now, or a carried-forward
        # last close). `last_closes` is the same "this symbol's value is
        # real at this label" marker the value walk used just above, so a
        # flow is removed on exactly the bar its value enters — no earlier.
        # A symbol that never prices here stays in `pending_flows` forever,
        # so its flows are never removed (the mirror rule, now per-bar).
        for symbol in [s for s in pending_flows if s in last_closes]:
            flow = pending_flows.pop(symbol)
            if flow:
                flows_by_label[label] = (
                    flows_by_label.get(label, 0.0) + flow
                )

        # A snapped-flat symbol has no value at this label. Forget its
        # carried-forward close so a later reopen cannot price against a
        # stale one, and drop any flows still pending for a symbol that
        # never priced at all (a round-trip on an unpriced ticker). The
        # flush above already ran for every symbol that had a close, so
        # popping both is safe and simple.
        for symbol in net_qty:
            if net_qty.get(symbol, 0.0) == 0.0:
                last_closes.pop(symbol, None)
                pending_flows.pop(symbol, None)

    # The plotted series may start later than the fetched axis (see the
    # leading-edge guard above). Values, costs, flows and every consumer
    # below (TWR, comparisons) must share that same trimmed label list.
    labels = series_labels

    # Time-weighted return: chain the value line with each bar's cash
    # flow removed. Label-keyed flows are aligned to the label order,
    # then the pure helper does the chaining — bar 0's flow is the
    # BASE and is ignored by design. index_values may be SHORTER than
    # labels (truncation) or null (nothing computable) — honest states,
    # never a 0/0 NaN.
    flows = [flows_by_label.get(label, 0.0) for label in labels]
    index_values, twrr_pct = _time_weighted_return(values, flows)

    # The TWR index starts at the first bar with a positive base and pads
    # earlier bars with None. Benchmarks must share that axis: None before
    # twr_start, rebased to 100 exactly at twr_start (a carried-forward
    # close anchors a benchmark whose market was closed that day). When
    # the index is null there is no TWR start, so the benchmark keeps the
    # full-label rebase (twr_start = 0).
    twr_start = 0
    if index_values is not None:
        twr_start = next(
            (i for i, value in enumerate(index_values) if value is not None),
            0,
        )

    def benchmark_values(symbol):
        """Rebase one comparison onto the TWR index's own starting bar."""
        closes = benchmark_histories.get(symbol, {})
        if twr_start == 0:
            return _rebase_series(labels, closes)
        series = _rebase_series(labels, closes)
        anchor = next(
            (value for value in reversed(series[:twr_start + 1])
             if value is not None),
            None,
        )
        if anchor is not None:
            return [None] * twr_start + [
                100.0 * value / anchor if value is not None else None
                for value in series[twr_start:]
            ]
        # No close on or before twr_start: start the benchmark at 100 on
        # its first available bar after twr_start.
        return [None] * twr_start + _rebase_series(
            labels[twr_start:], closes
        )

    payload = {
        "labels": labels, "values": values, "costs": costs,
        "index_values": index_values, "twrr_pct": twrr_pct,
    }
    # Only a degraded chart gets the additive keys: absent means complete.
    valuation_status = None
    if valuation_degraded:
        valuation_status = "partial" if any_position_priced else "unavailable"
        payload["valuation_status"] = valuation_status
        if valuation_unpriced:
            payload["unpriced_symbols"] = sorted(valuation_unpriced)
    if benchmark_symbols:
        payload["benchmarks"] = [
            {
                "symbol": symbol,
                "values": (
                    None if symbol in benchmark_errors
                    else benchmark_values(symbol)
                ),
                "error": benchmark_errors.get(symbol),
            }
            for symbol in benchmark_symbols
        ]
    response = jsonify(payload)
    if valuation_status:
        response.headers["Cache-Control"] = "no-store"
    return response


# ---------------------------------------------------------------------------
# PORTFOLIO SUMMARY — the dashboard header's live numbers: total value,
# today's move, and total return, computed from the ledger + live quotes.
#
# The header's numbers used to be hardcoded mockup data ("$143.96" in the
# template, painted once and never updated). This route is their data
# source, and the first slice of the brief's full "value summary strip".
#
# Two portfolio views, two price sources — deliberately:
#   /api/portfolio/history  prices the portfolio at HISTORY closes
#   /api/portfolio/summary  prices it at LIVE quotes (right now)
# The answers are close but never identical by design: a quote is "the
# last traded price", a daily bar's close is "where that day ended".
#
# CURRENCY (permanent design decision): the summary always displays in
# CAD, regardless of the dashboard's "Show USD in USD" ledger toggle
# (that toggle flips only the ledger; the portfolio total is deliberately
# untouched by it). USD
# amounts convert at the LIVE USDCAD rate (current value = a potential
# sell), while the cost basis converts each transaction at its OWN stored
# fx_rate (a past fact — see _derive_fx_rate). A CAD total gain therefore
# includes currency movement, which is the honest CAD picture.
# ---------------------------------------------------------------------------

def _cad_long_value(held, quote, live_rate):
    """The CAD value of one open long position, or `(None, reason)`.

    This is THE allocation-base valuation, shared by the summary's Ticker
    holdings and every allocation dimension. A position is usable only
    when it has a real quote, a supported USD/CAD currency, a live USD
    rate when needed, and a positive finite CAD value. Everything else is
    named in `excluded` instead of silently shrinking the pie's
    denominator.
    """
    if quote is None:
        return None, "couldn't be priced"
    currency = quote.get("currency")
    if currency not in ("USD", "CAD"):
        return None, f"unsupported currency: {currency}"
    if currency == "USD" and not _usable_fx_rate(live_rate):
        return None, "USDCAD rate unavailable"
    price = quote.get("price")
    if (isinstance(price, bool) or not isinstance(price, (int, float))
            or not math.isfinite(price) or price <= 0):
        return None, "invalid price"
    value = held * price * (live_rate if currency == "USD" else 1.0)
    if not math.isfinite(value) or value <= 0:
        return None, "invalid value"
    return value, None


def _portfolio_summary_data(portfolio_id, request_id):
    """Return the portfolio header's headline numbers as raw floats, in
    CAD.

    Shared by the dashboard route below and the Android widget's
    GET /api/widget/summary (#51), so the two can never disagree. The
    caller has already resolved WHICH portfolio this is (the session hook
    or a widget token); this helper makes no ownership decision and logs
    under the caller's request id.

    No parameters: the ledger decides WHAT is held; live quotes decide
    what it's worth; the live USDCAD rate converts it. Shape of the reply:
        total_value     Σ net_qty × live price × rate (priced tickers)
        day_gain        Σ net_qty × quote.change × rate (today's move)
        day_gain_pct    day_gain ÷ yesterday's value (null if no base)
        total_gain      total_value − cost_basis (realized + unrealized)
        total_gain_pct  total_gain ÷ cost_basis (null if no base)
        cost_basis      Σ (±price × qty + fee) × tx fx — buys paid
                        minus sells recouped, each at ITS day's rate
        unpriced        tickers excluded from ALL sums: quote failed, FX
                        unavailable for a USD holding, or a currency the
                        CAD display doesn't support. A FLAT ticker (net
                        qty ~0) needs no quote and is NOT unpriced: its
                        realized cost still feeds cost_basis/total_gain —
                        unless its transactions are in an unsupported
                        currency, or its unrated USD cost has no live FX
        currency        "CAD" — declared so the frontend can label it
        holdings        the allocation donut's By Ticker slice: one
                        {ticker, value, weight} per priced ticker with a
                        NET-LONG position and a usable positive CAD value,
                        sorted value-DESCENDING; weight is value ÷ (sum of
                        the usable long values), so the wedges close the
                        circle; a short (net qty < 0) counts in total_value
                        but gets NO wedge (it's a bet against, not an
                        allocation); [] when nothing is priced, held long,
                        or held at all
        allocation_coverage
                        {priced_value, classified_weight, unknown_weight,
                        not_applicable_weight} for the Ticker view: the same
                        CAD base the other allocation views use. Ticker is
                        always fully classified, so the last three are
                        1/0/0 when the base is positive and null at zero.
        allocation_excluded
                        one {ticker, reason} per open LONG without a usable
                        CAD value. Flat/short positions are never listed;
                        the headline `unpriced` list keeps its old meaning.
    """
    # The ledger is the source of truth for what is held. Order doesn't
    # matter here — everything below is sums, not a forward walk.
    transactions = db.get_transactions(portfolio_id)

    # Pass 1 — FACTS ONLY (no network): fold every transaction into per-
    # ticker figures.
    #   net_qty:    BUY adds shares, SELL subtracts — the same fold the
    #               history route does, but only the final state matters.
    #   cost_stored: Σ (±price × qty + fee) × stored fx_rate — CAD cost of
    #               every transaction whose rate is a known fact. CAD rows
    #               carry fx_rate 1.0, so one formula serves both.
    #   cost_unrated: Σ (±price × qty + fee) for USD rows whose rate is not
    #               a usable fact: NULL (pre-feature rows, or Yahoo couldn't
    #               answer at insert time) OR a non-finite/non-positive
    #               stored value. Their rate is genuinely unknown — they
    #               convert at the LIVE rate as a documented per-request
    #               fallback.
    #   A buy adds what was PAID including fees; a sell SUBTRACTS net proceeds.
    #   The
    #   gap between today's value and this net figure is the position's
    #   whole lifetime gain (realized + unrealized) in ONE formula.
    net_qty = {}
    cost_stored = {}
    cost_unrated = {}
    unsupported_tx_currency = {}
    for tx in transactions:
        symbol = tx["ticker"]
        sign = 1 if tx["transaction_type"] == "BUY" else -1
        net_qty[symbol] = net_qty.get(symbol, 0) + sign * tx["qty"]
        if tx["currency"] not in ("USD", "CAD"):
            unsupported_tx_currency.setdefault(symbol, tx["currency"])
        if tx["currency"] == "USD" \
                and not _usable_fx_rate(tx["fx_rate"]):
            cost_unrated[symbol] = (
                cost_unrated.get(symbol, 0.0)
                + sign * tx["price"] * tx["qty"] + (tx["fee"] or 0)
            )
        else:
            # USD rows use their stored rate; every other currency uses 1
            # (CAD rows store exactly that; non-USD/CAD rows never reach a
            # cost that matters — they're excluded from all sums below).
            rate = tx["fx_rate"] if tx["currency"] == "USD" else 1.0
            cost_stored[symbol] = (
                cost_stored.get(symbol, 0.0)
                + (sign * tx["price"] * tx["qty"]
                   + (tx["fee"] or 0)) * rate
            )

    # (An empty ledger falls through this loop and returns all zeros +
    # null pcts below — a normal state, not an error, same rule as the
    # history route. No special case needed.)

    # One quote per UNIQUE ticker — the same dedup as list_transactions
    # (30 trades in one ticker pay for exactly one quote; the 120s cache
    # makes repeats free). Per-symbol resilience, the same rule as
    # everywhere quotes are fetched: a dead ticker goes into "unpriced"
    # and contributes to NOTHING — not value, not day move, not cost
    # basis. Excluding it from the cost basis too is what keeps every
    # number describing the SAME priced-only slice of the portfolio
    # (adding its cost but not its value would fake a loss that never
    # happened). The frontend surfaces the gap via a tooltip.
    # One quote per UNIQUE ticker, fetched in parallel — same pattern
    # as portfolio_history and the other quote endpoints.
    def fetch_summary_quote(symbol):
        try:
            return symbol, get_quote(symbol), None
        except Exception as exc:
            # Wide catch on purpose: yfinance fails in many ways, and
            # the ledger's facts still stand — degrade, never 500.
            # TIER 1: this log line is the only trace a dead ticker
            # leaves (on screen it's just absent from the totals).
            return symbol, None, type(exc).__name__

    # Flat tickers need no quote (Pass 2 states their realized cost from
    # ledger facts alone), so only open positions are fetched/logged.
    fetch_symbols = [
        symbol for symbol, held in net_qty.items()
        if abs(held) > FLAT_QTY_TOL
    ]
    quotes = {}
    quote_failures = []
    _fx_needed_summary = any(
        tx["currency"] == "USD"
        and tx["ticker"] not in unsupported_tx_currency
        for tx in transactions
    )
    live_rate = None
    _fx_error_summary = None
    _fx_prefetched_summary = False
    _deadline = time.monotonic() + _UPSTREAM_DEADLINE_SECONDS
    if fetch_symbols or _fx_needed_summary:
        _workers = min(8, len(fetch_symbols) + (1 if _fx_needed_summary else 0))
        pool = ThreadPoolExecutor(max_workers=max(1, _workers))
        try:
            _fx_fut = _submit(pool, _fetch_live_fx) if _fx_needed_summary else None
            if _fx_needed_summary:
                _fx_prefetched_summary = True
            _futures = {
                s: _submit(pool, fetch_summary_quote, s) for s in fetch_symbols}
            for symbol, _fut in _futures.items():
                try:
                    _sym, quote, error_type = _result_before_deadline(
                        _fut, _deadline)
                except (TimeoutError, FuturesTimeoutError):
                    quotes[symbol] = None
                    quote_failures.append((symbol, "TimeoutError"))
                    continue
                quotes[_sym] = quote
                if error_type is not None:
                    quote_failures.append((symbol, error_type))
            if _fx_fut is not None:
                try:
                    live_rate, _fx_error_summary = _result_before_deadline(
                        _fx_fut, _deadline)
                except (TimeoutError, FuturesTimeoutError):
                    live_rate, _fx_error_summary = None, "TimeoutError"
        finally:
            # wait=False: a stalled worker must not hold this request thread
            # past the deadline (the context-manager exit would block).
            pool.shutdown(wait=False, cancel_futures=True)
    if _fx_prefetched_summary:
        _log_fx_degraded("portfolio_summary", request_id, _fx_error_summary)

    _log_aggregate_degradation(
        "market_quotes_degraded", "portfolio_summary", len(fetch_symbols),
        len(fetch_symbols) - len(quote_failures), quote_failures,
    )

    def _snapped_unrated_cost(symbol):
        value = cost_unrated.get(symbol, 0.0)
        return 0.0 if abs(value) <= FLAT_QTY_TOL else value

    needs_live_rate = any(
        _snapped_unrated_cost(symbol) != 0.0
        for symbol in net_qty if symbol not in unsupported_tx_currency
    ) or any(
        quote is not None and quote["currency"] == "USD"
        for symbol, quote in quotes.items()
        if symbol not in unsupported_tx_currency
    )
    if needs_live_rate and not _fx_prefetched_summary:
        # Quote currency differed from stored and was not prefetched.
        # Bound by the same overall deadline as the main pool above.
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            _fx_fut = _submit(pool, _fetch_live_fx)
            try:
                live_rate, _fx_err = _result_before_deadline(
                    _fx_fut, _deadline)
            except (TimeoutError, FuturesTimeoutError):
                live_rate, _fx_err = None, "TimeoutError"
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        _log_fx_degraded("portfolio_summary", request_id, _fx_err)
    elif needs_live_rate and _fx_prefetched_summary:
        pass  # never retry a failed prefetched FX call

    # Pass 2 — price the priced slice in CAD. held == 0 (fully-sold
    # ticker) contributes 0 to value and day move, but its net cost still
    # feeds cost_basis — which is exactly how a realized gain (bought
    # low, sold high, nothing left) shows up in total_gain.
    total_value = 0.0
    day_gain = 0.0
    cost_basis = 0.0
    unpriced = []
    holdings = []
    allocation_excluded = []
    for symbol, held in net_qty.items():
        if abs(held) <= FLAT_QTY_TOL:
            # Flat: no quote was fetched and none is needed — the realized
            # gain is a ledger fact. Unsupported tx currency, or an unrated
            # cost with no usable live rate, leaves no honest CAD cost.
            if symbol in unsupported_tx_currency:
                unpriced.append(symbol)
                continue
            unrated = _snapped_unrated_cost(symbol)
            if unrated != 0.0 and not _usable_fx_rate(live_rate):
                unpriced.append(symbol)
                continue
            flat_cost = (
                cost_stored.get(symbol, 0.0)
                + (unrated * live_rate if unrated else 0.0)
            )
            if not math.isfinite(flat_cost):
                unpriced.append(symbol)
                continue
            cost_basis += flat_cost
            continue
        if symbol in unsupported_tx_currency:
            # The transaction currency is the root cause whatever the
            # quote side would have said — name it, consistently.
            unpriced.append(symbol)
            if held > FLAT_QTY_TOL:
                reason = ("unsupported currency: "
                          f"{unsupported_tx_currency[symbol]}")
                allocation_excluded.append({"ticker": symbol,
                                            "reason": reason})
            continue
        quote = quotes[symbol]
        if quote is None:
            unpriced.append(symbol)
            if held > FLAT_QTY_TOL:
                _, reason = _cad_long_value(held, quote, live_rate)
                allocation_excluded.append({"ticker": symbol,
                                            "reason": reason})
            continue
        # The QUOTE's currency is the live truth (it's the same source the
        # ledger's currency was derived from at insert time). Only USD↔CAD
        # conversion is supported: anything else is excluded, not faked.
        currency = quote["currency"]
        if currency not in ("USD", "CAD"):
            app.logger.warning(
                "event=market_currency_unsupported request_id=%s "
                "operation=portfolio_summary symbol=%r currency=%r",
                request_id, symbol, currency,
            )
            unpriced.append(symbol)
            if held > FLAT_QTY_TOL:
                _, reason = _cad_long_value(held, quote, live_rate)
                allocation_excluded.append({"ticker": symbol,
                                            "reason": reason})
            continue
        if currency == "USD" and not _usable_fx_rate(live_rate):
            unpriced.append(symbol)   # no FX → no honest CAD number
            if held > FLAT_QTY_TOL:
                _, reason = _cad_long_value(held, quote, live_rate)
                allocation_excluded.append({"ticker": symbol,
                                            "reason": reason})
            continue
        unrated = cost_unrated.get(symbol, 0.0)
        if abs(unrated) <= FLAT_QTY_TOL:
            unrated = 0.0
        # An unrated USD cost still needs a usable live rate even when the
        # QUOTE says CAD (the quote's currency decides the VALUE side, not
        # which cost rows are unrated). Without one there is no honest CAD
        # cost, so the whole symbol joins "unpriced" — the same
        # all-or-nothing rule as the quote/FX gates above.
        if currency != "USD" and unrated != 0.0 \
                and not _usable_fx_rate(live_rate):
            unpriced.append(symbol)
            if held > FLAT_QTY_TOL:
                allocation_excluded.append(
                    {"ticker": symbol, "reason": "USDCAD rate unavailable"})
            continue
        value_rate = live_rate if currency == "USD" else 1.0
        # The headline uses this native multiplication. The Ticker wedge
        # below reuses the SAME quote and rate through _cad_long_value, so
        # the two agree for a normal position while the allocation base can
        # still reject a nonpositive/nonfinite CAD value.
        # One value per ticker, computed ONCE: the headline total and the
        # donut's wedge must come from the same number, or a wedge could
        # disagree with the total it claims to be a fraction of.
        try:
            position_value = held * quote["price"] * value_rate
            day_contribution = held * quote["change"] * value_rate
        except (TypeError, ValueError):
            position_value = day_contribution = float("nan")
        cost_contribution = (
            cost_stored.get(symbol, 0.0)
            + (unrated * live_rate if unrated else 0.0)
        )
        # Defense-in-depth (L2): never let a non-finite quote/FX product
        # reach the totals — Flask would emit invalid JSON Infinity/NaN.
        if not (math.isfinite(position_value)
                and math.isfinite(day_contribution)
                and math.isfinite(cost_contribution)):
            app.logger.warning(
                "event=market_quote_nonfinite request_id=%s "
                "operation=portfolio_summary symbol=%r",
                request_id, symbol,
            )
            unpriced.append(symbol)
            if held > FLAT_QTY_TOL:
                allocation_excluded.append({"ticker": symbol,
                                             "reason": "non-finite quote value"})
            continue
        total_value += position_value
        day_gain += day_contribution
        # The donut's per-ticker slice, accumulated in the SAME pass (same
        # quotes, same rate — no refetch). LONG positions only: the donut
        # plots what you HOLD, and a short (net qty < 0 — the ledger's
        # oversell fold opens one deliberately) is a bet AGAINST, not an
        # allocation. A fully-sold ticker (net qty 0) gets NO entry either:
        # a zero-value wedge is invisible clutter at best and a 0/0 weight
        # NaN at worst. The allocation base also requires a usable CAD
        # value (positive, finite, supported currency, FX when needed) so
        # the Ticker view and every other view partition one base.
        if held > 0:
            alloc_value, reason = _cad_long_value(held, quote, live_rate)
            if alloc_value is None:
                allocation_excluded.append({"ticker": symbol,
                                            "reason": reason})
            else:
                holdings.append({"ticker": symbol, "value": alloc_value})
        # Cost: stored-rate amounts pass through; legacy unrated amounts
        # (USD rows with fx_rate NULL) convert at the live rate.
        cost_basis += cost_contribution

    unpriced.sort()  # stable, human-readable order for the tooltip
    allocation_excluded.sort(key=lambda e: e["ticker"])

    # THE DONUT SLICE — weights over the PRICED, LONG-ONLY total. Two
    # exclusions already happened above, each for the same reason from
    # opposite directions:
    #   unpriced ticker → excluded from total_value AND holdings, so a
    #     dead ticker can never inflate the other wedges (a weight over a
    #     phantom denominator would misstate every holding that DID price);
    #   short position → its negative value still counts in total_value
    #     (that netting is the headline's existing, tested math) but gets
    #     NO wedge, so the weights divide by the sum of the LONG values
    #     only — the visible circle closes even when a short is quietly
    #     shrinking the headline.
    # Sorted value-DESCENDING so the donut's legend reads biggest-first —
    # the frontend reads, never re-derives. No zero-division guard is
    # needed past this point: every entry in holdings is a positive value,
    # so the sum is positive whenever the list is non-empty (empty ledger,
    # fully-sold, all-short, or nothing priced → no wedges at all — a
    # weight computed over an empty base is exactly how a NaN reaches
    # JSON, and the NaN contract forbids that).
    holdings.sort(key=lambda entry: entry["value"], reverse=True)
    long_total = sum(entry["value"] for entry in holdings)
    for entry in holdings:
        entry["weight"] = entry["value"] / long_total

    # The Ticker view always classifies every usable long: the ticker IS
    # the key. Coverage still uses the shared object shape so the frontend
    # can paint one component for Ticker and the six dimension views.
    if long_total > 0:
        allocation_coverage = {
            "priced_value": long_total,
            "classified_weight": 1.0,
            "unknown_weight": 0.0,
            "not_applicable_weight": 0.0,
        }
    else:
        allocation_coverage = {
            "priced_value": 0.0,
            "classified_weight": None,
            "unknown_weight": None,
            "not_applicable_weight": None,
        }

    # Percentages need a meaningful BASE to divide by — otherwise the
    # math produces confident-looking nonsense:
    #   day_gain_pct divides by YESTERDAY'S value (today's minus the day
    #     move). With nothing held net, there is no base at all.
    #   total_gain_pct divides by cost basis, which drops to ≤ 0 once
    #     every position is sold (proceeds outweigh payments).
    # null tells the frontend to show the signed amount without a %.
    yesterdays_value = total_value - day_gain
    day_gain_pct = (
        day_gain / yesterdays_value * 100 if yesterdays_value > 0 else None
    )
    total_gain = total_value - cost_basis
    total_gain_pct = (
        total_gain / cost_basis * 100 if cost_basis > 0 else None
    )

    return {
        "total_value": total_value,
        "day_gain": day_gain,
        "day_gain_pct": day_gain_pct,
        "total_gain": total_gain,
        "total_gain_pct": total_gain_pct,
        "cost_basis": cost_basis,
        "unpriced": unpriced,
        "currency": "CAD",
        "holdings": holdings,
        "allocation_coverage": allocation_coverage,
        "allocation_excluded": allocation_excluded,
    }


@app.route("/api/portfolio/summary")
def portfolio_summary():
    """The dashboard header's data. Thin wrapper over the shared helper:
    the session hook resolved g.portfolio_id against the signed-in user."""
    return jsonify(_portfolio_summary_data(g.portfolio_id, g.request_id))


# ---------------------------------------------------------------------------
# WIDGET TOKENS — the Android home-screen widget's scoped read-only access
# (#51).
#
# The problem: a home-screen widget has no browser session; it runs on its
# own schedule and cannot type a password. Handing it the session cookie
# would give it the whole account and make revocation impossible (Flask
# cookies are stateless signed blobs). So the phone mints a narrow
# credential instead, at the moment the user connects the widget:
#
#   POST   /api/widget/tokens          session-auth; names ONE portfolio
#   GET    /api/widget/tokens          session-auth; list for Preferences
#   DELETE /api/widget/tokens/<id>     session-auth; revoke
#   GET    /api/widget/summary         BEARER-ONLY data for the widget
#
# Only the SHA-256 hash is stored; the plaintext is returned exactly once,
# to the phone that created it. The bearer route is in the auth gate's
# exempt set (a widget has no session) and validates the token itself; the
# token is accepted on THAT ROUTE ONLY — every other API still needs a
# session. Tokens never expire, but revoking one, deleting its portfolio,
# or deleting its owner answers 401 immediately afterwards. The token and
# the Authorization header are never logged.
# ---------------------------------------------------------------------------

def _hash_widget_token(token):
    """SHA-256 hex of a bearer token. One-way: the DB holds only this."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _now_iso_utc():
    """Second-resolution ISO-8601 UTC — the tokens table's timestamp text
    (SQLite has no datetime type). Timezone-aware on purpose: display can
    format it without guessing whether a naive value was local or UTC."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _widget_no_store(response):
    """Mark a widget-route response non-cacheable (tokens/payloads)."""
    if isinstance(response, tuple):
        response = app.make_response(response)
    response.headers["Cache-Control"] = "no-store"
    return response


def _widget_origin_denied():
    """True when an Origin header names a different origin than this host.

    Same comparison as _read_telemetry_json; a MISSING Origin is fine
    (the Android widget sends none, and a non-browser client cannot be
    a confused deputy the way a cross-site browser form can).
    """
    origin = request.headers.get("Origin")
    return origin is not None and origin != request.host_url.rstrip("/")


def _touch_widget_token_safely(row):
    """Record last_used_at at most once an hour, never failing the fetch.

    A naive or malformed stored timestamp counts as stale (touch it);
    an aware one younger than an hour is left alone — a widget polls
    often, and a write per poll is wasted disk. A failed touch only
    logs (token id ONLY — never the credential or the header).
    """
    token_id = row["id"]
    last_used = row.get("last_used_at") if hasattr(row, "get") else None
    parsed = None
    if isinstance(last_used, str) and last_used:
        try:
            parsed = datetime.fromisoformat(last_used)
        except ValueError:
            parsed = None
    if parsed is not None and parsed.tzinfo is not None:
        age = datetime.now(timezone.utc) - parsed
        # 0 <= age < 1h is fresh. A FUTURE timestamp (age < 0, e.g. clock
        # skew) counts as stale too, so it refreshes instead of freezing.
        if timedelta(0) <= age < timedelta(hours=1):
            return
    try:
        db.touch_widget_token(token_id, _now_iso_utc())
    except Exception:
        app.logger.warning(
            "event=widget_token_touch_failed request_id=%s token_id=%s",
            getattr(g, "request_id", "none"), token_id)


def _widget_freshness_fields():
    """Additive H9 freshness fields for widget payloads: when served and
    whether _stale_scope observed any stale cache hit during this request."""
    scope = getattr(g, "_stale_scope", None) or _stale_scope_var.get()
    stale = bool(scope.get("served_stale")) if isinstance(scope, dict) else False
    return {"served_at": int(time.time()), "stale": stale}


def _widget_create_error(exc):
    """Map db.create_widget_token's cap/replace refusals to HTTP."""
    if isinstance(exc, sqlite3.IntegrityError):
        # e.g. the portfolio was deleted between the ownership check and
        # the insert (FK violation) — a 404, not a 500.
        return _widget_no_store(
            (jsonify({"error": "not found"}), 404))
    if str(exc) == "widget_token_cap":
        return _widget_no_store((jsonify({
            "error": "widget token limit reached;"
                     " revoke a token in Preferences first"}), 409))
    if str(exc) == "replace_not_owned":
        return _widget_no_store(
            (jsonify({"error": "token not found"}), 404))
    raise exc


def _widget_portfolio_id(body):
    """A positive integer portfolio_id from a JSON body, or None.

    bool is checked FIRST because `isinstance(True, int)` is True in
    Python — without it, `{"portfolio_id": true}` would be read as id 1.
    The 2**63-1 bound keeps SQLite's signed-64-bit integer binding safe.
    """
    if not isinstance(body, dict):
        return None
    pid = body.get("portfolio_id")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid < 1 \
            or pid > 2**63 - 1:
        return None
    return pid


@app.route("/api/widget/tokens", methods=["GET", "POST"])
def widget_tokens_api():
    """List (GET) or create (POST) widget tokens for the signed-in user.

    Creation takes either `{"portfolio_id": N}` (the portfolio widget) or
    `{"scope": "watchlist"}` (the watchlist widget, #59). The ownership
    check for a portfolio is explicit because this path sits outside the
    portfolio hook's scope. The reply carries the plaintext token ONCE —
    the list endpoint never repeats it.
    """
    if request.method == "GET":
        return _widget_no_store(jsonify(db.list_widget_tokens(g.user["id"])))
    if _widget_origin_denied():
        return _widget_no_store(
            (jsonify({"error": "forbidden origin"}), 403))

    body = request.get_json(silent=True)
    # Optional replace: the phone reconfiguring a widget replaces its
    # CURRENT token in the same write, so creation at the cap still fits
    # and exactly one credential per widget stays live. Absent = create.
    replace_token_id = None
    if isinstance(body, dict) and "replace_token_id" in body:
        raw_replace = body["replace_token_id"]
        if isinstance(raw_replace, bool) or not isinstance(raw_replace, int) \
                or raw_replace < 1 or raw_replace > 2**63 - 1:
            return _widget_no_store((jsonify({
                "error": "replace_token_id must be a positive integer"}), 400))
        replace_token_id = raw_replace

    scope = body.get("scope") if isinstance(body, dict) else None
    if scope == "watchlist":
        if "portfolio_id" in body:
            # Ambiguous: a watchlist token names no portfolio.
            return _widget_no_store((jsonify(
                {"error": "watchlist tokens take no portfolio_id"}), 400))
        token = secrets.token_urlsafe(32)
        created_at = _now_iso_utc()
        try:
            token_id = db.create_widget_token(
                g.user["id"], None, _hash_widget_token(token), created_at,
                scope="watchlist", replace_token_id=replace_token_id)
        except (ValueError, sqlite3.IntegrityError) as exc:
            return _widget_create_error(exc)
        app.logger.info(
            "event=widget_token_created request_id=%s scope=watchlist"
            " token_id=%d", g.request_id, token_id)
        return _widget_no_store((jsonify({
            "id": token_id,
            "token": token,
            "scope": "watchlist",
            "created_at": created_at,
        }), 201))

    # An explicit "portfolio" scope is accepted as a synonym for the
    # portfolio_id path below; any other value is an unknown scope.
    if scope is not None and scope != "portfolio":
        return _widget_no_store((jsonify({"error": "unknown scope"}), 400))

    portfolio_id = _widget_portfolio_id(body)
    if portfolio_id is None:
        return _widget_no_store((jsonify(
            {"error": "portfolio_id must be a positive integer"}), 400))
    portfolio = db.get_portfolio(portfolio_id, g.user["id"])
    if portfolio is None:
        return _widget_no_store(
            (jsonify({"error": "portfolio not found"}), 404))

    token = secrets.token_urlsafe(32)
    created_at = _now_iso_utc()
    try:
        token_id = db.create_widget_token(
            g.user["id"], portfolio["id"], _hash_widget_token(token),
            created_at, replace_token_id=replace_token_id)
    except (ValueError, sqlite3.IntegrityError) as exc:
        return _widget_create_error(exc)
    # Audit without the credential: ids and the portfolio only.
    app.logger.info(
        "event=widget_token_created request_id=%s portfolio_id=%d token_id=%d",
        g.request_id, portfolio["id"], token_id)
    return _widget_no_store((jsonify({
        "id": token_id,
        "token": token,
        "scope": "portfolio",
        "portfolio_id": portfolio["id"],
        "portfolio_name": portfolio["name"],
        "created_at": created_at,
    }), 201))


@app.route("/api/widget/tokens/<int:token_id>", methods=["DELETE"])
def widget_token_api(token_id):
    """Revoke one token. Another user's token reads as a 404, the same
    rule as every other owned row in this file."""
    if _widget_origin_denied():
        return _widget_no_store(
            (jsonify({"error": "forbidden origin"}), 403))
    if token_id > 2**63 - 1:
        # Outside SQLite's signed-64-bit range: no such row can exist,
        # and binding it would raise OverflowError instead of a 404.
        return _widget_no_store(
            (jsonify({"error": "token not found"}), 404))
    if not db.delete_widget_token(token_id, g.user["id"]):
        return _widget_no_store(
            (jsonify({"error": "token not found"}), 404))
    app.logger.info("event=widget_token_revoked request_id=%s token_id=%d",
                    g.request_id, token_id)
    return _widget_no_store(("", 204))


@app.route("/api/widget/summary")
def widget_summary():
    """The portfolio widget's data: one bearer token in, the CAD payload out.

    This route is in AUTH_EXEMPT_ENDPOINTS because a widget has no
    session; the token check below IS the authentication. Only a
    `scope='portfolio'` token is accepted here (#59's watchlist token is
    401). The reply is a
    deliberate SUBSET of the dashboard summary — only what the widget
    paints (no holdings, no cost basis) — and the numbers come from the
    same `_portfolio_summary_data` helper, so the two can never drift.
    An explicit ?portfolio_id= query is ignored: the token names its
    portfolio, and nothing may steer it.
    """
    header = request.headers.get("Authorization", "")
    token = header[len("Bearer "):].strip() if header.startswith("Bearer ") else ""
    row = db.get_widget_token(_hash_widget_token(token)) if token else None
    if (row is None or row["scope"] != "portfolio"
            or row["portfolio_name"] is None):
        # Fail closed: a portfolio token whose portfolio row is gone (only
        # reachable by editing the DB by hand) must not serve zeros.
        return _widget_no_store(
            (jsonify({"error": "authentication required"}), 401))

    data = _portfolio_summary_data(row["portfolio_id"], g.request_id)
    response = jsonify({
        "portfolio_name": row["portfolio_name"],
        "currency": data["currency"],
        "total_value": data["total_value"],
        "day_gain": data["day_gain"],
        "day_gain_pct": data["day_gain_pct"],
        "total_gain": data["total_gain"],
        "total_gain_pct": data["total_gain_pct"],
        "unpriced": data["unpriced"],
        **_widget_freshness_fields(),
    })
    # Touch runs after payload assembly, so it cannot delay computing the
    # payload above; it still runs on this request thread, so a locked DB
    # can add wait here.
    _touch_widget_token_safely(row)
    return _widget_no_store(response)


@app.route("/api/widget/watchlist")
def widget_watchlist():
    """The watchlist widget's data (#59): one bearer token in, the
    watchlist quotes out.

    Same exemption and same self-check as widget_summary. Only a
    `scope='watchlist'` token is accepted here; a portfolio token is 401.
    The reply DELIBERATELY diverges from the session /api/watchlist
    route: through the shared `_watchlist_quotes_payload` helper with
    `for_widget=True` it is capped at 200 symbols (`truncated_count`)
    and quotes carry no company names. The token names its owner, so
    no query can steer it.
    """
    header = request.headers.get("Authorization", "")
    token = header[len("Bearer "):].strip() if header.startswith("Bearer ") else ""
    row = db.get_widget_token(_hash_widget_token(token)) if token else None
    if row is None or row["scope"] != "watchlist":
        return _widget_no_store(
            (jsonify({"error": "authentication required"}), 401))

    payload = _watchlist_quotes_payload(
        row["user_id"], g.request_id, "widget_watchlist", for_widget=True)
    payload.update(_widget_freshness_fields())
    response = jsonify(payload)
    # Touch runs after payload assembly (see widget_summary): it cannot
    # delay computing the payload, but it still runs on this thread.
    _touch_widget_token_safely(row)
    return _widget_no_store(response)


# ---------------------------------------------------------------------------
# GET /api/portfolio/realized — the "Closed sales" table's data source.
#
# Every SELL transaction becomes one row carrying the REALIZED result of
# that sale in CAD: proceeds vs what the sold shares actually cost. This
# is the number the ledger's per-row gain can never give you — that gain
# compares the sell price to YESTERDAY'S close (market noise), while this
# compares it to the position's cost basis (performance).
#
# AVERAGE-COST REPLAY (the one formula that answers "what did I make?"):
#   The ledger is folded oldest-first (date, then id — db.get_transactions
#   returns newest-first, so it's reversed). Per ticker, three running
#   figures: qty, native cost pool, CAD cost pool.
#     BUY  → pool grows:  qty += q;  pools += q × price (+ × fx_rate)
#     SELL → cover min(q, qty) shares at the pool's AVERAGE:
#              realized = covered × (sell_price × fx − avg_cad_cost)
#            pools shrink by the covered shares' average — the leftover
#            shares keep the SAME average for the next sell.
#   Average cost (not FIFO) because it matches the ledger's Avg Cost
#   column and the Canadian ACB convention — one method, everywhere.
#
# NO QUOTE OR FX CALLS: every rate is a STORED FACT (fx_rate captured
# at log time; CAD rows store 1.0). A realized gain is history — it
# cannot go stale, so the money math never waits on Yahoo and never
# needs refreshing. (Names are the one courtesy fetch: get_name
# consults the process-lifetime name cache — one .info per sold ticker
# after a restart; a ticker Yahoo can't name retries after the name
# failure cache's TTL. Only the name can degrade; the money never waits on it.)
#
# SHORTS ARE SYMMETRIC, not special-cased (nothing stops a SELL bigger
# than the position — the summary's net_qty already goes negative):
#   - The covered part realizes normally.
#   - The excess opens a SHORT whose basis is the sell price (the pools
#     go negative with the qty — one uniform "average = pool ÷ qty").
#   - A later BUY covering the short realizes (short basis − buy price).
#     That gain is earned on a BUY event, so NO row carries it — but
#     total_realized (the fold's full sum) must. Rows ⊂ total is the
#     documented divergence, locked by test_realized.py.
#
# RECOMPUTE-ON-READ (same philosophy as /api/portfolio/summary): nothing
# is stored, so editing an old BUY through the PUT route retroactively
# rewrites realized history — the honest consequence of an editable
# ledger. Replay cost is a few hundred in-memory operations.
#
# DEGRADATION, NEVER FABRICATION: a row's CAD math needs every leg of its
# position to carry a known rate. A NULL fx_rate (pre-feature rows, or
# Yahoo couldn't answer at log time) or an unsupported currency (only
# USD↔CAD is supported, permanent rule) makes the pool's CAD value
# unknowable: the row keeps its FACTS (native prices, qty, dates) but
# realized/pct go null with a reason, and one degraded row poisons
# total_realized to null — a partial sum that looks complete is a lie.
# The flag follows the POSITION LIFECYCLE: it clears when the pool
# returns to flat, so a fresh position after a degraded one computes
# normally. Native math (avg cost in the security's own currency) never
# degrades — currency purity means fx plays no part in it.
# ---------------------------------------------------------------------------

@app.route("/api/portfolio/realized")
def portfolio_realized():
    """Return one row per SELL with its realized CAD result, newest first.

    Shape of the reply:
        currency        "CAD" — declared so the frontend can label it
        total_realized  the fold's full realized sum in CAD — including
                        short-cover gains no row carries. null when ANY
                        row is degraded (never a partial sum).
        rows[]          newest-first, one per SELL transaction:
            id               the SELL transaction's id
            ticker / name    identity (name null when Yahoo can't say)
            transaction_date the SELL's date
            qty              shares sold (the FULL sell, even when only
                             part was covered)
            currency         the security's native currency
            price            native sell price
            avg_cost         native average cost of the covered shares
            avg_cost_fx      fx-weighted average CAD rate of those shares
            realized         CAD gain (proceeds − basis); null = degraded
            realized_pct     realized ÷ basis × 100; null when basis ≤ 0
            degraded         null, or a human-readable reason
    """
    include_names, _err = _parse_bool_param(
        request.args.get("include_names"), "include_names")
    if _err is not None:
        return _err

    transactions = db.get_transactions(g.portfolio_id)
    transactions.reverse()  # the replay runs oldest-first

    def stored_rate(tx):
        """The transaction's STORED CAD conversion fact, or None when it
        is genuinely unknowable. CAD rows carry fx_rate 1.0 by convention;
        USD rows carry the USDCAD close of their day (or NULL for legacy
        rows); anything else was never supported — None, not a fake 1:1."""
        if tx["currency"] == "CAD":
            return 1.0
        if tx["currency"] == "USD":
            return tx["fx_rate"]
        return None

    def unrated_reason(tx):
        """Why a leg's CAD rate is unknowable — surfaced verbatim in the
        degraded row's tooltip, so the ledger can be fixed at the source."""
        if tx["currency"] == "USD":
            return (f"missing fx_rate on {tx['transaction_date']} "
                    f"{tx['transaction_type']}")
        return f"unsupported currency: {tx['currency']}"

    # Per-ticker replay state. rated/reason: whether the CAD pool's value
    # is exactly known (an unrated leg entering the pool flips it False
    # until the position goes flat — degradation follows the lifecycle).
    positions = {}
    rows = []
    fold_total = 0.0
    # An unrated leg whose gain is unknowable even in principle (an
    # unrated BUY covering a short) can't degrade any row — it books no
    # row at all — but it makes the TOTAL unverifiable. This flag nulls it.
    total_uncertain = False

    for tx in transactions:
        pos = positions.setdefault(tx["ticker"], {
            "qty": 0.0, "cost_native": 0.0, "cost_cad": 0.0,
            "rated": True, "reason": None,
        })
        q = tx["qty"]
        price = tx["price"]
        fee_per_share = (tx["fee"] or 0) / q
        buy_unit = price + fee_per_share
        sell_unit = price - fee_per_share
        rate = stored_rate(tx)
        is_buy = tx["transaction_type"] == "BUY"
        qty_before = pos["qty"]

        if is_buy:
            # Covering an existing short first: the covered shares realize
            # (short basis − buy price). Buys emit no row, so this gain
            # lives only in fold_total — or, when the rate is unknown,
            # nowhere we can vouch for.
            if qty_before < 0:
                covered = min(q, -qty_before)
                if rate is not None and pos["rated"]:
                    fold_total += covered * (
                        pos["cost_cad"] / qty_before - buy_unit * rate
                    )
                else:
                    total_uncertain = True
                if pos["rated"]:
                    # The CAD side of the short shrinks only when its
                    # basis is exactly known — an unrated pool's CAD
                    # value is garbage and stays untouched until the
                    # flat wipe.
                    pos["cost_cad"] += covered * (
                        pos["cost_cad"] / qty_before
                    )
                # The NATIVE side shrinks UNCONDITIONALLY: currency
                # purity makes it exact even when the CAD pool is not.
                # Gating it on rated let an unrated short's stale basis
                # leak into later rows' avg_cost — a corrupted "fact"
                # (regression locked by
                # test_covering_buy_shrinks_unrated_short_native_pool).
                ps_native = pos["cost_native"] / qty_before
                pos["cost_native"] += covered * ps_native
                pos["qty"] = qty_before + covered
                q -= covered
            # Any remainder (or the whole buy, when no short existed)
            # joins — or opens — the long pool.
            if q > 0:
                pos["qty"] += q
                pos["cost_native"] += q * buy_unit
                if rate is not None:
                    pos["cost_cad"] += q * buy_unit * rate
                else:
                    # Unrated cost entering the pool: the pool's CAD value
                    # is no longer exactly known until it goes flat.
                    pos["rated"] = False
                    pos["reason"] = unrated_reason(tx)
        else:
            # ---- SELL: emit one row (this IS the closed sale) ----
            row = {
                "id": tx["id"],
                "ticker": tx["ticker"],
                "name": None,          # attached after the fold
                "transaction_date": tx["transaction_date"],
                "qty": q,
                "currency": tx["currency"],
                "price": price,
                "avg_cost": sell_unit,  # short-opening fallback
                "avg_cost_fx": rate,
                "realized": None,
                "realized_pct": None,
                "degraded": None,
            }
            if qty_before > 0:
                covered = min(q, qty_before)
                ps_native = pos["cost_native"] / qty_before
                ps_cad = (
                    pos["cost_cad"] / qty_before if pos["rated"] else None
                )
                row["avg_cost"] = ps_native
                row["avg_cost_fx"] = (
                    pos["cost_cad"] / pos["cost_native"]
                    if pos["rated"] and pos["cost_native"] != 0 else None
                )
                if pos["rated"] and rate is not None:
                    basis_cad = covered * ps_cad
                    realized = covered * sell_unit * rate - basis_cad
                    fold_total += realized
                    row["realized"] = realized
                    # A percentage needs a meaningful base to divide by
                    # (same rule as the summary route's gain pcts).
                    row["realized_pct"] = (
                        realized / basis_cad * 100 if basis_cad > 0 else None
                    )
                else:
                    row["degraded"] = (
                        pos["reason"] if not pos["rated"]
                        else unrated_reason(tx)
                    )
                # Pool bookkeeping is independent of the row's degradation:
                # the covered shares leave at their KNOWN average, so the
                # remaining pool stays exactly known (rated pools stay
                # rated even when THIS sell's proceeds were unrated).
                pos["qty"] = qty_before - covered
                pos["cost_native"] -= covered * ps_native
                if pos["rated"]:
                    pos["cost_cad"] -= covered * ps_cad
                q -= covered
            else:
                # Nothing held: the whole sell opens/extends a short. It
                # realizes NOTHING at this moment (the short's basis is
                # its own price) — zero is an exact answer, not a gap.
                if pos["rated"] and rate is not None:
                    row["realized"] = 0.0
                else:
                    row["degraded"] = (
                        pos["reason"] if not pos["rated"]
                        else unrated_reason(tx)
                    )
            # Everything beyond the held shares (or the whole sell, when
            # nothing was held) opens/extends a short: basis = sell price.
            # The pools go negative with the qty — the uniform
            # "average = pool ÷ qty" identity keeps working.
            if q > 0:
                pos["qty"] -= q
                pos["cost_native"] -= q * sell_unit
                if rate is not None:
                    pos["cost_cad"] -= q * sell_unit * rate
                else:
                    pos["rated"] = False
                    pos["reason"] = unrated_reason(tx)
            rows.append(row)

        # Going flat wipes the ancestry: a fresh position is judged fresh
        # (locked by test_degradation_follows_position_lifecycle). The
        # check is a TOLERANCE, not == 0: fractional qtys (the importer's
        # 6-decimal flagship input) leave binary residue — 0.1 + 0.2 − 0.3
        # is 5.55e-17 — and an exact check would glue an unrated ancestry
        # to the ticker forever, poisoning every later row and the total
        # (regression locked by test_fractional_positions_still_go_flat).
        # The comparison is INCLUSIVE and the quantity is written back as
        # exactly 0.0, so boundary dust cannot leak into a later position.
        if abs(pos["qty"]) <= FLAT_QTY_TOL:
            pos["qty"] = 0.0
            pos["cost_native"] = 0.0
            pos["cost_cad"] = 0.0
            pos["rated"] = True
            pos["reason"] = None

    # Names come from the process-lifetime name cache (market_data caches
    # successes; one .info per sold ticker after a restart, retried per
    # poll while Yahoo can't answer — the ONLY network this endpoint can
    # touch, and it never gates the money math). A ticker Yahoo can't
    # name keeps its full row: name null is cosmetic, not a gap in the
    # numbers.
    #
    # The lookups run in a SMALL bounded pool: a ledger with many distinct
    # sold tickers used to wait for the sum of every slow .info call. Four
    # workers overlap those waits without flooding Yahoo. Names attach in
    # one pass afterwards, keeping row order and the null fallback.
    sold_tickers = sorted({row["ticker"] for row in rows})
    names = {}
    if sold_tickers and include_names:

        def fetch_name(ticker):
            try:
                return ticker, get_name(ticker)
            except Exception:
                return ticker, None

        with ThreadPoolExecutor(
            max_workers=min(len(sold_tickers), 4)
        ) as pool:
            for ticker, name in pool.map(fetch_name, sold_tickers):
                names[ticker] = name

    for row in rows:
        row["name"] = names.get(row["ticker"])

    rows.reverse()  # replay was oldest-first; display newest-first

    return jsonify({
        "currency": "CAD",
        "names_included": include_names,
        "total_realized": (
            None if total_uncertain
            or any(row["degraded"] for row in rows)
            else fold_total
        ),
        "rows": rows,
    })


# ---------------------------------------------------------------------------
# ALLOCATION DONUT — multi-dimension slicing of the portfolio value.
#
# The dashboard's donut card offers 7 views: By Ticker (the summary's
# holdings slice) plus sector, country, type, asset class, company size
# and trading currency here. Every view partitions ONE base: the CAD value
# of priced, positive, open-long holdings. The base is computed before any
# metadata lookup, so a profile failure moves a holding to Unknown rather
# than shrinking the denominator.
#
# Each slice carries a status: "classified" (real key), "unknown" (the
# characteristic applies but data is missing) or "not_applicable" (the
# characteristic does not fit the instrument). Synthetic keys are the
# canonical "Unknown" and "n/a"; the status is what distinguishes them
# from a provider category that happens to share the name.
#
# DATA SOURCE: trading currency classifies off the quote's own currency
# (zero extra network). The other dimensions consult get_profile()
# (market_data.py) — one Ticker.info call per ticker, process-lifetime
# cached (the name-cache pattern). Missing metadata becomes a visible
# synthetic wedge with a plain reason, never a fabricated category.
#
# COMPANY SIZE: USD market caps convert at the live rate so all buckets
# are CAD-consistent. Thresholds: Large ≥ $10B CAD, Mid $2–10B,
# Small < $2B. Only direct equities use a company cap; known non-equity
# instruments are n/a (an ETF's AUM or crypto's cap is not a company
# size), and an unknown type or a stock without a cap is Unknown.
#
# EXCLUDED LIST: only a long holding without a usable CAD value (dead
# quote, unsupported currency, missing USD rate, nonpositive/nonfinite
# value) lands in `excluded` with {ticker, reason}. Flat/short positions
# are filtered out before quote work and never appear. Priced holdings
# with a missing/inapplicable share land in `unclassified` instead.
# ---------------------------------------------------------------------------

# Market-cap bucket thresholds (CAD). USD caps convert at the live rate
# before bucketing, so the thresholds are currency-agnostic.
_CAP_LARGE = 10_000_000_000   # ≥ $10B CAD
_CAP_MID = 2_000_000_000      # ≥ $2B CAD
# Small = everything below $2B CAD


def _cap_bucket(market_cap_cad):
    """Classify a CAD-converted market cap into a human-readable bucket.
    Returns the bucket label, or None if the cap is missing."""
    if market_cap_cad is None:
        return None
    if market_cap_cad >= _CAP_LARGE:
        return "Large"
    if market_cap_cad >= _CAP_MID:
        return "Mid"
    return "Small"


# The two synthetic wedge labels for dimensions where a holding cannot be
# cleanly classified. `n/a` = the concept does not apply to the instrument
# (a commodity fund has no country; crypto has no sector); `Unknown` = the
# concept applies but the data is missing (an ETF's country). Both are real,
# visible slices so a wedge never silently drops a holding the way the old
# "excluded" path did. Country/Sector/Asset class can also be assigned by
# hand; Type/Company size/Trading currency stay derived.
NA_WEDGE = "n/a"
UNKNOWN_WEDGE = "Unknown"

# The status is what makes the synthetic wedges machine-readable. A real
# label named "Unknown" (a user override, say) still becomes the canonical
# synthetic key; the status distinguishes the reason from a provider's own
# category name.
CLASSIFIED_STATUS = "classified"
UNKNOWN_STATUS = "unknown"
NOT_APPLICABLE_STATUS = "not_applicable"

_FUND_TYPES = frozenset(("ETF", "MUTUALFUND"))
_KNOWN_NON_EQUITY_TYPES = frozenset((
    "ETF", "MUTUALFUND", "CRYPTOCURRENCY", "FUTURE", "CURRENCY",
    "INDEX", "BOND",
))
# Asset-mix labels that prove a non-stock sleeve for the Sector view.
# Preferred / Real Estate / Other are deliberately absent: they are not
# proof that a holding is outside the Sector definition.
_CONFIRMED_NON_STOCK_MIX_LABELS = (
    "Bonds", "Cash", "Convertible", "Commodities", "Crypto",
)
# Fund sleeves with no country at all. A fund's own reported country is a
# domicile, never an issuer country, and is ignored.
_COUNTRYLESS_MIX_LABELS = ("Commodities", "Crypto")
_ASSET_CLASS_DIRECT_MAP = {
    "EQUITY": "Stocks", "CRYPTOCURRENCY": "Crypto",
    "FUTURE": "Commodities", "CURRENCY": "Cash", "BOND": "Bonds",
}
_SYNTHETIC_OVERRIDE_LABELS = {
    "unknown": (UNKNOWN_WEDGE, UNKNOWN_STATUS),
    "n/a": (NA_WEDGE, NOT_APPLICABLE_STATUS),
    "not applicable": (NA_WEDGE, NOT_APPLICABLE_STATUS),
}
_MIX_EPSILON = 1e-9
# Yahoo reports fractions; a tiny cumulative rounding overage is shaved,
# a material one is not. The market-data layer already validates this, but
# the route defends itself against a malformed injected profile too.
_MIX_ROUNDING_CEILING = 1.001


def _override_parts(override):
    """A stored override ({label: fraction}) as
    [(key, fraction, status, reason)].

    Defensive: a non-numeric or non-positive entry is dropped so a corrupted
    row can never inject a NaN weight into the donut. Manual labels are
    trimmed and case-folded only to find the reserved synthetic names; other
    labels keep the existing whole-mix semantics (the route normalizes them
    to 1 before storage).
    """
    if not override:
        return None
    parts = []
    for label, fraction in override.items():
        if (isinstance(fraction, bool)
                or not isinstance(fraction, (int, float))
                or not math.isfinite(fraction)
                or fraction <= 0):
            continue
        if not isinstance(label, str):
            continue
        clean = label.strip()
        synthetic = _SYNTHETIC_OVERRIDE_LABELS.get(clean.casefold())
        if synthetic is not None:
            parts.append((synthetic[0], float(fraction), synthetic[1], None))
        elif clean:
            parts.append((clean, float(fraction), CLASSIFIED_STATUS, None))
    return parts or None


def _validated_mix(raw):
    """Return `(parts, invalid)` for a provider/reported mix.

    `parts` is {label: fraction} with positive finite weights summing to
    1 or less, or None when the mix is absent/empty. `invalid` is True
    when a populated cell is malformed, negative, non-finite, or the raw
    total is materially above 1. A tiny rounding overage (≤ 0.1%) is
    scaled down; a deficit is never scaled up.
    """
    if raw is None or raw == {}:
        return None, False
    if not isinstance(raw, dict):
        return None, True
    parts = {}
    total = 0.0
    for label, weight in raw.items():
        if not isinstance(label, str) or not label.strip():
            return None, True
        if (isinstance(weight, bool)
                or not isinstance(weight, (int, float))
                or not math.isfinite(weight)
                or weight < 0):
            return None, True
        if weight > 0:
            parts[label] = parts.get(label, 0.0) + float(weight)
            total += float(weight)
    if not parts or total <= 0:
        return None, False
    if total > _MIX_ROUNDING_CEILING:
        return None, True
    if total > 1.0:
        parts = {label: weight / total
                 for label, weight in parts.items()}
    return parts, False


def _fund_asset_class_parts(asset_mix):
    mix, invalid = _validated_mix(asset_mix)
    if invalid:
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                 "unusable fund asset-class data")]
    if not mix:
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                 "no asset-class data")]
    parts = [(label, weight, CLASSIFIED_STATUS, None)
             for label, weight in mix.items()]
    total = sum(weight for _, weight, _, _ in parts)
    if total < 1.0 - _MIX_EPSILON:
        parts.append((UNKNOWN_WEDGE, 1.0 - total, UNKNOWN_STATUS,
                      "incomplete asset-class data"))
    return parts


def _fund_country_parts(asset_mix):
    mix, invalid = _validated_mix(asset_mix)
    if invalid:
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                 "unusable fund asset-class data")]
    if not mix:
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS, "no country data")]
    countryless = sum(mix.get(label, 0.0)
                      for label in _COUNTRYLESS_MIX_LABELS)
    parts = []
    if countryless > _MIX_EPSILON:
        parts.append((NA_WEDGE, countryless, NOT_APPLICABLE_STATUS,
                      "country not applicable"))
    remainder = 1.0 - countryless
    if remainder > _MIX_EPSILON:
        parts.append((UNKNOWN_WEDGE, remainder, UNKNOWN_STATUS,
                      "no country data"))
    return parts or [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                      "no country data")]


def _fund_sector_parts(asset_mix, sector_mix):
    mix, invalid = _validated_mix(asset_mix)
    if invalid:
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                 "unusable fund asset-class data")]
    if not mix:
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                 "no asset-class data")]
    stock_sleeve = mix.get("Stocks", 0.0)
    non_stock = sum(mix.get(label, 0.0)
                    for label in _CONFIRMED_NON_STOCK_MIX_LABELS)
    sector, sector_invalid = _validated_mix(sector_mix)
    parts = []
    classified_stock = 0.0
    sector_reason = None
    if sector_invalid:
        sector_reason = "unusable fund sector data"
    elif sector:
        for label, weight in sector.items():
            share = weight * stock_sleeve
            if share > _MIX_EPSILON:
                parts.append((label, share, CLASSIFIED_STATUS, None))
                classified_stock += share
        if stock_sleeve - classified_stock > _MIX_EPSILON:
            sector_reason = "incomplete sector data"
    elif stock_sleeve > _MIX_EPSILON:
        sector_reason = "no sector data"
    # The part of the stock sleeve the sector report did not cover.
    stock_gap = stock_sleeve - classified_stock
    if stock_gap > _MIX_EPSILON and sector_reason is not None:
        parts.append((UNKNOWN_WEDGE, stock_gap, UNKNOWN_STATUS,
                      sector_reason))
    # Confirmed non-stock sleeves are outside the Sector definition.
    if non_stock > _MIX_EPSILON:
        parts.append((NA_WEDGE, non_stock, NOT_APPLICABLE_STATUS,
                      "sector not applicable to non-equity holdings"))
    # Whatever is left is neither a confirmed stock nor a confirmed
    # non-stock sleeve: Preferred / Real Estate / Other, or an unreported
    # part of the fund.
    remainder = 1.0 - stock_sleeve - non_stock
    if remainder > _MIX_EPSILON:
        parts.append((UNKNOWN_WEDGE, remainder, UNKNOWN_STATUS,
                      "incomplete asset-class data"))
    return parts or [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                      "no sector data")]


def _classify_company_size(profile, currency, live_rate):
    """Company-size (cap) parts for one priced long."""
    quote_type = profile.get("quote_type")
    if quote_type == "EQUITY":
        market_cap = profile.get("market_cap")
        if (market_cap is not None
                and not isinstance(market_cap, bool)
                and isinstance(market_cap, (int, float))
                and math.isfinite(market_cap)
                and market_cap > 0):
            if currency == "USD" and _usable_fx_rate(live_rate):
                market_cap = market_cap * live_rate
            bucket = _cap_bucket(market_cap)
            if bucket is not None:
                return [(bucket, 1.0, CLASSIFIED_STATUS, None)]
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                 "no market-cap data")]
    if quote_type in _KNOWN_NON_EQUITY_TYPES:
        return [(NA_WEDGE, 1.0, NOT_APPLICABLE_STATUS,
                 "company size not applicable")]
    return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS, "no company-size data")]


def _classify_holding(by, profile, override):
    """Classify one priced long holding for a wedge dimension.

    Returns a non-empty list of `(key, fraction, status, reason)` parts.
    `reason` is a plain human string for a synthetic part (None for a
    classified part). An owner override always wins, before any lookup
    failure. `by` is one of sector/country/asset_class/type; company size
    and currency are handled by their own helpers.
    """
    override_parts = _override_parts(override)
    if override_parts is not None:
        return override_parts
    if profile is None:
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                 "couldn't fetch profile")]

    quote_type = profile.get("quote_type")
    asset_mix = profile.get("asset_mix")
    sector_mix = profile.get("sector_mix")

    if by == "type":
        if not quote_type:
            return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS, "no type data")]
        return [(_quote_type_label(quote_type), 1.0,
                 CLASSIFIED_STATUS, None)]

    if by == "asset_class":
        if quote_type in _FUND_TYPES:
            return _fund_asset_class_parts(asset_mix)
        mapped = _ASSET_CLASS_DIRECT_MAP.get(quote_type)
        if mapped:
            return [(mapped, 1.0, CLASSIFIED_STATUS, None)]
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                 "no asset-class data")]

    if by == "country":
        if quote_type in _FUND_TYPES:
            return _fund_country_parts(asset_mix)
        if quote_type == "EQUITY":
            country = profile.get("country")
            if country:
                return [(country, 1.0, CLASSIFIED_STATUS, None)]
            return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                     "no country data")]
        if quote_type in ("CRYPTOCURRENCY", "FUTURE", "CURRENCY"):
            return [(NA_WEDGE, 1.0, NOT_APPLICABLE_STATUS,
                     "country not applicable")]
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS, "no country data")]

    # by == "sector"
    if quote_type in _FUND_TYPES:
        return _fund_sector_parts(asset_mix, sector_mix)
    if quote_type in _KNOWN_NON_EQUITY_TYPES:
        return [(NA_WEDGE, 1.0, NOT_APPLICABLE_STATUS,
                 "sector not applicable")]
    sector = profile.get("sector")
    if sector:
        return [(sector, 1.0, CLASSIFIED_STATUS, None)]
    return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS, "no sector data")]


@app.route("/api/portfolio/allocation")
def portfolio_allocation():
    """Return per-dimension allocation slices for the donut carousel.

    Every view partitions ONE base: the CAD value of priced, positive,
    open-long holdings. The base is priced BEFORE any metadata lookup, so a
    profile failure can move a holding between classified and Unknown but
    can never change the denominator. Flat/short positions are filtered out
    before quote work; `excluded[]` is only for long holdings without a
    usable CAD value (dead quote, unsupported currency, missing USD rate,
    nonpositive/nonfinite value).

    Shape of the reply:

        by              the dimension key ("sector", "currency", ...)
        currency        "CAD" — all values are CAD
        slices[]        stable value-desc then key:
            key         the dimension value ("Technology", "USD", ...) or
                        the canonical synthetic "n/a"/"Unknown"
            value       this wedge's share of the priced-long CAD base
            weight      value ÷ coverage.priced_value (null at zero base)
            status      "classified" | "unknown" | "not_applicable"
        coverage        {priced_value, classified_weight, unknown_weight,
                         not_applicable_weight}; priced_value is always
                         numeric (0 when there is no base), the three
                         fractions are null when there is no denominator
        unclassified[]  one {ticker, reason} per priced holding with a
                        missing/inapplicable share; reasons are deduped and
                        joined with "; "
        excluded[]      one {ticker, reason} per long holding that could not
                        be valued in CAD

    A fund's value is split across its real composition; a missing or
    non-applicable dimension becomes an n/a/Unknown wedge instead of
    silently dropping the holding. Slices may be [] when every holding is
    excluded — that's honest, not an error. Empty ledger/only flat/short
    positions → empty slices with a zero-base coverage object.
    """
    # Validate the dimension key BEFORE doing any work — the same
    # "fail early, fail friendly" pattern as portfolio_history's period
    # validation.
    by = request.args.get("by", "sector").lower()
    if by not in ALLOCATION_DIMENSIONS:
        options = ", ".join(sorted(ALLOCATION_DIMENSIONS))
        return jsonify({"error": f"by must be one of: {options}"}), 400

    dimension = ALLOCATION_DIMENSIONS[by]
    profile_field = dimension["field"]  # None for currency

    def zero_base_reply(excluded):
        return jsonify({
            "by": by,
            "currency": "CAD",
            "slices": [],
            "unclassified": [],
            "excluded": sorted(excluded, key=lambda e: e["ticker"]),
            "coverage": {
                "priced_value": 0.0,
                "classified_weight": None,
                "unknown_weight": None,
                "not_applicable_weight": None,
            },
        })

    # ── PASS 1: fold transactions into per-ticker net quantities ─────────
    transactions = db.get_transactions(g.portfolio_id)
    net_qty = {}
    # symbol -> first unsupported STORED currency (mirrors the summary's
    # unsupported_tx_currency dict, incl. its reason wording below).
    _unsupported_stored_alloc = {}
    for tx in transactions:
        symbol = tx["ticker"]
        if tx.get("currency") not in ("USD", "CAD"):
            _unsupported_stored_alloc.setdefault(symbol, tx.get("currency"))
        sign = 1 if tx["transaction_type"] == "BUY" else -1
        net_qty[symbol] = net_qty.get(symbol, 0) + sign * tx["qty"]

    # Allocation is open-long-only. Filter BEFORE quote work: a dead short
    # or flat position earns no quote call, no excluded entry, no wedge.
    # Fractional residue (0.1 + 0.2 - 0.3) is not a holding either, so the
    # filter uses FLAT_QTY_TOL, not a bare > 0.
    longs = {symbol: held for symbol, held in net_qty.items()
             if held > FLAT_QTY_TOL}
    if not longs:
        return zero_base_reply([])

    # ── PASS 2: quote the long candidates and price the CAD base ─────────
    def fetch_alloc_quote(symbol):
        try:
            return symbol, get_quote(symbol), None
        except Exception as exc:
            return symbol, None, type(exc).__name__

    def fetch_alloc_profile(symbol):
        try:
            return symbol, get_profile(symbol), None
        except Exception as exc:
            return symbol, None, type(exc).__name__

    quotes = {}
    quote_failures = []
    profiles = {}
    profile_failures_all = []
    # Stored unsupported-currency longs are excluded BEFORE any quote/
    # profile/FX task: the summary excludes them on the stored currency
    # alone whatever a live quote would say, so allocation must never
    # quote/profile them, count them in the base/coverage, or miscount
    # them in profile degradation logging. Reason matches summary.
    _pre_excluded_alloc = [
        {"ticker": s,
         "reason": f"unsupported currency: {_unsupported_stored_alloc[s]}"}
        for s in sorted(longs) if s in _unsupported_stored_alloc
    ]
    ordered_longs = [s for s in sorted(longs)
                     if s not in _unsupported_stored_alloc]
    _profile_candidates_alloc = (
        [s for s in ordered_longs
         if profile_field is not None and s not in _unsupported_stored_alloc]
        if profile_field is not None else [])
    _fx_needed_alloc = any(
        tx.get("currency") == "USD" and tx["ticker"] in longs
        and tx["ticker"] not in _unsupported_stored_alloc
        for tx in transactions)
    live_rate = None
    _fx_error_alloc = None
    _fx_prefetched_alloc = False
    _total_tasks_alloc = (len(ordered_longs) + len(_profile_candidates_alloc)
                          + (1 if _fx_needed_alloc else 0))
    with ThreadPoolExecutor(
        max_workers=max(1, min(8, _total_tasks_alloc))
    ) as pool:
        _fx_fut_alloc = _submit(pool, _fetch_live_fx) if _fx_needed_alloc else None
        if _fx_needed_alloc:
            _fx_prefetched_alloc = True
        _quote_futs_alloc = {}
        _profile_futs_alloc = {}
        # Interleave quote/profile submissions so neither starves.
        _qi = 0
        _pi = 0
        while _qi < len(ordered_longs) or _pi < len(_profile_candidates_alloc):
            if _qi < len(ordered_longs):
                _s = ordered_longs[_qi]; _qi += 1
                _quote_futs_alloc[_s] = _submit(pool, fetch_alloc_quote, _s)
            if _pi < len(_profile_candidates_alloc):
                _s2 = _profile_candidates_alloc[_pi]; _pi += 1
                _profile_futs_alloc[_s2] = _submit(pool, fetch_alloc_profile, _s2)
        for symbol in ordered_longs:
            _sym, quote, error_type = _quote_futs_alloc[symbol].result()
            quotes[_sym] = quote
            if error_type is not None:
                quote_failures.append((_sym, error_type))
        for symbol, _pfut in _profile_futs_alloc.items():
            _sym2, profile, error_type2 = _pfut.result()
            profiles[_sym2] = profile
            if error_type2 is not None:
                profile_failures_all.append((_sym2, error_type2))
        if _fx_fut_alloc is not None:
            live_rate, _fx_error_alloc = _fx_fut_alloc.result()
    if _fx_prefetched_alloc:
        _log_fx_degraded("allocation", g.request_id, _fx_error_alloc)

    _log_aggregate_degradation(
        "market_quotes_degraded", "allocation", len(ordered_longs),
        len(ordered_longs) - len(quote_failures), quote_failures,
    )

    needs_live_rate = any(
        quote is not None and quote.get("currency") == "USD"
        for quote in quotes.values()
    )
    if needs_live_rate and not _fx_prefetched_alloc:
        live_rate, _fx_err_alloc = _fetch_live_fx()
        _log_fx_degraded("allocation", g.request_id, _fx_err_alloc)

    base = []
    excluded = list(_pre_excluded_alloc)
    for symbol in ordered_longs:
        value, reason = _cad_long_value(
            longs[symbol], quotes.get(symbol), live_rate)
        if value is None:
            # No per-view warning for an unsupported quote currency: the
            # summary already logs that condition, and repeating it for
            # every carousel view would flood the log without new facts.
            excluded.append({"ticker": symbol, "reason": reason})
        else:
            base.append({"ticker": symbol, "value": value,
                         "quote": quotes[symbol]})

    if not base:
        return zero_base_reply(excluded)

    # Profiles were prefetched alongside quotes/FX above. Log degradation
    # only for base members (the historical attempted/succeeded meaning).
    if profile_field is not None and base:
        _base_tickers_alloc = {e["ticker"] for e in base}
        _profile_failures_base = [
            f for f in profile_failures_all if f[0] in _base_tickers_alloc]
        _log_aggregate_degradation(
            "market_profile_degraded", "allocation", len(_base_tickers_alloc),
            len(_base_tickers_alloc) - len(_profile_failures_base),
            _profile_failures_base, dimension=by,
        )

    # ── PASS 2.7: manual overrides (assignable dimensions only) ─────────
    # One query for the whole dimension — the table is tiny and install-wide.
    # An override always wins, even when the profile lookup failed.
    overrides = {}
    if by in _OVERRIDE_DIM:
        for row in db.get_classification_overrides(_OVERRIDE_DIM[by]):
            overrides[row["symbol"]] = row["weights"]

    # ── PASS 3: classify + aggregate by (status, key) ────────────────────
    slices = {}            # {(status, key): CAD value}
    unclassified_reasons = {}  # {ticker: set(reasons)}
    fund_degraded = 0      # profiles whose fund look-through fetch failed

    for entry in base:
        symbol = entry["ticker"]
        value = entry["value"]
        quote = entry["quote"]

        if by == "currency":
            parts = [(quote["currency"], 1.0, CLASSIFIED_STATUS, None)]
        elif by == "cap":
            profile = profiles.get(symbol)
            if profile is None:
                parts = [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                          "couldn't fetch profile")]
            else:
                parts = _classify_company_size(
                    profile, quote["currency"], live_rate)
        else:
            profile = profiles.get(symbol)
            if (by in _OVERRIDE_DIM and profile is not None
                    and profile.get("fund_degraded")):
                fund_degraded += 1
            parts = _classify_holding(by, profile, overrides.get(symbol))

        for key, fraction, status, reason in parts:
            if fraction <= _MIX_EPSILON or not math.isfinite(fraction):
                continue
            bucket = (status, key)
            slices[bucket] = slices.get(bucket, 0.0) + value * fraction
            if status != CLASSIFIED_STATUS and reason:
                unclassified_reasons.setdefault(symbol, set()).add(reason)

    if fund_degraded:
        app.logger.warning(
            "event=market_fund_degraded request_id=%s operation=allocation "
            "dimension=%s degraded=%d total=%d",
            g.request_id, by, fund_degraded, len(base),
        )

    # ── PASS 4: build the response ──────────────────────────────────────
    priced_value = sum(entry["value"] for entry in base)

    def _weight(part):
        return max(0.0, min(1.0, part / priced_value))

    status_values = {
        CLASSIFIED_STATUS: 0.0,
        UNKNOWN_STATUS: 0.0,
        NOT_APPLICABLE_STATUS: 0.0,
    }
    for (status, _key), value in slices.items():
        status_values[status] = status_values.get(status, 0.0) + value

    result_slices = [
        {"key": key, "value": value, "weight": _weight(value),
         "status": status}
        for (status, key), value in sorted(
            slices.items(),
            key=lambda item: (-item[1], item[0][1], item[0][0]),
        )
    ]

    coverage = {
        "priced_value": priced_value,
        "classified_weight": _weight(status_values[CLASSIFIED_STATUS]),
        "unknown_weight": _weight(status_values[UNKNOWN_STATUS]),
        "not_applicable_weight": _weight(
            status_values[NOT_APPLICABLE_STATUS]),
    }

    unclassified = [
        {"ticker": symbol, "reason": "; ".join(sorted(reasons))}
        for symbol, reasons in sorted(unclassified_reasons.items())
    ]

    return jsonify({
        "by": by,
        "currency": "CAD",
        "slices": result_slices,
        "unclassified": unclassified,
        "excluded": excluded,
        "coverage": coverage,
    })


# ---------------------------------------------------------------------------
# MANUAL FUND CLASSIFICATION (#62) — install-wide overrides.
#
# Yahoo has no country/region breakdown for funds, and some dimensions do not
# apply to some instruments (crypto has no sector). Rather than fabricate a
# value, the donut shows an n/a/Unknown wedge; a signed-in person can replace
# it with real weights from here. These rows are OBJECTIVE REFERENCE DATA (the
# same global category as the market overview/search/stock detail), so they are
# OWNERLESS and shared by every account — the documented exception to the
# "every row belongs to one account" rule.
#
# The frontend edits ONE dimension at a time on the stock page. Validation is
# route policy (the db layer stores what it is handed): dimensions are
# whitelisted, labels bounded and unique case-insensitively, weights finite
# 0–100 with at least one positive, and the surviving weights are normalized
# to fractions before storage so the resolver never re-normalizes.
# ---------------------------------------------------------------------------

_CLASSIFICATION_SYMBOL_RE = re.compile(r"^[A-Z0-9.\-=^]{1,20}$")
_CLASSIFICATION_DIMENSIONS = frozenset(("country", "sector", "asset"))
_MAX_OVERRIDE_LABELS = 50


def _canonical_classification_symbol(raw):
    """Uppercase + validate a ticker from the URL; None when invalid."""
    symbol = (raw or "").strip().upper()
    return symbol if _CLASSIFICATION_SYMBOL_RE.match(symbol) else None


def _validated_override_weights(weights):
    """Validate a {label: percent} mapping and normalize it to fractions.

    Raises ValueError with a human message on any invalid input; the route
    turns that into a 400. Zero-weight labels are dropped; if none survive
    (or the total is not positive) the mapping is rejected.
    """
    if not isinstance(weights, dict) or not weights:
        raise ValueError("weights must be a non-empty object")
    normalized = {}
    seen = set()
    total = 0.0
    for raw_label, raw_value in weights.items():
        if not isinstance(raw_label, str):
            raise ValueError("labels must be strings")
        label = raw_label.strip()
        if not label or len(label) > 40:
            raise ValueError("labels must be 1–40 characters")
        if label.casefold() in seen:
            raise ValueError("labels must be unique")
        seen.add(label.casefold())
        if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
            raise ValueError("weights must be numbers")
        value = float(raw_value)
        if not math.isfinite(value) or value < 0 or value > 100:
            raise ValueError("weights must be between 0 and 100")
        if value > 0:
            normalized[label] = value
            total += value
    if not normalized or total <= 0:
        raise ValueError("at least one weight must be positive")
    if len(normalized) > _MAX_OVERRIDE_LABELS:
        raise ValueError(f"too many labels (max {_MAX_OVERRIDE_LABELS})")
    return {label: value / total for label, value in normalized.items()}


@app.route("/api/fund-classification/<symbol>", methods=["GET"])
def get_fund_classification(symbol):
    """Every stored override for one symbol: {dimension: {weights, ...}}."""
    canonical = _canonical_classification_symbol(symbol)
    if canonical is None:
        return jsonify({"error": "invalid symbol"}), 400
    overrides = {}
    for row in db.get_classification_overrides(symbol=canonical):
        overrides[row["dimension"]] = {
            "weights": row["weights"],
            "as_of": row["as_of"],
            "updated_at": row["updated_at"],
        }
    return jsonify({"symbol": canonical, "overrides": overrides})


@app.route("/api/fund-classification/<symbol>", methods=["PUT"])
def put_fund_classification(symbol):
    """Insert or replace one dimension's override for one symbol.
    OWNER ONLY: this table is install-wide reference data, so changing it
    is an installation-level action. Checked before the body is parsed."""
    denied = _require_owner()
    if denied is not None:
        return denied
    canonical = _canonical_classification_symbol(symbol)
    if canonical is None:
        return jsonify({"error": "invalid symbol"}), 400

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "JSON body required"}), 400

    dimension = body.get("dimension")
    if (not isinstance(dimension, str)
            or dimension.lower() not in _CLASSIFICATION_DIMENSIONS):
        return jsonify({
            "error": "dimension must be one of: asset, country, sector",
        }), 400
    dimension = dimension.lower()

    try:
        normalized = _validated_override_weights(body.get("weights"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    as_of = body.get("as_of")
    if as_of is not None:
        if not isinstance(as_of, str):
            return jsonify({"error": "as_of must be an ISO date"}), 400
        try:
            date.fromisoformat(as_of)
        except ValueError:
            return jsonify({"error": "as_of must be an ISO date"}), 400

    db.set_classification_override(canonical, dimension, normalized, as_of)
    app.logger.info(
        "event=classification_override_set request_id=%s symbol=%s "
        "dimension=%s", g.request_id, canonical, dimension,
    )
    return jsonify({
        "symbol": canonical,
        "dimension": dimension,
        "weights": normalized,
        "as_of": as_of,
    })


@app.route("/api/fund-classification/<symbol>", methods=["DELETE"])
def delete_fund_classification(symbol):
    """Delete one dimension's override, or all of them when none is named.
    OWNER ONLY, checked before any lookup. GET stays shared."""
    denied = _require_owner()
    if denied is not None:
        return denied
    canonical = _canonical_classification_symbol(symbol)
    if canonical is None:
        return jsonify({"error": "invalid symbol"}), 400

    dimension = request.args.get("dimension")
    if dimension is None:
        deleted = db.delete_classification_overrides(canonical)
    else:
        dimension = dimension.lower()
        if dimension not in _CLASSIFICATION_DIMENSIONS:
            return jsonify({
                "error": "dimension must be one of: asset, country, sector",
            }), 400
        deleted = 1 if db.delete_classification_override(
            canonical, dimension) else 0

    app.logger.info(
        "event=classification_override_deleted request_id=%s symbol=%s "
        "dimension=%s deleted=%d",
        g.request_id, canonical, dimension or "all", deleted,
    )
    return jsonify({"deleted": deleted})


# JSON payload powering the live watchlist. One shape, two consumers:
#   "symbols" — the full stored list (source of truth for which rows exist)
#   "quotes"  — per-symbol quote dicts, successes only
# Why send both? The market overview's cells are fixed in HTML, so the
# browser already knows which symbols exist. Watchlist rows are dynamic, so
# the browser learns the list from THIS response — including rows whose
# quote failed this cycle (those render as "—", mirroring the market
# overview's gap-fill).
#
# Shared by the session route below and the widget bearer route
# (`/api/widget/watchlist`, #59). `operation` only labels the degradation
# log line. The widget DELIBERATELY diverges: it is capped at the first
# 200 symbols (with `truncated_count`) and skips company names entirely —
# a home-screen list needs neither a 201st row nor a second Yahoo call
# per symbol. The session payload is unchanged (full list, names, no cap).
def _watchlist_quotes_payload(user_id, request_id, operation, for_widget=False):
    # The DB read is the source of truth for what should be displayed —
    # and of WHOM: every read below belongs to the passed-in user.
    all_symbols = db.get_symbols(user_id)
    symbols = all_symbols[:200] if for_widget else all_symbols
    truncated_count = len(all_symbols) - len(symbols)
    if not all_symbols:
        payload = {"symbols": [], "quotes": []}
        if for_widget:
            payload["truncated_count"] = 0
        return payload

    # Fetch all watchlist symbols in parallel — each needs a quote + name,
    # both independent yfinance calls. Threading cuts wall time from
    # N×(quote+name) sequential to ~1×slowest pair.
    def fetch_quote_only(symbol):
        try:
            return symbol, dict(get_quote(symbol)), None
        except Exception as exc:
            return symbol, None, type(exc).__name__

    def fetch_name_only(symbol):
        try:
            return symbol, get_name(symbol), None
        except Exception as exc:
            return symbol, None, type(exc).__name__

    quotes_map = {}
    quote_failures = []
    name_failures = []
    _tasks = len(symbols) if for_widget else len(symbols) * 2
    pool = ThreadPoolExecutor(max_workers=min(8, _tasks))
    try:
        _deadline = time.monotonic() + _UPSTREAM_DEADLINE_SECONDS
        _q_futs = {}
        _n_futs = {}
        for symbol in symbols:
            _q_futs[symbol] = _submit(pool, fetch_quote_only, symbol)
            if not for_widget:
                _n_futs[symbol] = _submit(pool, fetch_name_only, symbol)
        _name_results = {}
        for symbol, _nf in _n_futs.items():
            try:
                _name_results[symbol] = _result_before_deadline(_nf, _deadline)
            except (TimeoutError, FuturesTimeoutError):
                _name_results[symbol] = (symbol, None, "TimeoutError")
        for symbol, _qf in _q_futs.items():
            try:
                _sym, quote, quote_error = _result_before_deadline(
                    _qf, _deadline)
            except (TimeoutError, FuturesTimeoutError):
                # Timed out: omit the symbol from quotes (widget) — the
                # same degradation as any other quote failure.
                quote_failures.append((symbol, "TimeoutError"))
                continue
            if quote_error is not None:
                quote_failures.append((_sym, quote_error))
                continue
            if not for_widget:
                _nsym, name_value, name_error = _name_results.get(symbol, (symbol, None, None))
                if name_error is not None:
                    name_failures.append((_nsym, name_error))
                    quote["name"] = None
                else:
                    quote["name"] = name_value
            quotes_map[_sym] = quote
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    _log_aggregate_degradation(
        "market_quotes_degraded", operation, len(symbols), len(quotes_map),
        quote_failures,
    )
    for symbol, error_type in name_failures:
        app.logger.debug(
            "event=market_name_unavailable request_id=%s operation=%s "
            "symbol=%r error_type=%s",
            request_id, operation, symbol, error_type,
        )

    # Preserve original symbol order for deterministic output.
    quotes = [quotes_map[s] for s in symbols if s in quotes_map]

    # An empty watchlist is a normal state, not an error — the frontend
    # shows a friendly "nothing here yet" message.
    payload = {"symbols": symbols, "quotes": quotes}
    if for_widget:
        payload["truncated_count"] = truncated_count
    return payload


@app.route("/api/watchlist")
def watchlist_quotes():
    return jsonify(_watchlist_quotes_payload(
        g.user["id"], g.request_id, "watchlist"))


# Add a ticker to the watchlist. The browser POSTs JSON like {"symbol": "aapl"}.
@app.route("/api/watchlist", methods=["POST"])
def add_to_watchlist():
    # request.get_json parses the request body as JSON. silent=True makes it
    # return None on malformed JSON instead of raising — we handle that as
    # our own 400 instead of an ugly crash page.
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or "symbol" not in body:
        return jsonify({"error": "expected JSON body like {\"symbol\": \"AAPL\"}"}), 400

    # Normalize: trim stray spaces and uppercase ("aapl" and "AAPL" are the
    # same ticker to Yahoo — storing one canonical form keeps 409-duplicate
    # detection honest).
    symbol = str(body["symbol"]).strip().upper()
    if not symbol:
        return jsonify({"error": "symbol is required"}), 400

    # Validate BEFORE storing: is this a real, quotable ticker? get_quote
    # raises for unknown/dead symbols, and as a bonus the successful call
    # warms the price cache so the new row can render instantly.
    try:
        get_quote(symbol)
    except Exception as exc:
        # 404 Not Found: the ticker doesn't exist (or Yahoo can't quote it).
        # TIER 1 at INFO — expected client behavior (typos happen), so no
        # traceback: the symbol string IS the story.
        app.logger.info(
            "event=watchlist_symbol_rejected request_id=%s symbol=%r "
            "reason=unquotable",
            g.request_id, symbol,
        )
        return jsonify({"error": f"unknown or unquotable symbol: {symbol}"}), 404

    try:
        db.add_symbol(symbol, g.user["id"])
    except sqlite3.IntegrityError:
        # The (user_id, symbol) pair is the watchlist's primary key, so
        # this specific database error means THIS USER already watches
        # the normalized ticker. Operational
        # failures (locked/full/unwritable DB) must escape to the JSON 500
        # handler instead of being mislabeled as a harmless duplicate.
        return jsonify({"error": f"{symbol} is already on the watchlist"}), 409

    app.logger.info(
        "event=watchlist_added request_id=%s symbol=%r", g.request_id, symbol
    )
    # 201 Created: standard status for "a new resource now exists".
    return jsonify({"symbol": symbol}), 201


# Remove a ticker. Flask passes the <symbol> part of the URL in as an argument.
@app.route("/api/watchlist/<symbol>", methods=["DELETE"])
def remove_from_watchlist(symbol):
    # Same normalization as add, so lookups match what we stored.
    symbol = symbol.strip().upper()
    if not db.remove_symbol(symbol, g.user["id"]):
        return jsonify({"error": f"{symbol} is not on the watchlist"}), 404
    app.logger.info(
        "event=watchlist_removed request_id=%s symbol=%r", g.request_id, symbol
    )
    # 204 No Content: success with nothing to say — the row is just gone.
    return "", 204


# ---------------------------------------------------------------------------
# TRANSACTION LEDGER — log, list, edit, and delete BUY/SELL events.
#
# The database stores immutable FACTS ONLY: nothing in the
# ledger table depends on a live market price. Total Value / Gain $ / Gain %
# are computed fresh on every GET request, from live quotes — never persisted.
#
# The edit boundary (why PUT can't touch two columns): ticker is the row's
# IDENTITY and currency is the yfinance fact DERIVED from it at insert
# time. Edits rewrite what the user typed — never what Yahoo supplied. A
# ticker sent in a PUT body is ignored outright.
#
# One naming subtlety: the JSON API uses short keys ("date", "type") because
# the browser writes them; the DB uses explicit columns ("transaction_date",
# "transaction_type") because schema is read by humans years later. The
# route is the translator between the two vocabularies.
# ---------------------------------------------------------------------------


def validate_tx_fields(body):
    """Validate the ticker-independent fields of a transaction:
    date, price, qty, type, and optional fee.

    ONE validator for BOTH routes that write transactions — POST (log) and
    PUT (edit). If the two routes each had their own checks they could
    drift apart, and an edit could smuggle in a state that logging would
    have rejected (qty 0, a fake date...). Shared code = one set of rules.

    Returns (fields, None) on success — fields holds the NORMALIZED values
    under their DB-column names ("transaction_date", "transaction_type")
    because this function is the translator between the browser's short
    keys and the DB's explicit ones. Returns (None, (response, status)) on
    the first bad field, ready for the route to `return error` as-is.
    """
    # Date: fromisoformat is the whole validation — it raises ValueError for
    # anything that isn't a real calendar date in "YYYY-MM-DD" form (Feb 30,
    # "08/31/2026", "yesterday"...). .isoformat() then gives back canonical
    # text, so what we store is always uniform.
    try:
        transaction_date = date.fromisoformat(str(body.get("date", ""))).isoformat()
    except ValueError:
        return None, (jsonify({"error": "date must be YYYY-MM-DD (a real calendar date)"}), 400)

    # Numbers: price and qty must be JSON numbers > 0. The isinstance guard
    # rejects strings ("10") and None outright — being lenient here would
    # let half-validated data into the ledger. The bool check looks odd but
    # matters: in Python, True/False ARE ints (bool is a subclass of int),
    # so without it, True would sneak through isinstance(x, int).
    def positive_number(value, field):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return jsonify({"error": f"{field} must be a number"}), 400
        if not math.isfinite(value):
            return jsonify({"error": f"{field} must be finite"}), 400
        if value <= 0:
            return jsonify({"error": f"{field} must be greater than 0"}), 400
        return None

    for field in ("price", "qty"):
        error = positive_number(body.get(field), field)
        if error:
            return None, error

    fee = body.get("fee")
    if fee is not None:
        if isinstance(fee, bool) or not isinstance(fee, (int, float)):
            return None, (jsonify({"error": "fee must be a number or null"}), 400)
        if not math.isfinite(fee):
            return None, (jsonify({"error": "fee must be finite"}), 400)
        if fee < 0:
            return None, (jsonify({"error": "fee must be at least 0"}), 400)

    # Type: normalize, then allow only the two verbs a ledger knows.
    transaction_type = str(body.get("type", "")).strip().upper()
    if transaction_type not in ("BUY", "SELL"):
        return None, (jsonify({"error": "type must be BUY or SELL"}), 400)

    return {
        "transaction_date": transaction_date,
        "price": body["price"],
        "qty": body["qty"],
        "fee": fee,
        "transaction_type": transaction_type,
    }, None


def compute_trade_warnings(rows, *, ticker, transaction_date, qty, price,
                           transaction_type, exclude_id, today=None):
    """Return human-readable, NON-BLOCKING sanity warnings for one saved
    trade.

    `rows` is db.get_transactions(portfolio_id) — stored facts, newest
    first (order is irrelevant: the future check is per-field and the
    oversell fold is a sum). `exclude_id` is the row the route just wrote
    (POST) or updated (PUT): a row must never flag itself.

    Pure and side-effect free: no DB, no network. The route owns the fetch
    and the reply. Warnings never block a write — POST still stores and
    returns 201; PUT still stores and returns 200.

    Three warnings, always in this order:
      1. the date is in the future,
      2. a SELL exceeds the position held on that date (a shorting strategy
         warns by design — this is a notice, not a rule),
      3. a same-day duplicate (same ticker, date, type, qty AND price).
    """
    warnings = []
    today_iso = (today or date.today()).isoformat()

    if transaction_date > today_iso:
        warnings.append("date is in the future")

    if transaction_type == "SELL":
        # Net shares held ON that date, excluding the row being judged:
        # every earlier-or-same-day BUY adds, every earlier-or-same-day
        # SELL subtracts. Same-day rows count because no intraday order is
        # stored; a later-dated BUY cannot rescue an earlier oversell.
        held = 0.0
        for row in rows:
            if row["id"] == exclude_id:
                continue
            if row["ticker"] != ticker:
                continue
            if row["transaction_date"] > transaction_date:
                continue
            if row["transaction_type"] == "BUY":
                held += row["qty"]
            else:
                held -= row["qty"]
        if qty > held + FLAT_QTY_TOL:
            # Display only: a flat position's binary residue (0.1+0.2-0.3)
            # would otherwise print as "-5.55e-17 shares held". The
            # comparison above already treats it as flat.
            held_display = 0.0 if abs(held) <= FLAT_QTY_TOL else held
            warnings.append(
                f"sell of {qty:g} exceeds the {held_display:g} shares held "
                f"on {transaction_date}"
            )

    for row in rows:
        if row["id"] == exclude_id:
            continue
        if (row["ticker"] == ticker
                and row["transaction_date"] == transaction_date
                and row["transaction_type"] == transaction_type
                and abs(row["qty"] - qty) <= FLAT_QTY_TOL
                and abs(row["price"] - price) <= FLAT_QTY_TOL):
            warnings.append(
                "duplicate: same ticker, date, type, quantity and price "
                "already logged"
            )
            break

    return warnings


def _derive_fx_rate(currency, transaction_date):
    """Derive a transaction's conversion FACT: how many CAD one unit of
    `currency` bought on `transaction_date`.

    THE LEDGER STORES THE HISTORICAL RATE, DELIBERATELY. The Price column
    and the cost basis describe the PAST — what the shares cost when they
    were bought — so they convert at the rate of the BUYING day (the
    USDCAD close on-or-before the transaction date) and freeze there
    forever. A rate change years later can never rewrite what a past
    trade cost. Current values (price_now, value, day gain) are a
    different story — they use the LIVE rate, because they answer "what
    would a sell bring in today?" (see list_transactions).

    Fallback ladder, best-effort like everything touching Yahoo:
      1. the date's historical close (the honest fact),
      2. the live rate (a visible approximation when the date's close is
         unavailable — the warning log is the audit trail),
      3. None ("rate unknown") — the ledger fact is still stored; the
         display layer falls back to the live rate per request, and
         editing the row later backfills the real date-based fact.
    """
    if currency == "CAD":
        return 1.0  # the true rate — CAD needs no conversion, ever
    if currency != "USD":
        # Only USD↔CAD is supported (the user's securities are CAD/USD).
        # Null is honest: display keeps such rows in their native currency.
        return None

    try:
        return get_fx_rate_on("USD", "CAD", transaction_date)
    except Exception as exc:
        # TIER 1 at warning: degraded-but-recovered (a live-rate fallback
        # follows). exc_info carries the actual cause — the thing a WIDE
        # catch exists for.
        app.logger.warning(
            "event=market_fx_degraded request_id=%s "
            "operation=transaction_fx_historical pair=USDCAD error_type=%s",
            _request_id(), type(exc).__name__,
        )

    try:
        return get_fx_rate("USD", "CAD")
    except Exception as exc:
        app.logger.warning(
            "event=market_fx_degraded request_id=%s "
            "operation=transaction_fx_live pair=USDCAD error_type=%s",
            _request_id(), type(exc).__name__,
        )
        return None


def _derive_fx_rates_for_rows(rows, quotes):
    """Decorate every VALID import row with its fx_rate, memoized per
    (currency, date) — a batch of 30 rows spanning 3 dates pays for 3
    history lookups, not 30.

    Shared by BOTH import routes. Preview uses it to SHOW what would be
    stored; commit uses it to STORE them (each route derives from the
    same paste independently — commit never trusts preview's work, only
    the same paste). Rows with no quote are skipped: the caller marks
    them failed separately, and a row without a currency has no
    conversion fact to derive.
    """
    memo = {}
    for row in rows:
        if row.get("skipped") or row["error"] is not None:
            continue
        quote = quotes[row["ticker"]]
        if quote is None:
            continue  # unquotable — the caller's verdict loop reports it
        key = (quote["currency"], row["transaction_date"])
        if key not in memo:
            memo[key] = _derive_fx_rate(
                quote["currency"], row["transaction_date"]
            )
        row["fx_rate"] = memo[key]


@app.route("/api/transactions", methods=["POST"])
def log_transaction():
    """Record one transaction. The browser POSTs JSON like:
        {"ticker": "AAPL", "date": "2026-08-31", "price": 229.50,
         "qty": 10, "type": "BUY"}
    """
    _start_telemetry_action("save_create")
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "expected JSON body with ticker, date, price, qty, type, optional fee"}), 400

    # --- Ticker: same trim + uppercase normalization as the watchlist add
    # route — one canonical form everywhere ("aapl" and "AAPL" must match).
    # (The other four fields share validate_tx_fields with the PUT route.)
    # A non-string value must not be stringified into a fake symbol
    # ("TRUE", "123", "NONE", "[]", "{}"): require a real string.
    raw_ticker = body.get("ticker")
    if not isinstance(raw_ticker, str):
        return jsonify({"error": "ticker is required"}), 400
    ticker = raw_ticker.strip().upper()
    if not ticker:
        return jsonify({"error": "ticker is required"}), 400

    fields, error = validate_tx_fields(body)
    if error:
        return error

    # Prove the ticker is real BEFORE storing it (same rule as the watchlist
    # add route: unknown tickers get 404, never a row). The successful call
    # doubles as the currency source: the quote knows the security's trading
    # currency, so the user never types it — and the price cache gets warmed
    # for the ledger UI's later gain calculations.
    try:
        quote = get_quote(ticker)
    except Exception as exc:
        # TIER 1 at INFO — same expected-client-behavior rule as the
        # watchlist add route: a bad ticker is a typo, not a malfunction.
        app.logger.info(
            "event=transaction_ticker_rejected request_id=%s ticker=%r "
            "reason=unquotable",
            g.request_id, ticker,
        )
        g.telemetry_outcome = ("failed", "unquotable")
        return jsonify({"error": f"unknown or unquotable symbol: {ticker}"}), 404
    currency = quote["currency"]

    # Derive the conversion FACT (see _derive_fx_rate): the USDCAD close
    # on the transaction's date, stored once and never recomputed.
    fx_rate = _derive_fx_rate(currency, fields["transaction_date"])

    # All checks passed — write the immutable facts.
    tx_id = db.add_transaction(
        ticker=ticker,
        transaction_date=fields["transaction_date"],
        price=fields["price"],
        qty=fields["qty"],
        currency=currency,
        transaction_type=fields["transaction_type"],
        fx_rate=fx_rate,
        fee=fields["fee"],
        portfolio_id=g.portfolio_id,
    )
    app.logger.info(
        "event=transaction_created request_id=%s tx_id=%d ticker=%r type=%r",
        g.request_id, tx_id, ticker, fields["transaction_type"],
    )

    # Non-blocking sanity warnings (#45). The row is already stored; these
    # only tell the form what looks off (future date, oversell, duplicate).
    warnings = compute_trade_warnings(
        db.get_transactions(g.portfolio_id),
        ticker=ticker,
        transaction_date=fields["transaction_date"],
        qty=fields["qty"],
        price=fields["price"],
        transaction_type=fields["transaction_type"],
        exclude_id=tx_id,
    )

    # 201 Created, echoing the stored row (note the DB's explicit column
    # names in the reply — the browser now learns the ledger's vocabulary).
    return jsonify({
        "id": tx_id,
        "ticker": ticker,
        "transaction_date": fields["transaction_date"],
        "price": fields["price"],
        "qty": fields["qty"],
        "fee": fields["fee"],
        "currency": currency,
        "fx_rate": fx_rate,
        "transaction_type": fields["transaction_type"],
        "portfolio_id": g.portfolio_id,
        "warnings": warnings,
    }), 201


def _parse_bool_param(raw, param_name):
    """Parse a 0/1/true/false query param (default True when absent).

    Returns (value, None) or (None, error_response)."""
    if raw is None:
        return True, None
    value = raw.strip().lower()
    if value in ("1", "true"):
        return True, None
    if value in ("0", "false"):
        return False, None
    return None, (jsonify({
        "error": f"{param_name} must be one of: 0, 1, true, false"}), 400)


_STRICT_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _strict_iso_date(value):
    """Return value only when it is a strict YYYY-MM-DD real-calendar
    date with year 1000-9999; otherwise None."""
    if not isinstance(value, str) or not _STRICT_ISO_DATE_RE.match(value):
        return None
    if int(value[:4]) < 1000:
        return None
    try:
        date.fromisoformat(value)
    except ValueError:
        return None
    return value


def _net_qty_by_ticker(transactions):
    """Signed quantity per ticker (BUY +, SELL -), first-seen order."""
    net = {}
    for tx in transactions:
        signed = tx["qty"] if tx["transaction_type"] == "BUY" else -tx["qty"]
        net[tx["ticker"]] = net.get(tx["ticker"], 0) + signed
    return net


def _build_summary_payload(transactions, display, quotes, include_closed):
    """Compact per-ticker summary from decorated rows (view=summary)."""
    total_transactions = len(transactions)
    latest_buy_date = None
    for tx in transactions:
        if tx["transaction_type"] != "BUY":
            continue
        valid = _strict_iso_date(tx["transaction_date"])
        if valid is not None and (latest_buy_date is None
                                  or valid > latest_buy_date):
            latest_buy_date = valid

    groups = {}
    for tx in transactions:
        groups.setdefault(tx["ticker"], []).append(tx)

    net_by_ticker = _net_qty_by_ticker(transactions)
    summary_groups = []
    for ticker, rows in groups.items():
        if not include_closed and abs(net_by_ticker[ticker]) <= FLAT_QTY_TOL:
            continue
        quote = quotes.get(ticker)
        quoted = quote is not None
        first = rows[0]
        summary_groups.append({
            "ticker": ticker,
            "tx_count": len(rows),
            "net_qty": net_by_ticker[ticker],
            "currency": quote["currency"] if quoted else first["currency"],
            "display_currency": first.get("display_currency",
                                          first["currency"]),
            "avg_cost": first.get("group_avg_cost"),
            "quoted": quoted,
            "price_now": quote["price"] if quoted else None,
            "value": first.get("group_value") if quoted else None,
            "cost_basis": first.get("group_cost_basis") if quoted else None,
            "total_gain": first.get("group_total_gain") if quoted else None,
            "total_gain_pct": (first.get("group_total_gain_pct")
                               if quoted else None),
            "day_gain": first.get("group_day_gain") if quoted else None,
            "day_gain_pct": (first.get("group_day_gain_pct")
                             if quoted else None),
        })

    return {
        "currency": display,
        "latest_buy_date": latest_buy_date,
        "total_transactions": total_transactions,
        "groups": summary_groups,
    }


def _decorate_transactions(transactions, display, quote_symbols):
    """Decorate transaction rows in place (price_display, live math,
    group aggregates); return the per-ticker quotes dict.
    quote_symbols lists the tickers to fetch a live quote for;
    every other ticker is treated as unquoted (facts only).
    Shared by list_transactions and list_ticker_transactions so
    both routes share one decoration implementation."""
    # One quote per UNIQUE ticker — the same dedup as before (30 trades in
    # one ticker pay for exactly one quote), but fetched in parallel.
    _quote_set = set(quote_symbols)
    unique_symbols = []
    seen = set()
    for tx in transactions:
        _ticker = tx["ticker"]
        if _ticker in _quote_set and _ticker not in seen:
            seen.add(_ticker)
            unique_symbols.append(_ticker)

    def fetch_tx_quote(symbol):
        try:
            return symbol, get_quote(symbol), None
        except Exception as exc:
            # Same per-symbol resilience as everywhere else: a dead ticker
            # (delisted, Yahoo hiccup) must not sink the whole response.
            # None marks "couldn't quote" — its rows stay facts-only.
            return symbol, None, type(exc).__name__

    quotes = {tx["ticker"]: None for tx in transactions}
    quote_failures = []
    _fx_needed_tx = display == "CAD" and any(
        tx["currency"] == "USD" and tx["ticker"] in _quote_set
        for tx in transactions)
    live_rate = None
    _fx_error_tx = None
    _fx_prefetched_tx = False
    if unique_symbols or _fx_needed_tx:
        _workers_tx = min(8, len(unique_symbols) + (1 if _fx_needed_tx else 0))
        with ThreadPoolExecutor(max_workers=max(1, _workers_tx)) as pool:
            _fx_fut_tx = _submit(pool, _fetch_live_fx) if _fx_needed_tx else None
            if _fx_needed_tx:
                _fx_prefetched_tx = True
            _futures_tx = [_submit(pool, fetch_tx_quote, s) for s in unique_symbols]
            for _fut_tx in _futures_tx:
                symbol, quote, error_type = _fut_tx.result()
                quotes[symbol] = quote
                if quote is None:
                    quote_failures.append((symbol, error_type))
            if _fx_fut_tx is not None:
                live_rate, _fx_error_tx = _fx_fut_tx.result()
    if _fx_prefetched_tx:
        _log_fx_degraded("transaction_list", g.request_id, _fx_error_tx)
    if quote_failures:
        _log_aggregate_degradation(
            "market_quotes_degraded", "transaction_list",
            len(unique_symbols), len(unique_symbols) - len(quote_failures),
            quote_failures,
        )
    if display == "CAD" and not _fx_prefetched_tx and any(
        quote is not None and quote["currency"] == "USD"
        for quote in quotes.values()
    ):
        live_rate, _fx_err_tx = _fetch_live_fx()
        _log_fx_degraded("transaction_list", g.request_id, _fx_err_tx)

    for tx in transactions:
        quote = quotes[tx["ticker"]]
        # The row's LIVE currency truth: the quote's, or (when the ticker
        # couldn't be quoted) the stored fact. They agree by construction;
        # the quote merely wins when both exist.
        row_currency = quote["currency"] if quote else tx["currency"]

        # CAN this row display in CAD?
        #   Native mode: never (that's the whole point of the toggle).
        #   Non-USD row: never needs to — native CAD display IS the CAD
        #     display, and other currencies aren't supported (honesty
        #     beats a fake 1:1 rate).
        #   USD row, quoted: needs the live rate (the value side).
        #   USD row, unquoted: needs only its STORED rate (the price is a
        #     past fact — it converts without any live data).
        if display == "CAD" and row_currency == "USD":
            # A quoted row converts only with a USABLE live rate; an
            # unquoted row needs only its stored fact (the price is a past
            # fact — it converts without live data). NaN/Inf/<=0 is the
            # same as no rate.
            converts = (
                _usable_fx_rate(live_rate) if quote is not None
                else _usable_fx_rate(tx["fx_rate"])
            )
        else:
            converts = False

        if converts:
            # The row's cost-side rate: its own stored fact when usable,
            # else the live rate (a quoted row proved it usable above).
            row_rate = (
                tx["fx_rate"] if _usable_fx_rate(tx["fx_rate"])
                else live_rate
            )
            tx["display_currency"] = "CAD"
            tx["price_display"] = tx["price"] * row_rate
        else:
            tx["display_currency"] = tx["currency"]
            tx["price_display"] = tx["price"]

        if quote is None:
            continue  # undecorated row; the frontend gap-fills with "—"

        live_price = quote["price"]
        bought_at = tx["price"]  # the stored fact, NOT the live price
        tx["price_now"] = live_price  # native — a fact, never displayed

        if converts:
            # CAD display: value and day move scale by the LIVE rate;
            # the gain compares today's CAD value against the original
            # gross trade and fee at the stored rate.
            cad_cost = (bought_at * tx["qty"] + (tx["fee"] or 0)) * row_rate
            tx["value"] = live_price * tx["qty"] * live_rate
            tx["total_gain"] = tx["value"] - cad_cost
            # cad_cost > 0: price, qty and rates are all validated > 0.
            tx["total_gain_pct"] = tx["total_gain"] / cad_cost * 100
            tx["day_gain"] = quote["change"] * tx["qty"] * live_rate
        else:
            # Native display: today's math, unchanged by this feature.
            tx["value"] = live_price * tx["qty"]

            # TOTAL gain — accumulated since the transaction date. For a BUY
            # row this is the position's unrealized gain: what it's worth now
            # vs what was paid. (Its % is this position's return since purchase
            # — qty matters, 100 shares "gained" more dollars than 1.)
            tx["total_gain"] = ((live_price - bought_at) * tx["qty"]
                                - (tx["fee"] or 0))
            # bought_at > 0 is enforced at insert time, so this division is safe.
            basis = bought_at * tx["qty"] + (tx["fee"] or 0)
            tx["total_gain_pct"] = tx["total_gain"] / basis * 100

            # DAILY gain — TODAY's market move applied to the position. The
            # quote already carries the move (change = live − previous close,
            # both validated inside get_quote), so this is just that move
            # scaled by the position size.
            tx["day_gain"] = quote["change"] * tx["qty"]

        # Day % companion — both branches: a % move is a property of the
        # PRICE, not the position or the currency — identical for 1 share
        # or 1000, in USD or CAD.
        #
        # Fun edge case: a transaction dated TODAY shows total ≈ day gain
        # (bought today, so its whole lifetime IS today). Correct, not a bug.
        tx["day_gain_pct"] = quote["change_pct"]

    # --- GROUP AGGREGATES — the numbers the ledger's collapsed summary
    # rows (and its sorter) display. Each row also carries its TICKER's
    # group-level fields, so the frontend renders aggregates instead of
    # re-deriving them: one holdings formula, one implementation.
    #
    # THE MATH MIRRORS /api/portfolio/summary exactly (app.py, Pass 1/2
    # there) — same netting, same two-rate contract, same guards:
    #   group_value          = net_qty × live price × value-rate
    #   group_cost_basis     = Σ (±price × qty + fee) × display rate — buys
    #                          paid minus net proceeds from sells
    #   group_total_gain     = value − cost (realized + unrealized in ONE
    #                          formula, like the summary)
    #   group_total_gain_pct = gain ÷ cost, NULL when cost ≤ 0 (a ≤ 0
    #                          basis is no honest denominator)
    #   group_day_gain       = net_qty × quote.change × value-rate
    #   group_day_gain_pct   = the ticker's daily move (price-level)
    # A SELL therefore moves everything EXCEPT nothing: value, day move
    # and cost basis all shrink by the shares sold — which is what makes
    # the ledger's ticker rows agree with the portfolio header.
    #
    # SEPARATE FROM THOSE LIVE FIELDS: group_avg_cost is the CURRENT open
    # position's average acquisition price — an oldest-first average-cost
    # replay of stored facts (price_display, so it follows the CAD/native
    # toggle and each row's stored FX). It answers a different question
    # than group_cost_basis / net_qty: a partial sale removes shares at
    # the pool's EXISTING average, so sale proceeds never reprice the
    # shares that remain (BUY 10@100, SELL 4@110 → still 100, not
    # 560/6 = 93.33). Crossing through flat opens the opposite side at
    # the crossing transaction's price; a flat position is NULL. Because
    # it needs no quote, it is attached even when the live quote failed —
    # the parent Price cell stays honest while Value/Gain show "—".
    #
    # Oversold positions (net qty < 0, e.g. a SELL-only group) display
    # honestly negative — the summary route does the same; no clamping.
    # Their group_avg_cost is the short's weighted average OPENING price
    # (positive — a price, not a signed quantity).
    #
    # WHY EVERY ROW CARRIES THEM: the reply is a JSON array of
    # transactions (the frontend's render contract — see the tests in
    # tests/test_ledger_groups.py). All rows of one ticker share the same
    # quote and the same rate situation (quotes are fetched per UNIQUE
    # ticker above), so the group's fields are identical across its rows
    # and the frontend reads them off the group's first row.
    groups = {}
    for tx in transactions:
        groups.setdefault(tx["ticker"], []).append(tx)

    for ticker, rows in groups.items():
        # --- Average-cost replay (stored facts; quote-independent). ---
        # rows arrive newest-first (db.get_transactions order); the pool
        # must fold oldest-first, so walk reversed(rows).
        # Flat checks use the module-level FLAT_QTY_TOL (same epsilon as
        # the realized-gain fold): a remainder inside it is a closed
        # position, never a huge average from dividing by dust.
        pos_qty = 0.0
        pos_cost = 0.0
        for tx in reversed(rows):
            signed = (
                tx["qty"] if tx["transaction_type"] == "BUY" else -tx["qty"]
            )
            px = tx["price_display"]
            fee_per_share = ((tx["fee"] or 0) / tx["qty"]
                             * px / tx["price"])
            opening_price = px + fee_per_share if signed > 0 else px - fee_per_share

            if abs(pos_qty) <= FLAT_QTY_TOL:
                # Flat (or dust): this transaction opens the pool at its
                # own price — long for BUY, short for SELL.
                pos_qty = signed
                pos_cost = abs(signed) * opening_price
                continue

            if (pos_qty > 0) == (signed > 0):
                # Same side: grow the pool; the weighted average follows.
                pos_qty += signed
                pos_cost += abs(signed) * opening_price
                continue

            # Opposite side: close at the pool's CURRENT average first.
            # The closing transaction's price must not reprice the shares
            # it covers — that is the whole product rule.
            pool_avg = pos_cost / abs(pos_qty)
            if abs(signed) <= abs(pos_qty):
                pos_qty += signed
                pos_cost = abs(pos_qty) * pool_avg
                if abs(pos_qty) <= FLAT_QTY_TOL:
                    pos_qty = 0.0
                    pos_cost = 0.0
            else:
                # Crosses through flat: only the EXCESS opens the
                # opposite-side pool, at this transaction's own price.
                excess = abs(signed) - abs(pos_qty)
                if excess <= FLAT_QTY_TOL:
                    pos_qty = 0.0
                    pos_cost = 0.0
                else:
                    pos_qty = excess if signed > 0 else -excess
                    pos_cost = excess * opening_price

        avg_cost = (
            pos_cost / abs(pos_qty)
            if abs(pos_qty) > FLAT_QTY_TOL
            else None
        )
        # Mixed display currencies inside ONE ticker (an unquoted USD
        # group where a stored-rate row converts to CAD but a legacy
        # fx_rate=None row stays native): folding both price scales into
        # one pool would invent a blended number with no real currency.
        # Unavailable → NULL → the parent Price renders "—"; each detail
        # row keeps its own honest price_display / display_currency.
        if len({tx["display_currency"] for tx in rows}) > 1:
            avg_cost = None
        # Attach BEFORE the quote guard below: average price is facts-
        # only, so a dead ticker still shows its parent-row Price.
        for tx in rows:
            tx["group_avg_cost"] = avg_cost

        quote = quotes[ticker]
        if quote is None:
            # Unquoted ticker: attach NOTHING MORE. The rows keep their
            # fact-derived group_avg_cost, and the frontend's existing
            # hasLive / "—" gap-fill (which keys on the live fields'
            # absence) renders the live cells degraded.
            continue

        # The group's conversion decision — the SAME expression the
        # per-row loop uses for quoted rows (display CAD + USD quote +
        # live rate available). All rows of a ticker share it because
        # they share the quote, so the group's numbers are internally
        # consistent: one currency, one value-side rate.
        converts = (
            display == "CAD"
            and quote["currency"] == "USD"
            and _usable_fx_rate(live_rate)
        )
        value_rate = live_rate if converts else 1.0

        # Pass A — facts: net shares and the net cost basis. price_display
        # is already in display currency (stored-rate CAD or native), so
        # the cost side needs no further conversion — buys paid, sells
        # recouped, each at ITS day's rate.
        net_qty = 0
        cost = 0.0
        for tx in rows:
            sign = 1 if tx["transaction_type"] == "BUY" else -1
            net_qty += sign * tx["qty"]
            cost += (sign * tx["price_display"] * tx["qty"]
                     + (tx["fee"] or 0) * tx["price_display"] / tx["price"])

        # Pass B — live math: value and day move apply to the NET
        # position (sold shares no longer move with the market).
        value = net_qty * quote["price"] * value_rate
        day_gain = net_qty * quote["change"] * value_rate
        total_gain = value - cost
        # Same denominator guard as the summary: only a POSITIVE cost
        # basis backs a percentage. Fully-sold-at-profit and SELL-only
        # groups land here — their pct is None, which the frontend
        # renders as "—" (and sorts last).
        total_gain_pct = total_gain / cost * 100 if cost > 0 else None

        for tx in rows:
            tx["group_value"] = value
            tx["group_cost_basis"] = cost
            tx["group_total_gain"] = total_gain
            tx["group_total_gain_pct"] = total_gain_pct
            tx["group_day_gain"] = day_gain
            # The % is the price's move — position- and currency-
            # independent, identical to the per-row day_gain_pct.
            tx["group_day_gain_pct"] = quote["change_pct"]

    return quotes


@app.route("/api/transactions")
def list_transactions():
    """Return every transaction, newest first: facts + display math.

    Each row's stored facts (date, price, qty, currency, fx_rate, type)
    come straight from the DB and NEVER change shape — the edit form
    prefills from them, so a converted number here could never be allowed
    to flow back into a PUT. On top, this route attaches the display
    numbers the ledger UI needs — computed HERE, per request. This is the
    facts-only rule working as designed: the numbers exist for exactly
    one response, then vanish. Nothing stale is ever persisted.

    DISPLAY CURRENCY (?currency=): "CAD" (the default) or "NATIVE" —
    this param is what the dashboard's "Show USD in USD" toggle flips.
    The dashboard's totals (summary, chart) are ALWAYS CAD; this is the
    only endpoint the toggle touches. The reply's display contract:
        display_currency  the currency the DISPLAY fields are in — "CAD"
                          when this row was converted, the stored code
                          otherwise (so an unconvertible row never lies)
        price_display     the price in display_currency — for a converted
                          USD row, price × its STORED fx_rate (a frozen
                          past fact, never the live rate)
        value/total_gain/day_gain (+ pcts) — the live math, in
                          display_currency

    THE TWO-RATE CONTRACT in CAD mode (why one row has two rates):
        price_display & cost side  → the row's STORED fx_rate (what the
                                     trade cost in CAD back then)
        value & day_gain side      → the LIVE rate (what a sell brings
                                     in TODAY)
        total_gain                 = CAD value − CAD cost, so its %
                                     includes currency movement — the
                                     honest CAD return for a Canadian.
    A row converts only when it CAN: a USD row needs its stored rate
    (or, for legacy NULL rows, the live rate) AND — when quoted — a live
    rate for the value side. Anything unconvertible displays native;
    nothing is ever faked with a 1:1 rate.

    Why decorate server-side? The ledger can hold tickers the user never
    added to the watchlist, so the browser has no other way to price them —
    and this keeps main.js a pure renderer (numbers in, text out), matching
    the architecture rule in AGENTS.md.
    """
    transactions = db.get_transactions(g.portfolio_id)

    # Validate the display-currency key BEFORE doing any work — the same
    # contract as the chart's ?period= (a named 400 listing the options).
    display = request.args.get("currency", "CAD").strip().upper()
    if display not in ("CAD", "NATIVE"):
        return jsonify({"error": "currency must be one of: CAD, NATIVE"}), 400

    include_closed, _err = _parse_bool_param(
        request.args.get("include_closed"), "include_closed")
    if _err is not None:
        return _err

    view = request.args.get("view", "rows").strip().lower()
    if view not in ("rows", "summary"):
        return jsonify({"error": "view must be one of: rows, summary"}), 400

    if include_closed:
        quote_symbols = list(dict.fromkeys(tx["ticker"]
                                           for tx in transactions))
    else:
        _net = _net_qty_by_ticker(transactions)
        quote_symbols = [ticker for ticker, net_qty in _net.items()
                         if abs(net_qty) > FLAT_QTY_TOL]

    quotes = _decorate_transactions(transactions, display, quote_symbols)

    if view == "summary":
        return jsonify(_build_summary_payload(
            transactions, display, quotes, include_closed))
    return jsonify(transactions)


@app.route("/api/transactions/<int:tx_id>", methods=["PUT"])
def edit_transaction(tx_id):
    """Correct the user-typed facts of ONE existing transaction. The
    browser PUTs JSON like:
        {"date": "2026-08-30", "price": 231.10, "qty": 12, "type": "BUY"}

    The body has those required fields plus an optional fee. Ticker and
    currency are NOT editable (see the section banner above: identity and
    its yfinance-derived fact). If a client sends a "ticker" anyway it is
    ignored outright — the route never reads it.

    The ONE extra thing PUT does beyond POST: re-derive fx_rate from the
    (possibly corrected) date. The rate is a yfinance fact derived from
    the DATE, not the ticker — correcting the date while keeping the old
    rate would store a wrong fact.
    """
    # 404 BEFORE validation: when the id is the wrong part, "no transaction
    # with that id" is the useful answer — field-checking a nonexistent row
    # would just confuse. (Flask's <int:tx_id> converter 404s non-numeric
    # ids before this code even runs.) The row itself is kept: its
    # (non-editable) currency feeds the fx_rate re-derivation below.
    _start_telemetry_action("save_edit")
    row = db.get_transaction(tx_id, g.portfolio_id)
    if row is None:
        return jsonify({"error": f"no transaction with id {tx_id}"}), 404

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "expected JSON body with date, price, qty, type, optional fee"}), 400

    # Same validator as POST — one set of rules, no drift (see its docstring).
    fields, error = validate_tx_fields(body)
    if error:
        return error

    # update_transaction's SET list names the editable facts PLUS
    # the date-derived fx_rate, so ticker/currency physically cannot
    # change here. A False return means the row vanished between the
    # existence check and the UPDATE (deleted in another window) — same
    # 404 as above.
    if not db.update_transaction(
        tx_id,
        transaction_date=fields["transaction_date"],
        price=fields["price"],
        qty=fields["qty"],
        transaction_type=fields["transaction_type"],
        fx_rate=_derive_fx_rate(row["currency"], fields["transaction_date"]),
        fee=fields["fee"],
        portfolio_id=g.portfolio_id,
    ):
        return jsonify({"error": f"no transaction with id {tx_id}"}), 404

    # 200 with the truth, RE-READ from the DB: the reply shows exactly what
    # is now on disk (including the untouched ticker/currency), not what we
    # think we wrote.
    stored = db.get_transaction(tx_id, g.portfolio_id)
    app.logger.info(
        "event=transaction_updated request_id=%s tx_id=%d ticker=%r type=%r",
        g.request_id, tx_id, stored["ticker"], stored["transaction_type"],
    )
    # Same non-blocking warnings as POST (#45); exclude_id keeps the edited
    # row from flagging itself as its own duplicate/oversell.
    stored["warnings"] = compute_trade_warnings(
        db.get_transactions(g.portfolio_id),
        ticker=stored["ticker"],
        transaction_date=fields["transaction_date"],
        qty=fields["qty"],
        price=fields["price"],
        transaction_type=fields["transaction_type"],
        exclude_id=tx_id,
    )
    return jsonify(stored)


@app.route("/api/transactions/<int:tx_id>", methods=["DELETE"])
def remove_transaction(tx_id):
    """Delete one transaction permanently. 204 = gone. 404 = it never
    existed or was already deleted (double click, or another tab got there
    first) — the frontend refreshes either way and shows the stored truth,
    same rule as watchlist removal.
    """
    if not db.delete_transaction(tx_id, g.portfolio_id):
        return jsonify({"error": f"no transaction with id {tx_id}"}), 404
    app.logger.info(
        "event=transaction_deleted request_id=%s tx_id=%d", g.request_id, tx_id
    )
    # 204 No Content: success with nothing to say — the row is just gone.
    return "", 204


@app.route("/api/transactions/ticker/<symbol>", methods=["GET"])
def list_ticker_transactions(symbol):
    """Return one ticker's decorated rows in THIS portfolio, newest first.

    Same row shape and decoration as GET /api/transactions, fetched with
    exactly one get_quote call for the requested ticker (zero calls when
    the ticker has no rows here)."""
    ticker = symbol.strip().upper()
    if not ticker:
        return jsonify({"error": "ticker is required"}), 400

    display = request.args.get("currency", "CAD").strip().upper()
    if display not in ("CAD", "NATIVE"):
        return jsonify({"error": "currency must be one of: CAD, NATIVE"}), 400

    transactions = db.get_transactions_for_ticker(g.portfolio_id, ticker)
    if transactions:
        _decorate_transactions(transactions, display, [ticker])
    return jsonify(transactions)


@app.route("/api/transactions/ticker/<symbol>", methods=["DELETE"])
def remove_ticker_transactions(symbol):
    """Delete EVERY transaction of one ticker — the ledger's BULK verb,
    what the frontend's group row (one summary row per ticker) deletes.

    No collision with the per-row route above: its <int:tx_id> converter
    only matches digits, so the literal "ticker" path segment can never
    be mistaken for an id (and this route needs TWO segments after
    /api/transactions anyway).

    The reply shape mirrors the per-row verb exactly: 204 = gone,
    404 = nothing matched (unknown ticker, empty ledger, or another
    window already got there first). Watchlist membership is deliberately
    NOT touched — the watchlist is a separate list; watching a ticker and
    holding it are independent decisions.

    Deliberately no market data here: this route acts purely on stored
    facts, so it works even for a delisted ticker Yahoo can no longer
    quote — often exactly the ledger you WANT to wipe.
    """
    # Same trim + uppercase normalization as every route that takes a
    # symbol from a URL: "aapl" in the path must hit the stored "AAPL".
    ticker = symbol.strip().upper()

    deleted = db.delete_transactions_for_ticker(ticker, g.portfolio_id)
    if deleted == 0:
        # TIER 1 at INFO: expected client behavior (stale UI, typo, double
        # click) — no traceback; the ticker string IS the story.
        app.logger.info(
            "event=ticker_delete_rejected request_id=%s ticker=%r "
            "reason=no_transactions",
            g.request_id, ticker,
        )
        return jsonify(
            {"error": f"no transactions for ticker {ticker}"}
        ), 404

    # TIER 1 at INFO: an audit trail for a bulk destructive action — the
    # one line that says how many immutable facts this request erased.
    app.logger.info(
        "event=ticker_transactions_deleted request_id=%s ticker=%r "
        "deleted_count=%d",
        g.request_id, ticker, deleted,
    )
    return "", 204


# ---------------------------------------------------------------------------
# TRANSACTION IMPORTER — bulk-load a pasted batch of transactions.
#
# Two source formats, chosen by the request's "format" value:
#   tsv (default): tab-separated rows, four columns each —
#       CM<TAB>16 Mar 2026<TAB>132.55<TAB>1.296383
#   ws: Wealthsimple-style sentences, one per line —
#       CAGE - CIBC Asset Management Inc. - Avantis CIBC All-equity Asset
#       Allocation ETF: Bought 0.9167 shares at $23.17 per share
#       (executed at 2026-10-05)
# No side column (every imported row is a BUY) and no currency (derived
# from yfinance, exactly as POST /api/transactions does for hand-logged
# rows). WS rows resolve their bare ticker to ONE Yahoo listing by matching
# the fund description; no match or an ambiguous match is an error.
#
# Two routes, one parse function:
#   preview — parse + resolve/quote-check, return the report, write NOTHING.
#             The user sees exactly what commit would store before agreeing.
#   commit  — re-parse the SAME text (the server trusts nothing the client
#             could have edited between the two calls), then write.
# Best-effort per row, matching this codebase's resilience philosophy
# (market overview, portfolio history): 50 rows shouldn't die because row 17
# has a typo — valid rows import, broken rows come back with reasons.
# ---------------------------------------------------------------------------

IMPORT_FORMATS = ("tsv", "ws")
_WS_TAIL_RE = re.compile(
    r"^(?P<action>\S+) (?P<qty>\S+) shares at "
    r"\$(?P<price>\S+) per share \(executed at (?P<date>[^)]+)\)$"
)
_WS_NUMBER_RE = re.compile(r"^(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$")
_WS_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_WS_FORMAT_ERROR = (
    "expected WS format: TICKER - ISSUER - FUND NAME: Bought QTY shares "
    "at $PRICE per share (executed at YYYY-MM-DD)"
)
_WS_NON_TRADE_RE = re.compile(
    r"^(?:Money transfer (?:into|out of) the account|Deposit|Withdrawal)"
    r"(?: \(executed at \d{4}-\d{2}-\d{2}\))?$",
    re.IGNORECASE,
)


def _new_import_row(line_no, line):
    return {
        "line": line_no,
        "raw": line,
        "ticker": None,
        "transaction_date": None,
        "price": None,
        "qty": None,
        "transaction_type": None,
        "error": None,
    }


def _parse_tsv_import_rows(text):
    """Parse the original four-column tab-separated format."""
    rows = []
    # splitlines() handles both Unix (\n) and Windows (\r\n) endings, and
    # a trailing newline simply produces no extra element. Blank lines are
    # paste noise — skipped, but they still COUNT for line numbering, so
    # the report's line numbers match what the user sees in their editor.
    for line_no, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        # Every line gets a row dict up front — even one that fails at the
        # first check must appear in the report (with its reason).
        row = _new_import_row(line_no, line)
        rows.append(row)

        fields = line.split("\t")
        if len(fields) != 4:
            row["error"] = (
                f"expected 4 tab-separated columns, got {len(fields)}"
            )
            continue

        # .strip() per field: padded columns ("CM ␣␣\t16 Mar 2026 ␣") are
        # paste cosmetics, not a different format.
        ticker, date_text, price_text, qty_text = (
            field.strip() for field in fields
        )

        # Ticker: same trim + uppercase normalization as log_transaction —
        # "cm" and "CM" must land as the same ledger identity.
        row["ticker"] = ticker.upper()
        if not ticker:
            row["error"] = "ticker is required"
            continue

        # Date: strptime both VALIDATES ("16 Mar 2026" — day, abbreviated
        # English month, year) and PARSES it. The .date() matters: strptime
        # returns a DATETIME, and its isoformat() would smuggle a
        # "T00:00:00" tail into the ledger's date column. (A non-padded
        # day like "1 May 2026" parses fine.)
        try:
            row["transaction_date"] = datetime.strptime(
                date_text, "%d %b %Y"
            ).date().isoformat()
        except ValueError:
            row["error"] = f"date must be like '16 Mar 2026', got '{date_text}'"
            continue

        # Numbers: float() accepts everything the format promises, and a
        # fractional qty like 1.296383 is exactly why the qty column is
        # REAL. Strings like "10" never reach here as strings — the paste
        # is text, so EVERY value arrives as a string and gets converted.
        try:
            row["price"] = float(price_text)
        except ValueError:
            row["error"] = f"price must be a number, got '{price_text}'"
            continue
        try:
            row["qty"] = float(qty_text)
        except ValueError:
            row["error"] = f"qty must be a number, got '{qty_text}'"
            continue

        if not math.isfinite(row["price"]):
            row["error"] = f"price must be finite, got '{price_text}'"
            continue
        if not math.isfinite(row["qty"]):
            row["error"] = f"qty must be finite, got '{qty_text}'"
            continue

        # Same > 0 rule as validate_tx_fields: however well "0" or "-3"
        # parses, it's nonsense in a ledger.
        if row["price"] <= 0:
            row["error"] = f"price must be greater than 0, got '{price_text}'"
            continue
        if row["qty"] <= 0:
            row["error"] = f"qty must be greater than 0, got '{qty_text}'"
            continue

        # The format has no side column: every imported row is a BUY.
        # (Rework trigger: the day the source includes sells, this fixed
        # assignment becomes a column read.)
        row["transaction_type"] = "BUY"

    return rows


def _parse_ws_number(value, field_name):
    if not _WS_NUMBER_RE.fullmatch(value):
        return None, f"{field_name} must be a positive number, got '{value}'"
    number = float(value.replace(",", ""))
    if not math.isfinite(number):
        return None, f"{field_name} must be finite, got '{value}'"
    if number <= 0:
        return None, f"{field_name} must be greater than 0, got '{value}'"
    return number, None


def _parse_ws_import_rows(text):
    """Parse Wealthsimple-style sentence rows; pure (no network)."""
    rows = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        row = _new_import_row(line_no, line)
        rows.append(row)

        # Cash-account activity can appear in the same pasted field. It is
        # not a security trade, so keep the line visible as skipped instead
        # of flagging it as a broken transaction.
        if _WS_NON_TRADE_RE.fullmatch(line):
            row["skipped"] = True
            row["skip_reason"] = "non-transaction line"
            continue

        # Split at the LAST ": " before matching the fixed sentence tail.
        # A greedy regex head followed by a free-form date is quadratic on
        # long malformed lines; rpartition is linear and still preserves
        # colons inside the issuer/fund name.
        head, sep, tail = line.rpartition(": ")
        match = _WS_TAIL_RE.fullmatch(tail) if sep else None
        if not match:
            row["error"] = _WS_FORMAT_ERROR
            continue

        parts = head.split(" - ", 2)
        if len(parts) != 3:
            row["error"] = _WS_FORMAT_ERROR
            continue
        ticker, issuer, fund_name = (part.strip() for part in parts)
        if not ticker or not issuer or not fund_name:
            row["error"] = _WS_FORMAT_ERROR
            continue

        row["ticker"] = ticker.upper()
        row["_ws_name_parts"] = (issuer, fund_name)

        action = match.group("action")
        if action == "Sold":
            row["error"] = "only Bought rows are supported, got 'Sold'"
            continue
        if action != "Bought":
            row["error"] = (
                f"action must be Bought, got '{action}'")
            continue

        qty_text = match.group("qty")
        price_text = match.group("price")
        row["qty"], qty_error = _parse_ws_number(qty_text, "qty")
        if qty_error:
            row["error"] = qty_error
            continue
        row["price"], price_error = _parse_ws_number(price_text, "price")
        if price_error:
            row["error"] = price_error
            continue

        date_text = match.group("date")
        if not _WS_DATE_RE.fullmatch(date_text):
            row["error"] = (
                f"date must be like '2026-10-05', got '{date_text}'")
            continue
        try:
            row["transaction_date"] = date.fromisoformat(date_text).isoformat()
        except ValueError:
            row["error"] = f"date must be a valid date, got '{date_text}'"
            continue

        row["transaction_type"] = "BUY"

    return rows


def parse_import_text(text, fmt="tsv"):
    """Parse a paste of transaction rows into report dicts.

    `fmt` is "tsv" (default, original format) or "ws" (Wealthsimple
    sentences). Unknown formats raise ValueError; routes validate first.
    Returns a list where every item describes ONE line of the paste:
      * a valid row: normalized fields with error=None
      * a broken row: error="<human-readable reason>" — partial fields stay
    Both shapes carry "line" and "raw". Broken rows are DATA, never
    exceptions: one bad line must not abort the batch. WS rows also carry
    private `_ws_name_parts` for the resolver; `_resolve_ws_rows` removes it
    before any response is serialized. Known account-activity lines in WS
    input (deposits/transfers) carry skipped=True and no error.
    """
    if fmt == "tsv":
        return _parse_tsv_import_rows(text)
    if fmt == "ws":
        return _parse_ws_import_rows(text)
    raise ValueError(f"unknown import format: {fmt!r}")


def _import_text_or_error():
    """Shared body check for both import routes.

    Returns (text, format, None) on success. Returns (None, None,
    (response, status)) when the body is missing/not JSON/not a dict, the
    text is not a nonblank string, or the format is not exactly "tsv" or
    "ws". Missing format defaults to "tsv" for old clients.
    """
    body = request.get_json(silent=True)
    text = body.get("text") if isinstance(body, dict) else None
    if not isinstance(text, str) or not text.strip():
        return None, None, (
            jsonify({"error": "expected JSON body like {\"text\": \"<pasted rows>\"}"}),
            400,
        )
    fmt = body.get("format", "tsv")
    if not isinstance(fmt, str) or fmt not in IMPORT_FORMATS:
        return None, None, (
            jsonify({"error": "format must be 'tsv' or 'ws'"}),
            400,
        )
    return text, fmt, None


def _resolve_ws_rows(rows):
    """Resolve WS source tickers to unique Yahoo listings.

    Returns the set of line numbers whose resolution failed. Memoizes by
    (uppercased source ticker, description parts) per request, caching both
    successes and failures. Removes `_ws_name_parts` from every WS row on
    every path so it never leaks into a response or database call. Skipped
    rows and TSV rows are untouched and return an empty failure set.
    """
    failed_lines = set()
    memo = {}
    for row in rows:
        if row.get("skipped") or "_ws_name_parts" not in row:
            continue
        source = row["ticker"]
        name_parts = row.pop("_ws_name_parts")
        if row["error"] is not None:
            continue
        key = (source, name_parts)
        if key not in memo:
            try:
                memo[key] = (resolve_ws_ticker(source, name_parts), None)
            except ValueError as exc:
                memo[key] = (None, str(exc) or (
                    f"could not resolve WS ticker {source} to a unique "
                    "Yahoo listing"))
            except Exception as exc:
                app.logger.warning(
                    "event=ws_ticker_resolution_failed request_id=%s "
                    "line=%s error_type=%s",
                    _request_id(), row["line"], type(exc).__name__,
                )
                memo[key] = (
                    None,
                    f"could not resolve WS ticker {source} to a unique "
                    "Yahoo listing",
                )
        resolved, error = memo[key]
        if error is not None:
            row["error"] = error
            failed_lines.add(row["line"])
        else:
            row["ticker"] = resolved
    return failed_lines


def _quote_unique_tickers(rows, include_failures=False):
    """One get_quote per UNIQUE ticker among the parseable rows.

    Same dedup idea as list_transactions: a batch of 30 CM trades pays for
    exactly ONE quote. Unquotable tickers map to None rather than raising —
    the caller decides what "can't be priced" means for its row (here: the
    row can't be stored, because currency comes FROM the quote).
    """
    quotes = {}
    failures = []
    for row in rows:
        if (row.get("skipped") or row["error"] is not None
                or row["ticker"] in quotes):
            continue
        try:
            quotes[row["ticker"]] = get_quote(row["ticker"])
        except Exception as exc:
            # Wide catch on purpose: yfinance fails in many ways, and a
            # dead ticker is data (a report line), not a crash.
            quotes[row["ticker"]] = None
            failures.append((row["ticker"], type(exc).__name__))
    return (quotes, failures) if include_failures else quotes


def mark_import_duplicates(rows, existing):
    """Mark each valid preview row that matches an existing transaction.

    The match rule is the same five fields as compute_trade_warnings
    (#45): ticker, transaction_date, transaction_type, qty and price
    must all match, with qty/price compared within FLAT_QTY_TOL. FEE IS
    DELIBERATELY NOT COMPARED: the paste format has no fee column, so an
    existing row logged with a fee must still flag as a possible
    duplicate.

    `existing` is db.get_transactions(g.portfolio_id) — the caller
    scopes it to ONE portfolio. The first match wins, so one row never
    counts twice. Every row gets a boolean "duplicate" key; rows already
    carrying an error (parse or quote) are skipped: they cannot be
    imported, so there is nothing to warn about.

    Pure and side-effect free apart from stamping the rows: no DB, no
    network. Returns the number of flagged rows. The write routes never
    call this — duplicates are a preview warning, not a rule.
    """
    count = 0
    for row in rows:
        row["duplicate"] = False
        if row.get("skipped") or row["error"] is not None:
            continue
        for tx in existing:
            if (tx["ticker"] == row["ticker"]
                    and tx["transaction_date"] == row["transaction_date"]
                    and tx["transaction_type"] == row["transaction_type"]
                    and abs(tx["qty"] - row["qty"]) <= FLAT_QTY_TOL
                    and abs(tx["price"] - row["price"]) <= FLAT_QTY_TOL):
                row["duplicate"] = True
                count += 1
                break
    return count


def _import_cost_basis_summary(rows):
    """Summarize the CAD cost basis that the preview's valid rows add.

    Pure and read-only: no DB or network. Returns
    (cost_basis_added, unavailable_count). Every valid import row is a
    BUY with no fee, so its cost is price * qty * its own stored fx_rate
    — the same formula the dashboard's cost basis uses. Possible
    duplicates count because commit writes them after confirmation;
    skipped and errored rows do not count.

    A row converts only when its currency is USD or CAD and its fx_rate
    is usable. If ANY valid row cannot convert, cost_basis_added is None
    (never a partial sum that looks complete) and unavailable_count says
    how many valid rows lacked a conversion. With no valid rows, the
    total is 0.0 and the count is 0. Preview's rate comes from its own
    derivation (including the live-rate fallback), so a later commit can
    derive a different live rate for the same row.
    """
    total = 0.0
    unavailable_count = 0
    for row in rows:
        if row.get("skipped") or row["error"] is not None:
            continue
        rate = row.get("fx_rate")
        if (row.get("currency") not in ("USD", "CAD")
                or not _usable_fx_rate(rate)):
            unavailable_count += 1
            continue
        product = row["price"] * row["qty"] * rate
        new_total = total + product
        if not math.isfinite(product) or not math.isfinite(new_total):
            unavailable_count += 1
            continue
        total = new_total
    if unavailable_count:
        return None, unavailable_count
    return total, 0


@app.route("/api/transactions/import/preview", methods=["POST"])
def import_preview():
    """Parse the paste and quote-check its tickers. Writes NOTHING.

    Body {"text": ..., "format": "tsv" | "ws"}; missing format means "tsv".
    Returns {"rows": [...], "valid_count": n, "invalid_count": m,
    "skipped_count": s, "duplicate_count": k, "cost_basis_added": x,
    "cost_basis_unavailable_count": u}, where valid rows are decorated
    with their yfinance-derived "currency", the date-derived "fx_rate"
    (the USDCAD close on that row's own date) AND the boolean "duplicate"
    flag from mark_import_duplicates — so the user sees exactly what
    commit will store, conversion fact included, plus which rows already
    exist in the ledger. cost_basis_added is the CAD cost basis all valid
    rows add (possible duplicates included), or null with u = the number
    of valid rows lacking an honest CAD conversion. WS account-activity
    rows are counted as skipped and excluded from valid/invalid. The
    zero-writes rule is what makes the preview trustworthy: the ledger
    is untouched, so previewing is always safe.
    """
    _start_telemetry_action("import_preview")
    text, fmt, error = _import_text_or_error()
    if error:
        g.telemetry_outcome = ("failed", "format")
        return error

    rows = parse_import_text(text, fmt)
    resolution_failed_lines = _resolve_ws_rows(rows)
    quotes, quote_failures = _quote_unique_tickers(rows, include_failures=True)
    _log_aggregate_degradation(
        "market_quotes_degraded", "import_preview", len(quotes),
        len(quotes) - len(quote_failures), quote_failures,
    )

    reasons = set()
    for row in rows:
        if row.get("skipped"):
            continue  # cash-account line, not a trade
        if row["error"] is not None:
            reasons.add(
                "unquotable" if row["line"] in resolution_failed_lines
                else "format")
            continue  # already broken at parse time — leave that reason
        quote = quotes[row["ticker"]]
        if quote is None:
            # Same rule as log_transaction's 404: the ticker isn't proven
            # real, and with no quote there is no currency — no row.
            row["error"] = "unknown or unquotable ticker"
            reasons.add("unquotable")
        else:
            row["currency"] = quote["currency"]

    # Same decoration as the currency, one fact deeper: each valid row
    # shows the conversion rate of ITS OWN date (memoized per date).
    _derive_fx_rates_for_rows(rows, quotes)

    # The ledger is READ, never written: preview stays zero-writes. The
    # comparison is scoped to the caller's portfolio by the hook.
    duplicate_count = mark_import_duplicates(
        rows, db.get_transactions(g.portfolio_id))

    skipped_count = sum(1 for row in rows if row.get("skipped"))
    valid_count = sum(1 for row in rows
                      if not row.get("skipped") and row["error"] is None)
    invalid_count = len(rows) - valid_count - skipped_count
    cost_basis_added, cost_basis_unavailable_count = (
        _import_cost_basis_summary(rows))
    _record_import_outcome(valid_count, reasons)
    return jsonify({
        "rows": rows,
        "valid_count": valid_count,
        "invalid_count": invalid_count,
        "skipped_count": skipped_count,
        "duplicate_count": duplicate_count,
        "cost_basis_added": cost_basis_added,
        "cost_basis_unavailable_count": cost_basis_unavailable_count,
    })


@app.route("/api/transactions/import/commit", methods=["POST"])
def import_commit():
    """Write the paste's valid rows into the ledger. Best-effort per row.

    Body {"text": ..., "format": "tsv" | "ws"} AGAIN — the same text and
    format preview saw (missing format means "tsv"). Re-parsing and
    re-resolving server-side (instead of trusting a client-sent row list)
    means the ledger only ever stores what THIS parse says; the browser had
    no opportunity to edit anything in between.

    Returns {"imported": n, "failed": [...]} at 200 even when imported
    is 0 — the request succeeded; the report IS the answer. A 400 would
    claim the request was malformed, when the honest story is "nothing
    qualified".
    """
    _start_telemetry_action("import_commit")
    text, fmt, error = _import_text_or_error()
    if error:
        g.telemetry_outcome = ("failed", "format")
        return error

    rows = parse_import_text(text, fmt)
    resolution_failed_lines = _resolve_ws_rows(rows)
    quotes, quote_failures = _quote_unique_tickers(rows, include_failures=True)
    _log_aggregate_degradation(
        "market_quotes_degraded", "import_commit", len(quotes),
        len(quotes) - len(quote_failures), quote_failures,
    )

    # Derive every valid row's conversion fact up front (memoized per
    # currency+date) — the commit-side twin of preview's decoration.
    _derive_fx_rates_for_rows(rows, quotes)

    imported_count = 0
    failed = []
    reasons = set()
    for row in rows:
        if row.get("skipped"):
            continue
        if row["error"] is not None:
            reasons.add(
                "unquotable" if row["line"] in resolution_failed_lines
                else "format")
            failed.append(row)  # parse-stage failure: report it, skip it
            continue

        quote = quotes[row["ticker"]]
        if quote is None:
            # Quotable at preview but dead by commit (Yahoo hiccup) is the
            # same verdict as any other bad ticker: skip, report, never
            # fatal to the rest of the batch.
            row["error"] = "unknown or unquotable ticker"
            reasons.add("unquotable")
            failed.append(row)
            continue

        # All checks passed — write the immutable facts (BUY forced by the
        # parser; currency from the quote; fx_rate from the row's OWN
        # date — commit trusts the re-parse, never the preview).
        row["currency"] = quote["currency"]
        try:
            row["id"] = db.add_transaction(
                ticker=row["ticker"],
                transaction_date=row["transaction_date"],
                price=row["price"],
                qty=row["qty"],
                currency=quote["currency"],
                transaction_type=row["transaction_type"],
                fx_rate=row["fx_rate"],
                fee=None,
                portfolio_id=g.portfolio_id,
            )
        except Exception:
            app.logger.warning(
                "event=import_database_write_failed request_id=%s line=%s",
                g.request_id, row["line"],
                exc_info=True,
            )
            row["error"] = "database write failed"
            reasons.add("write")
            failed.append(row)
            continue
        imported_count += 1

    # TIER 1 at INFO: a batch with failures is normal client behavior (a
    # paste with typos), fully visible in the response — this line is the
    # audit trail, not a cry for help.
    app.logger.info(
        "event=transaction_import_completed request_id=%s imported_count=%d "
        "failed_count=%d",
        g.request_id, imported_count, len(failed),
    )
    _record_import_outcome(imported_count, reasons)
    return jsonify({"imported": imported_count, "failed": failed})


# ---------------------------------------------------------------------------
# STOCK DETAIL PAGE — /stock/<symbol> plus the JSON endpoints that feed it.
#
# The dashboard prices a PORTFOLIO (ledger facts + live quotes); this page
# prices ONE SECURITY. Same visual shell, simpler math: a stock has no
# ledger behind it, so there is no cost basis — and therefore no total
# return, the one dashboard number this page deliberately lacks.
#
# Four endpoints, sized to their data's weight and refresh rhythm:
#   /api/stock/<symbol>              light  (fast_info)  — polled every 60s
#   /api/stock/<symbol>/stats        heavy  (Ticker.info) — once per page load
#   /api/stock/<symbol>/financials   heavy  (income_stmt) — once per page load
#   /api/stock/<symbol>/history      medium (bar closes)  — per button click
#
# ERROR CONVENTION (differs from the dashboard's multi-symbol endpoints on
# purpose): an unquotable symbol here is 404, not graceful degradation —
# when ONE symbol is the entire request there is nothing left to degrade
# to. Same verdict as watchlist-add and transaction-log.
#
# /api/search lives in this section too: it exists to feed the navbar's
# suggestion dropdown, whose whole job is navigating to this page.
# ---------------------------------------------------------------------------


@app.route("/stock/<symbol>")
def stock_page(symbol):
    """Render the detail-page shell. Rendering NEVER touches the network:
    the template ships blank placeholders and stock.js fills them from the
    JSON endpoints below — the same "browser does all rendering" rule as
    the dashboard. The uppercased symbol rides into the template so it can
    stamp <body data-symbol> (stock.js's identity hook) and <title>.

    One DB read rides along (never Yahoo): whether this symbol is already
    on the SESSION USER's watchlist. Stamping the answer into the HTML
    (data-watched) lets stock.js paint the button's check mark at load —
    the alternative, a fetch on boot, would flicker and put a network call
    on the critical path. The symbol is uppercased FIRST so the lookup
    matches what the watchlist routes stored."""
    symbol = symbol.strip().upper()
    return render_template(
        "stock.html", symbol=symbol,
        watched=db.is_watched(symbol, g.user["id"])
    )


@app.route("/api/search")
def ticker_search():
    """Turn a free-text query into ticker suggestions for the navbar.

    ?q=apple  ->  {"results": [{symbol, name, exchange, type}, ...]}

    An empty/missing q is a 400 BEFORE any network call (nothing to
    search). Empty results are a normal 200 with an empty list — the
    dropdown shows "No matches". A failed Yahoo search is a 503: the
    SEARCH service is unavailable and the dropdown says so, but the page
    keeps working — search is an entry point, not the page's data.
    """
    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({"error": "query parameter q is required"}), 400

    try:
        results = search_tickers(query)
    except Exception as exc:
        # Wide catch on purpose: yfinance fails in many ways. TIER 1 at
        # warning WITH the traceback — a dead search is a degraded app
        # (everything else still works), and the cause is not knowable
        # from the outside.
        app.logger.warning(
            "event=search_failed request_id=%s query_length=%d error_type=%s",
            g.request_id, len(query), type(exc).__name__,
        )
        return jsonify({"error": "search service unavailable"}), 503

    return jsonify({"results": results})


@app.route("/api/market/volume-leaders")
def volume_leaders():
    """Top 10 highest-volume stocks today, top 1 per market sector.

    Scans hardcoded sector leaders (2-3 liquid tickers per sector) and
    picks the highest-volume stock per sector, then returns the top 10
    overall by volume. Cached server-side for 5 minutes.

    Reply shape: {"leaders": [{symbol, name, price, change, change_pct,
                                volume}, ...]}

    Never a 500 — partial data is fine. If everything fails, the list
    is empty and the frontend shows a graceful empty state.
    """
    try:
        leaders = get_volume_leaders()
    except Exception as exc:
        # Wide catch on purpose: volume leaders are a convenience feature,
        # not core data. A total failure degrades to an empty list — the
        # tab shows "No data available" rather than breaking the page.
        app.logger.warning(
            "event=volume_leaders_failed request_id=%s error_type=%s",
            g.request_id, type(exc).__name__,
        )
        leaders = []

    return jsonify({"leaders": leaders})


@app.route("/api/quote/<symbol>")
def quote(symbol):
    """One security's live price — the LIGHTWEIGHT slice of
    /api/stock/<symbol> that the ledger's Ticker field calls to prefill the
    Price input when a symbol is picked (from the suggestion dropdown or the
    stock page's deep-link).

    Why a separate endpoint instead of reusing /api/stock/<symbol>: that
    route also fetches the display NAME via get_name (the heavy `Ticker.info`
    endpoint — process-lifetime cached, but slow on a cold process). The form
    only needs the number, so this route ships the get_quote dict alone and
    never touches get_name — picking a symbol on the ledger must feel instant,
    not like a company-profile lookup.

    Reply shape: exactly the get_quote dict (symbol, price, previous_close,
    currency, change, change_pct). Same contract as the other single-symbol
    routes: case-normalized, and an unquotable symbol is a plain 404 — the
    prefill silently leaves the price empty and the user types it (the POST
    route re-validates the ticker anyway).

    Optional `?date=YYYY-MM-DD` asks for the recorded close ON-OR-BEFORE
    that date instead of the live quote — the ledger uses it to price a
    past transaction by the selected Date. Its reply shape is narrower
    (symbol, price, date) because a historical close has no change fields.
    A malformed date is a 400; a date with no covered bar is a 404.
    """
    # Same normalize-to-canonical-form rule as every symbol route.
    symbol = symbol.strip().upper()

    date_arg = request.args.get("date")
    if date_arg is not None:
        # Reject impossible calendar days (2026-02-30) here: the client
        # only ever sends a real date, so a bad one is a bug, not data.
        try:
            date_iso = date.fromisoformat(date_arg).isoformat()
        except ValueError:
            return jsonify({"error": "date must be YYYY-MM-DD (a real calendar date)"}), 400

        try:
            price = get_price_on(symbol, date_iso)
        except Exception:
            # TIER 1 at INFO — a date before the symbol existed needs no
            # stack trace; the form just leaves the price empty.
            app.logger.info(
                "event=historical_price_unavailable request_id=%s symbol=%r "
                "date=%r",
                g.request_id, symbol, date_iso,
            )
            return jsonify({"error": f"no price for {symbol} on {date_iso}"}), 404

        return jsonify({"symbol": symbol, "price": price, "date": date_iso})

    try:
        # Keep the route's response object independent from the data-layer
        # result, matching the decoration pattern used by stock_quote.
        return jsonify(dict(get_quote(symbol)))
    except Exception:
        # TIER 1 at INFO — same expected-client-behavior rule as stock_quote:
        # an unquotable symbol is usually a typo, not a malfunction.
        app.logger.info(
            "event=quote_unavailable request_id=%s operation=quote symbol=%r",
            g.request_id, symbol,
        )
        return jsonify({"error": f"unknown or unquotable symbol: {symbol}"}), 404


@app.route("/api/stock/<symbol>")
def stock_quote(symbol):
    """One security's live quote + display name — the detail page's polled
    endpoint (every 60s, like the dashboard's sections).

    Reply shape: the get_quote dict (symbol, price, previous_close,
    currency, change, change_pct) plus "name" — None when Yahoo's heavier
    name endpoint flakes, so the header falls back to the bare symbol
    (same degrade rule as the watchlist rows).
    """
    # Same normalize-to-canonical-form rule as every route that takes a
    # symbol from the URL: "aapl" and "AAPL" must hit the same cache slot.
    symbol = symbol.strip().upper()

    def _sq_quote():
        try:
            return dict(get_quote(symbol)), None
        except Exception as exc:
            return None, type(exc).__name__

    def _sq_name():
        try:
            return get_name(symbol), None
        except Exception as exc:
            return None, type(exc).__name__

    # Explicit pool (not `with`): on the 404 path the name fetch is useless
    # and must not block the reply — shutdown(wait=False, cancel_futures=True).
    pool = ThreadPoolExecutor(max_workers=2)
    _quote_fut = _submit(pool, _sq_quote)
    _name_fut = _submit(pool, _sq_name)
    quote, _quote_err = _quote_fut.result()
    if quote is None:
        app.logger.info(
            "event=quote_unavailable request_id=%s operation=stock_quote "
            "symbol=%r",
            g.request_id, symbol,
        )
        pool.shutdown(wait=False, cancel_futures=True)
        return jsonify({"error": f"unknown or unquotable symbol: {symbol}"}), 404
    try:
        name_value, name_error = _name_fut.result()
    finally:
        pool.shutdown(wait=True)
    if name_error is not None:
        app.logger.debug(
            "event=market_name_unavailable request_id=%s operation=stock_quote "
            "symbol=%r error_type=%s",
            g.request_id, symbol, name_error,
        )
        quote["name"] = None
    else:
        quote["name"] = name_value
    return jsonify(quote)


@app.route("/api/stock/<symbol>/stats")
def stock_stats(symbol):
    """The detail page's stats grid, fetched ONCE per page load (not
    polled): these numbers reset daily, and the endpoint behind them
    (Ticker.info) is the heaviest one yfinance offers."""
    symbol = symbol.strip().upper()

    try:
        return jsonify(get_stats(symbol))
    except Exception as exc:
        # The quote worked (the page rendered) but stats didn't — degraded,
        # not dead. TIER 1 at warning with traceback: on screen the grid
        # just gap-fills to "—" and this log line is the reason.
        app.logger.warning(
            "event=stock_data_degraded request_id=%s operation=stats "
            "symbol=%r error_type=%s",
            g.request_id, symbol, type(exc).__name__,
        )
        return jsonify({"error": f"no stats available for {symbol}"}), 404


@app.route("/api/portfolio/position")
def portfolio_position():
    """The signed-in person's holding in ONE security, in NATIVE money.

    The stock detail page's "your stake" card: net qty, average cost
    (the same oldest-first replay the ledger group rows use), cost
    basis, live worth, profit $/%, and the day move. Native currency
    only — no FX call, so a USD holding never needs a rate.

    A symbol not held returns {"symbol", "held": false} (the frontend
    hides the card). A held symbol whose quote fails returns facts
    only (qty, avg_cost, cost_basis); live keys are omitted so the
    frontend gap-fills "—" instead of a fake number.
    """
    symbol = (request.args.get("symbol") or "").strip().upper()
    if not symbol:
        return jsonify({"error": "symbol is required"}), 400

    # One-ticker scoped read: the ledger can hold thousands of unrelated
    # rows, and the position card only ever replays this symbol.
    rows = db.get_transactions_for_ticker(g.portfolio_id, symbol)
    if not rows:
        return jsonify({"symbol": symbol, "held": False})

    pos_qty = 0.0
    pos_cost = 0.0
    for tx in reversed(rows):
        signed = tx["qty"] if tx["transaction_type"] == "BUY" else -tx["qty"]
        px = tx["price"]
        # Legacy-zero guard (same rule as the other two replays).
        fee_per_share = ((tx["fee"] or 0) / tx["qty"] * px / tx["price"]
                         if tx["qty"] and tx["price"] else 0)
        opening_price = px + fee_per_share if signed > 0 else px - fee_per_share
        if abs(pos_qty) <= FLAT_QTY_TOL:
            pos_qty = signed
            pos_cost = abs(signed) * opening_price
            continue
        if (pos_qty > 0) == (signed > 0):
            pos_qty += signed
            pos_cost += abs(signed) * opening_price
            continue
        pool_avg = pos_cost / abs(pos_qty)
        if abs(signed) <= abs(pos_qty):
            pos_qty += signed
            pos_cost = abs(pos_qty) * pool_avg
            if abs(pos_qty) <= FLAT_QTY_TOL:
                pos_qty = 0.0
                pos_cost = 0.0
        else:
            excess = abs(signed) - abs(pos_qty)
            if excess <= FLAT_QTY_TOL:
                pos_qty = 0.0
                pos_cost = 0.0
            else:
                pos_qty = excess if signed > 0 else -excess
                pos_cost = excess * opening_price

    avg_cost = (
        pos_cost / abs(pos_qty) if abs(pos_qty) > FLAT_QTY_TOL else None
    )

    net_qty = 0.0
    cost = 0.0
    for tx in rows:
        sign = 1 if tx["transaction_type"] == "BUY" else -1
        net_qty += sign * tx["qty"]
        cost += sign * tx["price"] * tx["qty"] + (tx["fee"] or 0)

    if abs(net_qty) <= FLAT_QTY_TOL or avg_cost is None:
        return jsonify({"symbol": symbol, "held": False})

    currency = rows[0]["currency"]
    facts = {
        "symbol": symbol,
        "currency": currency,
        "qty": net_qty,
        "avg_cost": avg_cost,
        "cost_basis": cost,
        "held": True,
    }

    try:
        quote = get_quote(symbol)
    except Exception as exc:
        app.logger.warning(
            "event=stock_data_degraded request_id=%s operation=position "
            "symbol=%r error_type=%s",
            g.request_id, symbol, type(exc).__name__,
        )
        return jsonify(facts)

    value = net_qty * quote["price"]
    gain = value - cost
    return jsonify({
        **facts,
        "price": quote["price"],
        "previous_close": quote["previous_close"],
        "value": value,
        "gain": gain,
        "gain_pct": gain / cost * 100 if cost > 0 else None,
        "day_gain": net_qty * quote["change"],
        "day_gain_pct": quote["change_pct"],
    })


@app.route("/api/stock/<symbol>/financials")
def stock_financials(symbol):
    """The detail page's annual income statement, fetched ONCE per page
    load (not polled): yearly figures from Yahoo's heaviest statement
    endpoint — same refresh rhythm as the stats grid, for the same
    reason. Securities with no statement (ETFs, crypto, indices) get a
    404 and the frontend hides the table; that absence is normal, not
    an error worth a traceback."""
    symbol = symbol.strip().upper()

    try:
        return jsonify(get_financials(symbol))
    except Exception as exc:
        # A missing statement must not sink the page — degraded, not
        # dead. TIER 1 at warning WITHOUT a traceback: on screen the
        # card just stays hidden and this log line is the reason.
        app.logger.warning(
            "event=stock_data_degraded request_id=%s operation=financials "
            "symbol=%r error_type=%s",
            g.request_id, symbol, type(exc).__name__,
        )
        return jsonify({"error": f"no financials available for {symbol}"}), 404


@app.route("/api/stock/<symbol>/events")
def stock_events(symbol):
    """The detail page's earnings/dividend Events card, fetched ONCE per
    page load (not polled): event dates reset at most daily, and the
    calendar endpoint is heavy — same refresh rhythm as the stats grid,
    for the same reason. Securities with no calendar or dividends
    (crypto, many growth ETFs) get a 404 and the frontend hides the
    card; that absence is normal, not an error worth a traceback."""
    symbol = symbol.strip().upper()

    try:
        return jsonify(get_events(symbol))
    except Exception as exc:
        # A missing calendar must not sink the page — degraded, not
        # dead. TIER 1 at warning WITHOUT a traceback: on screen the
        # card just stays hidden and this log line is the reason.
        app.logger.warning(
            "event=stock_data_degraded request_id=%s operation=events "
            "symbol=%r error_type=%s",
            g.request_id, symbol, type(exc).__name__,
        )
        return jsonify({"error": f"no events available for {symbol}"}), 404


@app.route("/api/stock/<symbol>/history")
def stock_history(symbol):
    """One security's close prices over a timeframe — the raw line the
    chart plots. Same ?period= contract as /api/portfolio/history
    (validated against the same PERIOD_MAP), but no ledger math: the
    values ARE the closes.

    Without comparisons, get_history returns {label: close} and this route
    preserves the original raw-price reply. With `benchmark`, the primary
    symbol and every benchmark are rebased to growth-of-$100 on their union
    axis; failed benchmarks degrade independently while a failed primary
    remains a 404.
    """
    symbol = symbol.strip().upper()

    period = request.args.get("period", "5D").upper()
    if period not in PERIOD_MAP:
        # Identical validation to the portfolio route — same dict, same
        # "here are the valid options" reply.
        options = ", ".join(sorted(PERIOD_MAP))
        return jsonify({"error": f"period must be one of: {options}"}), 400

    try:
        benchmark_symbols = _parse_compare_symbols(
            request.args.get("benchmark", "")
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    # The primary cannot be its own comparison. Keep this defensive rule at
    # the route boundary even though the picker also blocks it.
    benchmark_symbols = [
        benchmark for benchmark in benchmark_symbols if benchmark != symbol
    ]
    symbols = [symbol] + benchmark_symbols
    results = {}
    errors = {}

    def fetch_one(history_symbol):
        try:
            return history_symbol, get_history(history_symbol, period), None
        except Exception as exc:
            return history_symbol, None, type(exc).__name__

    failures = []
    with ThreadPoolExecutor(max_workers=min(len(symbols), 8)) as pool:
        # _submit futures (not pool.map) so the stale scope propagates.
        _hist_futs = [_submit(pool, fetch_one, s) for s in symbols]
        for history_symbol, history, error_type in [f.result() for f in _hist_futs]:
            if history is None or (history_symbol != symbol and not history):
                errors[history_symbol] = (
                    f"no history available for {history_symbol}"
                )
                failures.append((history_symbol, error_type or "EmptyHistory"))
            else:
                results[history_symbol] = history

    _log_aggregate_degradation(
        "market_history_degraded", "stock_history", len(symbols),
        len(results), failures, period=period,
    )

    if symbol in errors:
        return jsonify({"error": f"no history available for {symbol}"}), 404

    primary = results[symbol]
    if not benchmark_symbols:
        labels = sorted(primary)
        return jsonify({
            "labels": labels,
            "values": [primary[label] for label in labels],
        })

    all_labels = set(primary)
    for benchmark in benchmark_symbols:
        if benchmark in results:
            all_labels.update(results[benchmark])
    labels = sorted(all_labels)

    return jsonify({
        "labels": labels,
        "values": _rebase_series(labels, primary),
        "normalized": True,
        "benchmarks": [
            {
                "symbol": benchmark,
                "values": (
                    None if benchmark in errors
                    else _rebase_series(labels, results[benchmark])
                ),
                "error": errors.get(benchmark),
            }
            for benchmark in benchmark_symbols
        ],
    })


# ---------------------------------------------------------------------------
# CLI — one maintenance command for the person at the server's terminal.
#
#   python app.py reset-password <username>
#
# This is the ONLY "forgot password" recovery path: it runs where the
# owner runs (the machine the dev server lives on), so no web-facing
# reset, no email, no questions. It is deliberately usable even when the
# person is signed out and is the ONLY user — the exact case the web
# routes cannot help with.
# ---------------------------------------------------------------------------

def perform_password_reset(username, new_password):
    """Set a NEW password for one account. Returns (ok, message).

    Same rules the web forms enforce: trim the username, 8..128
    character passwords, uniform wording. Bumps password_version so all
    browsers sign out.
    """
    user = db.get_user_by_username((username or "").strip())
    if user is None:
        return False, "No account with that name on this server."
    if not PASSWORD_MIN <= len(new_password or "") <= PASSWORD_MAX:
        return False, "Passwords are 8 to 128 characters."
    outcome = db.set_password_and_bump(
        user["id"], generate_password_hash(new_password))
    if outcome == "missing":
        return False, "No account with that name on this server."
    app.logger.info(
        "event=password_reset user_id=%d username=%r",
        user["id"], user["username"],
    )
    return True, f"Password updated for {user['username']}."


def run_reset_password_command(username):
    """Terminal entry for reset-password: typed-twice hidden input."""
    first = getpass.getpass("New password: ")
    confirm = getpass.getpass("Confirm password: ")
    if first != confirm:
        print("Passwords do not match.", file=sys.stderr)
        return 1
    ok, message = perform_password_reset(username, first)
    print(message, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def run_assign_owner_command(username):
    """Local-only recovery: promote ONE existing account to owner.

    Exit 0 assigned, 1 refused (owner exists or no such account), and 2
    invalid arguments. Never transfers ownership and never enables sign-up.
    """
    target = (username or "").strip()
    if not 1 <= len(target) <= USERNAME_MAX:
        print("Usage: python app.py assign-owner <username>",
              file=sys.stderr)
        return 2
    outcome = db.assign_owner(target)
    if outcome == "assigned":
        print(f"Owner assigned to {target}.")
        return 0
    if outcome == "owner-exists":
        print("This server already has an owner; ownership is not "
              "transferred.", file=sys.stderr)
        return 1
    print("No account with that name on this server.", file=sys.stderr)
    return 1


def run_rotate_session_secret_command():
    """Local-only recovery: replace the session signing key.

    Run this with the service STOPPED. The running process reads the secret
    at startup, so a restart is REQUIRED before the new key takes effect.
    All old cookies then require a new login.
    """
    db.rotate_session_secret()
    print("Session secret rotated. Restart the server for it to take "
          "effect; all existing sessions must sign in again.")
    return 0


def perform_fx_backfill(user_id):
    """Repair one user's USD rows that have no stored fx_rate.

    For every transaction whose currency is USD and whose fx_rate is NULL
    (pre-feature rows, or rows Yahoo could not answer for at save time),
    re-derive the USDCAD close on that row's OWN date with
    `get_fx_rate_on` and store it. HISTORICAL ONLY: there is deliberately
    NO live-rate fallback here, so a date with no bar stays NULL instead
    of freezing an approximation as a fact.

    Returns {"fixed": int, "unresolved": [{"ticker", "date",
    "reason"}, ...]}. Logs one INFO summary with counts and no amounts.
    """
    summary = {"fixed": 0, "unresolved": []}
    for portfolio in db.get_portfolios(user_id):
        for row in db.get_unrated_usd_transactions(portfolio["id"]):
            try:
                rate = get_fx_rate_on("USD", "CAD", row["transaction_date"])
            except Exception as exc:
                # Broad catch on purpose: a Yahoo gap raises ValueError,
                # but network/parse failures raise other types — all of
                # them mean "the historical fact is unavailable", which
                # is a NULL row, never a guess.
                summary["unresolved"].append({
                    "ticker": row["ticker"],
                    "date": row["transaction_date"],
                    "reason": str(exc),
                })
                continue
            db.set_fx_rate(row["id"], rate)
            summary["fixed"] += 1
    app.logger.info(
        "event=fx_backfill user_id=%d fixed=%d unresolved=%d",
        user_id, summary["fixed"], len(summary["unresolved"]),
    )
    return summary


def run_backfill_fx_command(target):
    """Terminal entry for backfill-fx: one named user, or --all users.

    Exit 0 when the command ran (unresolved rows are honest, not a
    failure); 1 only for an unknown user.
    """
    if target == "--all":
        users = db.get_users()
        if not users:
            print("No accounts on this server.")
            return 0
    else:
        user = db.get_user_by_username((target or "").strip())
        if user is None:
            print("No account with that name on this server.",
                  file=sys.stderr)
            return 1
        users = [user]

    unresolved_lines = []
    for user in users:
        summary = perform_fx_backfill(user["id"])
        print(
            f"Fixed {summary['fixed']} rate(s) for {user['username']}; "
            f"{len(summary['unresolved'])} could not be resolved."
        )
        for item in summary["unresolved"]:
            unresolved_lines.append(
                f"Could not resolve: {item['ticker']} {item['date']} "
                f"({item['reason']})"
            )
    for line in unresolved_lines:
        print(line)
    return 0


def main(argv=None):
    """The `python app.py` entry. argv=None means the REAL command line:
    zero arguments boots the dev server, anything else is dispatch. A
    LIST argument never boots the server — tests call main(["app.py",
    ...]) to exercise the dispatch without Flask. Returns an int exit
    status."""
    real = argv is None
    argv = list(argv if argv is not None else sys.argv)
    if len(argv) <= 1:
        if real:
            # Development launch is LOCAL ONLY. Debug is on only when the
            # environment says exactly "1"; production uses Gunicorn.
            app.run(debug=os.getenv("PORTFOLIARR_DEBUG") == "1",
                    host="127.0.0.1")
        return 0
    return _dispatch(argv)


def _dispatch(argv):
    args = argv[1:]
    command = args[0] if args else ""
    if command == "reset-password" and len(args) == 2:
        return run_reset_password_command(args[1])
    if command == "backfill-fx" and len(args) == 2:
        return run_backfill_fx_command(args[1])
    if command == "assign-owner":
        if len(args) != 2:
            print("usage: python app.py assign-owner <username>",
                  file=sys.stderr)
            return 2
        return run_assign_owner_command(args[1])
    if command == "rotate-session-secret":
        if len(args) != 1:
            print("usage: python app.py rotate-session-secret",
                  file=sys.stderr)
            return 2
        return run_rotate_session_secret_command()
    print("usage: python app.py reset-password <username>", file=sys.stderr)
    print("usage: python app.py backfill-fx <username|--all>", file=sys.stderr)
    print("usage: python app.py assign-owner <username>", file=sys.stderr)
    print("usage: python app.py rotate-session-secret", file=sys.stderr)
    return 1


def _collect_warm_targets():
    """Bounded symbols for the opt-in cache warmer."""
    seen = []
    seen_set = set()

    def add(symbol):
        if symbol and symbol not in seen_set and len(seen) < 120:
            seen_set.add(symbol)
            seen.append(symbol)

    add("USDCAD=X")
    for symbol in INDEX_SYMBOLS:
        add(symbol)
    try:
        users = db.get_users()
    except Exception:  # noqa: BLE001
        users = []
    for user in users or []:
        user_id = user.get("id") if isinstance(user, dict) else None
        if user_id is None:
            continue
        try:
            portfolios = db.get_portfolios(user_id)
        except Exception:  # noqa: BLE001
            continue
        for portfolio in portfolios or []:
            try:
                txs = db.get_transactions(portfolio["id"])
            except Exception:  # noqa: BLE001
                continue
            net = {}
            for tx in txs or []:
                sign = 1 if tx.get("transaction_type") == "BUY" else -1
                net[tx.get("ticker")] = net.get(tx.get("ticker"), 0) + sign * (tx.get("qty") or 0)
            for symbol, qty in net.items():
                if abs(qty) > FLAT_QTY_TOL:
                    add(symbol)
    return seen


def _get_warm_targets():
    return _collect_warm_targets()


if os.getenv("PORTFOLIARR_CACHE_WARMER") == "1":
    _starter = getattr(market_data, "start_cache_warmer", None)
    if callable(_starter):
        try:
            _starter(_get_warm_targets)
        except TypeError:
            try:
                _starter(_collect_warm_targets())
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            pass


# This guard only runs the block when app.py is executed directly, not
# when it is imported by another module.
if __name__ == "__main__":
    sys.exit(main())
