"""Market data access layer.

Fetches market data from Yahoo Finance via yfinance: live quotes (with a
short-lived in-memory cache so repeated requests don't hammer Yahoo),
company names, stats-grid numbers, price history, and free-text ticker
search.

This module knows nothing about Flask or HTTP — routes decide that.
"""

import contextvars
import logging
import math
import os
import re
import threading
import time
import unicodedata
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from numbers import Real

import yfinance as yf

# Pure, thread-safe metrics sink (no Flask, no logging): every cache
# boundary and upstream Yahoo call records its duration here, tagged with
# the cache outcome. The route layer reads and logs it.
import db
import perf

logger = logging.getLogger(__name__)

# date/timedelta build the lookup window for get_fx_rate_on: it fetches a
# small calendar range of daily bars around the transaction's date and
# picks the close on-or-before it.
from datetime import date, timedelta

# How long a cached quote stays trustworthy, in seconds.
TTL_SECONDS = 120
# SWR hard TTL for quotes: past soft TTL we may serve stale until this age.
QUOTE_HARD_TTL_SECONDS = 30 * 60  # 1800
# SQLite persistence TTL for slow-changing metadata (names/profiles/fund mixes).
METADATA_DISK_TTL_SECONDS = 7 * 24 * 3600
# A single-flight waiter never blocks longer than this on another caller's
# fetch: a stalled owner raises TimeoutError instead of hanging forever.
_SINGLE_FLIGHT_WAIT_TIMEOUT_SECONDS = 12.0

# ── Stale-While-Revalidate plumbing (#134) ─────────────────────────────
# Request-scoped scope dict set by app.py via stale_serving_scope(); shared
# by reference across submit_in_context() pool workers so a worker can mark
# scope["served_stale"] = True for the caller.
_stale_scope = contextvars.ContextVar(
    "portfoliarr_stale_scope", default=None)

# Bounded background-refresh pool: at most 2 concurrent Yahoo refreshes.
_swr_executor = ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="swr-refresh")

# Monotonic epoch guarding background writes: incremented whenever caches
# are cleared, so a refresh that started before a clear can never
# repopulate the cleared cache. Guarded by _market_lock (see below).
_cache_epoch = 0


@contextmanager
def stale_serving_scope(allow_stale=True):
    """Set the request-scoped stale-serving scope; yields the scope dict."""
    scope = {"allow_stale": bool(allow_stale), "served_stale": False}
    token = _stale_scope.set(scope)
    try:
        yield scope
    finally:
        _stale_scope.reset(token)


def submit_in_context(pool, fn, *args, **kwargs):
    """Submit `fn` to `pool` with the caller's contextvars copied in.

    The copied context shares the same scope dict object, so mutations
    (e.g. served_stale) made by the worker are visible to the caller.
    """
    ctx = contextvars.copy_context()
    return pool.submit(ctx.run, fn, *args, **kwargs)


def _disk_get(kind, symbol):
    """Best-effort SQLite metadata read (never raises)."""
    try:
        return db.get_market_metadata(
            kind, symbol, METADATA_DISK_TTL_SECONDS)
    except Exception:
        logger.debug("market_metadata disk get failed kind=%s symbol=%s",
                     kind, symbol, exc_info=True)
        return None


def _disk_set(kind, symbol, value):
    """Best-effort SQLite metadata write (never raises)."""
    try:
        return db.set_market_metadata(kind, symbol, value)
    except Exception:
        logger.debug("market_metadata disk set failed kind=%s symbol=%s",
                     kind, symbol, exc_info=True)
        return False

# Module-level cache: {symbol: {"data": <quote dict>, "fetched_at": <epoch seconds>}}
# Lives as long as the Flask process does; starts empty on every restart.
_cache = {}

# In-flight coordination: {symbol: concurrent.futures.Future}. Held ONLY while
# a Yahoo fetch for that symbol is running — it is not a cache and never
# retains completed entries. A Flask install has ONE process; concurrent
# threads (summary, allocation, watchlist all polling the same portfolio)
# can miss the same cache entry in the same 120s window. Without this map
# each thread fires its own Yahoo request for the same symbol. With it, the
# first misser OWNS the fetch and every other misser WAITS on the same
# future. `_market_lock` guards the cache dicts and this map while the
# actual Yahoo network call happens OUTSIDE the lock, so different symbols
# still fetch concurrently.
_market_lock = threading.Lock()
_inflight_quotes = {}

# Company-name cache: {symbol: "Apple Inc"}. Different data, different
# policy: a company's name never changes, so entries stay valid forever —
# no TTL, no timestamps. One Yahoo call per symbol per process lifetime.
_name_cache = {}
# Single-flight + negative cache, mirroring quotes: concurrent misses for
# one symbol share ONE Ticker.info call via _inflight_names, and a failure
# (exception or missing name) is remembered until its monotonic expiry in
# _name_failures so a flaky symbol is not re-fetched on every poll.
_inflight_names = {}
_name_failures = {}
_NAME_FAILURE_TTL_SECONDS = 600

# ── History cache — the chart's answer to "clicking a timeframe re-buys
#    the same data from Yahoo every time".
#
# {(symbol, period_key): {"data": {label: close}, "fetched_at": epoch}}
# Same shape as the quote cache, different TTLs — because the two data
# kinds age differently:
#   settled bars (the date-spaced 3M–MAX series) are SETTLED history — a
#   past close never changes — but a fresh fetch must still pick up NEW
#   bars at the right edge (today's close lands after this session's
#   close), so 600s (ten minutes) keeps repeat clicks instant without
#   serving a whole evening of stale data.
#   "live" series include TODAY's bar, which keeps moving all session —
#   600s would freeze the line mid-day — so they live only 120s, the
#   same cadence as the quote cache. That's 1D (today's 5-minute bars)
#   plus 5D (30-minute bars) and 1M (hourly bars), including today.
# Dies on restart like every module-level dict here — acceptable (the
# quote cache made the same call; restarting re-warms it once).
_HISTORY_TTL_SETTLED = 600    # seconds: settled date-spaced bars
_HISTORY_TTL_LIVE = 120       # seconds: series including today's live bar
# A SUCCESSFUL empty result is not reliable history: it is often a transient
# provider gap, not "this ticker has no bars". Keep it only briefly (15s) so
# the next chart click retries rather than serving a blank line for the full
# normal TTL. A non-empty result keeps the normal TTL above.
_HISTORY_TTL_EMPTY_S = 15
# SWR hard TTLs per period: stale may be served past the soft TTL until
# this age. Every hard TTL exceeds its period's soft TTL (live 120s /
# settled 600s). Empty histories never use these (hard == soft == empty TTL).
_HISTORY_HARD_TTL = {
    "1D": 1800,
    "5D": 3600,
    "1M": 7200,
    "3M": 7200,
    "6M": 10800,
    "YTD": 10800,
    "1Y": 21600,
    "5Y": 21600,
    "MAX": 21600,
}
_history_cache = {}

# In-flight coordination: {(symbol, period_key): Future}. Same rule as
# quotes and profiles — held only while one fetch runs, never a cache.
# Two clients, or a prefetch and a click, can miss the same key at once;
# without this they each pay for the identical Yahoo call. Different keys
# never wait on each other. Guarded by _market_lock; the network call runs
# outside it.
_inflight_history = {}


def clear_history_cache():
    """Empty the history cache — test isolation's escape hatch.

    Production never needs this (entries expire by TTL); tests do, or a
    chart test would inherit an entry a previous test cached and call
    counts would depend on execution order."""
    global _cache_epoch
    with _market_lock:
        _cache_epoch += 1
        _history_cache.clear()
        # In-flight entries should be empty between tests already; clearing
        # keeps a stray future from leaking across tests if one remains.
        _inflight_history.clear()

# ── Profile cache — the allocation donut's answer to "what sector is this
#    ticker in?".
#
# {symbol: {sector, country, quote_type, market_cap}} — the four surviving
# dimensions after the By Industry / By Exchange cut (fields nothing reads
# are dead code). Same data lifetime policy as _name_cache: a company's
# profile never changes, so entries stay valid forever — no TTL, no
# timestamps. One Ticker.info call per symbol per process lifetime.
# Deliberately a SEPARATE cache from _name_cache (get_name RAISES when no
# name exists — a profile must not inherit that rule; missing FIELDS are
# fine, missing DATA is not).
_profile_cache = {}

# Same per-symbol in-flight coordination as quotes: concurrent frontend
# threads (summary + allocation profiles for the same ticker) share ONE
# Ticker.info call while a miss is in flight. Guarded by _market_lock.
_inflight_profiles = {}

# ── Fund look-through cache (#62) — the allocation donut's answer to
#    "what is inside this ETF?".
#
# {symbol: {"asset_mix": {label: fraction}, "sector_mix": {label: fraction},
#           "degraded": bool}}
# folded from yfinance FundsData (asset_classes, sector_weightings,
# fund_overview.categoryName). Kept SEPARATE from _profile_cache and
# successes-only: a whole fetch OR a single field access that raises must
# NOT be cached, so the next get_profile retries it instead of poisoning
# the base profile with a permanent None. A successfully empty field is a
# real answer and caches normally. Fetched once per symbol per process
# lifetime on success (fund composition changes slowly; a restart
# refreshes it). Guarded by _market_lock.
_fund_cache = {}
_inflight_funds = {}

# ── Financials cache — the stock page's annual income statement ─────
#
# {symbol: {"data": <financials reply dict>, "fetched_at": epoch}} — the
# last four fiscal years of Total Revenue, Cost Of Revenue, Gross Profit,
# Operating Expense, Operating Income, Total Expenses, Net Income, and
# Diluted EPS from Yahoo's annual income_stmt.
# Annual figures never move intraday, so the TTL is a full day (compare
# the 120s quote cache); a wrong TTL here costs either a stale year or
# a heavy Yahoo call per page load, and neither is worth it. Same
# successes-only rule as every cache here: a failed fetch is never
# stored, so ETFs/crypto/indices (no statement) retry next visit
# instead of posing as "no financials" for a day. Dies on restart —
# acceptable, same call as the quote cache.
_FINANCIALS_TTL = 86400
_financials_cache = {}

# ── Events cache — the stock page's earnings/dividend dates ─────────
#
# {symbol: {"data": <events reply dict>, "fetched_at": epoch}} — the
# next earnings date, ex-dividend and dividend dates from Yahoo's
# `Ticker.calendar`, plus the recent dividend history and its
# trailing-12-month total from `Ticker.dividends`.
# Event dates never move intraday, so the TTL is a full day (the same
# as financials). Same successes-only rule as every cache here: a
# failed fetch is never stored, so crypto/ETFs with no calendar retry
# next visit instead of posing as "no events" for a day. Dies on
# restart — acceptable, same call as the quote cache.
_EVENTS_TTL = 86400
_events_cache = {}

# ── Ticker search cache — navbar suggestions + WS listing resolver ──
# {(norm_query, max_results): {"hits": list, "fetched_at": epoch}}
# Searches are user-typed but repeat often (typing, reopen, WS retries), so
# a bounded 5-minute cache keeps repeated lookups instant without serving
# stale listings for long. Successes-only (including a valid empty answer);
# failures are never stored. When full, the oldest key is evicted.
_SEARCH_TTL_SECONDS = 300
_SEARCH_CACHE_MAX_ENTRIES = 500
_search_cache = {}
# In-flight coordination: {(norm_query, max_results): Future}. Same rule as
# the other single-flight maps: held only while one fetch runs, never a cache.
_inflight_search = {}


def clear_profile_cache():
    """Empty the profile cache — test isolation's escape hatch.

    Production never needs this (entries live forever); tests do, or a
    profile test would inherit an entry a previous test cached and call
    counts would depend on execution order."""
    _profile_cache.clear()


