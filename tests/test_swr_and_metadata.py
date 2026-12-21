# tests/test_swr_and_metadata.py — SWR (#134), SQLite market metadata
# persistence, stale scope, and the cache warmer.

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pandas as pd
import pytest

import db
import market_data
import perf


def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


@pytest.fixture
def fake_yf(monkeypatch):
    calls = []
    state = {
        "fast_info": {"lastPrice": 150.0, "previousClose": 145.0,
                      "currency": "USD"},
        "info": {"shortName": "Apple Inc", "longName": None,
                 "sector": "Technology", "country": "United States",
                 "quoteType": "EQUITY", "marketCap": 1000.0},
        "history": pd.DataFrame(
            {"Close": [100.0, 110.0]},
            index=pd.to_datetime(["2026-08-27", "2026-08-28"])),
        "fail_quote": False,
        "fail_history": False,
        "funds": None,
        "funds_calls": 0,
        "gate": None,          # threading.Event held by gated fetches
        "gate_enabled": False,
        "entered": [],
    }

    class FakeTicker:
        def __init__(self, symbol):
            self.symbol = symbol
            calls.append(symbol)

        @property
        def fast_info(self):
            if state["gate_enabled"] and state["gate"] is not None:
                state["entered"].append(self.symbol)
                if not state["gate"].wait(10):
                    raise RuntimeError("gate never opened")
            if state["fail_quote"]:
                raise RuntimeError("Yahoo is down")
            return dict(state["fast_info"])

        @property
        def info(self):
            return state["info"]

        @property
        def funds_data(self):
            state["funds_calls"] += 1
            return state["funds"]

        def history(self, period=None, interval="1d", start=None, end=None,
                    auto_adjust=None):
            calls.append((self.symbol, period, interval))
            if state["gate_enabled"] and state["gate"] is not None:
                state["entered"].append(self.symbol)
                if not state["gate"].wait(10):
                    raise RuntimeError("gate never opened")
            if state["fail_history"]:
                raise ValueError("history failed")
            return state["history"]

    monkeypatch.setattr(market_data, "yf",
                        SimpleNamespace(Ticker=FakeTicker))
    return SimpleNamespace(calls=calls, state=state)


def backdate_quote(symbol, age):
    market_data._cache[symbol]["fetched_at"] = time.time() - age


def backdate_history(symbol, period, age):
    market_data._history_cache[(symbol, period)]["fetched_at"] = (
        time.time() - age)


def perf_count(name, cache, period=None):
    for row in perf.snapshot()["metrics"]:
        tags = row["tags"]
        if row["name"] == name and tags.get("cache") == cache and (
                period is None or tags.get("period") == period):
            return row["count"]
    return 0


# ── Hard TTLs exceed soft TTLs ─────────────────────────────────────────

def test_hard_ttls_exceed_soft_ttls():
    assert market_data.QUOTE_HARD_TTL_SECONDS > market_data.TTL_SECONDS
    for period, hard in market_data._HISTORY_HARD_TTL.items():
        tf = market_data.PERIOD_MAP[period]
        soft = (market_data._HISTORY_TTL_LIVE if tf["live"]
                else market_data._HISTORY_TTL_SETTLED)
        assert hard > soft, period


# ── db.market_metadata helpers ─────────────────────────────────────────

def test_metadata_helpers_roundtrip_and_expiry(fresh_db):
    assert db.get_market_metadata("name", "AAPL", 3600) is None
    assert db.set_market_metadata("name", "AAPL", "Apple Inc") is True
    assert db.get_market_metadata("name", "AAPL", 3600) == "Apple Inc"
    # dict values round-trip too
    assert db.set_market_metadata("base_profile", "AAPL",
                                  {"sector": "Technology"}) is True
    assert db.get_market_metadata(
        "base_profile", "AAPL", 3600) == {"sector": "Technology"}
    # Expired: age beyond max_age -> None
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute(
            "UPDATE market_metadata SET updated_at = ?"
            " WHERE kind = 'name'",
            (time.time() - 4000,))
    assert db.get_market_metadata("name", "AAPL", 3600) is None
    # clear removes everything
    assert db.clear_market_metadata() is True
    assert db.get_market_metadata(
        "base_profile", "AAPL", 3600) is None


