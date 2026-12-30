# tests/test_market_data.py
# =========================
# Unit tests for market_data.py — with the network FAKED.
#
# THE NEW CONCEPT IN THIS FILE: MOCKING.
#   market_data.py's job is to call Yahoo Finance. Real tests must NOT:
#   they'd be slow (seconds per fetch), flaky (rate limits, weekends,
#   outages) and non-deterministic (prices change!). So we replace
#   yfinance with a FAKE — a hand-written stand-in object that returns
#   canned data and remembers how often it was used.
#
#   monkeypatch.setattr(market_data, "yf", FakeYf) swaps the `yf` name
#   inside market_data's own namespace. After the test, monkeypatch
#   restores the real yfinance — the fake can't leak into other tests.
#
# THE GOLDEN MOCKING RULE this file exercises:
#   "Patch where it's USED, not where it's defined."
#   market_data.py uses the name `yf`, so THAT is what we replace. (In
#   test_routes.py you'll see the same rule apply to `app.get_quote`.)
#
# WHAT'S WORTH TESTING HERE?
#   - the quote MATH (change = price - previous_close, and its %)
#   - the cache POLICY: one fetch per TTL window, refetch after expiry,
#     names cached for the process lifetime
#   - the error GUARD (incomplete data → named ValueError)
#   - get_history's label formatting (dates for daily bars, times for 1D)

import threading
import time
from datetime import date as real_date
from types import SimpleNamespace

import pandas as pd
import pytest

import market_data


# ── Fixtures ──────────────────────────────────────────────────────────

@pytest.fixture
def fake_yf(monkeypatch):
    """Replace market_data's `yf` with a controllable fake.

    Returns a namespace with:
      calls — every FakeTicker construction, as either the symbol string
              (quote/name paths) or a (symbol, period, interval) tuple
              (history path), so tests can count "network" hits and prove
              the PERIOD_MAP unpacking
      state — the canned data tests may edit per scenario (set lastPrice
              to None to simulate bad data, swap the DataFrame, ...)
    """
    calls = []
    state = {
        "fast_info": {"lastPrice": 150.0, "previousClose": 145.0,
                      "currency": "USD"},
        "info": {"shortName": "Apple Inc", "longName": None},
        "history": None,  # tests assign a DataFrame here
        "history_by_interval": {},  # optional per-interval DataFrames
        "fail_intervals": set(),    # history() raises for these intervals
        "search": None,   # tests assign a list of Yahoo search hits here
        "search_kwargs": [],  # keyword flags passed to yf.Search, in order
    }

    class FakeTicker:
        def __init__(self, symbol):
            self.symbol = symbol
            calls.append(symbol)
            self.fast_info = dict(state["fast_info"])

        @property
        def info(self):
            return state["info"]

        def history(self, period=None, interval="1d", start=None, end=None,
                    auto_adjust=None):
            # Record the unpacked PERIOD_MAP values so tests can prove the
            # mapping reaches yfinance intact. The start/end form is the
            # date-window fetch (get_fx_rate_on); record it distinctly.
            if period is not None:
                calls.append((self.symbol, period, interval))
            else:
                calls.append(("range", self.symbol, start, end))
            if interval in state["fail_intervals"]:
                raise ValueError("history failed")
            return state["history_by_interval"].get(
                interval, state["history"])

    class FakeSearch:
        """Stand-in for yf.Search: same constructor signature, same
        .quotes attribute the real library exposes after its fetch."""
        def __init__(self, query, max_results=8, **kwargs):
            calls.append(("search", query, max_results))
            state["search_kwargs"].append(kwargs)
            by_query = state.get("search_by_query") or {}
            self.quotes = by_query.get(query, state["search"])

    class FakeYf:
        Ticker = FakeTicker
        Search = FakeSearch

    monkeypatch.setattr(market_data, "yf", FakeYf)
    return SimpleNamespace(calls=calls, state=state)


# ── get_quote: payload & math ─────────────────────────────────────────

def test_get_quote_builds_payload_with_correct_math(fake_yf):
    """The quote dict must carry raw floats AND the derived day-move
    numbers. 150 - 145 = 5.0; 5/145*100 = 3.448...% — assert with approx
    because floats."""
    quote = market_data.get_quote("AAPL")
    assert quote["symbol"] == "AAPL"
    assert quote["price"] == 150.0
    assert quote["previous_close"] == 145.0
    assert quote["currency"] == "USD"
    assert quote["change"] == pytest.approx(5.0)
    assert quote["change_pct"] == pytest.approx(5 / 145 * 100)


def test_quote_within_ttl_is_served_from_cache(fake_yf):
    """Second call inside the 120s window must NOT re-fetch — the whole
    point of the cache (Yahoo rate limits). Callers receive independent
    dicts so one route cannot mutate data seen by another."""
    first = market_data.get_quote("AAPL")
    second = market_data.get_quote("AAPL")
    assert fake_yf.calls == ["AAPL"]   # constructed once = one "network" call
    assert first == second
    assert first is not second


def test_quote_after_ttl_expires_refetches(fake_yf):
    """Backdate the cache entry past the HARD TTL, and the next call must
    pay the network cost again synchronously. (Between soft and hard TTL
    the entry is served stale under SWR instead — see
    test_swr_and_metadata.py.) No clock-mocking needed: age the timestamp."""
    market_data.get_quote("AAPL")
    market_data._cache["AAPL"]["fetched_at"] -= (
        market_data.QUOTE_HARD_TTL_SECONDS + 1)
    market_data.get_quote("AAPL")
    assert fake_yf.calls == ["AAPL", "AAPL"]


def test_incomplete_quote_data_raises(fake_yf):
    """A quote without a price must raise ValueError — a DELIBERATE, named
    error instead of a ZeroDivisionError later (change/previous_close)."""
    fake_yf.state["fast_info"]["lastPrice"] = None
    with pytest.raises(ValueError):
        market_data.get_quote("AAPL")


def test_quote_rejects_nan_price(fake_yf):
    """NaN is not a price — and the `not price` guard can't even SEE it:
    NaN is truthy in Python (only 0/None/"" are falsy), so it sails past
    `if not price`. Unchecked, a NaN lastPrice rides every payload that
    echoes a quote — and jsonify emits a bare `NaN` token, which is
    INVALID JSON for a browser (JSON.parse throws on it). One NaN quote
    would blank the ledger/watchlist/summary the same way a NaN close
    blanks a chart. Same named ValueError as the None case."""
    fake_yf.state["fast_info"]["lastPrice"] = float("nan")
    with pytest.raises(ValueError):
        market_data.get_quote("AAPL")


def test_quote_rejects_nan_previous_close(fake_yf):
    """The same NaN-truthiness hole, other input: change and change_pct
    are DERIVED from previous_close, so a NaN there poisons the derived
    fields even when the price itself is fine. Guarded identically."""
    fake_yf.state["fast_info"]["previousClose"] = float("nan")
    with pytest.raises(ValueError):
        market_data.get_quote("AAPL")


@pytest.mark.parametrize("field", ["lastPrice", "previousClose"])
@pytest.mark.parametrize("value", [float("inf"), float("-inf")])
def test_quote_rejects_infinite_values(fake_yf, field, value):
    fake_yf.state["fast_info"][field] = value
    with pytest.raises(ValueError):
        market_data.get_quote("AAPL")


def test_quote_cache_returns_defensive_copies(fake_yf):
    first = market_data.get_quote("AAPL")
    first["price"] = -1
    second = market_data.get_quote("AAPL")
    assert second["price"] == 150.0
    assert fake_yf.calls == ["AAPL"]


# ── Concurrency: one in-flight request per symbol ──────────────────────
#
# A cold dashboard starts summary + allocation + watchlist requests at the
# same time. Without coordination every route can miss the same cache entry
# and call Yahoo for the same symbol independently. These tests lock the
# fix: concurrent missers share ONE network fetch, different symbols still
# fetch concurrently, and a failed fetch wakes every waiter and stays
# retryable.