def clear_fund_cache():
    """Empty the fund look-through cache — test isolation's escape hatch."""
    with _market_lock:
        _fund_cache.clear()
        _inflight_funds.clear()


def clear_market_caches():
    """Clear every process-memory market cache for deterministic tests."""
    global _cache_epoch
    with _market_lock:
        _cache_epoch += 1
        _cache.clear()
        _name_cache.clear()
        _history_cache.clear()
        _inflight_history.clear()
        _profile_cache.clear()
        _fund_cache.clear()
        _financials_cache.clear()
        _events_cache.clear()
        _volume_cache.clear()
        _inflight_volume.clear()
        _search_cache.clear()
        _inflight_search.clear()
        # In-flight entries should be empty between tests already (no market
        # operation is active at fixture time); clearing keeps stale state
        # from leaking across tests if a test left one behind.
        _inflight_quotes.clear()
        _inflight_names.clear()
        _name_failures.clear()
        _inflight_profiles.clear()
        _inflight_funds.clear()


def _finite_number(value):
    """Return a real finite provider value, otherwise None."""
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    return value if math.isfinite(value) else None


def _percent_number(value):
    """A Yahoo fraction (0.12 = 12%) as a percent number (12.0).

    Returns None for a missing or non-finite value (same rule as
    _finite_number). NO rounding — the frontend formats. Different fields
    arrive in different scales from Yahoo: the margins, payoutRatio, ROE
    and growth come as fractions and need this ×100; debtToEquity and
    dividendYield ship ALREADY scaled and use _finite_number verbatim.
    """
    number = _finite_number(value)
    return None if number is None else number * 100


def _positive_finite_number(value):
    value = _finite_number(value)
    return value if value is not None and value > 0 else None


def _first_positive_finite(*values):
    for value in values:
        valid = _positive_finite_number(value)
        if valid is not None:
            return valid
    return None


# The page's timeframe buttons map to a Yahoo "period" + "interval" pair.
# This dict is the single source of truth for that mapping, shared by
# get_history (the HOW of fetching) and the portfolio-history route (also
# uses its keys to validate a client-supplied timeframe string). The two
# flags ride along so NO code has to sniff interval strings (the old
# `interval == "5m"` check already broke once when 5Y/MAX moved off daily
# bars — explicit flags can't be out-guessed):
#
#   period   — how far back Yahoo goes ("1d", "5d", "3mo", "max"...)
#   interval — the spacing of data points within that range:
#              "5m"  for 1D (intraday every 5 minutes),
#              "30m" for 5D (intraday across ~5 sessions — Google
#              Finance's choice; daily bars left 5D a 5-point zigzag),
#              "1h" for 1M, showing movement within each trading day,
#              "1d" for 3M/6M/YTD/1Y (one close per trading day),
#              "1wk"/"1mo" for 5Y/MAX (speed: weekly/monthly bars cut a
#              long-range payload ~5–25×, so MAX stops fetching ^GSPC's
#              ~25,000 daily bars since 1927 and 5Y drops from ~1,260
#              daily closes to ~260 weekly ones — the difference between
#              a chart that pops and one that grinds. Same trade Google
#              Finance makes: the long-horizon view is about SHAPE, and
#              a weekly line looks identical at this zoom).
#   intraday — True ONLY for the single-day 1D view. Its labels carry
#              clock times AND the date. The date is what keeps the
#              portfolio route honest — a transaction applies at its own
#              day's first bar, and two sessions (a closed market's
#              previous day, or a different exchange's open day) can't
#              collide under one bare "09:30" key. Retained as the
#              explicit single-day marker (the route no longer reads it:
#              every label is date-bearing, so one pointer rule serves
#              every period).
#   live     — True when the series includes TODAY's still-moving bar
#              (1D, 5D and 1M): those cache entries expire at the short
#              live TTL. Everything else is settled history (600s).
#   label    — the strftime format for the x-axis labels get_history
#              returns: full "YYYY-MM-DD HH:MM" whenever one day carries
#              SEVERAL bars (1D's 5-minute, 5D's 30-minute, 1M's hourly bars —
#              the date keeps same-day bars from colliding in the
#              {label: price} dict and sorts against transaction dates),
#              plain "YYYY-MM-DD" for one-bar-per-day ranges.
#   fold     — the bar size to rebuild when Yahoo returns only ONE bar for
#              a long range. Some interlisted NEO quotes (CGL-C.NE,
#              ZGLD.NE, ...) have hourly history but no daily/weekly/
#              monthly aggregation, so get_history folds the listing's own
#              1h bars to "day"/"week"/"month". Absent on intraday periods,
#              which already fetch fine-grained bars.
#   fallback_period — the hourly window used for that retry. Absent when
#              the primary period itself fits; 5Y/MAX use "2y" because
#              Yahoo caps hourly history at 730 days.
#   fallback_on_empty — retry even when the primary reply has ZERO bars,
#              not just one. MAX and YTD need this: yfinance rejects the
#              literal period "max"/"ytd" for a symbol that advertises only
#              short valid ranges, so the reply is empty rather than the
#              one-bar gap.
#   fallback_since_year_start — YTD's fallback fetches a full year because
#              "ytd" itself is rejected; keep only bars from the CURRENT
#              calendar year (a prior-year tail is not year-to-date).
PERIOD_MAP = {
    "1D":  {"period": "1d",  "interval": "5m",  "intraday": True,
            "live": True,  "label": "%Y-%m-%d %H:%M"},
    "5D":  {"period": "5d",  "interval": "30m", "intraday": False,
            "live": True,  "label": "%Y-%m-%d %H:%M"},
    "1M":  {"period": "1mo", "interval": "1h",  "intraday": False,
            "live": True,  "label": "%Y-%m-%d %H:%M"},
    "3M":  {"period": "3mo", "interval": "1d",  "intraday": False,
            "live": False, "label": "%Y-%m-%d", "fold": "day"},
    "6M":  {"period": "6mo", "interval": "1d",  "intraday": False,
            "live": False, "label": "%Y-%m-%d", "fold": "day"},
    "YTD": {"period": "ytd", "interval": "1d",  "intraday": False,
            "live": False, "label": "%Y-%m-%d", "fold": "day",
            "fallback_period": "1y", "fallback_on_empty": True,
            "fallback_since_year_start": True},
    "1Y":  {"period": "1y",  "interval": "1d",  "intraday": False,
            "live": False, "label": "%Y-%m-%d", "fold": "day"},
    "5Y":  {"period": "5y",  "interval": "1wk", "intraday": False,
            "live": False, "label": "%Y-%m-%d", "fold": "week",
            "fallback_period": "2y"},
    "MAX": {"period": "max", "interval": "1mo", "intraday": False,
            "live": False, "label": "%Y-%m-%d", "fold": "month",
            "fallback_period": "2y", "fallback_on_empty": True},
}


def _fetch_quote_data(symbol):
    """One Yahoo fast_info fetch -> quote dict. Raises on bad data."""
    fi = yf.Ticker(symbol).fast_info
    price = _positive_finite_number(fi["lastPrice"])
    previous_close = _positive_finite_number(fi["previousClose"])
    if price is None or previous_close is None:
        raise ValueError(f"incomplete quote data for {symbol}")
    data = {
        "symbol": symbol,
        "price": price,
        "previous_close": previous_close,
        "currency": fi["currency"],
    }
    data["change"] = price - previous_close
    data["change_pct"] = data["change"] / previous_close * 100
    return data


def _bg_refresh_quote(symbol, future, epoch):
    """Background SWR refresh for one quote. Never raises to the pool."""
    try:
        data = _fetch_quote_data(symbol)
    except Exception as exc:
        logger.debug("swr quote refresh failed symbol=%s", symbol,
                     exc_info=True)
        try:
            future.set_exception(exc)
        except Exception:
            pass
        with _market_lock:
            if _inflight_quotes.get(symbol) is future:
                del _inflight_quotes[symbol]
        return
    with _market_lock:
        if epoch == _cache_epoch:
            _cache[symbol] = {"data": data, "fetched_at": time.time()}
    try:
        future.set_result(data)
    except Exception:
        pass
    finally:
        with _market_lock:
            if _inflight_quotes.get(symbol) is future:
                del _inflight_quotes[symbol]


def _bg_refresh_history(cache_key, period_key, timeframe, future, epoch):
    """Background SWR refresh for one history series. Never raises."""
    try:
        result = _fetch_history_data(cache_key[0], period_key, timeframe)
    except Exception as exc:
        logger.debug("swr history refresh failed key=%s", cache_key,
                     exc_info=True)
        try:
            future.set_exception(exc)
        except Exception:
            pass
        with _market_lock:
            if _inflight_history.get(cache_key) is future:
                del _inflight_history[cache_key]
        return
    with _market_lock:
        # Epoch guard + never overwrite a good entry with an empty result.
        if epoch == _cache_epoch and result:
            _history_cache[cache_key] = {
                "data": result, "fetched_at": time.time()}
    try:
        future.set_result(result)
    except Exception:
        pass
    finally:
        with _market_lock:
            if _inflight_history.get(cache_key) is future:
                del _inflight_history[cache_key]


def _submit_bg(pool_fn, symbol_or_key):
    """Submit a bg refresh; on submit failure drop its in-flight slot."""
    try:
        pool_fn()
    except Exception:
        logger.debug("swr submit failed key=%s", symbol_or_key,
                     exc_info=True)
        with _market_lock:
            if isinstance(symbol_or_key, tuple):
                _inflight_history.pop(symbol_or_key, None)
            else:
                _inflight_quotes.pop(symbol_or_key, None)


# ── Cache warmer (#134) ────────────────────────────────────────────────
_warmer_lock = threading.Lock()
_warmer_thread = None
_warmer_stop = None


def _warmer_loop(get_warm_targets, stop_event):
    while not stop_event.is_set():
        try:
            targets = get_warm_targets() or {}
        except Exception:
            logger.debug("cache warmer targets failed", exc_info=True)
            targets = {}
        if isinstance(targets, dict):
            quote_symbols = list(targets.get("quote_symbols") or [])[:40]
            history_symbols = list(targets.get("history_symbols") or [])[:20]
        elif isinstance(targets, (list, tuple, set)):
            # Tolerate a bare symbol list (app.py's collector shape).
            quote_symbols = list(targets)[:40]
            history_symbols = list(targets)[:20]
        else:
            quote_symbols = []
            history_symbols = []
        for symbol in quote_symbols:
            if stop_event.is_set():
                break
            try:
                with stale_serving_scope(allow_stale=False):
                    get_quote(symbol)
            except Exception:
                logger.debug("cache warmer quote failed symbol=%s",
                             symbol, exc_info=True)
        for symbol in history_symbols:
            if stop_event.is_set():
                break
            try:
                with stale_serving_scope(allow_stale=False):
                    get_history(symbol, "5D")
            except Exception:
                logger.debug("cache warmer history failed symbol=%s",
                             symbol, exc_info=True)
        try:
            interval = max(
                30, int(os.environ.get(
                    "PORTFOLIARR_CACHE_WARMER_INTERVAL", "90")))
        except Exception:
            interval = 90
        if stop_event.wait(interval):
            break


def start_cache_warmer(get_warm_targets):
    """Start the single guarded warmer daemon thread, opt-in only.

    Returns the thread, or None when disabled / already running.
    """
    global _warmer_thread, _warmer_stop
    if os.environ.get("PORTFOLIARR_CACHE_WARMER") != "1":
        return None
    with _warmer_lock:
        if _warmer_thread is not None and _warmer_thread.is_alive():
            return _warmer_thread
        stop_event = threading.Event()
        thread = threading.Thread(
            target=_warmer_loop, args=(get_warm_targets, stop_event),
            daemon=True, name="cache-warmer")
        _warmer_stop = stop_event
        _warmer_thread = thread
        thread.start()
        return thread