def test_metadata_helpers_never_raise_on_db_errors(fresh_db, monkeypatch):
    def exploding(*args, **kwargs):
        raise RuntimeError("db exploded")

    monkeypatch.setattr(db, "_connection", exploding)
    assert db.get_market_metadata("name", "AAPL", 3600) is None
    assert db.set_market_metadata("name", "AAPL", "Apple Inc") is False
    assert db.clear_market_metadata() is False


def test_metadata_helpers_survive_bad_json(fresh_db):
    db.set_market_metadata("name", "AAPL", "Apple Inc")
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute(
            "UPDATE market_metadata SET value_json = '{not json'"
            " WHERE kind = 'name'")
    assert db.get_market_metadata("name", "AAPL", 3600) is None


# ── SQLite persistence across memory clears ────────────────────────────

def test_name_persists_in_sqlite_across_memory_clear(fake_yf):
    assert market_data.get_name("AAPL") == "Apple Inc"
    assert fake_yf.calls == ["AAPL"]
    market_data.clear_market_caches()  # memory only, disk row survives
    fake_yf.state["info"] = {"shortName": "Changed Inc"}
    assert market_data.get_name("AAPL") == "Apple Inc"
    assert fake_yf.calls == ["AAPL"]  # no second Yahoo fetch


def test_name_disk_row_expires_after_seven_days(fake_yf):
    market_data.get_name("AAPL")
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute(
            "UPDATE market_metadata SET updated_at = ? WHERE kind = 'name'",
            (time.time() - market_data.METADATA_DISK_TTL_SECONDS - 10,))
    market_data.clear_market_caches()
    fake_yf.state["info"] = {"shortName": "Changed Inc"}
    assert market_data.get_name("AAPL") == "Changed Inc"


def test_base_profile_persists_across_memory_clear(fake_yf):
    profile = market_data.get_profile("AAPL")
    assert profile["sector"] == "Technology"
    calls_after_first = list(fake_yf.calls)
    market_data.clear_market_caches()
    fake_yf.state["info"] = {"sector": "Finance", "country": "Canada",
                             "quoteType": "EQUITY", "marketCap": 5.0}
    profile2 = market_data.get_profile("AAPL")
    assert profile2["sector"] == "Technology"  # from disk, not new fake data
    assert fake_yf.calls == calls_after_first


def test_fund_mix_persists_across_memory_clear(fake_yf):
    fake_yf.state["info"] = {"sector": None, "country": None,
                             "quoteType": "ETF", "marketCap": None}
    fake_yf.state["funds"] = SimpleNamespace(
        fund_overview={"categoryName": "Blend"},
        asset_classes={"stockPosition": 0.6, "bondPosition": 0.4},
        sector_weightings={"technology": 0.5, "energy": 0.5},
    )
    profile = market_data.get_profile("VEQT")
    assert profile["asset_mix"] == {"Stocks": 0.6, "Bonds": 0.4}
    assert fake_yf.state["funds_calls"] == 1
    market_data.clear_market_caches()
    fake_yf.state["funds"] = SimpleNamespace(
        fund_overview={"categoryName": "Blend"},
        asset_classes={"stockPosition": 1.0},
        sector_weightings={},
    )
    profile2 = market_data.get_profile("VEQT")
    assert profile2["asset_mix"] == {"Stocks": 0.6, "Bonds": 0.4}
    assert fake_yf.state["funds_calls"] == 1  # served from disk


def test_sqlite_failures_fall_back_without_breaking_requests(
        fake_yf, monkeypatch):
    def raising_set(*args, **kwargs):
        raise RuntimeError("disk full")

    def raising_get(*args, **kwargs):
        raise RuntimeError("disk locked")

    monkeypatch.setattr(db, "set_market_metadata", raising_set)
    monkeypatch.setattr(db, "get_market_metadata", raising_get)
    assert market_data.get_name("AAPL") == "Apple Inc"
    assert market_data.get_profile("MSFT")["sector"] == "Technology"


# ── SWR: quote boundaries ──────────────────────────────────────────────