def test_concurrent_quote_cache_misses_share_one_yahoo_request(monkeypatch):
    calls = []
    entered = []                     # one entry per thread inside .fast_info
    gate = threading.Event()
    state = {
        "fast_info": {"lastPrice": 150.0, "previousClose": 145.0,
                      "currency": "USD"},
    }

    class FakeTicker:
        def __init__(self, symbol):
            self.symbol = symbol
            calls.append(symbol)     # one entry per Yahoo fetch

        @property
        def fast_info(self):
            entered.append(self.symbol)
            # Hold the "network" open so threads cannot complete before the
            # test proves how many reached it. A genuine cache miss shares
            # ONE fetch; a naive implementation fires one per caller.
            if not gate.wait(10):
                raise RuntimeError("gate never opened")
            return dict(state["fast_info"])

    class FakeYf:
        Ticker = FakeTicker

    monkeypatch.setattr(market_data, "yf", FakeYf)

    def fetch():
        answers.append(market_data.get_quote("AAPL"))

    answers = []
    threads = [threading.Thread(target=fetch) for _ in range(4)]
    for t in threads:
        t.start()
    # Wait until the first caller is inside the fake network operation, then
    # give every other caller time to reach it too — the gate keeps the
    # cache cold, so a straggler can only arrive at a second fetch, not a
    # cache hit.
    deadline = time.monotonic() + 5
    while not entered and time.monotonic() < deadline:
        time.sleep(0.005)
    time.sleep(0.3)
    gate.set()
    for t in threads:
        t.join(10)
    assert not any(t.is_alive() for t in threads), \
        "concurrent callers hung — the in-flight coordination deadlocked"

    assert calls == ["AAPL"], \
        f"concurrent missers must share ONE Yahoo fetch, got {calls}"
    assert len(answers) == 4
    for quote in answers:
        assert quote == answers[0]
        assert quote["price"] == 150.0
    assert len({id(a) for a in answers}) == 4, \
        "each caller must receive its own defensive dict"


def test_different_quote_symbols_can_fetch_concurrently(monkeypatch):
    barrier = threading.Barrier(2, timeout=5)

    class FakeTicker:
        def __init__(self, symbol):
            self.symbol = symbol

        @property
        def fast_info(self):
            # Both symbols must be inside their network fetch AT THE SAME
            # TIME — a single global lock during Yahoo work would deadlock
            # this barrier into a BrokenBarrierError (test failure).
            barrier.wait()
            return {"lastPrice": 150.0, "previousClose": 145.0,
                    "currency": "USD"}

    class FakeYf:
        Ticker = FakeTicker

    monkeypatch.setattr(market_data, "yf", FakeYf)

    errors = []
    results = {}

    def fetch(symbol):
        try:
            results[symbol] = market_data.get_quote(symbol)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=fetch, args=("AAPL",)),
        threading.Thread(target=fetch, args=("MSFT",)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert not any(t.is_alive() for t in threads), \
        "different symbols must not serialize behind one lock"
    assert errors == []
    assert results["AAPL"]["symbol"] == "AAPL"
    assert results["MSFT"]["symbol"] == "MSFT"


def test_concurrent_quote_failure_wakes_waiters_and_stays_retryable(
        monkeypatch):
    calls = []
    gate = threading.Event()
    fail = True
    state = {
        "fast_info": {"lastPrice": 150.0, "previousClose": 145.0,
                      "currency": "USD"},
    }
    errors = []
    error_lock = threading.Lock()
    # All threads cross the same start gate right before calling get_quote,
    # so the four callers begin their lock-section race together; the main
    # thread waits for the owner's in-flight slot below, then a short
    # settle absorbs the join window for the remaining three waiters.
    arrivals = 0
    arrival_lock = threading.Lock()
    start = threading.Barrier(4, timeout=10)

    class FakeTicker:
        def __init__(self, symbol):
            self.symbol = symbol
            calls.append(symbol)

        @property
        def fast_info(self):
            # Hold the fetch open so every caller either joins the shared
            # future (fixed) or reaches its own fetch (naive) BEFORE the
            # first one raises — otherwise threads would serialize and the
            # test would never measure sharing.
            if not gate.wait(10):
                raise RuntimeError("gate never opened")
            if fail:
                raise RuntimeError("Yahoo is down")
            return dict(state["fast_info"])

    class FakeYf:
        Ticker = FakeTicker

    monkeypatch.setattr(market_data, "yf", FakeYf)

    def fetch():
        nonlocal arrivals
        with arrival_lock:
            arrivals += 1
        try:
            start.wait()
            market_data.get_quote("AAPL")
        except Exception as exc:  # noqa: BLE001 — every failure is collected
            with error_lock:
                errors.append(exc)

    threads = [threading.Thread(target=fetch) for _ in range(4)]
    for t in threads:
        t.start()
    # Wait until ALL four callers are about to run get_quote, then for the
    # owner's in-flight slot to be registered (it is, before the network
    # call). Opening the gate any later would let a straggler become a
    # SECOND owner after the first failure cleared its slot — the exact
    # duplicate-fetch race this whole PR removes.
    deadline = time.monotonic() + 5
    while arrivals < 4 and time.monotonic() < deadline:
        time.sleep(0.005)
    assert arrivals == 4, "all four callers must reach the start gate"
    deadline = time.monotonic() + 5
    while market_data._inflight_quotes.get("AAPL") is None \
            and time.monotonic() < deadline:
        time.sleep(0.005)
    assert market_data._inflight_quotes.get("AAPL") is not None, \
        "the owner must register its in-flight slot before the network call"
    time.sleep(0.3)
    gate.set()
    for t in threads:
        t.join(10)
    assert not any(t.is_alive() for t in threads), \
        "concurrent callers hung on a shared failure"
    assert len(errors) == 4, "every waiter must receive the owner's failure"
    for exc in errors:
        assert isinstance(exc, RuntimeError)
    assert "AAPL" not in market_data._cache, \
        "a failed fetch must not be cached"
    assert "AAPL" not in market_data._inflight_quotes, \
        "a completed failure must not leave a stale in-flight entry"

    # Round 2: Yahoo recovers — the next call starts a fresh fetch.
    fail = False
    quote = market_data.get_quote("AAPL")
    assert quote["price"] == 150.0
    assert calls == ["AAPL", "AAPL"], \
        f"one failed round + one retry = two fetches, got {calls}"


# ── get_name: permanent cache ─────────────────────────────────────────

def test_get_name_is_cached_for_the_process_lifetime(fake_yf):
    """Names never change, so ONE fetch ever — a second call is a pure
    dict lookup (still exactly one FakeTicker construction)."""
    assert market_data.get_name("AAPL") == "Apple Inc"
    assert market_data.get_name("AAPL") == "Apple Inc"
    assert fake_yf.calls == ["AAPL"]


def test_get_name_falls_back_to_long_name(fake_yf):
    """shortName missing/empty → longName is equally fine to show."""
    fake_yf.state["info"] = {"shortName": "", "longName": "Apple Incorporated"}
    assert market_data.get_name("AAPL") == "Apple Incorporated"


def test_get_name_raises_when_no_name_exists(fake_yf):
    fake_yf.state["info"] = {}
    with pytest.raises(ValueError):
        market_data.get_name("AAPL")


def test_concurrent_get_name_misses_share_one_upstream(monkeypatch):
    """Five concurrent callers for one uncached symbol pay for ONE
    Ticker.info fetch; latecomers after completion hit the cache."""
    calls = []
    entered = []
    gate = threading.Event()

    class FakeTicker:
        def __init__(self, symbol):
            calls.append(symbol)

        @property
        def info(self):
            entered.append(1)
            if not gate.wait(10):
                raise RuntimeError("gate never opened")
            return {"shortName": "Apple Inc"}

    class FakeYf:
        Ticker = FakeTicker

    monkeypatch.setattr(market_data, "yf", FakeYf)
    results, errors = [], []

    def fetch():
        try:
            results.append(market_data.get_name("AAPL"))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=fetch) for _ in range(5)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + 5
    while not entered and time.monotonic() < deadline:
        time.sleep(0.005)
    time.sleep(0.3)
    gate.set()
    for t in threads:
        t.join(10)
    assert not any(t.is_alive() for t in threads)
    assert errors == []
    assert results == ["Apple Inc"] * 5
    assert calls == ["AAPL"]
    assert "AAPL" not in market_data._inflight_names
    # A later call is a plain cache hit — still no new upstream fetch.
    assert market_data.get_name("AAPL") == "Apple Inc"
    assert calls == ["AAPL"]