def stop_cache_warmer():
    """Signal the warmer to stop and join it briefly (test teardown)."""
    global _warmer_thread, _warmer_stop
    with _warmer_lock:
        thread = _warmer_thread
        stop_event = _warmer_stop
        _warmer_thread = None
        _warmer_stop = None
    if stop_event is not None:
        stop_event.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=5)


def get_quote(symbol):
    """Return a quote dict for `symbol`, serving from cache when fresh.

    Raises on network failure or bad data — the caller (route layer)
    decides how to translate that into an HTTP response.

    Concurrent missers for the SAME symbol share one Yahoo fetch: the first
    caller owns it and caches the result; the rest wait on its future.
    Different symbols never wait on each other (the lock is dropped before
    any network call).
    """
    # 1. Cache check under the lock — is our copy young enough to trust?
    #    If not, either join an in-flight fetch for this symbol or start one.
    started = time.perf_counter()
    now = time.time()
    scope = _stale_scope.get()
    stale_trigger = None
    stale_epoch = None
    with _market_lock:
        entry = _cache.get(symbol)
        if entry and (now - entry["fetched_at"]) < TTL_SECONDS:
            perf.record("market.get_quote",
                        (time.perf_counter() - started) * 1000, cache="hit")
            return dict(entry["data"])  # callers cannot mutate the cache

        # SWR: soft-expired but within hard TTL may be served stale.
        if entry and entry.get("data") is not None:
            age = now - entry["fetched_at"]
            if TTL_SECONDS <= age < QUOTE_HARD_TTL_SECONDS and not (
                    scope is not None and not scope.get("allow_stale")):
                if scope is not None:
                    scope["served_stale"] = True
                stale_data = dict(entry["data"])
                if symbol not in _inflight_quotes:
                    stale_trigger = Future()
                    _inflight_quotes[symbol] = stale_trigger
                    stale_epoch = _cache_epoch
                # fall through to submit + return below (outside lock)
            else:
                stale_data = None
        else:
            stale_data = None

        if stale_data is None:
            in_flight = _inflight_quotes.get(symbol)
            if in_flight is not None:
                waiter = in_flight
            else:
                waiter = None
                future = Future()
                _inflight_quotes[symbol] = future
        else:
            waiter = None
            future = None

    if stale_data is not None:
        if stale_trigger is not None:
            epoch = stale_epoch
            fut = stale_trigger
            _submit_bg(
                lambda: submit_in_context(
                    _swr_executor, _bg_refresh_quote, symbol, fut, epoch),
                symbol)
        perf.record("market.get_quote",
                    (time.perf_counter() - started) * 1000, cache="stale")
        return dict(stale_data)

    # 2. Waiter path: someone else already owns this symbol's fetch. Block
    #    on their future (outside the lock) and hand back a defensive copy
    #    of whatever they learned — success or the exact same failure.
    if waiter is not None:
        data = dict(waiter.result(timeout=_SINGLE_FLIGHT_WAIT_TIMEOUT_SECONDS))
        perf.record("market.get_quote",
                    (time.perf_counter() - started) * 1000, cache="wait")
        return data

    # 3. Owner path: pay the network cost (see _fetch_quote_data for the
    #    NaN/incomplete-data guard). Only SUCCESS is cached.
    try:
        data = _fetch_quote_data(symbol)
        with _market_lock:
            _cache[symbol] = {"data": data, "fetched_at": time.time()}
        future.set_result(data)
        perf.record("market.get_quote",
                    (time.perf_counter() - started) * 1000, cache="miss")
        return dict(data)
    except Exception as exc:
        perf.record("market.get_quote",
                    (time.perf_counter() - started) * 1000, cache="miss")
        future.set_exception(exc)
        raise
    finally:
        with _market_lock:
            # Identity check: never delete a NEWER future that a later caller
            # registered after we finished.
            if _inflight_quotes.get(symbol) is future:
                del _inflight_quotes[symbol]


def get_name(symbol):
    """Return the human-readable company name for `symbol` (e.g. "Apple Inc").

    Uses Ticker.info — a heavier Yahoo endpoint than fast_info (it fetches
    the full company profile), which is exactly why we cache its result for
    the process lifetime.

    Raises on failure or missing name — same boundary rule as get_quote:
    this layer reports problems, the route layer decides the HTTP response.
    Concurrent misses share one fetch (single-flight, like get_quote); a
    failure is negatively cached for _NAME_FAILURE_TTL_SECONDS.
    """
    started = time.perf_counter()
    with _market_lock:
        if symbol in _name_cache:
            perf.record("market.get_name",
                        (time.perf_counter() - started) * 1000, cache="hit")
            return _name_cache[symbol]
        expiry = _name_failures.get(symbol)
        if expiry is not None:
            if time.monotonic() < expiry:
                perf.record("market.get_name",
                            (time.perf_counter() - started) * 1000,
                            cache="hit")
                raise ValueError(f"no name available for {symbol}")
            del _name_failures[symbol]
        in_flight = _inflight_names.get(symbol)
        if in_flight is not None:
            waiter = in_flight
        else:
            waiter = None
            future = Future()
            _inflight_names[symbol] = future

    if waiter is not None:
        name = waiter.result()
        perf.record("market.get_name",
                    (time.perf_counter() - started) * 1000, cache="wait")
        return name

    # Disk check OUTSIDE _market_lock: a persisted name survives restarts.
    disk_name = _disk_get("name", symbol)
    if isinstance(disk_name, str) and disk_name:
        with _market_lock:
            _name_cache[symbol] = disk_name
            _name_failures.pop(symbol, None)
        try:
            future.set_result(disk_name)
        finally:
            with _market_lock:
                if _inflight_names.get(symbol) is future:
                    del _inflight_names[symbol]
        perf.record("market.get_name",
                    (time.perf_counter() - started) * 1000, cache="hit")
        return disk_name

    try:
        try:
            info = yf.Ticker(symbol).info
            # shortName is Yahoo's display name; longName is the fuller
            # legal one. `or` falls back when shortName is missing/empty.
            name = info.get("shortName") or info.get("longName")
            if not name:
                raise ValueError(f"no name available for {symbol}")
        except Exception as exc:
            with _market_lock:
                _name_failures[symbol] = (
                    time.monotonic() + _NAME_FAILURE_TTL_SECONDS)
            perf.record("market.get_name",
                        (time.perf_counter() - started) * 1000, cache="miss")
            future.set_exception(exc)
            raise
        with _market_lock:
            _name_cache[symbol] = name
            _name_failures.pop(symbol, None)
        future.set_result(name)
        _disk_set("name", symbol, name)  # OUTSIDE lock; best-effort
        perf.record("market.get_name",
                    (time.perf_counter() - started) * 1000, cache="miss")
        return name
    finally:
        with _market_lock:
            if _inflight_names.get(symbol) is future:
                del _inflight_names[symbol]


def get_stats(symbol):
    """Return the stock detail page's stats-grid numbers for `symbol`.

    Shares the heavy `Ticker.info` endpoint with get_name (the full
    company profile — slower than fast_info but the only place Yahoo
    exposes these fields). Deliberately NOT cached: names never change,
    but these figures reset every trading day, so a process-lifetime
    cache would serve yesterday's numbers all week. The route fetches
    stats once per page load, so the cost is one call per visit.

    Returns snake_case keys for the grid — the route layer's convention
    of translating Yahoo's camelCase at this boundary. The list is long;
    the returned dict below is the authoritative set of keys. In groups:
        open / day_high / day_low   today's bar so far
        prev_close                  yesterday's last price
        volume                      shares traded today
        week52_low / week52_high    the 52-week range
        market_cap                  shares outstanding × price
        pe_ratio / forward_pe       trailing / forward P/E
        peg_ratio                   price/earnings-to-growth
        price_to_book               price-to-book multiple
        eps                         trailing earnings per share
        dividend_yield              annual yield as a PERCENT figure, e.g.
                                    2.63 (NOT a fraction! verified live on
                                    CM.TO/RY.TO/AAPL/VZ Sep 2026: Yahoo's
                                    .info ships this already-scaled — making
                                    its own `dividendRate / price` check out.
                                    The frontend appends "%".)
        beta                        volatility vs. the market, ~1 = market
        fifty_day_average           the 50-day simple moving average price
        two_hundred_day_average     the 200-day simple moving average price
        avg_volume                  average daily volume (10 trading days)
        target_price                Wall Street's mean price target
        target_low / target_high    the analyst target range
        target_median               the median analyst target
        recommendation              analyst consensus key ("buy", "hold"...)
        recommendation_mean         the numeric consensus (1 = strong buy)
        num_analyst_opinions        how many analysts cover it
        payout_ratio                dividend payout share of earnings
        gross_margin / operating_margin / profit_margin
                                    profitability margins
        return_on_equity            return on equity
        revenue_growth / earnings_growth
                                    year-over-year growth
        total_cash / total_debt     balance-sheet cash and debt
        debt_to_equity              debt/equity, as Yahoo scales it
        free_cashflow / ebitda      cash generation and operating profit
        shares_outstanding / float_shares
                                    share counts
        employees                   full-time headcount
        sector / industry           classification strings
        country / quote_type        where and what kind of security
        website                     company home page (clickable in the UI)
        business_summary            free-text company description

    Percent fields are already ×100 percent numbers (payout_ratio, the
    margins, return_on_equity, growth) — the frontend only appends "%".
    debt_to_equity is passed through exactly as Yahoo scales it (78.445
    means 78.4%), NEVER multiplied again.

    business_summary is free text and by far the longest field — it is
    prose (the About paragraph), not a number, and still ships None when
    Yahoo has no summary.

    MISSING FIELDS → None, not an error: different security types
    legitimately lack different figures (an index has no marketCap, a
    non-payer company no dividendYield, an unprofitable one no P/E). The
    frontend gap-fills those cells with "—", the same visual convention as
    a failed quote. Only TOTAL failure (Yahoo returns nothing at all)
    raises — the boundary rule: this layer reports, the route layer
    decides the HTTP response.
    """
    started = time.perf_counter()
    try:
        info = yf.Ticker(symbol).info
    except Exception:
        perf.record("market.get_stats",
                    (time.perf_counter() - started) * 1000)
        raise

    # An empty profile means Yahoo knows nothing about this symbol —
    # fail loudly with a named error instead of returning a long list of
    # Nones that would masquerade as "real but empty" stats.
    if not info:
        perf.record("market.get_stats",
                    (time.perf_counter() - started) * 1000)
        raise ValueError(f"no stats data for {symbol}")

    # .get() everywhere: absent fields become None (see docstring). The
    # prev_close fallback covers Yahoo's two spellings of the same fact —
    # most tickers carry "regularMarketPreviousClose", a few only
    # "previousClose". (Same `or` fallback pattern as get_name.)
    stats = {
        "open": _finite_number(info.get("open")),
        "day_high": _finite_number(info.get("dayHigh")),
        "day_low": _finite_number(info.get("dayLow")),
        "prev_close": _first_positive_finite(
            info.get("regularMarketPreviousClose"), info.get("previousClose")
        ),
        "volume": _finite_number(info.get("volume")),
        "week52_low": _finite_number(info.get("fiftyTwoWeekLow")),
        "week52_high": _finite_number(info.get("fiftyTwoWeekHigh")),
        "market_cap": _finite_number(info.get("marketCap")),
        "pe_ratio": _finite_number(info.get("trailingPE")),
        "forward_pe": _finite_number(info.get("forwardPE")),
        "price_to_book": _finite_number(info.get("priceToBook")),
        "peg_ratio": _finite_number(info.get("pegRatio")),
        "eps": _finite_number(info.get("trailingEps")),
        # Verbatim pass-through: Yahoo ships this already as a percent
        # figure (2.63 → 2.63%), so any ×100 here is the double-scaling
        # bug that showed CM.TO at 263%. "No dividend" → .get() → None →
        # the grid shows "—", never a fabricated 0.0%.
        "dividend_yield": _finite_number(info.get("dividendYield")),
        "payout_ratio": _percent_number(info.get("payoutRatio")),
        "beta": _finite_number(info.get("beta")),
        "fifty_day_average": _finite_number(info.get("fiftyDayAverage")),
        "two_hundred_day_average": _finite_number(
            info.get("twoHundredDayAverage")
        ),
        "avg_volume": _finite_number(info.get("avgVolume10days")),
        # Profitability: Yahoo ships every margin and growth figure as a
        # FRACTION (0.48653 = 48.653%), so _percent_number ×100s them.
        "gross_margin": _percent_number(info.get("grossMargins")),
        "operating_margin": _percent_number(info.get("operatingMargins")),
        "profit_margin": _percent_number(info.get("profitMargins")),
        "return_on_equity": _percent_number(info.get("returnOnEquity")),
        "revenue_growth": _percent_number(info.get("revenueGrowth")),
        "earnings_growth": _percent_number(info.get("earningsGrowth")),
        # Balance sheet. debtToEquity is the dividend_yield case again:
        # Yahoo ships it ALREADY scaled (78.445 = 78.4%), so it goes
        # through _finite_number verbatim — a ×100 here is a bug.
        "total_cash": _finite_number(info.get("totalCash")),
        "total_debt": _finite_number(info.get("totalDebt")),
        "debt_to_equity": _finite_number(info.get("debtToEquity")),
        "free_cashflow": _finite_number(info.get("freeCashflow")),
        "ebitda": _finite_number(info.get("ebitda")),
        "shares_outstanding": _finite_number(info.get("sharesOutstanding")),
        "float_shares": _finite_number(info.get("floatShares")),
        "target_price": _finite_number(info.get("targetMeanPrice")),
        "target_low": _finite_number(info.get("targetLowPrice")),
        "target_high": _finite_number(info.get("targetHighPrice")),
        "target_median": _finite_number(info.get("targetMedianPrice")),
        "recommendation": info.get("recommendationKey"),
        "recommendation_mean": _finite_number(info.get("recommendationMean")),
        "num_analyst_opinions": _finite_number(
            info.get("numberOfAnalystOpinions")
        ),
        "employees": _finite_number(info.get("fullTimeEmployees")),
        "sector": info.get("sector"),
        "industry": info.get("industry"),
        # Profile facts: plain text, no numeric coercion.
        "country": info.get("country"),
        "quote_type": info.get("quoteType"),
        "website": info.get("website"),
        # The longest field: the free-text company description.
        "business_summary": info.get("longBusinessSummary"),
    }
    perf.record("market.get_stats", (time.perf_counter() - started) * 1000)
    return stats