def test_quote_fresh_hit_within_soft_ttl(fake_yf):
    market_data.get_quote("AAPL")
    backdate_quote("AAPL", market_data.TTL_SECONDS - 1)
    fake_yf.state["fast_info"] = {"lastPrice": 999.0,
                                  "previousClose": 145.0, "currency": "USD"}
    assert market_data.get_quote("AAPL")["price"] == 150.0
    assert fake_yf.calls == ["AAPL"]


def test_quote_soft_expired_serves_stale_and_refreshes_in_background(fake_yf):
    market_data.get_quote("AAPL")
    backdate_quote("AAPL", market_data.TTL_SECONDS + 10)
    fake_yf.state["fast_info"] = {"lastPrice": 160.0,
                                  "previousClose": 145.0, "currency": "USD"}
    stale = market_data.get_quote("AAPL")
    assert stale["price"] == 150.0  # stale served immediately
    assert perf_count("market.get_quote", "stale") == 1
    assert wait_until(
        lambda: market_data._cache.get("AAPL", {}).get("data", {}).get(
            "price") == 160.0)
    assert market_data.get_quote("AAPL")["price"] == 160.0


def test_quote_hard_expired_refetches_synchronously(fake_yf):
    market_data.get_quote("AAPL")
    backdate_quote("AAPL", market_data.QUOTE_HARD_TTL_SECONDS + 1)
    fake_yf.state["fast_info"] = {"lastPrice": 170.0,
                                  "previousClose": 145.0, "currency": "USD"}
    quote = market_data.get_quote("AAPL")
    assert quote["price"] == 170.0  # new value, fetched synchronously
    assert fake_yf.calls == ["AAPL", "AAPL"]
    assert perf_count("market.get_quote", "miss") == 2


def test_quote_single_flight_background_refresh(fake_yf):
    market_data.get_quote("AAPL")
    backdate_quote("AAPL", market_data.TTL_SECONDS + 10)
    gate = threading.Event()
    fake_yf.state["gate"] = gate
    fake_yf.state["gate_enabled"] = True
    fake_yf.state["fast_info"] = {"lastPrice": 160.0,
                                  "previousClose": 145.0, "currency": "USD"}
    results = []
    threads = [threading.Thread(
        target=lambda: results.append(market_data.get_quote("AAPL")))
        for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert not any(t.is_alive() for t in threads)
    assert all(r["price"] == 150.0 for r in results)  # all served stale
    assert wait_until(lambda: len(fake_yf.state["entered"]) >= 1)
    # exactly ONE background fetch beyond the initial populate
    assert fake_yf.calls.count("AAPL") == 2
    gate.set()
    assert wait_until(
        lambda: market_data._cache["AAPL"]["data"]["price"] == 160.0)


def test_quote_failed_background_refresh_leaves_stale_and_retryable(fake_yf):
    market_data.get_quote("AAPL")
    backdate_quote("AAPL", market_data.TTL_SECONDS + 10)
    fake_yf.state["fail_quote"] = True
    assert market_data.get_quote("AAPL")["price"] == 150.0
    # background fetch ran and failed; stale entry untouched, nothing cached
    assert wait_until(lambda: "AAPL" not in market_data._inflight_quotes
                      and fake_yf.calls.count("AAPL") == 2)
    assert market_data._cache["AAPL"]["data"]["price"] == 150.0
    # retryable: next stale serve triggers a fresh background attempt
    fake_yf.state["fail_quote"] = False
    fake_yf.state["fast_info"] = {"lastPrice": 180.0,
                                  "previousClose": 145.0, "currency": "USD"}
    assert market_data.get_quote("AAPL")["price"] == 150.0
    assert wait_until(
        lambda: market_data._cache["AAPL"]["data"]["price"] == 180.0)


def test_failed_sync_quote_fetch_is_never_cached(fake_yf):
    fake_yf.state["fail_quote"] = True
    with pytest.raises(RuntimeError):
        market_data.get_quote("MSFT")
    assert "MSFT" not in market_data._cache


def test_clear_market_caches_blocks_late_background_refresh(fake_yf):
    market_data.get_quote("AAPL")
    backdate_quote("AAPL", market_data.TTL_SECONDS + 10)
    gate = threading.Event()
    fake_yf.state["gate"] = gate
    fake_yf.state["gate_enabled"] = True
    fake_yf.state["fast_info"] = {"lastPrice": 160.0,
                                  "previousClose": 145.0, "currency": "USD"}
    market_data.get_quote("AAPL")  # triggers gated background refresh
    assert wait_until(lambda: len(fake_yf.state["entered"]) >= 1)
    future = market_data._inflight_quotes.get("AAPL")
    market_data.clear_market_caches()  # epoch bump while refresh in flight
    gate.set()
    if future is not None:
        future.result(timeout=5)
    assert wait_until(lambda: "AAPL" not in market_data._inflight_quotes)
    assert "AAPL" not in market_data._cache  # never repopulated


# ── SWR: history boundaries ────────────────────────────────────────────

@pytest.mark.parametrize("period,soft", [
    ("1D", market_data._HISTORY_TTL_LIVE),
    ("3M", market_data._HISTORY_TTL_SETTLED),
])
def test_history_boundaries(fake_yf, period, soft):
    hard = market_data._HISTORY_HARD_TTL[period]
    first = market_data.get_history("AAPL", period)
    # fresh
    backdate_history("AAPL", period, soft - 1)
    assert market_data.get_history("AAPL", period) == first
    hist_calls = [c for c in fake_yf.calls if isinstance(c, tuple)]
    assert len(hist_calls) == 1
    # soft-expired: stale served, background refresh brings new bars
    backdate_history("AAPL", period, soft + 10)
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [200.0, 210.0]},
        index=pd.to_datetime(["2026-08-27", "2026-08-28"]))
    stale = market_data.get_history("AAPL", period)
    assert stale == first
    assert perf_count("market.get_history", "stale", period) == 1
    assert wait_until(
        lambda: market_data._history_cache[("AAPL", period)]["data"]
        != first)
    # hard-expired: synchronous refetch
    backdate_history("AAPL", period, hard + 10)
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [300.0, 310.0]},
        index=pd.to_datetime(["2026-08-27", "2026-08-28"]))
    fresh = market_data.get_history("AAPL", period)
    assert set(fresh.values()) == {300.0, 310.0}