def test_concurrent_get_name_failure_shares_and_caches_negative(monkeypatch):
    """Concurrent failing misses share one upstream call and one failure;
    the failure is then negatively cached (no refetch) until its expiry,
    after which the next call retries upstream."""
    calls = []
    gate = threading.Event()
    state = {"fail": True}
    errors = []
    error_lock = threading.Lock()
    arrivals = 0
    arrival_lock = threading.Lock()
    start = threading.Barrier(5, timeout=10)

    class FakeTicker:
        def __init__(self, symbol):
            calls.append(symbol)

        @property
        def info(self):
            if not gate.wait(10):
                raise RuntimeError("gate never opened")
            if state["fail"]:
                raise RuntimeError("Yahoo is down")
            return {"shortName": "Recovered Inc"}

    class FakeYf:
        Ticker = FakeTicker

    monkeypatch.setattr(market_data, "yf", FakeYf)

    def fetch():
        nonlocal arrivals
        with arrival_lock:
            arrivals += 1
        try:
            start.wait()
            market_data.get_name("FAIL")
        except Exception as exc:  # noqa: BLE001 — every failure collected
            with error_lock:
                errors.append(exc)

    threads = [threading.Thread(target=fetch) for _ in range(5)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + 5
    while arrivals < 5 and time.monotonic() < deadline:
        time.sleep(0.005)
    assert arrivals == 5
    deadline = time.monotonic() + 5
    while market_data._inflight_names.get("FAIL") is None \
            and time.monotonic() < deadline:
        time.sleep(0.005)
    assert market_data._inflight_names.get("FAIL") is not None
    time.sleep(0.3)
    gate.set()
    for t in threads:
        t.join(10)
    assert not any(t.is_alive() for t in threads)
    assert calls == ["FAIL"], f"one shared upstream call, got {calls}"
    assert len(errors) == 5
    assert all(isinstance(exc, RuntimeError) for exc in errors)
    assert "FAIL" not in market_data._name_cache
    assert "FAIL" not in market_data._inflight_names
    assert "FAIL" in market_data._name_failures

    # Within the negative TTL: ValueError, and NO new upstream call.
    with pytest.raises(ValueError, match="no name available"):
        market_data.get_name("FAIL")
    assert calls == ["FAIL"]

    # Past expiry (backdated): the next call retries upstream and caches.
    market_data._name_failures["FAIL"] = time.monotonic() - 1
    state["fail"] = False
    assert market_data.get_name("FAIL") == "Recovered Inc"
    assert calls == ["FAIL", "FAIL"]
    assert "FAIL" not in market_data._name_failures


# ── get_history: labels ───────────────────────────────────────────────

def test_history_daily_bars_use_date_labels(fake_yf):
    """Daily bar labels are plain 'YYYY-MM-DD' strings — exactly what the
    frontend's chart wants, no timezone objects leaked to the browser.
    3M is the daily-bars representative; shorter ranges have datetime labels.
    Also asserts '3M' → period='3mo', interval='1d'."""
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [100.0, 110.0]},
        index=pd.to_datetime(["2026-08-28", "2026-08-31"]),
    )
    result = market_data.get_history("AAPL", "3M")
    assert result == {"2026-08-28": 100.0, "2026-08-31": 110.0}
    assert ("AAPL", "3mo", "1d") in fake_yf.calls


def test_history_intraday_bars_use_datetime_labels(fake_yf):
    """The 1D button maps to 5-minute bars — labels carry the DATE and
    time, so the route knows which session the bars belong to and two
    sessions cannot collide under one bare "09:30" key."""
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [150.0, 151.0]},
        index=pd.to_datetime(["2026-08-31 09:30", "2026-08-31 09:35"]),
    )
    result = market_data.get_history("AAPL", "1D")
    assert result == {"2026-08-31 09:30": 150.0, "2026-08-31 09:35": 151.0}
    assert ("AAPL", "1d", "5m") in fake_yf.calls


# ── get_history: NaN closes ───────────────────────────────────────────
# (Regression suite for the blank-chart outage of Sep 2026: Yahoo's
# current-day bar can ship Close = NaN, and a NaN that reached a chart
# payload left the whole chart blank — see the route-level tests in
# test_stock.py / test_routes.py for the end-to-end proof.)

def test_history_skips_nan_close_bars(fake_yf):
    """A NaN Close is NOT a price — it's "no bar printed yet" (Yahoo ships
    this for the in-progress current-day bar; observed live on META's
    2026-09-03 daily bar). Left in, it poisons every consumer: both chart
    routes would emit a bare `NaN` token, which browsers' JSON.parse
    rejects, so response.json() throws and the chart never paints. Skip
    the row — the chart's line just ends one bar earlier, exactly as if
    the bar had never arrived."""
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [100.0, float("nan"), 110.0]},
        index=pd.to_datetime(["2026-08-28", "2026-08-31", "2026-09-01"]),
    )
    result = market_data.get_history("AAPL", "3M")
    assert result == {"2026-08-28": 100.0, "2026-09-01": 110.0}


def test_history_skips_nan_intraday_bars(fake_yf):
    """Same skip for intraday (1D, 5-minute) bars — a session in progress
    can carry NaN closes mid-series too."""
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [150.0, float("nan"), 151.5]},
        index=pd.to_datetime(
            ["2026-08-31 09:30", "2026-08-31 09:35", "2026-08-31 09:40"]),
    )
    result = market_data.get_history("AAPL", "1D")
    assert result == {
        "2026-08-31 09:30": 150.0, "2026-08-31 09:40": 151.5,
    }


def test_history_all_nan_bars_yield_empty_dict(fake_yf):
    """When EVERY bar is NaN the result is {} — a normal empty history,
    not an exception (routes already serve an empty close dict as a blank
    chart, mirroring the empty-DataFrame behaviour)."""
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [float("nan"), float("nan")]},
        index=pd.to_datetime(["2026-08-28", "2026-08-31"]),
    )
    assert market_data.get_history("AAPL", "5D") == {}


def test_history_skips_infinite_close_bars(fake_yf):
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [100.0, float("inf"), float("-inf"), 110.0]},
        index=pd.to_datetime([
            "2026-08-28", "2026-08-31", "2026-09-01", "2026-09-02",
        ]),
    )
    assert market_data.get_history("AAPL", "3M") == {
        "2026-08-28": 100.0, "2026-09-02": 110.0,
    }


def test_history_empty_dataframe_returns_empty_dict(fake_yf):
    """A truly empty DataFrame (zero rows from yfinance — a delisted
    ticker, a Yahoo hiccup, or a period with no data) returns {} without
    crashing. Distinct from the all-NaN test above: that one has rows
    that drop; this one has NO rows at all. yfinance always provides a
    Close column with a DatetimeIndex, even on empty DataFrames."""
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": pd.Series(dtype=float)},
        index=pd.DatetimeIndex([], name="Date"),
    )
    assert market_data.get_history("AAPL", "1M") == {}


# ── get_history: sparse long-range series fall back to hourly bars ─────
#
# Yahoo has no daily/weekly/monthly history for some interlisted NEO
# quotes (CGL-C.NE, ZGLD.NE, CASH.NE, ...), but it does have hourly bars.
# A one-bar long-range reply is that provider gap's signature. Fold the
# listing's OWN hourly bars down to the requested bar size; never borrow
# another exchange's listing.

def _freeze_market_date(monkeypatch, today):
    class FixedDate(real_date):
        @classmethod
        def today(cls):
            return cls(today.year, today.month, today.day)

    monkeypatch.setattr(market_data, "date", FixedDate)