def get_financials(symbol):
    """Return the stock detail page's annual income statement for `symbol`.

    Reads Yahoo's annual `income_stmt` (a pandas DataFrame with one row
    per line item and one timestamp column per fiscal year — the same
    yearly figures finance sites print, native currency, up to four
    years from Yahoo regardless of start date).

    Returns the exact reply shape (years ascending, each row list
    aligned to years):
        years             ["2022", "2023", "2024", "2025"] — the last
                          four fiscal years, oldest first
        rows.total_revenue / cost_of_revenue / gross_profit /
        operating_expense / operating_income / total_expenses /
        net_income / diluted_eps
                          raw native-currency floats per year — NO
                          rounding, NO FX conversion; the frontend owns
                          all formatting (money rows compact, EPS two
                          decimals).

    Yahoo's index labels map EXACTLY (no guessing, no case folding):
    "Total Revenue", "Cost Of Revenue", "Gross Profit",
    "Operating Expense", "Operating Income", "Total Expenses",
    "Net Income", "Diluted EPS" (verified live on AAPL Sep 2026).
    A missing row becomes all-nulls; a NaN/inf cell
    becomes None via _finite_number (the same NaN guard as get_stats —
    a bare NaN token is invalid JSON for browsers). Only a WHOLLY
    unusable statement (empty frame, no columns, or not one finite
    number anywhere) raises ValueError — ETFs, crypto, and indices
    legitimately have no income statement, and the route turns that
    into a 404 the frontend answers by hiding the table.

    Cached per symbol for _FINANCIALS_TTL (annual data never moves
    intraday), successes only — a failure must stay retryable. A cache
    hit returns a COPY so callers cannot mutate the stored reply.

    Raises on failure — same boundary rule as get_quote: this layer
    reports problems, the route layer decides the HTTP response.
    """
    # 1. Cache check — is our copy young enough to trust?
    started = time.perf_counter()
    now = time.time()
    with _market_lock:
        entry = _financials_cache.get(symbol)
        if entry and (now - entry["fetched_at"]) < _FINANCIALS_TTL:
            perf.record("market.get_financials",
                        (time.perf_counter() - started) * 1000, cache="hit")
            return {
                "years": list(entry["data"]["years"]),
                "rows": {
                    key: list(values)
                    for key, values in entry["data"]["rows"].items()
                },
            }

    try:
        df = yf.Ticker(symbol).income_stmt
    except Exception:
        perf.record("market.get_financials",
                    (time.perf_counter() - started) * 1000, cache="miss")
        raise

    # An empty statement means Yahoo has no income data for this symbol —
    # fail loudly with a named error instead of returning null rows that
    # would masquerade as "real but empty" financials.
    if df is None or df.empty or len(df.columns) == 0:
        perf.record("market.get_financials",
                    (time.perf_counter() - started) * 1000, cache="miss")
        raise ValueError(f"no financials data for {symbol}")

    # Columns are fiscal-year timestamps (newest first from Yahoo): sort
    # ascending and keep the LAST four, so the table reads oldest first.
    cols = sorted(df.columns)[-4:]
    years = [col.strftime("%Y") for col in cols]

    # Exact Yahoo row labels — absent rows degrade to all-nulls (a ticker
    # that reports revenue but no EPS line still gets its table).
    label_map = [
        ("Total Revenue", "total_revenue"),
        ("Cost Of Revenue", "cost_of_revenue"),
        ("Gross Profit", "gross_profit"),
        ("Operating Expense", "operating_expense"),
        ("Operating Income", "operating_income"),
        ("Total Expenses", "total_expenses"),
        ("Net Income", "net_income"),
        ("Diluted EPS", "diluted_eps"),
    ]
    rows = {}
    for yahoo_label, app_key in label_map:
        if yahoo_label not in df.index:
            rows[app_key] = [None] * len(cols)
            continue
        cells = []
        for col in cols:
            number = _finite_number(df.loc[yahoo_label, col])
            cells.append(None if number is None else float(number))
        rows[app_key] = cells

    # No usable number anywhere (all-null frame) is the same verdict as
    # an empty frame: nothing to paint, so raise for the route's 404
    # rather than serve a table of "—".
    if all(cell is None for values in rows.values() for cell in values):
        perf.record("market.get_financials",
                    (time.perf_counter() - started) * 1000, cache="miss")
        raise ValueError(f"no financials data for {symbol}")

    data = {"years": years, "rows": rows}

    # Cache the SUCCESS (a raise above never reaches this line) under the
    # lock, and hand back a copy — see the docstring for why callers get
    # their own lists rather than the cached objects.
    with _market_lock:
        _financials_cache[symbol] = {"data": data, "fetched_at": time.time()}
    perf.record("market.get_financials",
                (time.perf_counter() - started) * 1000, cache="miss")
    return {
        "years": list(data["years"]),
        "rows": {key: list(values) for key, values in data["rows"].items()},
    }


def _events_date_to_iso(value):
    """A Yahoo calendar cell as an ISO YYYY-MM-DD string, else None.

    Newer yfinance hands back Timestamps, sometimes wrapped in a
    one-element list (earnings can carry several dates — the first is
    the next one); older versions hand back strings. A list/tuple
    unwraps to its first element; anything with strftime formats the
    date part only (never timezone math); a plain string keeps its
    first 10 characters when they look like a date. Anything else is
    not a date — None, never a guess.
    """
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    if value is None:
        return None
    if hasattr(value, "strftime"):
        try:
            return value.strftime("%Y-%m-%d")
        except Exception:
            return None
    if isinstance(value, str) and len(value) >= 10:
        candidate = value[:10]
        if (candidate[4] == "-" and candidate[7] == "-"
                and candidate[:4].isdigit()):
            return candidate
    return None


def _calendar_date(calendar, *keys):
    """First usable date for any of `keys` in a Yahoo calendar, else None.

    Handles both yfinance shapes: a dict (newer versions, keys are the
    Yahoo labels) and a DataFrame (older versions, labels on the index
    with the date in the first cell). An empty or missing calendar is
    not an error — it just has no dates.
    """
    if calendar is None:
        return None
    if isinstance(calendar, dict):
        for key in keys:
            if key in calendar:
                iso = _events_date_to_iso(calendar[key])
                if iso is not None:
                    return iso
        return None
    try:
        if getattr(calendar, "empty", False):
            return None
        index = getattr(calendar, "index", [])
        for key in keys:
            if key in index:
                cell = calendar.loc[key]
                if hasattr(cell, "iloc"):
                    cell = cell.iloc[0] if len(cell) else None
                iso = _events_date_to_iso(cell)
                if iso is not None:
                    return iso
    except Exception:
        return None
    return None


