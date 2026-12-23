# tests/test_ledger_perf_backend.py
# Bundle A (roadmap #69): include_closed / view=summary on
# GET /api/transactions, GET /api/transactions/ticker/<symbol>,
# include_names on GET /api/portfolio/realized.

import pytest
from types import SimpleNamespace

import db
import app as app_module


def make_quote(symbol, price, previous_close, currency="CAD"):
    return {
        "symbol": symbol,
        "price": price,
        "previous_close": previous_close,
        "currency": currency,
        "change": price - previous_close,
        "change_pct": (price - previous_close) / previous_close * 100,
    }


@pytest.fixture
def fake_market(monkeypatch):
    quotes = {}
    fx_rates = {}
    quote_calls = []
    fx_calls = []

    def fake_get_quote(symbol):
        quote_calls.append(symbol)
        return quotes[symbol]

    def fake_get_fx_rate(base, target):
        fx_calls.append((base, target))
        return fx_rates[f"{base}{target}"]

    monkeypatch.setattr(app_module, "get_quote", fake_get_quote)
    monkeypatch.setattr(app_module, "get_fx_rate", fake_get_fx_rate)
    return SimpleNamespace(quotes=quotes, fx_rates=fx_rates,
                           quote_calls=quote_calls, fx_calls=fx_calls)


@pytest.fixture
def fake_names(monkeypatch):
    names = {}
    calls = []

    def fake_get_name(symbol):
        calls.append(symbol)
        return names[symbol]

    monkeypatch.setattr(app_module, "get_name", fake_get_name)
    return SimpleNamespace(names=names, calls=calls)


def seed(ticker="AAPL", date="2026-08-01", price=100.0, qty=10,
         tx_type="BUY", currency="CAD", fx_rate=1.0, fee=0.0, portfolio_id=1):
    return db.add_transaction(ticker, date, price, qty, currency, tx_type,
                              fx_rate, fee=fee, portfolio_id=portfolio_id)


def add_quote(fake_market, ticker, price=105.0, prev=100.0, currency="CAD"):
    fake_market.quotes[ticker] = make_quote(ticker, price, prev, currency)


# ── Param validation ──────────────────────────────────────────────────

@pytest.mark.parametrize("url", [
    "/api/transactions?include_closed=maybe",
    "/api/transactions?include_closed=2",
    "/api/transactions?include_closed=",
    "/api/transactions?view=bogus",
    "/api/transactions?view=",
    "/api/transactions?currency=EUR",
])
def test_transactions_invalid_params_400(client, fake_market, url):
    res = client.get(url)
    assert res.status_code == 400


def test_transactions_invalid_include_closed_body(client, fake_market):
    res = client.get("/api/transactions?include_closed=maybe")
    assert res.get_json() == {
        "error": "include_closed must be one of: 0, 1, true, false"}


def test_transactions_invalid_view_body(client, fake_market):
    res = client.get("/api/transactions?view=bogus")
    assert res.get_json() == {"error": "view must be one of: rows, summary"}


@pytest.mark.parametrize("value", ["OPEN", "2", "", "yes"])
def test_realized_invalid_include_names_400(client, fake_names, value):
    res = client.get(f"/api/portfolio/realized?include_names={value}")
    assert res.status_code == 400
    assert res.get_json() == {
        "error": "include_names must be one of: 0, 1, true, false"}


def test_ticker_invalid_currency_400(client, fake_market):
    seed()
    add_quote(fake_market, "AAPL")
    res = client.get("/api/transactions/ticker/AAPL?currency=EUR")
    assert res.status_code == 400
    assert res.get_json() == {"error": "currency must be one of: CAD, NATIVE"}


def test_ticker_whitespace_symbol_400(client, fake_market):
    res = client.get("/api/transactions/ticker/%20")
    assert res.status_code == 400
    assert res.get_json() == {"error": "ticker is required"}
    assert fake_market.quote_calls == []


# ── view=summary basics ───────────────────────────────────────────────

def test_summary_empty_portfolio(client, fake_market):
    res = client.get("/api/transactions?view=summary")
    assert res.status_code == 200
    data = res.get_json()
    assert data == {"currency": "CAD", "latest_buy_date": None,
                    "total_transactions": 0, "groups": []}
    assert fake_market.quote_calls == []
    assert fake_market.fx_calls == []