@pytest.mark.parametrize(
    "period,fallback_period",
    [("3M", "3mo"), ("6M", "6mo"), ("YTD", "1y"), ("1Y", "1y")],
)
def test_sparse_daily_history_falls_back_to_hourly(
        fake_yf, monkeypatch, period, fallback_period):
    # Pin the calendar year so YTD's clip is stable in every future year.
    _freeze_market_date(monkeypatch, real_date(2026, 9, 2))
    fake_yf.state["history_by_interval"] = {
        "1d": pd.DataFrame(
            {"Close": [100.0]},
            index=pd.to_datetime(["2026-09-02"]),
        ),
        "1h": pd.DataFrame(
            {"Close": [10.0, 11.0, 20.0, 21.0, 30.0, 31.0]},
            index=pd.to_datetime([
                "2026-08-31 09:30", "2026-08-31 15:30",
                "2026-09-01 09:30", "2026-09-01 15:30",
                "2026-09-02 09:30", "2026-09-02 15:30",
            ]),
        ),
    }
    expected = {
        "2026-08-31": 11.0,
        "2026-09-01": 21.0,
        "2026-09-02": 31.0,
    }

    assert market_data.get_history("CGL-C.NE", period) == expected
    assert ("CGL-C.NE", fallback_period, "1h") in fake_yf.calls

    # The folded result is cached like any other success.
    assert market_data.get_history("CGL-C.NE", period) == expected
    assert fake_yf.calls.count(
        ("CGL-C.NE", fallback_period, "1h")) == 1


def test_sparse_weekly_history_falls_back_to_two_year_hourly(fake_yf):
    fake_yf.state["history_by_interval"] = {
        "1wk": pd.DataFrame(
            {"Close": [100.0]},
            index=pd.to_datetime(["2026-09-04"]),
        ),
        "1h": pd.DataFrame(
            {"Close": [10.0, 11.0, 12.0, 20.0, 30.0]},
            index=pd.to_datetime([
                "2026-09-03 15:30", "2026-09-04 09:30",
                "2026-09-04 15:30", "2026-09-08 15:30",
                "2026-09-15 15:30",
            ]),
        ),
    }

    assert market_data.get_history("CGL-C.NE", "5Y") == {
        "2026-09-04": 12.0,
        "2026-09-08": 20.0,
        "2026-09-15": 30.0,
    }
    assert ("CGL-C.NE", "5y", "1wk") in fake_yf.calls
    assert ("CGL-C.NE", "2y", "1h") in fake_yf.calls


def test_sparse_monthly_history_falls_back_to_two_year_hourly(fake_yf):
    fake_yf.state["history_by_interval"] = {
        "1mo": pd.DataFrame(
            {"Close": [100.0]},
            index=pd.to_datetime(["2026-11-02"]),
        ),
        "1h": pd.DataFrame(
            {"Close": [10.0, 20.0, 21.0, 30.0]},
            index=pd.to_datetime([
                "2026-09-30 15:30", "2026-10-01 09:30",
                "2026-10-30 15:30", "2026-11-02 15:30",
            ]),
        ),
    }

    assert market_data.get_history("CGL-C.NE", "MAX") == {
        "2026-09-30": 10.0,
        "2026-10-30": 21.0,
        "2026-11-02": 30.0,
    }
    assert ("CGL-C.NE", "max", "1mo") in fake_yf.calls
    assert ("CGL-C.NE", "2y", "1h") in fake_yf.calls


def test_empty_ytd_history_falls_back_and_clips_to_january(
        fake_yf, monkeypatch):
    _freeze_market_date(monkeypatch, real_date(2026, 1, 2))
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": pd.Series(dtype=float)},
        index=pd.Index([], name="Date"),
    )
    fake_yf.state["history_by_interval"] = {
        "1h": pd.DataFrame(
            {"Close": [10.0, 20.0]},
            index=pd.to_datetime([
                "2025-12-31 15:30", "2026-01-02 15:30",
            ]),
        ),
    }

    assert market_data.get_history("CGL-C.NE", "YTD") == {
        "2026-01-02": 20.0,
    }
    assert ("CGL-C.NE", "1y", "1h") in fake_yf.calls


def test_empty_ytd_history_prior_year_tail_is_empty(fake_yf, monkeypatch):
    # Early January, before this thin NEO quote has a bar in the new year:
    # the 1y fallback must not present last year's tail as year-to-date.
    _freeze_market_date(monkeypatch, real_date(2026, 1, 2))
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": pd.Series(dtype=float)},
        index=pd.Index([], name="Date"),
    )
    fake_yf.state["history_by_interval"] = {
        "1h": pd.DataFrame(
            {"Close": [10.0, 20.0, 30.0]},
            index=pd.to_datetime([
                "2025-11-03 15:30", "2025-12-30 15:30",
                "2025-12-31 15:30",
            ]),
        ),
    }

    assert market_data.get_history("CGL-C.NE", "YTD") == {}
    assert ("CGL-C.NE", "1y", "1h") in fake_yf.calls


def test_empty_max_history_falls_back_to_hourly(fake_yf):
    # yfinance returns an EMPTY frame for period="max" on a symbol whose
    # advertised valid ranges are only "1d"/"5d"; its index is a plain
    # Index, not a DatetimeIndex, so the empty reply must not crash.
    empty = pd.DataFrame(
        {"Close": pd.Series(dtype=float)},
        index=pd.Index([], name="Date"),
    )
    fake_yf.state["history_by_interval"] = {
        "1mo": empty,
        "1h": pd.DataFrame(
            {"Close": [10.0, 20.0]},
            index=pd.to_datetime([
                "2026-09-30 15:30", "2026-10-30 15:30",
            ]),
        ),
    }

    assert market_data.get_history("CGL-C.NE", "MAX") == {
        "2026-09-30": 10.0,
        "2026-10-30": 20.0,
    }
    assert ("CGL-C.NE", "max", "1mo") in fake_yf.calls
    assert ("CGL-C.NE", "2y", "1h") in fake_yf.calls


def test_empty_daily_history_does_not_fall_back(fake_yf):
    empty = pd.DataFrame(
        {"Close": pd.Series(dtype=float)},
        index=pd.Index([], name="Date"),
    )
    fake_yf.state["history"] = empty
    fake_yf.state["history_by_interval"] = {
        "1h": pd.DataFrame(
            {"Close": [10.0]},
            index=pd.to_datetime(["2026-09-02 15:30"]),
        ),
    }

    assert market_data.get_history("AAPL", "3M") == {}
    assert ("AAPL", "3mo", "1h") not in fake_yf.calls


def test_empty_5y_history_does_not_fall_back(fake_yf):
    empty = pd.DataFrame(
        {"Close": pd.Series(dtype=float)},
        index=pd.Index([], name="Date"),
    )
    fake_yf.state["history"] = empty
    fake_yf.state["history_by_interval"] = {
        "1h": pd.DataFrame(
            {"Close": [10.0]},
            index=pd.to_datetime(["2026-09-02 15:30"]),
        ),
    }

    # Only MAX/YTD opt into the zero-bar retry; an empty 5Y keeps the
    # short empty TTL instead of doubling provider calls.
    assert market_data.get_history("AAPL", "5Y") == {}
    assert ("AAPL", "5y", "1h") not in fake_yf.calls


def test_empty_max_history_keeps_empty_when_hourly_fails(fake_yf):
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": pd.Series(dtype=float)},
        index=pd.Index([], name="Date"),
    )
    fake_yf.state["fail_intervals"] = {"1h"}

    assert market_data.get_history("CGL-C.NE", "MAX") == {}
    assert ("CGL-C.NE", "2y", "1h") in fake_yf.calls


def test_healthy_daily_history_does_not_fall_back(fake_yf):
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [100.0, 105.0, 110.0]},
        index=pd.to_datetime(["2026-08-28", "2026-08-31", "2026-09-01"]),
    )

    assert market_data.get_history("AAPL", "3M") == {
        "2026-08-28": 100.0,
        "2026-08-31": 105.0,
        "2026-09-01": 110.0,
    }
    history_calls = [call for call in fake_yf.calls if isinstance(call, tuple)]
    assert history_calls == [("AAPL", "3mo", "1d")]


