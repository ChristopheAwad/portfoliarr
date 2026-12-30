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
if __name__ == "__main__":
    sys.modules.setdefault("app", sys.modules[__name__])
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
        return {
            "current_user_id": None,
            "initial_portfolios": None,
            "initial_known_tickers": None,
        }
    user_id = user.get("id") if isinstance(user, dict) else getattr(user, "id", None)
    if user_id is None:
        return {
            "current_user_id": None,
            "initial_portfolios": None,
            "initial_known_tickers": None,
        }
    try:
        portfolios = db.get_portfolios(user_id)
    except Exception:  # noqa: BLE001 - signed-in page must still render
        portfolios = []
    try:
        known_tickers = db.get_known_tickers(user_id)
    except Exception:  # noqa: BLE001 - signed-in page must still render
        known_tickers = []
    return {
        "current_user_id": user_id,
        "initial_portfolios": portfolios,
        "initial_known_tickers": known_tickers,
    }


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
SIGNUP_KEY = "allow_signup"

# Login throttle: home-LAN brute-force brake. In-memory only; a restart
# clears it. 10 fails per IP per 10 minutes, then 429.
_LOGIN_MAX_FAILS = 10
_LOGIN_WINDOW_S = 600
_LOGIN_FAILS = {}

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

_telemetry_last_warning = -math.inf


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


# ---------------------------------------------------------------------------
# Route modules and CLI — extracted from this file. Each module registers
# its routes on the Flask app via register_routes(app).
# ---------------------------------------------------------------------------
from routes import allocation as _allocation_routes
from routes import auth as _auth_routes
from routes import charts as _charts_routes
from routes import imports as _imports_routes
from routes import ledger as _ledger_routes
from routes import market as _market_routes
from routes import portfolios as _portfolios_routes
from routes import telemetry_routes as _telemetry_routes
from routes import widgets as _widgets_routes
import cli as _cli

for _route_module in (
    _allocation_routes,
    _auth_routes,
    _charts_routes,
    _imports_routes,
    _ledger_routes,
    _market_routes,
    _portfolios_routes,
    _telemetry_routes,
    _widgets_routes,
):
    _route_module.register_routes(app)

# Re-exports preserved for tests and route modules that reach through app.
from routes.allocation import ALLOCATION_DIMENSIONS, _OVERRIDE_DIM
from routes.market import (
    MARKET_CATEGORIES, DEFAULT_MARKET_CATEGORY, INDEX_SYMBOLS,
    _watchlist_quotes_payload,
)
from routes.auth import _require_owner, signup_allowed
from routes.telemetry_routes import (
    _client_endpoint, _telemetry_page_state, _start_telemetry_action,
    _finish_telemetry_action, _record_import_outcome,
    _note_completed_request, _log_perf_summary,
)
from routes.portfolios import _cad_long_value, _portfolio_summary_data
from routes.charts import (
    _time_weighted_return, _parse_compare_symbols, _usable_fx_rate,
    _rebase_series,
)
from routes.ledger import (
    validate_tx_fields, compute_trade_warnings, _derive_fx_rate,
    _derive_fx_rates_for_rows, _parse_bool_param,
)
from routes.imports import (
    parse_import_text, mark_import_duplicates, _import_cost_basis_summary,
    _import_text_or_error, _quote_unique_tickers, _resolve_ws_rows,
)
from cli import (
    perform_password_reset, run_reset_password_command,
    run_assign_owner_command, run_rotate_session_secret_command,
    perform_fx_backfill, run_backfill_fx_command, main, _dispatch,
)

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