def test_summary_basic_math_cad(client, fake_market):
    seed(price=100.0, qty=10)
    seed(date="2026-08-02", price=110.0, qty=4, tx_type="SELL")
    add_quote(fake_market, "AAPL", 105.0, 100.0)
    data = client.get("/api/transactions?view=summary").get_json()
    assert data["currency"] == "CAD"
    assert data["latest_buy_date"] == "2026-08-01"
    assert data["total_transactions"] == 2
    assert len(data["groups"]) == 1
    g = data["groups"][0]
    assert g["ticker"] == "AAPL"
    assert g["tx_count"] == 2
    assert g["net_qty"] == pytest.approx(6.0)
    assert g["currency"] == "CAD"
    assert g["display_currency"] == "CAD"
    assert g["avg_cost"] == pytest.approx(100.0)
    assert g["quoted"] is True
    assert g["price_now"] == pytest.approx(105.0)
    assert g["value"] == pytest.approx(630.0)
    assert g["cost_basis"] == pytest.approx(560.0)
    assert g["total_gain"] == pytest.approx(70.0)
    assert g["total_gain_pct"] == pytest.approx(12.5)
    assert g["day_gain"] == pytest.approx(30.0)
    assert g["day_gain_pct"] == pytest.approx(5.0)


def test_summary_matches_rows_math_native_and_fees(client, fake_market):
    seed(price=100.0, qty=10, currency="USD", fx_rate=1.40, fee=5.0)
    seed(date="2026-08-02", price=110.0, qty=4, tx_type="SELL",
         currency="USD", fx_rate=1.30, fee=2.0)
    add_quote(fake_market, "AAPL", 105.0, 100.0, currency="USD")
    fake_market.fx_rates["USDCAD"] = 1.25

    rows = client.get("/api/transactions?currency=NATIVE").get_json()
    data = client.get("/api/transactions?view=summary&currency=NATIVE").get_json()
    g = data["groups"][0]
    assert data["currency"] == "NATIVE"
    assert g["value"] == pytest.approx(rows[0]["group_value"])
    assert g["cost_basis"] == pytest.approx(rows[0]["group_cost_basis"])
    assert g["total_gain"] == pytest.approx(rows[0]["group_total_gain"])
    assert g["total_gain_pct"] == pytest.approx(rows[0]["group_total_gain_pct"])
    assert g["day_gain"] == pytest.approx(rows[0]["group_day_gain"])
    assert g["avg_cost"] == pytest.approx(rows[0]["group_avg_cost"])
    assert g["display_currency"] == "USD"
    assert g["price_now"] == pytest.approx(105.0)


def test_summary_group_order_newest_ticker_first(client, fake_market):
    seed(ticker="AAA", date="2026-08-01")
    seed(ticker="BBB", date="2026-08-03")
    seed(ticker="AAA", date="2026-08-02", price=110.0, qty=1)
    add_quote(fake_market, "AAA")
    add_quote(fake_market, "BBB")
    data = client.get("/api/transactions?view=summary").get_json()
    # db order newest first: BBB (08-03), AAA (08-02)
    assert [g["ticker"] for g in data["groups"]] == ["BBB", "AAA"]


def test_summary_unquoted_fields_null_avg_populated(client, fake_market):
    seed(price=100.0, qty=10, currency="USD", fx_rate=1.40)
    data = client.get("/api/transactions?view=summary").get_json()
    g = data["groups"][0]
    assert g["quoted"] is False
    assert g["price_now"] is None
    assert g["value"] is None
    assert g["cost_basis"] is None
    assert g["total_gain"] is None
    assert g["total_gain_pct"] is None
    assert g["day_gain"] is None
    assert g["day_gain_pct"] is None
    # stored-fx CAD average survives
    assert g["avg_cost"] == pytest.approx(140.0)
    assert g["display_currency"] == "CAD"
    assert g["currency"] == "USD"
    assert g["net_qty"] == pytest.approx(10.0)


def test_summary_mixed_currency_unquoted_avg_null(client, fake_market):
    seed(price=100.0, qty=10, currency="USD", fx_rate=1.40)
    seed(date="2026-08-02", price=100.0, qty=10, currency="USD", fx_rate=None)
    data = client.get("/api/transactions?view=summary").get_json()
    assert data["groups"][0]["avg_cost"] is None
    assert data["groups"][0]["quoted"] is False