def test_failed_hourly_fallback_keeps_the_sparse_primary(fake_yf):
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [100.0]},
        index=pd.to_datetime(["2026-09-02"]),
    )
    fake_yf.state["fail_intervals"] = {"1h"}

    assert market_data.get_history("CGL-C.NE", "3M") == {
        "2026-09-02": 100.0,
    }
    assert ("CGL-C.NE", "3mo", "1d") in fake_yf.calls
    assert ("CGL-C.NE", "3mo", "1h") in fake_yf.calls


def test_fallback_with_no_extra_bars_keeps_the_sparse_primary(fake_yf):
    fake_yf.state["history_by_interval"] = {
        "1d": pd.DataFrame(
            {"Close": [100.0]},
            index=pd.to_datetime(["2026-09-02"]),
        ),
        "1h": pd.DataFrame(
            {"Close": [99.0]},
            index=pd.to_datetime(["2026-09-02 15:30"]),
        ),
    }

    assert market_data.get_history("CGL-C.NE", "3M") == {
        "2026-09-02": 100.0,
    }
    assert ("CGL-C.NE", "3mo", "1h") in fake_yf.calls


def test_intraday_history_never_falls_back(fake_yf):
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [100.0]},
        index=pd.to_datetime(["2026-09-02 10:00"]),
    )
    fake_yf.state["fail_intervals"] = {"1h"}

    assert market_data.get_history("AAPL", "1D") == {
        "2026-09-02 10:00": 100.0,
    }
    history_calls = [call for call in fake_yf.calls if isinstance(call, tuple)]
    assert history_calls == [("AAPL", "1d", "5m")]


# ── get_stats: the detail page's stats grid ───────────────────────────

def test_get_stats_extracts_and_renames_the_grid_fields(fake_yf):
    """Yahoo's camelCase profile → our snake_case grid keys, exactly the
    translation the route layer relies on. Covers the ORIGINAL 8 keys AND
    every cheap addition read out of the same already-fetched profile (no
    extra network call, as of roadmap #52). dividendYield passes through
    VERBATIM: Yahoo already ships it as a percent (verified live on
    CM.TO/RY.TO/AAPL/VZ), so expecting 0.33 → 0.33 pins the pass-through
    that prevents the double-scaling bug (CM.TO showed 263%). The new
    fraction fields (margins, payout, ROE, growth) are the opposite case:
    Yahoo ships them as fractions, so they arrive ×100. This profile omits
    them, so they are None here — test_stock_stats.py pins the ×100 path."""
    fake_yf.state["info"] = {
        "open": 148.0, "dayHigh": 152.0, "dayLow": 147.5,
        "regularMarketPreviousClose": 145.0, "volume": 55_000_000,
        "fiftyTwoWeekLow": 164.0, "fiftyTwoWeekHigh": 237.25,
        "marketCap": 3_500_000_000_000,
        "trailingPE": 28.5, "trailingEps": 6.10, "dividendYield": 0.33,
        "beta": 1.2, "fiftyDayAverage": 228.4, "twoHundredDayAverage": 210.15,
        "avgVolume10days": 42_000_000, "targetMeanPrice": 260.0,
        "recommendationKey": "buy", "sector": "Technology",
        "industry": "Consumer Electronics",
    }
    assert market_data.get_stats("AAPL") == {
        "open": 148.0, "day_high": 152.0, "day_low": 147.5,
        "prev_close": 145.0, "volume": 55_000_000,
        "week52_low": 164.0, "week52_high": 237.25,
        "market_cap": 3_500_000_000_000,
        "pe_ratio": 28.5, "forward_pe": None, "price_to_book": None,
        "peg_ratio": None,
        "eps": 6.10, "dividend_yield": 0.33, "payout_ratio": None,
        "beta": 1.2, "fifty_day_average": 228.4, "two_hundred_day_average": 210.15,
        "avg_volume": 42_000_000,
        "gross_margin": None, "operating_margin": None, "profit_margin": None,
        "return_on_equity": None, "revenue_growth": None,
        "earnings_growth": None,
        "total_cash": None, "total_debt": None, "debt_to_equity": None,
        "free_cashflow": None, "ebitda": None, "shares_outstanding": None,
        "float_shares": None,
        "target_price": 260.0, "target_low": None, "target_high": None,
        "target_median": None,
        "recommendation": "buy", "recommendation_mean": None,
        "num_analyst_opinions": None, "employees": None,
        "sector": "Technology", "industry": "Consumer Electronics",
        "country": None, "quote_type": None, "website": None,
        "business_summary": None,
    }


def test_get_stats_dividend_yield_is_a_percent_pass_through(fake_yf):
    """Yahoo's .info ships dividendYield ALREADY as a percent (verified
    live Sep 2026: CM.TO 2.63 → 2.63%, AAPL 0.33 → 0.33%, VZ 5.59 → 5.59%
    — each matching dividendRate/currentPrice). So get_stats must pass it
    through VERBATIM; multiplying by 100 is the double-scaling bug that
    once showed CM.TO at 263%. A non-payer has no key at all → None
    (gap-fills "—")."""
    fake_yf.state["info"] = {"dividendYield": 0.33}
    assert market_data.get_stats("AAPL")["dividend_yield"] == 0.33

    fake_yf.state["info"] = {"open": 150.0}
    assert market_data.get_stats("AAPL")["dividend_yield"] is None


def test_get_stats_missing_fields_become_none(fake_yf):
    """Different security types legitimately lack different figures (an
    index has no marketCap, an unprofitable company no P/E): absent fields
    come back None — data the frontend gap-fills with "—", never a crash."""
    fake_yf.state["info"] = {"open": 5000.0}
    stats = market_data.get_stats("^GSPC")
    assert stats["open"] == 5000.0
    # The ORIGINAL 8 keys...
    assert stats["market_cap"] is None
    assert stats["volume"] is None
    # ...and ALL 11 cheap additions, in one loop (same contract: absent →
    # None, an index legitimately lacks every valuation/fundamental figure).
    for key in ("pe_ratio", "eps", "dividend_yield", "beta",
                "fifty_day_average", "two_hundred_day_average", "avg_volume",
                "target_price", "recommendation", "sector", "industry"):
        assert stats[key] is None


@pytest.mark.parametrize(
    "provider_key,result_key",
    [
        ("open", "open"),
        ("regularMarketPreviousClose", "prev_close"),
        ("volume", "volume"),
        ("marketCap", "market_cap"),
        ("trailingPE", "pe_ratio"),
    ],
)
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_get_stats_non_finite_numbers_become_none(
        fake_yf, provider_key, result_key, value):
    fake_yf.state["info"] = {provider_key: value}
    assert market_data.get_stats("AAPL")[result_key] is None


def test_get_stats_prev_close_falls_back_to_alt_spelling(fake_yf):
    """regularMarketPreviousClose missing → previousClose is the same fact
    under Yahoo's alternate key (same `or` pattern as get_name)."""
    fake_yf.state["info"] = {"previousClose": 145.0}
    assert market_data.get_stats("AAPL")["prev_close"] == 145.0


def test_get_stats_empty_profile_raises(fake_yf):
    """Yahoo returning NOTHING about the symbol is a total failure, not
    eight quiet Nones — raise the named ValueError the route layer
    translates into a 404."""
    fake_yf.state["info"] = {}
    with pytest.raises(ValueError):
        market_data.get_stats("NOPE")


# ── FX helpers: the CAD display layer's exchange rates ───────────────

def test_fx_rate_same_currency_shortcuts_to_one_without_network(
        fake_yf, monkeypatch):
    """CAD→CAD is 1.0 by definition — no Yahoo call may happen (proved by
    an attribute access on the fake RAISING if the code ever touched yf)."""
    class Exploding:
        def __getattr__(self, name):
            raise AssertionError("network touched for a same-currency rate")

    monkeypatch.setattr(market_data, "yf", Exploding)
    assert market_data.get_fx_rate("CAD", "CAD") == 1.0


def test_fx_rate_quotes_the_pair_symbol(fake_yf):
    """USD→CAD is Yahoo's 'USDCAD=X' pair: the live rate IS its last
    price. The fake's canned fast_info price is what comes back, and the
    construction log proves the pair symbol was used verbatim."""
    fake_yf.state["fast_info"] = {"lastPrice": 1.3821,
                                  "previousClose": 1.38,
                                  "currency": "CAD"}
    assert market_data.get_fx_rate("USD", "CAD") == 1.3821
    assert "USDCAD=X" in fake_yf.calls