def get_events(symbol):
    """Return the stock detail page's earnings/dividend events for `symbol`.

    Merges Yahoo's `Ticker.calendar` (next earnings date, ex-dividend
    and dividend dates) with `Ticker.dividends` (a pandas Series of
    payouts indexed by timestamps) in this ONE function, so the route
    makes ONE call.

    Returns the exact reply shape (no rounding, no FX conversion —
    native currency, the frontend owns all formatting):
        earnings_date / ex_dividend_date / dividend_date
                          ISO YYYY-MM-DD strings, None when Yahoo has
                          no such date
        ttm_total         sum of payouts within 365 days before the
                          LATEST payout date (anchored at the data, not
                          today, so backfilled series give stable
                          answers); None when there are no payouts
                          (not 0.0, so the frontend can show "—")
        recent            last 10 payouts, oldest first, each
                          {date: YYYY-MM-DD, amount: raw float}

    A NaN/inf payout is dropped via _finite_number (the same NaN guard
    as get_financials — a bare NaN token is invalid JSON for
    browsers). Only a WHOLLY unusable reply (all three dates None AND
    no payouts) raises ValueError — crypto and many ETFs legitimately
    have neither, and the route turns that into a 404 the frontend
    answers by hiding the card.

    Cached per symbol for _EVENTS_TTL (event dates never move
    intraday), successes only — a failure stays retryable. A cache hit
    returns a COPY so callers cannot mutate the stored reply.

    Raises on failure — same boundary rule as get_quote: this layer
    reports problems, the route layer decides the HTTP response.
    """
    # Canonical form first: the route uppercases, but direct callers may
    # not — one cache entry per symbol either way (the get_quote rule).
    symbol = symbol.strip().upper()
    # 1. Cache check — is our copy young enough to trust?
    started = time.perf_counter()
    now = time.time()
    with _market_lock:
        entry = _events_cache.get(symbol)
        if entry and (now - entry["fetched_at"]) < _EVENTS_TTL:
            perf.record("market.get_events",
                        (time.perf_counter() - started) * 1000, cache="hit")
            return {
                "earnings_date": entry["data"]["earnings_date"],
                "ex_dividend_date": entry["data"]["ex_dividend_date"],
                "dividend_date": entry["data"]["dividend_date"],
                "ttm_total": entry["data"]["ttm_total"],
                "recent": [dict(item)
                           for item in entry["data"]["recent"]],
            }

    try:
        ticker = yf.Ticker(symbol)
        calendar = ticker.calendar
        dividends = ticker.dividends
    except Exception:
        perf.record("market.get_events",
                    (time.perf_counter() - started) * 1000, cache="miss")
        raise

    earnings_date = _calendar_date(
        calendar, "Earnings Date", "Earnings Dates", "Earnings")
    ex_dividend_date = _calendar_date(
        calendar, "Ex-Dividend Date", "Ex Dividend Date", "Ex-Dividend",
        "exDividendDate")
    dividend_date = _calendar_date(
        calendar, "Dividend Date", "Dividend_Date", "DividendDate")

    pairs = []
    try:
        items = dividends.items() if dividends is not None and hasattr(
            dividends, "items") else []
    except Exception:
        items = []
    for ts, amount in items:
        number = _finite_number(amount)
        if number is None:
            continue
        if hasattr(ts, "strftime"):
            try:
                date_str = ts.strftime("%Y-%m-%d")
            except Exception:
                continue
        else:
            continue
        pairs.append((ts, date_str, float(number)))
    pairs.sort(key=lambda item: item[0])

    if earnings_date is None and ex_dividend_date is None \
            and dividend_date is None and not pairs:
        perf.record("market.get_events",
                    (time.perf_counter() - started) * 1000, cache="miss")
        raise ValueError(f"no events data for {symbol}")

    recent = [{"date": date_str, "amount": amount}
              for _, date_str, amount in pairs[-10:]]
    if pairs:
        latest = pairs[-1][0]
        try:
            cutoff = latest - timedelta(days=365)
        except Exception:
            cutoff = None
        if cutoff is None:
            ttm_total = float(sum(amount for _, _, amount in pairs))
        else:
            ttm_total = float(sum(amount for ts, _, amount in pairs
                                  if ts >= cutoff))
    else:
        ttm_total = None

    data = {
        "earnings_date": earnings_date,
        "ex_dividend_date": ex_dividend_date,
        "dividend_date": dividend_date,
        "ttm_total": ttm_total,
        "recent": recent,
    }

    # Cache the SUCCESS (a raise above never reaches this line) under
    # the lock, and hand back a copy — see the docstring for why
    # callers get their own lists rather than the cached objects.
    with _market_lock:
        _events_cache[symbol] = {"data": data, "fetched_at": time.time()}
    perf.record("market.get_events",
                (time.perf_counter() - started) * 1000, cache="miss")
    return {
        "earnings_date": data["earnings_date"],
        "ex_dividend_date": data["ex_dividend_date"],
        "dividend_date": data["dividend_date"],
        "ttm_total": data["ttm_total"],
        "recent": [dict(item) for item in data["recent"]],
    }


def _get_base_profile(symbol):
    """The base Ticker.info profile for `symbol` (sector/country/type/cap).

    One cached Ticker.info call, process-lifetime (a company's profile never
    changes, so the first success stays valid forever). Concurrent missers
    share one call (the same in-flight coordination as get_quote). Raises on
    failure; get_profile layers the fund look-through on top.
    """
    # 1. Cache check under the lock, plus in-flight coordination: join an
    #    existing fetch for this symbol or start (own) one.
    started = time.perf_counter()
    with _market_lock:
        if symbol in _profile_cache:
            perf.record("market.get_profile",
                        (time.perf_counter() - started) * 1000, cache="hit")
            return dict(_profile_cache[symbol])

        in_flight = _inflight_profiles.get(symbol)
        if in_flight is not None:
            waiter = in_flight
        else:
            waiter = None
            future = Future()
            _inflight_profiles[symbol] = future

    # 2. Waiter path: share the owner's result (or its failure).
    if waiter is not None:
        profile = dict(waiter.result())
        perf.record("market.get_profile",
                    (time.perf_counter() - started) * 1000, cache="wait")
        return profile

    # Disk check OUTSIDE _market_lock before any Yahoo fetch.
    disk_profile = _disk_get("base_profile", symbol)
    if isinstance(disk_profile, dict):
        with _market_lock:
            _profile_cache[symbol] = dict(disk_profile)
        try:
            future.set_result(dict(disk_profile))
        finally:
            with _market_lock:
                if _inflight_profiles.get(symbol) is future:
                    del _inflight_profiles[symbol]
        perf.record("market.get_profile",
                    (time.perf_counter() - started) * 1000, cache="hit")
        return dict(disk_profile)

    # 3. Owner path: pay the (slow) network cost once.
    try:
        info = yf.Ticker(symbol).info

        # An empty profile means Yahoo knows nothing about this symbol —
        # fail loudly with a named error instead of returning Nones that
        # masquerade as "real but empty" profiles.
        if not info:
            raise ValueError(f"no profile data for {symbol}")

        profile = {
            "sector": info.get("sector"),
            "country": info.get("country"),
            "quote_type": info.get("quoteType"),
            "market_cap": _finite_number(info.get("marketCap")),
        }

        # Only SUCCESS is cached (a failure must stay retryable), then the
        # shared future completes and the in-flight slot empties.
        with _market_lock:
            _profile_cache[symbol] = profile
        future.set_result(profile)
        _disk_set("base_profile", symbol, profile)  # OUTSIDE lock
        perf.record("market.get_profile",
                    (time.perf_counter() - started) * 1000, cache="miss")
        return dict(profile)
    except Exception as exc:
        perf.record("market.get_profile",
                    (time.perf_counter() - started) * 1000, cache="miss")
        future.set_exception(exc)
        raise
    finally:
        with _market_lock:
            # Identity check so cleanup never deletes a newer future.
            if _inflight_profiles.get(symbol) is future:
                del _inflight_profiles[symbol]


# Yahoo's fund asset-class keys → the semantic bucket labels the donut shows.
_ASSET_CLASS_LABELS = (
    ("stockPosition", "Stocks"),
    ("bondPosition", "Bonds"),
    ("cashPosition", "Cash"),
    ("preferredPosition", "Preferred"),
    ("convertiblePosition", "Convertible"),
)

# Yahoo's sector_weightings snake keys → the same display names info.sector
# uses, so a fund's sector slices and a stock's sector slice read alike.
_SECTOR_KEY_LABELS = {
    "realestate": "Real Estate",
    "consumer_cyclical": "Consumer Cyclical",
    "basic_materials": "Basic Materials",
    "consumer_defensive": "Consumer Defensive",
    "technology": "Technology",
    "communication_services": "Communication Services",
    "financial_services": "Financial Services",
    "utilities": "Utilities",
    "industrials": "Industrials",
    "energy": "Energy",
    "healthcare": "Healthcare",
}


# Yahoo documents these values as fractions of NAV in 0–1. A sum below 1
# is REAL missing coverage (the route shows it as Unknown), so it is never
# scaled up. A sum a hair above 1 can only be cumulative rounding; shave
# that tiny overage, but reject anything beyond it. `> 1.001` means more
# than 0.1 percentage points over — too much to explain as rounding.
_MAX_FRACTION_SUM = 1.001


def _fold_provider_fractions(raw, label_for_key):
    """Fold a provider weight dict into {label: fraction}, or None.

    Provider weights are 0–1 fractions of NAV. Absent/None cells are
    missing; a populated negative, non-finite, or non-numeric cell
    invalidates the whole mix (None). The validation total includes every
    populated weight, recognized or not, so an unknown key still counts
    toward the raw total while staying out of the output. That omitted
    share is real missing coverage, which the allocation route shows as
    Unknown.

    A total of (1, 1.001] is a rounding overage and is scaled back by the
    raw total; a total below 1 is left untouched. No positive usable
    mapped fractions -> None.
    """
    if not isinstance(raw, dict):
        return None
    buckets = {}
    total = 0.0
    for key, value in raw.items():
        if value is None:
            continue
        if (isinstance(value, bool)
                or not isinstance(value, Real)
                or not math.isfinite(value)
                or value < 0):
            return None
        total += float(value)
        if value == 0:
            continue
        label = label_for_key(key)
        if label is not None:
            buckets[label] = buckets.get(label, 0.0) + float(value)
    if not buckets or total <= 0:
        return None
    if total > _MAX_FRACTION_SUM:
        return None
    scale = total if total > 1.0 else 1.0
    folded = {label: value / scale for label, value in buckets.items()}
    # Division can land a hair above 1.0 even when the mathematical sum is
    # exactly 1; shave that floating residue so the contract (sum <= 1)
    # holds for callers that add the values back up.
    overflow = sum(folded.values())
    if overflow > 1.0:
        folded = {label: value / overflow
                  for label, value in folded.items()}
    return folded


def _fold_asset_classes(raw, category_name):
    """Fold Yahoo's asset_classes dict into {label: fraction}, or None."""
    category = (
        category_name.lower() if isinstance(category_name, str) else ""
    )
    if "commodit" in category:
        other_label = "Commodities"
    elif "digital" in category or "crypto" in category:
        other_label = "Crypto"
    elif "real estate" in category:
        other_label = "Real Estate"
    else:
        other_label = "Other"

    def label_for_key(key):
        for raw_key, label in _ASSET_CLASS_LABELS:
            if key == raw_key:
                return label
        if key == "otherPosition":
            # The provider's literal Other bucket. Category names only
            # refine it when the source verifiably says what it is.
            return other_label
        return None

    return _fold_provider_fractions(raw, label_for_key)


def _fold_sector_weightings(raw):
    """Fold Yahoo's sector_weightings dict into {label: fraction}, or None."""
    return _fold_provider_fractions(raw, _SECTOR_KEY_LABELS.get)


def _get_fund_mix(symbol):
    """Return {"asset_mix", "sector_mix", "degraded"} for a fund, or raise.

    Fetches yfinance FundsData once per symbol (process-lifetime, successes
    only) and folds it into two {label: fraction} dicts. Raises when the
    FundsData fetch itself fails: the caller (get_profile) turns that into
    a degraded profile so a failed fund fetch NEVER loses the base info.
    A failed fetch is not cached, so the next call retries.

    Each field is read separately. If ONE field access raises (a transient
    Yahoo failure), the other fields are still folded for THIS call and its
    waiters, and `degraded` is True. That partial result is NOT cached, so
    the next call retries the missing field. Successfully returned sparse
    data (None or empty) is a complete answer and caches normally.
    """
    started = time.perf_counter()
    with _market_lock:
        if symbol in _fund_cache:
            perf.record("market.get_fund_mix",
                        (time.perf_counter() - started) * 1000, cache="hit")
            return dict(_fund_cache[symbol])

        in_flight = _inflight_funds.get(symbol)
        if in_flight is not None:
            waiter = in_flight
        else:
            waiter = None
            future = Future()
            _inflight_funds[symbol] = future

    if waiter is not None:
        mix = dict(waiter.result())
        perf.record("market.get_fund_mix",
                    (time.perf_counter() - started) * 1000, cache="wait")
        return mix

    # Disk check OUTSIDE _market_lock (only non-degraded mixes persist).
    disk_mix = _disk_get("fund_mix", symbol)
    if isinstance(disk_mix, dict) and "asset_mix" in disk_mix \
            and "sector_mix" in disk_mix and not disk_mix.get("degraded"):
        mix = {
            "asset_mix": disk_mix.get("asset_mix"),
            "sector_mix": disk_mix.get("sector_mix"),
            "degraded": False,
        }
        with _market_lock:
            _fund_cache[symbol] = mix
        try:
            future.set_result(mix)
        finally:
            with _market_lock:
                if _inflight_funds.get(symbol) is future:
                    del _inflight_funds[symbol]
        perf.record("market.get_fund_mix",
                    (time.perf_counter() - started) * 1000, cache="hit")
        return dict(mix)

    try:
        funds = yf.Ticker(symbol).funds_data
        degraded = False
        try:
            overview = funds.fund_overview
            category_name = (
                overview.get("categoryName")
                if isinstance(overview, dict) else None
            )
        except Exception:
            category_name = None
            degraded = True
        try:
            raw_assets = funds.asset_classes
        except Exception:
            raw_assets = None
            degraded = True
        try:
            raw_sectors = funds.sector_weightings
        except Exception:
            raw_sectors = None
            degraded = True

        mix = {
            "asset_mix": _fold_asset_classes(raw_assets, category_name),
            "sector_mix": _fold_sector_weightings(raw_sectors),
            "degraded": degraded,
        }
        if not degraded:
            with _market_lock:
                _fund_cache[symbol] = mix
        future.set_result(mix)
        if not degraded:
            _disk_set("fund_mix", symbol, mix)  # OUTSIDE lock; success only
        perf.record("market.get_fund_mix",
                    (time.perf_counter() - started) * 1000, cache="miss")
        return dict(mix)
    except Exception as exc:
        perf.record("market.get_fund_mix",
                    (time.perf_counter() - started) * 1000, cache="miss")
        future.set_exception(exc)
        raise
    finally:
        with _market_lock:
            if _inflight_funds.get(symbol) is future:
                del _inflight_funds[symbol]