def test_summary_view_case_insensitive(client, fake_market):
    seed()
    add_quote(fake_market, "AAPL")
    data = client.get("/api/transactions?view=SUMMARY").get_json()
    assert isinstance(data, dict) and "groups" in data
    rows = client.get("/api/transactions?view=Rows").get_json()
    assert isinstance(rows, list)


# ── latest_buy_date ───────────────────────────────────────────────────

def test_latest_buy_date_includes_closed_and_ignores_sells_and_invalid(client, fake_market):
    # closed ticker with newest valid BUY
    seed(ticker="OLD", date="2026-01-01", price=10.0, qty=5)
    seed(ticker="OLD", date="2026-08-20", price=12.0, qty=5, tx_type="SELL")
    # invalid BUY dates that must be ignored even though later-looking
    seed(ticker="BAD", date="2026-02-30", price=10.0, qty=1)
    seed(ticker="BAD", date="2027-13-01", price=10.0, qty=1, tx_type="BUY")
    seed(ticker="BAD", date="2026/12/31", price=10.0, qty=1)
    seed(ticker="BAD", date="0999-12-31", price=10.0, qty=1)
    seed(ticker="BAD", date="not-a-date", price=10.0, qty=1)
    # newest valid BUY (open ticker)
    seed(ticker="NEW", date="2026-03-16", price=10.0, qty=1)
    # newer SELL must not count
    seed(ticker="NEW", date="2026-12-01", price=10.0, qty=1, tx_type="SELL")
    for t in ("OLD", "BAD", "NEW"):
        add_quote(fake_market, t, 10.0, 9.0)
    data = client.get("/api/transactions?view=summary").get_json()
    # OLD closed BUY 2026-01-01 vs NEW BUY 2026-03-16 -> 03-16 wins;
    # invalid 2026-12-31 slash / 2027-13 must not win
    assert data["latest_buy_date"] == "2026-03-16"


def test_latest_buy_date_from_closed_only(client, fake_market):
    seed(ticker="OLD", date="2026-01-01", price=10.0, qty=5)
    seed(ticker="OLD", date="2026-08-20", price=12.0, qty=5, tx_type="SELL")
    add_quote(fake_market, "OLD", 11.0, 10.0)
    data = client.get("/api/transactions?view=summary&include_closed=0").get_json()
    assert data["groups"] == []
    assert data["latest_buy_date"] == "2026-01-01"
    assert data["total_transactions"] == 2


def test_latest_buy_date_null_when_only_sells_or_invalid(client, fake_market):
    seed(ticker="S", date="2026-08-01", price=10.0, qty=5, tx_type="SELL")
    seed(ticker="B", date="2026-02-30", price=10.0, qty=5)
    add_quote(fake_market, "S", 10.0, 9.0)
    add_quote(fake_market, "B", 10.0, 9.0)
    data = client.get("/api/transactions?view=summary").get_json()
    assert data["latest_buy_date"] is None


# ── include_closed ────────────────────────────────────────────────────

def _seed_open_and_closed(fake_market):
    seed(ticker="OPEN", date="2026-08-01", price=100.0, qty=10)
    add_quote(fake_market, "OPEN", 105.0, 100.0)
    for i in range(5):
        t = f"C{i}"
        seed(ticker=t, date="2026-08-01", price=10.0, qty=5)
        seed(ticker=t, date="2026-08-02", price=12.0, qty=5, tx_type="SELL")
        add_quote(fake_market, t, 11.0, 10.0)


def test_summary_include_closed_0_skips_closed_quotes(client, fake_market):
    _seed_open_and_closed(fake_market)
    fake_market.quote_calls.clear()
    data = client.get(
        "/api/transactions?view=summary&include_closed=0").get_json()
    assert sorted(fake_market.quote_calls) == ["OPEN"]
    assert [g["ticker"] for g in data["groups"]] == ["OPEN"]
    assert data["total_transactions"] == 1 + 5 * 2