def test_fx_rate_is_cached_like_any_quote(fake_yf):
    """The rate rides the existing quote cache (TTL 120s): a second call
    within the window is a pure dict hit — one construction only."""
    fake_yf.state["fast_info"] = {"lastPrice": 1.3821,
                                  "previousClose": 1.38,
                                  "currency": "CAD"}
    market_data.get_fx_rate("USD", "CAD")
    market_data.get_fx_rate("USD", "CAD")
    assert fake_yf.calls == ["USDCAD=X"]


def test_fx_rate_failure_propagates(fake_yf):
    """Boundary rule: this layer RAISES; the route layer decides what a
    dead FX pair means (degrade to native, exclude, fall back)."""
    fake_yf.state["fast_info"] = {"lastPrice": None,
                                  "previousClose": 1.38,
                                  "currency": "CAD"}
    with pytest.raises(ValueError):
        market_data.get_fx_rate("USD", "CAD")


def test_fx_rate_on_returns_the_close_on_the_date(fake_yf):
    """The historical FACT a ledger row stores: the pair's daily close on
    the transaction's date (last bar on-or-before it)."""
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [1.402, 1.411, 1.398]},
        index=pd.to_datetime(["2026-08-27", "2026-08-28", "2026-08-31"]),
    )
    assert market_data.get_fx_rate_on("USD", "CAD", "2026-08-31") == 1.398
    # The date-window fetch reached yfinance (start = date − 10d grace
    # window, end = date + 1d so the date itself is included).
    assert ("range", "USDCAD=X", "2026-08-21", "2026-09-01") in fake_yf.calls


def test_fx_rate_on_weekend_falls_back_to_prior_close(fake_yf):
    """A Saturday buy has no bar — the last close ON OR BEFORE it (Friday)
    is the rate 'at the time of buying'."""
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [1.411, 1.398]},
        index=pd.to_datetime(["2026-08-28", "2026-08-31"]),
    )
    assert market_data.get_fx_rate_on("USD", "CAD", "2026-08-29") == 1.411


def test_fx_rate_on_same_currency_shortcuts(fake_yf, monkeypatch):
    class Exploding:
        def __getattr__(self, name):
            raise AssertionError("network touched for a same-currency rate")

    monkeypatch.setattr(market_data, "yf", Exploding)
    assert market_data.get_fx_rate_on("CAD", "CAD", "2026-08-31") == 1.0


def test_fx_rate_on_raises_when_no_bar_covers_the_date(fake_yf):
    """No close on-or-before the date (Yahoo gap, brand-new pair) is a
    named ValueError — the route's cue to fall back to the live rate."""
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [1.398]},
        index=pd.to_datetime(["2026-09-08"]),   # strictly AFTER the date
    )
    with pytest.raises(ValueError):
        market_data.get_fx_rate_on("USD", "CAD", "2026-08-31")


@pytest.mark.parametrize(
    "rate", [float("nan"), float("inf"), float("-inf"), 0.0, -1.0]
)
def test_fx_rate_on_rejects_invalid_rates(fake_yf, rate):
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [rate]}, index=pd.to_datetime(["2026-08-31"]),
    )
    with pytest.raises(ValueError):
        market_data.get_fx_rate_on("USD", "CAD", "2026-08-31")


# ── get_price_on: the ledger prefill's dated price ────────────────────

def test_price_on_returns_the_close_on_the_date(fake_yf):
    """The recorded price the ledger prefill wants: the security's daily
    close on the selected date (last bar on-or-before it)."""
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [101.0, 102.0, 103.0]},
        index=pd.to_datetime(["2026-08-27", "2026-08-28", "2026-08-31"]),
    )
    assert market_data.get_price_on("AAPL", "2026-08-31") == 103.0
    # The date-window fetch reached yfinance (start = date − 10d grace
    # window, end = date + 1d so the date itself is included).
    assert ("range", "AAPL", "2026-08-21", "2026-09-01") in fake_yf.calls


def test_price_on_weekend_falls_back_to_prior_close(fake_yf):
    """A Saturday date has no bar — the last close ON OR BEFORE it (Friday)
    is the recorded price the user should see."""
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [102.0, 103.0]},
        index=pd.to_datetime(["2026-08-28", "2026-08-31"]),
    )
    assert market_data.get_price_on("AAPL", "2026-08-29") == 102.0


def test_price_on_ignores_bars_after_the_date(fake_yf):
    """A later bar must never be used: the answer is on-or-before the date,
    never the next trading day's close."""
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [103.0, 999.0]},
        index=pd.to_datetime(["2026-08-31", "2026-09-02"]),
    )
    assert market_data.get_price_on("AAPL", "2026-08-31") == 103.0


def test_price_on_raises_when_no_bar_covers_the_date(fake_yf):
    """No close on-or-before the date (Yahoo gap, brand-new listing) is a
    named ValueError — the route's cue to serve 404 and leave the field
    empty rather than guess a price."""
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [103.0]},
        index=pd.to_datetime(["2026-09-08"]),   # strictly AFTER the date
    )
    with pytest.raises(ValueError):
        market_data.get_price_on("AAPL", "2026-08-31")


def test_price_on_empty_dataframe_raises(fake_yf):
    """An empty history is the same honest failure as a missing bar."""
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": []}, index=pd.to_datetime([]),
    )
    with pytest.raises(ValueError):
        market_data.get_price_on("AAPL", "2026-08-31")


@pytest.mark.parametrize(
    "price", [float("nan"), float("inf"), float("-inf"), 0.0, -1.0]
)
def test_price_on_rejects_invalid_prices(fake_yf, price):
    """NaN/inf/non-positive closes are nonsense, not prices — reject them so
    they can never ride the JSON payload."""
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [price]}, index=pd.to_datetime(["2026-08-31"]),
    )
    with pytest.raises(ValueError):
        market_data.get_price_on("AAPL", "2026-08-31")


# ── search_tickers: the navbar's suggestions ──────────────────────────

def test_search_normalizes_yahoo_hits_in_ranked_order(fake_yf):
    """Hits come back best-first (Yahoo ranks them) with display-friendly
    fields: shortname→longname and exchDisp→exchange fallbacks applied."""
    fake_yf.state["search"] = [
        {"symbol": "AAPL", "shortname": "Apple Inc.", "longname": None,
         "exchDisp": "NASDAQ", "typeDisp": "Equity"},
        {"symbol": "APLE", "shortname": None,
         "longname": "Apple Hospitality REIT, Inc.",
         "exchange": "NYQ", "typeDisp": "Equity"},
    ]
    results = market_data.search_tickers("apple")
    assert results == [
        {"symbol": "AAPL", "name": "Apple Inc.", "exchange": "NASDAQ",
         "type": "Equity"},
        {"symbol": "APLE", "name": "Apple Hospitality REIT, Inc.",
         "exchange": "NYQ", "type": "Equity"},
    ]
    # The query AND the limit both reached yfinance intact.
    assert ("search", "apple", 8) in fake_yf.calls


def test_search_empty_results_are_a_normal_state(fake_yf):
    """Gibberish finding nothing is normal — [] , not an error."""
    fake_yf.state["search"] = []
    assert market_data.search_tickers("zzzz") == []


def test_search_skips_hits_without_a_symbol(fake_yf):
    """A symbol-less hit can't be navigated to — dropped rather than let
    the dropdown offer a link to /stock/None."""
    fake_yf.state["search"] = [
        {"shortname": "mystery hit with no symbol"},
        {"symbol": "AAPL", "shortname": "Apple Inc."},
    ]
    results = market_data.search_tickers("apple")
    assert [r["symbol"] for r in results] == ["AAPL"]


def test_search_failure_propagates(monkeypatch):
    """Boundary rule: this layer RAISES, the route layer translates into
    HTTP (503 here). Verified with its own exploding fake."""
    class ExplodingSearch:
        def __init__(self, query, max_results=8):
            raise ConnectionError("yahoo down")

    class ExplodingYf:
        Search = ExplodingSearch

    monkeypatch.setattr(market_data, "yf", ExplodingYf)
    with pytest.raises(ConnectionError):
        market_data.search_tickers("apple")