def test_history_failed_background_refresh_keeps_stale(fake_yf):
    first = market_data.get_history("AAPL", "3M")
    backdate_history("AAPL", "3M", market_data._HISTORY_TTL_SETTLED + 10)
    fake_yf.state["fail_history"] = True
    assert market_data.get_history("AAPL", "3M") == first
    assert wait_until(
        lambda: ("AAPL", "3M") not in market_data._inflight_history)
    assert market_data._history_cache[("AAPL", "3M")]["data"] == first
    # retryable afterwards
    fake_yf.state["fail_history"] = False
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [200.0, 210.0]},
        index=pd.to_datetime(["2026-08-27", "2026-08-28"]))
    market_data.get_history("AAPL", "3M")
    assert wait_until(lambda: market_data._history_cache[("AAPL", "3M")]
                      ["data"] != first)


def test_empty_history_is_never_served_stale(fake_yf):
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": pd.Series(dtype=float)}, index=pd.to_datetime([]))
    assert market_data.get_history("AAPL", "3M") == {}
    # age past the empty TTL but well inside settled/hard TTLs
    backdate_history("AAPL", "3M", 100)
    fake_yf.state["history"] = pd.DataFrame(
        {"Close": [100.0, 110.0]},
        index=pd.to_datetime(["2026-08-27", "2026-08-28"]))
    result = market_data.get_history("AAPL", "3M")
    assert result == {"2026-08-27": 100.0, "2026-08-28": 110.0}  # sync refetch
    assert perf_count("market.get_history", "stale", "3M") == 0


def test_clear_history_cache_blocks_late_history_refresh(fake_yf):
    market_data.get_history("AAPL", "3M")
    backdate_history("AAPL", "3M", market_data._HISTORY_TTL_SETTLED + 10)
    gate = threading.Event()
    fake_yf.state["gate"] = gate
    fake_yf.state["gate_enabled"] = True
    market_data.get_history("AAPL", "3M")
    assert wait_until(lambda: len(fake_yf.state["entered"]) >= 1)
    future = market_data._inflight_history.get(("AAPL", "3M"))
    market_data.clear_history_cache()
    gate.set()
    if future is not None:
        future.result(timeout=5)
    assert ("AAPL", "3M") not in market_data._history_cache