def test_summary_include_closed_1_quotes_all(client, fake_market):
    _seed_open_and_closed(fake_market)
    fake_market.quote_calls.clear()
    data = client.get(
        "/api/transactions?view=summary&include_closed=1").get_json()
    assert sorted(fake_market.quote_calls) == sorted(
        ["OPEN", "C0", "C1", "C2", "C3", "C4"])
    assert len(data["groups"]) == 6


@pytest.mark.parametrize("val", ["0", "false", "FALSE", "False"])
def test_summary_include_closed_false_variants(client, fake_market, val):
    _seed_open_and_closed(fake_market)
    fake_market.quote_calls.clear()
    data = client.get(
        f"/api/transactions?view=summary&include_closed={val}").get_json()
    assert [g["ticker"] for g in data["groups"]] == ["OPEN"]


@pytest.mark.parametrize("val", ["1", "true", "TRUE", "True"])
def test_summary_include_closed_true_variants(client, fake_market, val):
    _seed_open_and_closed(fake_market)
    data = client.get(
        f"/api/transactions?view=summary&include_closed={val}").get_json()
    assert len(data["groups"]) == 6


def test_include_closed_0_short_is_open_and_quoted(client, fake_market):
    seed(ticker="SHORT", date="2026-08-01", price=110.0, qty=4, tx_type="SELL")
    add_quote(fake_market, "SHORT", 105.0, 100.0)
    fake_market.quote_calls.clear()
    data = client.get(
        "/api/transactions?view=summary&include_closed=0").get_json()
    assert fake_market.quote_calls == ["SHORT"]
    assert data["groups"][0]["net_qty"] == pytest.approx(-4.0)
    assert data["groups"][0]["quoted"] is True


def test_include_closed_0_dust_is_closed_not_quoted(client, fake_market):
    seed(ticker="DUST", date="2026-08-01", price=100.0, qty=1.0)
    seed(ticker="DUST", date="2026-08-02", price=110.0, qty=0.99999999995,
         tx_type="SELL")
    add_quote(fake_market, "DUST", 105.0, 100.0)
    fake_market.quote_calls.clear()
    data = client.get(
        "/api/transactions?view=summary&include_closed=0").get_json()
    assert fake_market.quote_calls == []
    assert data["groups"] == []
    assert data["total_transactions"] == 2


def test_include_closed_0_only_closed_zero_quote_zero_fx(client, fake_market):
    seed(ticker="USDX", date="2026-08-01", price=100.0, qty=5,
         currency="USD", fx_rate=1.40)
    seed(ticker="USDX", date="2026-08-02", price=120.0, qty=5,
         tx_type="SELL", currency="USD", fx_rate=1.40)
    add_quote(fake_market, "USDX", 110.0, 100.0, currency="USD")
    fake_market.fx_rates["USDCAD"] = 1.25
    fake_market.quote_calls.clear()
    fake_market.fx_calls.clear()
    data = client.get(
        "/api/transactions?view=summary&include_closed=0").get_json()
    assert data["groups"] == []
    assert data["total_transactions"] == 2
    assert fake_market.quote_calls == []
    assert fake_market.fx_calls == []


def test_rows_include_closed_0_closed_rows_no_live_fields(client, fake_market):
    _seed_open_and_closed(fake_market)
    fake_market.quote_calls.clear()
    rows = client.get("/api/transactions?include_closed=0").get_json()
    assert sorted(fake_market.quote_calls) == ["OPEN"]
    closed = [r for r in rows if r["ticker"].startswith("C")]
    assert len(closed) == 10
    for r in closed:
        assert r["group_avg_cost"] is None
        assert "price_display" in r
        assert "display_currency" in r
        for k in ("price_now", "value", "total_gain", "day_gain",
                  "group_value", "group_cost_basis", "group_total_gain",
                  "group_day_gain"):
            assert k not in r, (r["ticker"], k)
    open_rows = [r for r in rows if r["ticker"] == "OPEN"]
    assert open_rows[0]["group_value"] == pytest.approx(1050.0)