def test_search_uses_slim_payload_flags(fake_yf):
    """yfinance is asked for quotes only: no news, lists, CBs, nav links,
    or research cards."""
    fake_yf.state["search"] = [{"symbol": "AAPL", "shortname": "Apple Inc."}]
    market_data.search_tickers("apple")
    assert fake_yf.state["search_kwargs"] == [{
        "news_count": 0,
        "lists_count": 0,
        "include_cb": False,
        "include_nav_links": False,
        "include_research": False,
    }]


def test_search_cache_normalizes_query_case_and_whitespace(fake_yf):
    """Same query with different casing/whitespace reuses the cached hits."""
    fake_yf.state["search"] = [
        {"symbol": "AAPL", "shortname": "Apple Inc.",
         "exchDisp": "NASDAQ", "typeDisp": "Equity"},
    ]
    first = market_data.search_tickers("Apple")
    second = market_data.search_tickers("  apple  ")
    assert first == second
    search_calls = [c for c in fake_yf.calls if c[0] == "search"]
    assert search_calls == [("search", "Apple", 8)]


def test_search_cache_separates_different_limits(fake_yf):
    """A cached limit=8 answer must not satisfy a limit=5 request."""
    fake_yf.state["search"] = [{"symbol": "AAPL", "shortname": "Apple Inc."}]
    market_data.search_tickers("apple", limit=8)
    market_data.search_tickers("apple", limit=5)
    search_calls = [c for c in fake_yf.calls if c[0] == "search"]
    assert search_calls == [
        ("search", "apple", 8),
        ("search", "apple", 5),
    ]


def test_search_cache_expires_after_ttl(fake_yf):
    """An entry older than _SEARCH_TTL_SECONDS refetches from Yahoo."""
    fake_yf.state["search"] = [{"symbol": "AAPL", "shortname": "Apple Inc."}]
    market_data.search_tickers("apple")
    key = ("apple", 8)
    market_data._search_cache[key]["fetched_at"] -= (
        market_data._SEARCH_TTL_SECONDS + 1)
    market_data.search_tickers("apple")
    search_calls = [c for c in fake_yf.calls if c[0] == "search"]
    assert len(search_calls) == 2


def test_search_cache_evicts_oldest_when_full(fake_yf, monkeypatch):
    """The cache stays bounded: inserting a fourth entry evicts the first."""
    monkeypatch.setattr(market_data, "_SEARCH_CACHE_MAX_ENTRIES", 3)
    fake_yf.state["search"] = [{"symbol": "AAPL", "shortname": "Apple Inc."}]
    for query in ("q1", "q2", "q3", "q4"):
        market_data.search_tickers(query)
    assert len(market_data._search_cache) == 3
    assert ("q1", 8) not in market_data._search_cache
    assert all((q, 8) in market_data._search_cache for q in ("q2", "q3", "q4"))


def test_search_cache_returns_independent_dicts(fake_yf):
    """Cached hits are shallow-copied so callers cannot mutate the cache."""
    fake_yf.state["search"] = [{"symbol": "AAPL", "shortname": "Apple Inc."}]
    first = market_data.search_tickers("apple")
    first[0]["symbol"] = "MUTATED"
    second = market_data.search_tickers("apple")
    assert second[0]["symbol"] == "AAPL"


def test_search_empty_result_is_cached(fake_yf):
    """[] is a valid Yahoo answer and is cached like any other success."""
    fake_yf.state["search"] = []
    assert market_data.search_tickers("zzzz") == []
    assert market_data.search_tickers("zzzz") == []
    search_calls = [c for c in fake_yf.calls if c[0] == "search"]
    assert len(search_calls) == 1


def test_search_failure_is_not_cached_and_retries(monkeypatch):
    """A failed search raises, is not cached, and the next call retries."""
    attempts = []

    class FlakySearch:
        def __init__(self, query, max_results=8, **kwargs):
            attempts.append(query)
            if len(attempts) == 1:
                raise ConnectionError("yahoo down")
            self.quotes = [{"symbol": "AAPL", "shortname": "Apple Inc."}]

    class FlakyYf:
        Search = FlakySearch

    monkeypatch.setattr(market_data, "yf", FlakyYf)
    with pytest.raises(ConnectionError):
        market_data.search_tickers("apple")
    results = market_data.search_tickers("apple")
    assert [r["symbol"] for r in results] == ["AAPL"]
    assert attempts == ["apple", "apple"]


def test_concurrent_searches_share_one_yahoo_call(monkeypatch):
    """Two simultaneous uncached searches for one key share one fetch."""
    entered = threading.Event()
    release = threading.Event()
    joined = threading.Event()
    calls = []
    calls_lock = threading.Lock()

    class BlockingSearch:
        def __init__(self, query, max_results=8, **kwargs):
            with calls_lock:
                calls.append(query)
            entered.set()
            if not release.wait(timeout=5):
                raise RuntimeError("test did not release search")
            self.quotes = [{"symbol": "AAPL", "shortname": "Apple Inc."}]

    class BlockingYf:
        Search = BlockingSearch

    base_future = market_data.Future

    class SignallingFuture(base_future):
        def result(self, timeout=None):
            joined.set()
            return super().result(timeout=timeout)

    monkeypatch.setattr(market_data, "yf", BlockingYf)
    monkeypatch.setattr(market_data, "Future", SignallingFuture)

    results = []
    errors = []

    def worker():
        try:
            results.append(market_data.search_tickers("aapl"))
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    owner = threading.Thread(target=worker, daemon=True)
    owner.start()
    assert entered.wait(timeout=2)

    waiter = threading.Thread(target=worker, daemon=True)
    waiter.start()
    assert joined.wait(timeout=2)

    release.set()
    owner.join(timeout=5)
    waiter.join(timeout=5)

    assert not owner.is_alive() and not waiter.is_alive()
    assert errors == []
    assert calls == ["aapl"]
    assert len(results) == 2
    assert results[0] == results[1]
    assert results[0] is not results[1]


# ── WS listing resolution ─────────────────────────────────────────────

def test_normalize_listing_name_handles_case_hyphen_ampersand_punctuation():
    assert market_data.normalize_listing_name(
        "Avantis CIBC All-equity Asset Allocation ETF") == \
        "avantis cibc all equity asset allocation etf"
    assert market_data.normalize_listing_name(
        "All-Equity & Income, Ltd.") == "all equity and income ltd"
    assert market_data.normalize_listing_name("  Équité  ") == "equite"
    assert market_data.normalize_listing_name(
        "Fidelity Advantage Bitcoin ETFTM") == \
        "fidelity advantage bitcoin etf"
    assert market_data.normalize_listing_name(None) == ""
    assert market_data.normalize_listing_name(123) == ""


WS_CAGE_HITS = [
    {"symbol": "CAGE", "shortname": "Calamos Autocallable Growth ETF",
     "longname": None},
    {"symbol": "CAGE.TO", "shortname": "AVANTIS CIBC ALL EQTY ASSET ALL",
     "longname": "Avantis CIBC All-Equity Asset Allocation ETF"},
    {"symbol": "CAGEX", "shortname": "Calamos Global Equity Fund-Clas",
     "longname": "Calamos Global Equity A"},
    {"symbol": "CAGE.NE", "shortname": "AVANTIS CIBC ALL-EQUITY ASSET A",
     "longname": None},
]


def test_select_ws_listing_resolves_sample_to_cage_to():
    assert market_data.select_ws_listing(
        "CAGE", "Avantis CIBC All-equity Asset Allocation ETF",
        WS_CAGE_HITS) == "CAGE.TO"


def test_select_ws_listing_rejects_wrong_listing_only():
    with pytest.raises(ValueError):
        market_data.select_ws_listing(
            "CAGE", "Avantis CIBC All-equity Asset Allocation ETF",
            [WS_CAGE_HITS[0]])