def get_profile(symbol):
    """Return the classification profile for `symbol`.

    A cached Ticker.info call (via _get_base_profile) serves the base keys;
    for funds it also carries the look-through mixes from _get_fund_mix:
        sector          e.g. "Technology" (None for crypto, indices, ETFs)
        country         e.g. "United States" (None for funds/crypto)
        quote_type      e.g. "EQUITY", "ETF", "CRYPTOCURRENCY", "INDEX"
        market_cap      shares × price (None for indices, some ETFs)
        asset_mix       {"Stocks": 0.60, "Bonds": 0.30} — funds only (#62);
                        positive fractions of NAV summing to <= 1 (missing
                        coverage is honest, not scaled up), else None
        sector_mix      {"Technology": 0.40, ...} — equity funds, else None
        fund_degraded   True when a fund look-through fetch/field failed

    Missing fields → None, not an error (different security types legitimately
    lack different fields). An EMPTY info payload raises ValueError — the
    symbol is genuinely unknown, not "sparse profile". A failed fund fetch is
    swallowed into `fund_degraded=True` (the base info is never lost) and is
    NOT cached, so the next call retries. A one-field failure keeps the other
    successfully folded mix for this call but is also not cached.

    Raises on a base-info failure — same boundary rule as get_quote.
    """
    base = _get_base_profile(symbol)
    profile = dict(base)
    if base.get("quote_type") in ("ETF", "MUTUALFUND"):
        try:
            mix = _get_fund_mix(symbol)
            profile["asset_mix"] = mix.get("asset_mix")
            profile["sector_mix"] = mix.get("sector_mix")
            profile["fund_degraded"] = bool(mix.get("degraded"))
        except Exception:
            profile["asset_mix"] = None
            profile["sector_mix"] = None
            profile["fund_degraded"] = True
    else:
        profile["asset_mix"] = None
        profile["sector_mix"] = None
        profile["fund_degraded"] = False
    return profile


_FALLBACK_INTERVAL = "1h"
_FOLD_LABEL_FORMATS = {
    "day": "%Y-%m-%d",
    "week": "%G-%V",   # ISO year-week keeps New Year's week together
    "month": "%Y-%m",
}


def _valid_history_closes(df):
    """Drop NaN and non-finite closes from a Yahoo history frame."""
    valid = df["Close"].dropna()
    return valid[valid.map(lambda value: _finite_number(value) is not None)]


def _fold_hourly_closes(closes, fold):
    """Fold hourly closes to the LAST close per day/week/month.

    `fold` is PERIOD_MAP data, not an interval string, so the caller never
    sniffs Yahoo's interval dialect. The returned index still points at a
    real bar, and get_history's label format turns it into a plain date.
    """
    keys = list(closes.index.strftime(_FOLD_LABEL_FORMATS[fold]))
    return closes.groupby(keys, sort=False).tail(1)


def _fetch_history_data(symbol, period_key, timeframe):
    """One Yahoo history fetch -> {label: close}. Raises on network failure."""
    label_format = timeframe["label"]
    ticker = yf.Ticker(symbol)
    df = ticker.history(
        period=timeframe["period"],
        interval=timeframe["interval"],
        auto_adjust=False,
    )
    valid = _valid_history_closes(df)
    fold = timeframe.get("fold")
    sparse = len(valid) == 1 or (
        len(valid) == 0 and timeframe.get("fallback_on_empty"))
    if fold is not None and sparse:
        fallback_period = timeframe.get(
            "fallback_period", timeframe["period"])
        try:
            fallback_df = ticker.history(
                period=fallback_period,
                interval=_FALLBACK_INTERVAL,
                auto_adjust=False,
            )
            fallback_valid = _valid_history_closes(fallback_df)
            if len(fallback_valid) > len(valid):
                folded = _fold_hourly_closes(fallback_valid, fold)
                if timeframe.get("fallback_since_year_start") \
                        and not folded.empty:
                    year_start = f"{date.today().year}-01-01"
                    folded = folded[
                        folded.index.strftime("%Y-%m-%d") >= year_start]
                valid = folded
        except Exception:
            pass
    if valid.empty:
        return {}
    labels = valid.index.strftime(label_format)
    return dict(zip(labels, valid))


def get_history(symbol, period_key):
    """Return a {label: close_price} dict for `symbol` over a timeframe.

    Used by the portfolio-value chart, which multiplies each ticker's
    close price by its held quantity on every date (or intraday tick)
    to plot portfolio value over time.

    `period_key` is one of the PERIOD_MAP keys ("5D", "1M"...); it is
    looked up here so both the validation keys and the fetch go through
    the same dict.

    The returned dict maps a plain-string label to that point's CLOSE
    price (the standard "price at end of that bar"). The closes are RAW
    (auto_adjust=False): the price the market printed that day, not a
    dividend/split-adjusted stand-in — the ledger's quantities and costs
    are raw facts too, so the chart's multiplication stays consistent.
    The label SHAPE per
    timeframe comes straight from PERIOD_MAP's "label" format:
      - 1D (single intraday day):  "YYYY-MM-DD HH:MM"
        ("2026-10-16 09:30") — the date part keeps the route honest about
        which session the bars belong to, and stops two sessions from
        colliding under one bare "09:30" key in this dict.
      - 5D (30-minute bars) and 1M (hourly bars): "YYYY-MM-DD HH:MM"
        ("2026-08-31 09:30") — the date part is what keeps Monday's
        "09:30" from colliding with Tuesday's in this dict.
      - Date-spaced ranges (3M, 6M, YTD, 1Y, 5Y, MAX — daily, weekly
        or monthly bars): "YYYY-MM-DD" ("2026-08-31").

    These plain strings are exactly what the frontend wants for
    Chart.js x-axis labels — no timezone math leaked to the browser.

    Cached per (symbol, period_key) — see _history_cache for the TTL
    policy. A cache hit returns a COPY: callers keep their result around
    (the portfolio route stores it in `histories`), and handing everyone
    the same dict object would let one accidental mutation rewrite
    history for every future caller.

    Raises on failure — same boundary rule as get_quote: this layer
    reports problems, the route layer decides the HTTP response. A
    raised error also means NOTHING was cached: the next call retries
    the network, so a transient Yahoo hiccup can't masquerade as a dead
    ticker for a whole TTL window.
    """
    # Unpack the chosen timeframe into the args yfinance wants — plus the
    # label format and "live" flag that drive everything below. No
    # interval string-sniffing: these are explicit PERIOD_MAP data (see
    # the map's comment for why — a string check already broke once).
    # The lookup happens BEFORE any in-flight slot exists, so an invalid
    # key raises KeyError without leaving a future behind.
    timeframe = PERIOD_MAP[period_key]
    label_format = timeframe["label"]

    # Cache check — is our copy young enough to trust? The TTL depends on
    # the data's age profile: a "live" series (1D, 5D, 1M) includes today's
    # still-moving bar, so 120s; settled history (3M–MAX) keeps 600s.
    started = time.perf_counter()
    now = time.time()
    ttl = _HISTORY_TTL_LIVE if timeframe["live"] else _HISTORY_TTL_SETTLED
    hard_ttl = _HISTORY_HARD_TTL.get(period_key, ttl * 10)
    cache_key = (symbol, period_key)
    scope = _stale_scope.get()
    stale_trigger = None
    stale_epoch = None
    stale_data = None
    with _market_lock:
        entry = _history_cache.get(cache_key)
        # An empty success expires on the short empty TTL on EVERY period:
        # a transient gap must not blank the chart for the full window.
        # Empty entries are NEVER served stale (hard == soft for them).
        if entry and not entry["data"]:
            ttl = _HISTORY_TTL_EMPTY_S
            hard_ttl = _HISTORY_TTL_EMPTY_S
        if entry and (now - entry["fetched_at"]) < ttl:
            perf.record("market.get_history",
                        (time.perf_counter() - started) * 1000,
                        cache="hit", period=period_key)
            return dict(entry["data"])  # cache hit: no network involved

        if entry and entry.get("data"):
            age = now - entry["fetched_at"]
            if ttl <= age < hard_ttl and not (
                    scope is not None and not scope.get("allow_stale")):
                if scope is not None:
                    scope["served_stale"] = True
                stale_data = dict(entry["data"])
                if cache_key not in _inflight_history:
                    stale_trigger = Future()
                    _inflight_history[cache_key] = stale_trigger
                    stale_epoch = _cache_epoch

        if stale_data is None:
            in_flight = _inflight_history.get(cache_key)
            waiter = None
            future = None
            if in_flight is not None:
                waiter = in_flight
            else:
                future = Future()
                _inflight_history[cache_key] = future
        else:
            waiter = None
            future = None

    if stale_data is not None:
        if stale_trigger is not None:
            epoch = stale_epoch
            fut = stale_trigger
            _submit_bg(
                lambda: submit_in_context(
                    _swr_executor, _bg_refresh_history,
                    cache_key, period_key, timeframe, fut, epoch),
                cache_key)
        perf.record("market.get_history",
                    (time.perf_counter() - started) * 1000,
                    cache="stale", period=period_key)
        return dict(stale_data)

    # Waiter path: share the owner's result (or its exact failure). The
    # waiter never writes the cache and gets its own copy.
    if waiter is not None:
        data = dict(waiter.result())
        perf.record("market.get_history",
                    (time.perf_counter() - started) * 1000,
                    cache="wait", period=period_key)
        return data

    # Owner path: pay the network cost once, then publish.
    try:
        try:
            result = _fetch_history_data(symbol, period_key, timeframe)
        except Exception:
            perf.record("market.get_history",
                        (time.perf_counter() - started) * 1000,
                        cache="miss", period=period_key)
            raise
        # Cache the SUCCESS; an empty result keeps the short empty TTL.
        with _market_lock:
            _history_cache[cache_key] = {
                "data": result,
                "fetched_at": time.time(),
            }
        future.set_result(result)
        perf.record("market.get_history",
                    (time.perf_counter() - started) * 1000,
                    cache="miss", period=period_key)
        return dict(result)
    except Exception as exc:
        future.set_exception(exc)
        raise
    finally:
        with _market_lock:
            # Identity check: never delete a newer future that a later
            # caller registered after this owner finished.
            if _inflight_history.get(cache_key) is future:
                del _inflight_history[cache_key]