def test_rows_include_closed_0_usd_closed_price_display_stored_fx(client, fake_market):
    seed(ticker="USDX", date="2026-08-01", price=100.0, qty=5,
         currency="USD", fx_rate=1.40)
    seed(ticker="USDX", date="2026-08-02", price=120.0, qty=5,
         tx_type="SELL", currency="USD", fx_rate=1.40)
    add_quote(fake_market, "USDX", 110.0, 100.0, currency="USD")
    fake_market.fx_rates["USDCAD"] = 1.25
    fake_market.quote_calls.clear()
    fake_market.fx_calls.clear()
    rows = client.get("/api/transactions?include_closed=0").get_json()
    assert fake_market.quote_calls == []
    assert fake_market.fx_calls == []
    assert rows[0]["price_display"] == pytest.approx(120.0 * 1.40)
    assert rows[0]["display_currency"] == "CAD"


def test_rows_default_includes_closed_quotes(client, fake_market):
    _seed_open_and_closed(fake_market)
    fake_market.quote_calls.clear()
    rows = client.get("/api/transactions").get_json()
    assert len(fake_market.quote_calls) == 6
    assert isinstance(rows, list) and len(rows) == 11


def test_summary_include_closed_0_usd_open_still_fetches_fx(client, fake_market):
    seed(ticker="OPENUSD", date="2026-08-01", price=100.0, qty=10,
         currency="USD", fx_rate=1.40)
    seed(ticker="CLOSEDUSD", date="2026-08-01", price=10.0, qty=5,
         currency="USD", fx_rate=1.40)
    seed(ticker="CLOSEDUSD", date="2026-08-02", price=12.0, qty=5,
         tx_type="SELL", currency="USD", fx_rate=1.40)
    add_quote(fake_market, "OPENUSD", 105.0, 100.0, currency="USD")
    add_quote(fake_market, "CLOSEDUSD", 11.0, 10.0, currency="USD")
    fake_market.fx_rates["USDCAD"] = 1.25
    fake_market.quote_calls.clear()
    data = client.get(
        "/api/transactions?view=summary&include_closed=0").get_json()
    assert fake_market.quote_calls == ["OPENUSD"]
    assert len(fake_market.fx_calls) >= 1
    g = data["groups"][0]
    assert g["value"] == pytest.approx(10 * 105 * 1.25)
    assert g["cost_basis"] == pytest.approx(10 * 100 * 1.40)


# ── GET /api/transactions/ticker/<symbol> ─────────────────────────────

def test_ticker_endpoint_returns_only_that_ticker_newest_first(client, fake_market):
    seed(ticker="AAPL", date="2026-08-01", price=100.0, qty=10)
    seed(ticker="MSFT", date="2026-08-04", price=200.0, qty=2)
    seed(ticker="AAPL", date="2026-08-03", price=110.0, qty=4, tx_type="SELL")
    add_quote(fake_market, "AAPL", 105.0, 100.0)
    add_quote(fake_market, "MSFT", 210.0, 200.0)
    fake_market.quote_calls.clear()
    res = client.get("/api/transactions/ticker/AAPL")
    assert res.status_code == 200
    rows = res.get_json()
    assert [r["transaction_date"] for r in rows] == ["2026-08-03", "2026-08-01"]
    assert all(r["ticker"] == "AAPL" for r in rows)
    assert fake_market.quote_calls == ["AAPL"]
    # same group math as full list
    full = [r for r in client.get("/api/transactions").get_json()
            if r["ticker"] == "AAPL"]
    assert rows[0]["group_value"] == pytest.approx(full[0]["group_value"])
    assert rows[0]["group_avg_cost"] == pytest.approx(100.0)


def test_ticker_endpoint_lowercase_normalized(client, fake_market):
    seed(ticker="AAPL")
    add_quote(fake_market, "AAPL")
    rows = client.get("/api/transactions/ticker/aapl").get_json()
    assert len(rows) == 1 and rows[0]["ticker"] == "AAPL"


def test_ticker_endpoint_unknown_200_empty_zero_calls(client, fake_market):
    seed(ticker="AAPL")
    add_quote(fake_market, "AAPL")
    fake_market.quote_calls.clear()
    fake_market.fx_calls.clear()
    res = client.get("/api/transactions/ticker/NOPE")
    assert res.status_code == 200
    assert res.get_json() == []
    assert fake_market.quote_calls == []
    assert fake_market.fx_calls == []


