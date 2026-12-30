# tests/test_known_tickers_db.py
# Unit tests for db.get_known_tickers — the user's distinct tickers from
# the watchlist and portfolio transactions, enriched with cached metadata.

import sqlite3
import time

import db
from conftest import seed_user


def _add_tx(ticker, portfolio_id, transaction_type="BUY"):
    db.add_transaction(
        ticker, "2026-01-02", 10.0, 1.0, "USD", transaction_type, 1.0,
        portfolio_id=portfolio_id,
    )


def test_empty_user_returns_empty_list(fresh_db):
    user_id = seed_user("empty")
    assert db.get_known_tickers(user_id) == []


def test_unknown_user_returns_empty_list(fresh_db):
    assert db.get_known_tickers(99999) == []


def test_deduplicates_and_sorts_across_watchlist_and_portfolios(fresh_db):
    user_id = seed_user("owner")
    main_id = db.get_portfolios(user_id)[0]["id"]
    second_id = db.create_portfolio("Second", user_id)

    db.add_symbol("MSFT", user_id)
    db.add_symbol("AAPL", user_id)
    _add_tx("AAPL", main_id)
    _add_tx("TSLA", main_id)
    _add_tx("MSFT", second_id)
    _add_tx("TSLA", second_id, "SELL")

    tickers = db.get_known_tickers(user_id)
    assert [t["symbol"] for t in tickers] == ["AAPL", "MSFT", "TSLA"]
    for item in tickers:
        assert set(item) == {"symbol", "name", "exchange", "type"}
        assert item["exchange"] is None


def test_fresh_metadata_populates_name_and_friendly_type(fresh_db):
    user_id = seed_user("owner")
    db.add_symbol("AAPL", user_id)
    db.add_symbol("SPY", user_id)
    db.add_symbol("QQQ", user_id)
    db.add_symbol("WEIRD", user_id)

    db.set_market_metadata("name", "AAPL", "Apple Inc.")
    db.set_market_metadata("profile", "AAPL", {"quote_type": "EQUITY"})
    db.set_market_metadata("name", "SPY", "SPDR S&P 500 ETF")
    db.set_market_metadata("profile", "SPY", {"quote_type": "ETF"})
    db.set_market_metadata("name", "QQQ", "Invesco QQQ")
    db.set_market_metadata("profile", "QQQ", {"quote_type": "adj custom"})
    db.set_market_metadata("name", "WEIRD", " Weird Corp ")
    db.set_market_metadata(
        "profile", "WEIRD", {"quote_type": "MUTUALFUND"})

    by_symbol = {t["symbol"]: t for t in db.get_known_tickers(user_id)}
    assert by_symbol["AAPL"] == {
        "symbol": "AAPL", "name": "Apple Inc.", "exchange": None,
        "type": "Equity",
    }
    assert by_symbol["SPY"]["name"] == "SPDR S&P 500 ETF"
    assert by_symbol["SPY"]["type"] == "ETF"
    assert by_symbol["QQQ"]["type"] == "adj custom"
    assert by_symbol["WEIRD"]["name"] == "Weird Corp"
    assert by_symbol["WEIRD"]["type"] == "Mutual Fund"


def test_base_profile_kind_is_also_recognized(fresh_db):
    """market_data persists profiles under 'base_profile'; support both."""
    user_id = seed_user("owner")
    db.add_symbol("NVDA", user_id)
    db.set_market_metadata("name", "NVDA", "NVIDIA Corporation")
    db.set_market_metadata(
        "base_profile", "NVDA", {"quote_type": "EQUITY"})

    tickers = db.get_known_tickers(user_id)
    assert len(tickers) == 1
    assert tickers[0]["name"] == "NVIDIA Corporation"
    assert tickers[0]["type"] == "Equity"


def test_expired_and_corrupt_metadata_falls_back_to_none(fresh_db):
    user_id = seed_user("owner")
    db.add_symbol("OLD", user_id)
    db.add_symbol("BADJSON", user_id)
    db.add_symbol("NONSTRING", user_id)
    db.add_symbol("NONDICT", user_id)

    db.set_market_metadata("name", "OLD", "Old Corp")
    db.set_market_metadata("profile", "OLD", {"quote_type": "EQUITY"})
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute(
            "UPDATE market_metadata SET updated_at = ?"
            " WHERE symbol = 'OLD'",
            (time.time() - 1000,),
        )

    db.set_market_metadata("name", "BADJSON", "X")
    db.set_market_metadata("profile", "BADJSON", {"quote_type": "EQUITY"})
    db.set_market_metadata("name", "NONSTRING", "X")
    db.set_market_metadata("profile", "NONSTRING", {"quote_type": "EQUITY"})
    db.set_market_metadata("name", "NONDICT", "X")
    db.set_market_metadata("profile", "NONDICT", {"quote_type": "EQUITY"})
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute(
            "UPDATE market_metadata SET value_json = '{not json'"
            " WHERE symbol = 'BADJSON'")
        conn.execute(
            "UPDATE market_metadata SET value_json = '123'"
            " WHERE symbol = 'NONSTRING'")
        conn.execute(
            "UPDATE market_metadata SET value_json = '[1, 2]'"
            " WHERE symbol = 'NONDICT'")

    # A custom age limit also expires OLD without touching its row.
    tickers = {
        t["symbol"]: t
        for t in db.get_known_tickers(
            user_id, metadata_max_age_seconds=10)
    }
    for symbol in ("OLD", "BADJSON", "NONSTRING", "NONDICT"):
        assert tickers[symbol]["name"] is None, symbol
        assert tickers[symbol]["type"] is None, symbol

    # Default age limit: MANY malformed JSON values still never raise.
    tickers = {t["symbol"]: t for t in db.get_known_tickers(user_id)}
    for symbol in ("BADJSON", "NONSTRING", "NONDICT"):
        assert tickers[symbol]["name"] is None, symbol
        assert tickers[symbol]["type"] is None, symbol
    assert tickers["OLD"]["name"] == "Old Corp"
    assert tickers["OLD"]["type"] == "Equity"


def test_limit_caps_sorted_results_and_invalid_inputs_return_empty(fresh_db):
    user_id = seed_user("owner")
    for symbol in ("MSFT", "AAPL", "TSLA", "NVDA"):
        db.add_symbol(symbol, user_id)

    assert [t["symbol"] for t in db.get_known_tickers(user_id, limit=2)] == [
        "AAPL", "MSFT"]
    assert db.get_known_tickers(user_id, limit=0) == []
    assert db.get_known_tickers(user_id, limit=-5) == []
    assert db.get_known_tickers(None) == []
    assert db.get_known_tickers(None, limit=2) == []


def test_multi_user_isolation(fresh_db):
    alice = seed_user("alice")
    bob = seed_user("bob")
    alice_main = db.get_portfolios(alice)[0]["id"]
    bob_main = db.get_portfolios(bob)[0]["id"]

    db.add_symbol("AAPL", alice)
    _add_tx("MSFT", alice_main)
    db.add_symbol("NVDA", bob)
    _add_tx("TSLA", bob_main)
    _add_tx("AMZN", bob_main)

    assert [t["symbol"] for t in db.get_known_tickers(alice)] == [
        "AAPL", "MSFT"]
    assert [t["symbol"] for t in db.get_known_tickers(bob)] == [
        "AMZN", "NVDA", "TSLA"]