# ── FX rates — the CAD display layer's exchange rates ─────────────────
#
# Yahoo lists currency pairs as regular quotable symbols: "USDCAD=X" is
# "how many CAD one USD buys", and its live price / daily closes are
# fetched exactly like any stock's. That means the LIVE rate rides the
# existing quote cache for free (same symbol every 60s poll), while the
# HISTORICAL rate is a one-shot history fetch per lookup.
#
# Only base→target pairs in Yahoo's "<BASE><TARGET>=X" form are supported
# here — the app's display policy is USD↔CAD, nothing else.


def get_fx_rate(base, target):
    """Return the LIVE exchange rate: how many `target` units one `base`
    unit buys right now.

    Same-currency asks (CAD→CAD) answer 1.0 WITHOUT touching the network
    — a rate of one is arithmetic, not data. Anything else builds the
    Yahoo pair symbol and goes through get_quote, inheriting its 120s
    cache and its raise-on-failure boundary rule.
    """
    if base == target:
        return 1.0
    return get_quote(f"{base}{target}=X")["price"]


def get_fx_rate_on(base, target, date_iso):
    """Return the pair's daily CLOSE on-or-before `date_iso` — the
    historical fact a ledger row stores as its conversion rate.

    Why on-or-before: the ledger's dates are calendar days, markets close
    on weekends/holidays, and a Saturday buy's "rate at the time of
    buying" is the last close the market actually printed (Friday's).
    That's the same spirit as the portfolio chart's next-trading-day
    rule, applied to a cost fact instead of a value.

    The fetch is a small calendar WINDOW (ten days back covers every
    long weekend; one day forward so the date itself is included —
    yfinance's `end` is exclusive) rather than a PERIOD_MAP period,
    because the input here is a specific date, not a chart button.

    Raises ValueError when no bar covers the date (a Yahoo gap, a brand-
    new pair) — the route layer decides what an unavailable historical
    rate means (fall back to the live rate, store NULL, ...).
    """
    if base == target:
        return 1.0

    started = time.perf_counter()
    d = date.fromisoformat(date_iso)
    try:
        # auto_adjust=False for uniformity with the other reads: an FX
        # pair has no dividends or splits, so this is a no-op in practice.
        df = yf.Ticker(f"{base}{target}=X").history(
            start=(d - timedelta(days=10)).isoformat(),
            end=(d + timedelta(days=1)).isoformat(),
            interval="1d",
            auto_adjust=False,
        )
    except Exception:
        perf.record("market.get_fx_rate_on",
                    (time.perf_counter() - started) * 1000)
        raise

    # Walk the (ascending) bars and keep the last close whose calendar
    # day is on-or-before the target date. A bar AFTER it means we've
    # walked past the answer — stop early.
    rate = None
    for ts, row in df.iterrows():
        if ts.date() <= d:
            candidate = _positive_finite_number(row["Close"])
            if candidate is not None:
                rate = float(candidate)
        else:
            break

    if rate is None:
        perf.record("market.get_fx_rate_on",
                    (time.perf_counter() - started) * 1000)
        raise ValueError(
            f"no {base}{target} close on or before {date_iso}"
        )
    perf.record("market.get_fx_rate_on",
                (time.perf_counter() - started) * 1000)
    return rate


def get_price_on(symbol, date_iso):
    """Return the symbol's daily CLOSE on-or-before `date_iso` — the
    recorded price for a ledger row whose Date is in the past.

    Why on-or-before: the ledger's dates are calendar days, markets close
    on weekends/holidays, and a Saturday trade's "price at the time of
    trading" is the last close the market actually printed (Friday's).
    This is the exact rule `get_fx_rate_on` applies to conversion rates.

    The fetch is a small calendar WINDOW (ten days back covers every
    long weekend; one day forward so the date itself is included —
    yfinance's `end` is exclusive) rather than a PERIOD_MAP period,
    because the input here is a specific date, not a chart button.

    Un-cached on purpose, same as `get_fx_rate_on`: the lookups are
    user-driven (one per date change) and effectively unique, so a cache
    would almost never hit.

    Raises ValueError when no bar covers the date (a Yahoo gap, or a
    date before the symbol existed) — the route layer turns that into a
    404 and the form leaves the price empty for the user to type.
    """
    started = time.perf_counter()
    d = date.fromisoformat(date_iso)
    try:
        # auto_adjust=False: the recorded price for a past ledger row is
        # the RAW close — the price the market actually printed that day,
        # not a dividend/split-adjusted stand-in.
        df = yf.Ticker(symbol).history(
            start=(d - timedelta(days=10)).isoformat(),
            end=(d + timedelta(days=1)).isoformat(),
            interval="1d",
            auto_adjust=False,
        )
    except Exception:
        perf.record("market.get_price_on",
                    (time.perf_counter() - started) * 1000)
        raise

    # Walk the (ascending) bars and keep the last close whose calendar
    # day is on-or-before the target date. A bar AFTER it means we've
    # walked past the answer — stop early.
    price = None
    for ts, row in df.iterrows():
        if ts.date() <= d:
            candidate = _positive_finite_number(row["Close"])
            if candidate is not None:
                price = float(candidate)
        else:
            break

    if price is None:
        perf.record("market.get_price_on",
                    (time.perf_counter() - started) * 1000)
        raise ValueError(f"no price for {symbol} on or before {date_iso}")
    perf.record("market.get_price_on",
                (time.perf_counter() - started) * 1000)
    return price


def _call_yf_search(query, max_results):
    """Call yf.Search with slim payload flags, falling back to the plain
    signature when a fake or older yfinance does not accept the flags."""
    try:
        search = yf.Search(
            query,
            max_results=max_results,
            news_count=0,
            lists_count=0,
            include_cb=False,
            include_nav_links=False,
            include_research=False,
        )
    except TypeError:
        search = yf.Search(query, max_results=max_results)
    return search.quotes or []


def _search_raw(query, max_results):
    """Run one Yahoo search and record its duration. Returns raw hit dicts.

    Shared by the navbar's search and the WS importer's listing resolver;
    both need the same yf.Search call and perf metric, but different fields.
    Successful answers (including an empty list) are cached for
    _SEARCH_TTL_SECONDS under a normalized (query, max_results) key, bounded
    to _SEARCH_CACHE_MAX_ENTRIES; failures are never cached. Concurrent
    uncached callers for one key share a single Yahoo call via single-flight
    deduplication. Callers get shallow copies so cached dicts cannot be
    mutated.
    """
    started = time.perf_counter()
    key = (str(query).strip().casefold(), int(max_results))

    with _market_lock:
        entry = _search_cache.get(key)
        if entry is not None and (
                time.time() - entry["fetched_at"]) < _SEARCH_TTL_SECONDS:
            cached_hits = [dict(h) for h in entry["hits"]]
            cache_hit = True
            waiter = None
        else:
            cache_hit = False
            cached_hits = None
            waiter = _inflight_search.get(key)
            if waiter is None:
                future = Future()
                _inflight_search[key] = future
                start_epoch = _cache_epoch

    if cache_hit:
        perf.record("market.search",
                    (time.perf_counter() - started) * 1000, cache="hit")
        return cached_hits

    if waiter is not None:
        hits = waiter.result(timeout=_SINGLE_FLIGHT_WAIT_TIMEOUT_SECONDS)
        perf.record("market.search",
                    (time.perf_counter() - started) * 1000, cache="wait")
        return [dict(h) for h in hits]

    try:
        hits = _call_yf_search(query, max_results)
        with _market_lock:
            if _cache_epoch == start_epoch and \
                    _inflight_search.get(key) is future:
                if key not in _search_cache and \
                        len(_search_cache) >= _SEARCH_CACHE_MAX_ENTRIES:
                    del _search_cache[next(iter(_search_cache))]
                _search_cache[key] = {
                    "hits": [dict(h) for h in hits],
                    "fetched_at": time.time(),
                }
            if _inflight_search.get(key) is future:
                del _inflight_search[key]
    except BaseException as exc:
        # Remove the failed call before waking waiters so a retry starts a
        # fresh fetch instead of joining the failed Future, and never cache
        # the exception (successes-only rule).
        with _market_lock:
            if _inflight_search.get(key) is future:
                del _inflight_search[key]
        future.set_exception(exc)
        perf.record("market.search",
                    (time.perf_counter() - started) * 1000, cache="miss")
        raise

    future.set_result(hits)
    perf.record("market.search",
                (time.perf_counter() - started) * 1000, cache="miss")
    return [dict(h) for h in hits]


def search_tickers(query, limit=8):
    """Search Yahoo's ticker universe for a free-text query.

    Powers the navbar's search suggestions. yf.Search is Yahoo's own
    search endpoint — the same one finance.yahoo.com's search box uses —
    so anything typed there finds here: stocks, ETFs, indices, crypto,
    international tickers (the brief's "anything Yahoo has is searchable").

    Returns a list of normalized hits, best match first (Yahoo ranks
    them), each shaped for the dropdown:
        symbol    "AAPL", "BTC-USD" — the navigation target
        name      "Apple Inc." — shortname, falling back to longname
                  (same `or` fallback as get_name)
        exchange  "NASDAQ" — the FRIENDLY display name (exchDisp) when
                  Yahoo offers it, the raw code ("NMS") otherwise
        type      "Equity", "ETF", "Index", "Cryptocurrency" — lets the
                  dropdown badge what kind of thing each hit is

    Successful answers are cached for five minutes in a bounded cache
    (normalized by trimmed, case-folded query and limit), and concurrent
    identical misses share one Yahoo search via single-flight
    deduplication in `_search_raw`. Failures are never cached.

    Returns [] when nothing matches — a normal state, not an error.
    Raises on network failure — the boundary rule: this layer reports,
    the route layer decides the HTTP response.
    """
    hits = _search_raw(query, max_results=limit)
    results = []
    for hit in hits:
        symbol = hit.get("symbol")
        # A hit without a symbol can't be navigated to — skip it rather
        # than let the dropdown offer a link to /stock/None.
        if not symbol:
            continue
        results.append({
            "symbol": symbol,
            "name": hit.get("shortname") or hit.get("longname"),
            "exchange": hit.get("exchDisp") or hit.get("exchange"),
            "type": hit.get("typeDisp"),
        })
    return results


# ── WS importer: ticker resolution ────────────────────────────────────
#
# A WS sentence carries a bare symbol plus description segments (issuer,
# fund name, or series). A bare symbol can be ambiguous on Yahoo (CAGE is a
# US ETF, while the CIBC fund described in the line is CAGE.TO). Resolve by
# searching Yahoo for the bare symbol, keeping listings based on that symbol
# (including dotted class forms such as CGL.C -> CGL-C.TO), and matching a
# description segment by normalized equality or word-boundary prefix. A
# single match wins; an exact symbol beside other matches is ambiguous;
# otherwise a single TSX (.TO) match is preferred over other listings. No
# match or an unresolved tie is an error — the importer never falls back to
# the possibly-wrong bare symbol.

def normalize_listing_name(name):
    """Normalize a fund/listing name for comparison."""
    if not isinstance(name, str):
        return ""
    ascii_name = unicodedata.normalize("NFKD", name).encode(
        "ascii", "ignore").decode("ascii")
    ascii_name = ascii_name.casefold().replace("&", " and ")
    normalized = re.sub(r"[^a-z0-9]+", " ", ascii_name).strip()
    return re.sub(r"\betftm\b", "etf", normalized)