def test_ticker_endpoint_matches_rows_view_usd_cad(client, fake_market):
    seed(ticker="AAPL", price=100.0, qty=10, currency="USD", fx_rate=1.40)
    seed(ticker="AAPL", date="2026-08-02", price=110.0, qty=4,
         tx_type="SELL", currency="USD", fx_rate=1.30)
    add_quote(fake_market, "AAPL", 105.0, 100.0, currency="USD")
    fake_market.fx_rates["USDCAD"] = 1.25
    rows = client.get("/api/transactions/ticker/AAPL").get_json()
    assert rows[0]["display_currency"] == "CAD"
    assert rows[0]["group_value"] == pytest.approx(787.5)
    assert rows[0]["group_cost_basis"] == pytest.approx(828.0)
    native = client.get("/api/transactions/ticker/AAPL?currency=NATIVE").get_json()
    assert native[0]["display_currency"] == "USD"
    assert native[0]["group_value"] == pytest.approx(630.0)


def test_ticker_endpoint_unquoted_rows_facts_only(client, fake_market):
    seed(price=100.0, qty=10, currency="USD", fx_rate=1.40)
    rows = client.get("/api/transactions/ticker/AAPL").get_json()
    assert rows[0]["group_avg_cost"] == pytest.approx(140.0)
    assert "group_value" not in rows[0]
    assert "price_now" not in rows[0]


def test_ticker_endpoint_cross_portfolio_isolation(client, fake_market):
    second = db.create_portfolio("Second", 1)
    seed(ticker="AAPL", portfolio_id=second)
    add_quote(fake_market, "AAPL")
    # default portfolio (1) has no AAPL
    res = client.get("/api/transactions/ticker/AAPL")
    assert res.get_json() == []
    res2 = client.get(f"/api/transactions/ticker/AAPL?portfolio_id={second}")
    assert res2.status_code == 200
    assert len(res2.get_json()) == 1


def test_ticker_endpoint_encoded_symbol(client, fake_market):
    seed(ticker="BRK.B", price=100.0, qty=1)
    add_quote(fake_market, "BRK.B")
    res = client.get("/api/transactions/ticker/BRK.B")
    assert res.status_code == 200
    assert len(res.get_json()) == 1


# ── GET /api/portfolio/realized include_names ─────────────────────────

def _seed_realized():
    seed(price=100.0, qty=10)
    seed(date="2026-08-05", price=120.0, qty=10, tx_type="SELL")


def test_realized_include_names_0_skips_get_name(client, fake_names):
    _seed_realized()
    fake_names.names["AAPL"] = "Apple Inc."
    payload = client.get("/api/portfolio/realized?include_names=0").get_json()
    assert fake_names.calls == []
    assert payload["names_included"] is False
    assert payload["rows"][0]["name"] is None
    assert payload["total_realized"] == pytest.approx(200.0)
    assert payload["rows"][0]["realized"] == pytest.approx(200.0)


@pytest.mark.parametrize("val", ["0", "false", "FALSE", "False"])
def test_realized_include_names_false_variants(client, fake_names, val):
    _seed_realized()
    payload = client.get(
        f"/api/portfolio/realized?include_names={val}").get_json()
    assert payload["names_included"] is False
    assert fake_names.calls == []


@pytest.mark.parametrize("val", ["1", "true", "TRUE", "True"])
def test_realized_include_names_true_variants(client, fake_names, val):
    _seed_realized()
    fake_names.names["AAPL"] = "Apple Inc."
    payload = client.get(
        f"/api/portfolio/realized?include_names={val}").get_json()
    assert payload["names_included"] is True
    assert payload["rows"][0]["name"] == "Apple Inc."
    assert fake_names.calls == ["AAPL"]


def test_realized_default_includes_names(client, fake_names):
    _seed_realized()
    fake_names.names["AAPL"] = "Apple Inc."
    payload = client.get("/api/portfolio/realized").get_json()
    assert payload["names_included"] is True
    assert payload["rows"][0]["name"] == "Apple Inc."
    assert payload["total_realized"] == pytest.approx(200.0)


def test_realized_include_names_0_empty_ledger(client, fake_names):
    payload = client.get("/api/portfolio/realized?include_names=0").get_json()
    assert payload["rows"] == []
    assert payload["total_realized"] == pytest.approx(0.0)
    assert payload["names_included"] is False
    assert fake_names.calls == []