def test_select_ws_listing_rejects_ambiguous_exact_matches():
    candidates = [
        {"symbol": "CAGE", "longname":
         "Avantis CIBC All-Equity Asset Allocation ETF", "shortname": None},
        {"symbol": "CAGE.NE", "longname":
         "Avantis CIBC All-Equity Asset Allocation ETF", "shortname": None},
    ]
    with pytest.raises(ValueError) as exc:
        market_data.select_ws_listing(
            "CAGE", "Avantis CIBC All-equity Asset Allocation ETF",
            candidates)
    assert "CAGE" in str(exc.value)
    assert "CAGE.NE" in str(exc.value)


def test_select_ws_listing_symbol_predicate():
    hit = {"symbol": "CAGEX",
           "longname": "Avantis CIBC All-Equity Asset Allocation ETF"}
    with pytest.raises(ValueError):
        market_data.select_ws_listing(
            "CAGE", "Avantis CIBC All-Equity Asset Allocation ETF", [hit])

    # An already-suffixed source requires an exact symbol, never its base.
    with pytest.raises(ValueError):
        market_data.select_ws_listing(
            "CAGE.TO", "Avantis CIBC All-Equity Asset Allocation ETF",
            [WS_CAGE_HITS[0]])


def test_select_ws_listing_returns_uppercase_candidate_symbol():
    hit = {"symbol": "cage.to",
           "longname": "Avantis CIBC All-Equity Asset Allocation ETF"}
    assert market_data.select_ws_listing(
        "CAGE", "Avantis CIBC All-equity Asset Allocation ETF",
        [hit]) == "CAGE.TO"


def test_select_ws_listing_counts_same_symbol_once():
    hit = {"symbol": "CAGE.TO",
           "shortname": "Avantis CIBC All-Equity Asset Allocation ETF",
           "longname": "Avantis CIBC All-Equity Asset Allocation ETF"}
    assert market_data.select_ws_listing(
        "CAGE", "Avantis CIBC All-equity Asset Allocation ETF",
        [hit]) == "CAGE.TO"


@pytest.mark.parametrize("fund", ["---", " ", None])
def test_select_ws_listing_rejects_empty_normalized_fund(fund):
    with pytest.raises(ValueError):
        market_data.select_ws_listing("CAGE", fund, WS_CAGE_HITS)


def test_select_ws_listing_skips_symbol_less_hits():
    hits = [
        {"longname": "Avantis CIBC All-Equity Asset Allocation ETF"},
        {"symbol": 123, "longname":
         "Avantis CIBC All-Equity Asset Allocation ETF"},
    ]
    with pytest.raises(ValueError):
        market_data.select_ws_listing(
            "CAGE", "Avantis CIBC All-equity Asset Allocation ETF", hits)


def test_resolve_ws_ticker_queries_ticker_with_limit_ten(fake_yf):
    fake_yf.state["search"] = WS_CAGE_HITS
    assert market_data.resolve_ws_ticker(
        " cage ", "Avantis CIBC All-equity Asset Allocation ETF") == "CAGE.TO"
    assert ("search", "CAGE", 10) in fake_yf.calls


WS_FBTC_HITS = [
    {"symbol": "FBTC", "shortname": "Fidelity Wise Origin Bitcoin Fu",
     "longname": "Fidelity Wise Origin Bitcoin Trust"},
    {"symbol": "FBTC.TO", "shortname": "FIDELITY ADVANTAGE BITCOIN ETF",
     "longname": "Fidelity Advantage Bitcoin ETFTM"},
    {"symbol": "FBTC-U.TO", "shortname": "FIDELITY ADVANTAGE BITCOIN ETF ",
     "longname": "Fidelity Advantage Bitcoin ETFTM"},
    {"symbol": "FBTCX", "shortname": "Fidelity Advisor Biotechnology",
     "longname": "Fidelity Advisor Biotechnology C"},
]

WS_CGL_C_HITS = [
    {"symbol": "CGL.TO", "shortname": "ISHARES GOLD BULLION ETF HDG",
     "longname": "iShares Gold Bullion ETF (CAD-Hedged)"},
    {"symbol": "CGLCF", "shortname": "Cassiar Gold Corp.",
     "longname": "Cassiar Gold Corp."},
    {"symbol": "CGL-C.TO", "shortname": "ISHARES GOLD BULLION ETF NON HD",
     "longname": "iShares Gold Bullion ETF (Non-Hedged)"},
    {"symbol": "CGL-C.NE", "shortname": "ISHARES GOLD BULLION ETF",
     "longname": None},
]


def test_select_ws_listing_fbtc_matches_tsx_not_us_listing():
    assert market_data.select_ws_listing(
        "FBTC",
        ("Fidelity Advantage Bitcoin ETF", "Series L"),
        WS_FBTC_HITS,
    ) == "FBTC.TO"
    longname_only = {
        "symbol": "FBTC.TO",
        "shortname": None,
        "longname": "Fidelity Advantage Bitcoin ETFTM",
    }
    assert market_data.select_ws_listing(
        "FBTC", ("Fidelity Advantage Bitcoin ETF", "Series L"),
        [longname_only]) == "FBTC.TO"


def test_select_ws_listing_dotted_ticker_prefers_tsx_listing():
    assert market_data.select_ws_listing(
        "CGL.C",
        ("BlackRock Asset Management Canada Limited",
         "iShares Gold Bullion ETF"),
        WS_CGL_C_HITS,
    ) == "CGL-C.TO"


def test_select_ws_listing_dotted_ticker_rejects_other_class():
    with pytest.raises(ValueError):
        market_data.select_ws_listing(
            "CGL.C",
            ("BlackRock Asset Management Canada Limited",
             "iShares Gold Bullion ETF"),
            [WS_CGL_C_HITS[0]],
        )


def test_select_ws_listing_exact_plus_tsx_is_ambiguous():
    hits = [
        {"symbol": "SHOP", "longname": "Shopify Inc."},
        {"symbol": "SHOP.TO", "longname": "Shopify Inc."},
    ]
    with pytest.raises(ValueError) as exc:
        market_data.select_ws_listing(
            "SHOP", ("Shopify Inc.",), hits)
    assert "SHOP" in str(exc.value)
    assert "SHOP.TO" in str(exc.value)


def test_select_ws_listing_multiple_tsx_matches_is_ambiguous():
    hits = [
        {"symbol": "TEST-A.TO", "longname": "Test Fund"},
        {"symbol": "TEST.A.TO", "longname": "Test Fund"},
    ]
    with pytest.raises(ValueError):
        market_data.select_ws_listing("TEST.A", ("Test Fund",), hits)


def test_resolve_ws_ticker_rejects_empty_description_without_search(fake_yf):
    with pytest.raises(ValueError):
        market_data.resolve_ws_ticker("CAGE", ("---", ""))
    assert not any(call[0] == "search" for call in fake_yf.calls)


def test_resolve_ws_ticker_dotted_falls_back_to_hyphen_search(fake_yf):
    fake_yf.state["search_by_query"] = {
        "CGL.C": [],
        "CGL-C": WS_CGL_C_HITS,
    }
    assert market_data.resolve_ws_ticker(
        "CGL.C",
        ("BlackRock Asset Management Canada Limited",
         "iShares Gold Bullion ETF"),
    ) == "CGL-C.TO"
    assert ("search", "CGL.C", 10) in fake_yf.calls
    assert ("search", "CGL-C", 10) in fake_yf.calls


@pytest.mark.parametrize("source", ["", "   ", None, 0, b"CAGE"])
def test_resolve_ws_ticker_rejects_empty_source_without_search(fake_yf, source):
    with pytest.raises(ValueError):
        market_data.resolve_ws_ticker(source, "Fund")
    assert not any(call[0] == "search" for call in fake_yf.calls)


def test_resolve_ws_ticker_propagates_search_failure(monkeypatch):
    class ExplodingSearch:
        def __init__(self, query, max_results=8):
            raise ConnectionError("yahoo down")

    class ExplodingYf:
        Search = ExplodingSearch

    monkeypatch.setattr(market_data, "yf", ExplodingYf)
    with pytest.raises(ConnectionError):
        market_data.resolve_ws_ticker("CAGE", "Fund")