def _ws_description_parts(name_parts):
    if isinstance(name_parts, str):
        raw_parts = [name_parts]
    elif isinstance(name_parts, (list, tuple)):
        raw_parts = list(name_parts)
    else:
        raw_parts = []
    return [part.strip() for part in raw_parts
            if isinstance(part, str) and part.strip()]


def _ws_symbol_matches(source, symbol):
    """True when a Yahoo symbol is a listing of the WS source ticker.

    Allows exchange suffixes (CAGE -> CAGE.TO / CAGE.NE) and Wealthsimple's
    dotted class form (CGL.C -> CGL-C.TO) without matching unrelated tickers
    that merely share a prefix (CAGEX is not CAGE).
    """
    if symbol == source:
        return True
    source_alt = source.replace(".", "-")
    root = symbol.rsplit(".", 1)[0] if "." in symbol else symbol
    return root == source or root == source_alt


def _ws_name_matches(part_norm, candidate_norm):
    if not part_norm or not candidate_norm:
        return False
    if part_norm == candidate_norm:
        return True
    return (candidate_norm.startswith(part_norm + " ")
            or part_norm.startswith(candidate_norm + " "))


def select_ws_listing(source_ticker, name_parts, candidates):
    """Pick one Yahoo symbol matching the WS bare ticker + description.

    `name_parts` is one string or a sequence of description segments
    (issuer/fund/series). A candidate matches when any segment equals a
    normalized long/short name or is a word-boundary prefix of it (e.g.
    "iShares Gold Bullion ETF" matches "... ETF (Non-Hedged)"). Pure:
    takes raw Yahoo search hits. Raises ValueError with a user-safe reason
    when no candidate or no single safe candidate matches.
    """
    source = source_ticker.strip().upper() if isinstance(
        source_ticker, str) else ""
    parts = _ws_description_parts(name_parts)
    part_norms = {
        normalize_listing_name(part) for part in parts
    } - {""}
    if not source or not part_norms:
        raise ValueError(
            f"WS ticker {source or source_ticker!r} has no description to match")

    matches = set()
    for hit in candidates or []:
        if not isinstance(hit, dict):
            continue
        raw_symbol = hit.get("symbol")
        if not isinstance(raw_symbol, str):
            continue
        symbol = raw_symbol.strip().upper()
        if not symbol or not _ws_symbol_matches(source, symbol):
            continue
        names = {
            normalize_listing_name(hit.get("longname")),
            normalize_listing_name(hit.get("shortname")),
        } - {""}
        if any(_ws_name_matches(part, candidate_name)
               for part in part_norms for candidate_name in names):
            matches.add(symbol)

    label = " / ".join(parts)
    if not matches:
        raise ValueError(
            f"WS ticker {source} matches no Yahoo listing for '{label}'")
    if len(matches) == 1:
        return next(iter(matches))
    # An exact-symbol match beside another listing is ambiguous (e.g. a
    # company trading under the same name on US and TSX exchanges). Among
    # prefixed CDR/class listings, prefer the primary TSX (.TO) listing.
    if source in matches:
        raise ValueError(
            f"WS ticker {source} matches multiple Yahoo listings: "
            + ", ".join(sorted(matches)))
    tsx_matches = sorted(s for s in matches if s.endswith(".TO"))
    if len(tsx_matches) == 1:
        return tsx_matches[0]
    raise ValueError(
        f"WS ticker {source} matches multiple Yahoo listings: "
        + ", ".join(sorted(matches)))


def resolve_ws_ticker(source_ticker, name_parts):
    """Search Yahoo for the WS bare ticker and return its unique listing."""
    source = source_ticker.strip().upper() if isinstance(
        source_ticker, str) else ""
    if not source:
        raise ValueError("WS ticker is required")
    parts = _ws_description_parts(name_parts)
    if not any(normalize_listing_name(part) for part in parts):
        raise ValueError(
            f"WS ticker {source} has no description to match")
    queries = [source]
    if "." in source:
        alt = source.replace(".", "-")
        if alt != source:
            queries.append(alt)
    hits = []
    last_error = None
    for query in queries:
        hits.extend(_search_raw(query, max_results=10))
        try:
            return select_ws_listing(source, name_parts, hits)
        except ValueError as exc:
            last_error = exc
    raise last_error


# ── Volume leaders — "what's hot today" sidebar tab ───────────────────
#
# Hardcoded sector leaders: 2-3 highly liquid tickers per market sector.
# We scan these (not the whole market) to keep API calls fast — the goal
# is top-1-per-sector, then top-10-by-volume, not a full market scan.
# One Ticker.info call per candidate, parallelized with ThreadPoolExecutor.
#
# Volume changes slowly during the day, so the result cache has a longer
# TTL than quotes (5 minutes vs. 2 minutes).

SECTOR_LEADERS = {
    "Technology":       ["AAPL", "MSFT", "NVDA"],
    "Healthcare":       ["UNH", "JNJ", "LLY"],
    "Financials":       ["JPM", "BAC", "GS"],
    "Consumer Cyclical":["AMZN", "TSLA", "HD"],
    "Communication":    ["GOOGL", "META", "NFLX"],
    "Industrials":      ["GE", "CAT", "RTX"],
    "Consumer Staples": ["PG", "KO", "COST"],
    "Energy":           ["XOM", "CVX", "COP"],
    "Real Estate":      ["AMT", "PLD", "CCI"],
    "Utilities":        ["NEE", "DUK", "SO"],
    "Basic Materials":  ["LIN", "APD", "SHW"],
}

_VOLUME_TTL = 300  # 5 minutes — volume changes slowly during the day
# Single-entry cache: _volume_cache["data"] = {"leaders": [...], "fetched_at": epoch}
# One composite result (per-sector winners, sorted, capped) instead of
# per-symbol entries — every consumer of this endpoint wants the same list.
_volume_cache = {}

# All consumers share the same composite scan. The lock protects this slot
# and the cache; provider calls and waits happen outside it.
_inflight_volume = {}


def get_volume_leaders():
    """Return today's highest-volume stocks, top 1 per sector, capped at 10.

    Scans SECTOR_LEADERS candidates in parallel via Ticker.info (the heavy
    endpoint that includes volume). Picks the highest-volume ticker per
    sector, sorts all sector leaders by volume descending, returns top 10.

    Caches the full result for _VOLUME_TTL seconds — volume data is
    quote-like (changes during the session) but not as volatile as price,
    so 5 minutes is a reasonable freshness/cost tradeoff.

    Returns a list of dicts:
        [{symbol, name, price, change, change_pct, volume}, ...]

    Raises ValueError when NO usable leader resolves — a total failure is
    never cached, so the next poll retries (same successes-only rule as
    the history cache; a transient Yahoo hiccup can't pose as "no volume
    anywhere" for a TTL window). Partial failures are graceful: sectors
    that couldn't answer are simply absent from the result.
    """
    # A cold or expired composite result has one owner; other callers wait
    # for that owner's scan instead of each starting 33 provider calls.
    started = time.perf_counter()
    now = time.time()
    with _market_lock:
        entry = _volume_cache.get("data")
        if entry and (now - entry["fetched_at"]) < _VOLUME_TTL:
            perf.record("market.get_volume_leaders",
                        (time.perf_counter() - started) * 1000, cache="hit")
            return [dict(leader) for leader in entry["leaders"]]

        waiter = _inflight_volume.get("data")
        if waiter is None:
            future = Future()
            _inflight_volume["data"] = future

    if waiter is not None:
        leaders = waiter.result()
        perf.record("market.get_volume_leaders",
                    (time.perf_counter() - started) * 1000, cache="wait")
        return [dict(leader) for leader in leaders]

    try:
        leaders = _scan_volume_leaders()
        with _market_lock:
            # A test may clear the caches while this scan is active. Its
            # original waiters still get the result, but it must not replace
            # a newer scan's cache or repopulate the cleared cache.
            if _inflight_volume.get("data") is future:
                _volume_cache["data"] = {
                    "leaders": leaders, "fetched_at": time.time(),
                }
    except BaseException as exc:
        # Remove the failed scan before waking its waiters. A caller that
        # retries as soon as it sees the error must start a new scan, not
        # join the already-failed Future. Do not remove a replacement.
        with _market_lock:
            if _inflight_volume.get("data") is future:
                del _inflight_volume["data"]
        # Notify every waiter even for an unexpected owner interruption,
        # then propagate the same failure to the owner.
        future.set_exception(exc)
        perf.record("market.get_volume_leaders",
                    (time.perf_counter() - started) * 1000, cache="miss")
        raise
    else:
        future.set_result(leaders)
        perf.record("market.get_volume_leaders",
                    (time.perf_counter() - started) * 1000, cache="miss")
        return [dict(leader) for leader in leaders]
    finally:
        with _market_lock:
            if _inflight_volume.get("data") is future:
                del _inflight_volume["data"]


def _scan_volume_leaders():
    """Run one uncached sector scan; the caller handles sharing and caching."""

    # Flatten all candidate symbols (deduplicated — a ticker might appear
    # in multiple sectors, though our list avoids that).
    all_candidates = []
    seen = set()
    for sector, tickers in SECTOR_LEADERS.items():
        for t in tickers:
            if t not in seen:
                all_candidates.append((sector, t))
                seen.add(t)

    # Fetch info for all candidates in parallel
    from concurrent.futures import ThreadPoolExecutor, as_completed

    results = {}  # {sector: {"symbol": ..., "info": <info dict>}}

    def _fetch(sector, symbol):
        # The one deliberate except-Exception in the data layer: a 33-ticker
        # parallel scan needs PER-SYMBOL resilience (one dead ticker must not
        # sink the scan, same rule as the indices route). The boundary rule
        # still holds at the function level — get_volume_leaders raises when
        # NOTHING survives, and never caches that failure.
        try:
            info = yf.Ticker(symbol).info
            volume = _positive_finite_number(info.get("volume"))
            price = _first_positive_finite(
                info.get("regularMarketPrice"), info.get("currentPrice")
            )
            prev_close = _first_positive_finite(
                info.get("regularMarketPreviousClose"),
                info.get("previousClose"),
            )
            if volume is None or price is None or prev_close is None:
                return None
            change = price - prev_close
            return (symbol, sector, {
                "symbol": symbol,
                "name": info.get("shortName") or info.get("longName"),
                "price": price,
                "change": change,
                "change_pct": change / prev_close * 100,
                "volume": volume,
            })
        except Exception:
            return None  # skip failed tickers; counted as "sector didn't answer"

    with ThreadPoolExecutor(max_workers=min(len(all_candidates), 8)) as pool:
        futures = {
            pool.submit(_fetch, sector, sym): (sector, sym)
            for sector, sym in all_candidates
        }
        for future in as_completed(futures):
            result = future.result()
            if result is None:
                continue
            symbol, sector, leader = result
            # If we already have a leader for this sector, keep the one
            # with higher volume.
            if sector in results:
                existing_vol = results[sector]["volume"]
                if leader["volume"] <= existing_vol:
                    continue
            results[sector] = leader

    # Build leader dicts, sorted by volume descending, capped at 10
    leaders = list(results.values())
    leaders.sort(key=lambda item: (-item["volume"], item["symbol"]))
    leaders = leaders[:10]

    # Successes-only cache rule: an EMPTY result means Yahoo answered for
    # nobody (or nobody had usable prices) — that's a failed fetch, so
    # raise instead of caching it. The route's wide catch degrades the
    # raise to 200 + {"leaders": []}, and the next poll retries rather
    # than reading "no volume anywhere" out of the cache for 5 minutes.
    if not leaders:
        raise ValueError("no volume leaders resolved from any sector")

    return leaders