# ── Stale scope ────────────────────────────────────────────────────────

def test_stale_scope_disallows_stale_and_fetches_synchronously(fake_yf):
    market_data.get_quote("AAPL")
    backdate_quote("AAPL", market_data.TTL_SECONDS + 10)
    fake_yf.state["fast_info"] = {"lastPrice": 190.0,
                                  "previousClose": 145.0, "currency": "USD"}
    with market_data.stale_serving_scope(allow_stale=False) as scope:
        quote = market_data.get_quote("AAPL")
        assert quote["price"] == 190.0  # fetched sync, not stale 150
        assert scope["served_stale"] is False
    assert fake_yf.calls.count("AAPL") == 2


def test_stale_scope_marks_served_stale_across_pool_workers(fake_yf):
    market_data.get_quote("AAPL")
    backdate_quote("AAPL", market_data.TTL_SECONDS + 10)
    fake_yf.state["fast_info"] = {"lastPrice": 195.0,
                                  "previousClose": 145.0, "currency": "USD"}
    pool = ThreadPoolExecutor(max_workers=2)
    try:
        with market_data.stale_serving_scope(allow_stale=True) as scope:
            future = market_data.submit_in_context(
                pool, market_data.get_quote, "AAPL")
            quote = future.result(timeout=5)
            assert quote["price"] == 150.0  # stale from the worker
            assert scope["served_stale"] is True
    finally:
        pool.shutdown(wait=True)
    assert wait_until(
        lambda: market_data._cache["AAPL"]["data"]["price"] == 195.0)


def test_stale_scope_resets_contextvar_on_exit(fake_yf):
    assert market_data._stale_scope.get() is None
    with market_data.stale_serving_scope(allow_stale=False) as scope:
        assert market_data._stale_scope.get() is scope
    assert market_data._stale_scope.get() is None


# ── Cache warmer ───────────────────────────────────────────────────────

@pytest.fixture
def warmer_teardown():
    yield
    market_data.stop_cache_warmer()


def test_warmer_disabled_by_default(fake_yf, monkeypatch, warmer_teardown):
    monkeypatch.delenv("PORTFOLIARR_CACHE_WARMER", raising=False)
    thread = market_data.start_cache_warmer(
        lambda: {"quote_symbols": ["AAPL"], "history_symbols": []})
    assert thread is None
    assert market_data._warmer_thread is None
    assert fake_yf.calls == []


def test_warmer_single_guarded_daemon_when_enabled(
        fake_yf, monkeypatch, warmer_teardown):
    monkeypatch.setenv("PORTFOLIARR_CACHE_WARMER", "1")
    targets = {"quote_symbols": ["AAPL"], "history_symbols": ["MSFT"]}
    thread = market_data.start_cache_warmer(lambda: targets)
    assert thread is not None
    assert thread.daemon is True
    # second start returns the same thread — never a second copy
    assert market_data.start_cache_warmer(lambda: targets) is thread
    assert wait_until(lambda: "AAPL" in fake_yf.calls)
    assert wait_until(lambda: any(
        isinstance(c, tuple) and c[0] == "MSFT" for c in fake_yf.calls))
    market_data.stop_cache_warmer()
    assert wait_until(lambda: not thread.is_alive())
    assert market_data._warmer_thread is None


def test_warmer_is_exception_isolated(fake_yf, monkeypatch, warmer_teardown):
    monkeypatch.setenv("PORTFOLIARR_CACHE_WARMER", "1")
    fake_yf.state["fail_quote"] = True

    def exploding_targets():
        raise RuntimeError("targets boom")

    thread = market_data.start_cache_warmer(exploding_targets)
    assert thread is not None and thread.is_alive()
    market_data.stop_cache_warmer()
    assert wait_until(lambda: not thread.is_alive())

    # a failing symbol fetch must not kill the warmer either
    fake_yf.state["fail_quote"] = True
    market_data.clear_market_caches()
    thread2 = market_data.start_cache_warmer(
        lambda: {"quote_symbols": ["BAD"], "history_symbols": []})
    assert thread2 is not None
    assert wait_until(lambda: "BAD" in fake_yf.calls)
    assert thread2.is_alive()
    market_data.stop_cache_warmer()
