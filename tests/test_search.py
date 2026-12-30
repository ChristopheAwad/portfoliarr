# tests/test_search.py
# ====================
# Route tests for GET /api/search — the navbar's suggestion endpoint.
#
# Same machinery as test_routes.py (test client, conftest's fixtures),
# with one new twist: the endpoint's dependency is `search_tickers`,
# which app.py imported from market_data — so per the golden mocking
# rule ("patch where it's USED") we patch app.search_tickers, NOT
# market_data.search_tickers.
#
# WHAT'S WORTH TESTING — the endpoint's own contract:
#   - 400 BEFORE any network work when q is missing or blank
#   - 200 passthrough: the query travels intact, results come back as-is
#   - empty results are a normal 200 (the dropdown shows "No matches")
#   - a dead Yahoo search is 503 ("it's me, not you") — search is an
#     entry point, so its failure degrades the dropdown, never the page

import json
import re

import pytest

import app as app_module
import db
from conftest import CLIENT_USER_ID, seed_user


@pytest.fixture
def fake_search(monkeypatch):
    """Swap app.search_tickers for a controllable fake.

    state["results"]  — what the fake returns (tests set this)
    state["error"]    — when set, the fake raises it (Yahoo outage)
    state["queried"]  — the (query, limit) the route actually passed,
                        proving the request reached the data layer intact
    """
    state = {"results": [], "error": None, "queried": None}

    def fake_search_tickers(query, limit=8):
        if state["error"] is not None:
            raise state["error"]
        state["queried"] = (query, limit)
        return state["results"]

    monkeypatch.setattr(app_module, "search_tickers", fake_search_tickers)
    return state


# ── Input validation ──────────────────────────────────────────────────

def test_missing_query_returns_400_before_any_work(client, fake_search):
    """No ?q= at all → 400, and the fake was never called — validation
    happens BEFORE the (potentially slow) Yahoo round-trip."""
    res = client.get("/api/search")
    assert res.status_code == 400
    assert "q" in res.get_json()["error"]
    assert fake_search["queried"] is None


def test_blank_query_returns_400(client, fake_search):
    """Whitespace-only is as good as missing — strip() normalizes it to
    empty, same 400."""
    res = client.get("/api/search?q=%20%20%20")
    assert res.status_code == 400
    assert fake_search["queried"] is None


# ── Success paths ─────────────────────────────────────────────────────

def test_search_returns_results_passthrough(client, fake_search):
    """The route adds nothing and filters nothing — the data layer's
    normalized hits go straight to the browser (200)."""
    fake_search["results"] = [
        {"symbol": "AAPL", "name": "Apple Inc.", "exchange": "NASDAQ",
         "type": "Equity"},
    ]
    res = client.get("/api/search?q=apple")
    assert res.status_code == 200
    assert res.get_json() == {"results": fake_search["results"]}
    assert fake_search["queried"] == ("apple", 8)  # query + default limit


def test_search_empty_results_are_a_normal_200(client, fake_search):
    """Gibberish finding nothing is not an error — an empty list the
    dropdown renders as 'No matches'."""
    res = client.get("/api/search?q=zzzznope")
    assert res.status_code == 200
    assert res.get_json() == {"results": []}


# ── Failure path ──────────────────────────────────────────────────────

def test_search_failure_returns_503(client, fake_search):
    """A raised exception (any yfinance failure) becomes 503 Service
    Unavailable — the same all-failed convention as the market overview."""
    fake_search["error"] = ConnectionError("yahoo down")
    res = client.get("/api/search?q=apple")
    assert res.status_code == 503
    assert "unavailable" in res.get_json()["error"]


# ── Embedded known tickers ────────────────────────────────────────────

def _embedded_known_tickers(html):
    match = re.search(
        r'<script id="initial-known-tickers" type="application/json">(.*?)</script>',
        html,
        re.S,
    )
    assert match is not None
    return json.loads(match.group(1))


def _add_transaction(ticker, portfolio_id):
    db.add_transaction(
        ticker, "2026-01-02", 10.0, 1.0, "USD", "BUY", 1.0,
        portfolio_id=portfolio_id,
    )


def test_embedded_known_tickers_signed_in(client):
    """A signed-in page embeds the user's watchlist and ledger symbols."""
    main_id = db.get_portfolios(CLIENT_USER_ID)[0]["id"]
    db.add_symbol("AAPL", CLIENT_USER_ID)
    _add_transaction("MSFT", main_id)
    db.set_market_metadata("name", "AAPL", "Apple Inc.")
    db.set_market_metadata("profile", "AAPL", {"quote_type": "EQUITY"})

    html = client.get("/").get_data(as_text=True)
    tickers = _embedded_known_tickers(html)
    by_symbol = {item["symbol"]: item for item in tickers}
    assert set(by_symbol) == {"AAPL", "MSFT"}
    assert by_symbol["AAPL"] == {
        "symbol": "AAPL",
        "name": "Apple Inc.",
        "exchange": None,
        "type": "Equity",
    }
    for item in tickers:
        assert set(item) == {"symbol", "name", "exchange", "type"}


def test_embedded_known_tickers_absent_signed_out(fresh_db):
    web = app_module.app.test_client()
    html = web.get("/auth/login").get_data(as_text=True)
    assert "initial-known-tickers" not in html


def test_embedded_known_tickers_scoped_to_current_user(client, fresh_db):
    """User A's page never includes tickers that belong only to User B."""
    user_b = seed_user("other")
    other_main = db.get_portfolios(user_b)[0]["id"]
    db.add_symbol("BONLY", user_b)
    _add_transaction("LEDGERB", other_main)
    db.add_symbol("AONLY", CLIENT_USER_ID)

    html = client.get("/").get_data(as_text=True)
    symbols = [item["symbol"] for item in _embedded_known_tickers(html)]
    assert symbols == ["AONLY"]
    assert "BONLY" not in html
    assert "LEDGERB" not in html


def test_embedded_known_tickers_failure_keeps_page_and_portfolios(
        client, monkeypatch):
    """A ticker lookup failure degrades to [] and keeps initial-portfolios."""
    def boom(user_id):
        raise RuntimeError("known tickers unavailable")

    monkeypatch.setattr(db, "get_known_tickers", boom)
    res = client.get("/")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert _embedded_known_tickers(html) == []
    assert 'id="initial-portfolios"' in html
    match = re.search(
        r'<script id="initial-portfolios" type="application/json">(.*?)</script>',
        html,
        re.S,
    )
    assert match is not None
    assert json.loads(match.group(1))[0]["name"] == "Main"
