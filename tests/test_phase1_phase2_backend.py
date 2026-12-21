"""Wave 1B: overlap, gzip, immutable assets, embedded portfolios, stale."""
import gzip as gzip_module
import hashlib
import json
import logging
import re
import threading
from pathlib import Path

import db
import perf
import app as app_module
from app import app
from conftest import CLIENT_USER_ID, make_quote

ROOT = Path(__file__).resolve().parents[1]


def seed(ticker="AAPL", date="2026-08-01", price=100.0, qty=10,
         tx_type="BUY", currency="CAD", fx_rate=1.0):
    return db.add_transaction(ticker, date, price, qty, currency, tx_type,
                              fx_rate, portfolio_id=1)


def make_profile(sector="Technology"):
    return {"sector": sector, "country": "US", "quote_type": "EQUITY",
            "market_cap": 1_000_000_000, "asset_mix": None,
            "sector_mix": None, "fund_degraded": False}


def barrier_pair(monkeypatch):
    barrier = threading.Barrier(2, timeout=5)
    return barrier


# Barrier FX overlap: summary

def test_summary_fx_overlaps_quote(client, fake_market, monkeypatch):
    seed(currency="USD", fx_rate=1.30)
    barrier = barrier_pair(monkeypatch)

    def q(sym):
        barrier.wait()
        return make_quote(sym, 150.0, 145.0, "USD")

    def fx(base, target):
        barrier.wait()
        return 1.5

    monkeypatch.setattr(app_module, "get_quote", q)
    monkeypatch.setattr(app_module, "get_fx_rate", fx)
    body = client.get("/api/portfolio/summary").get_json()
    assert body["total_value"] == 10 * 150.0 * 1.5


def test_summary_cad_only_never_calls_fx(client, fake_market, monkeypatch):
    seed(ticker="RY.TO", currency="CAD")
    calls = []
    monkeypatch.setattr(app_module, "get_fx_rate",
                        lambda b, t: calls.append((b, t)) or 1.5)
    monkeypatch.setattr(app_module, "get_quote",
                        lambda s: make_quote(s, 51.0, 50.0, "CAD"))
    body = client.get("/api/portfolio/summary").get_json()
    assert body["total_value"] == 510.0
    assert calls == []


def test_summary_failed_prefetched_fx_not_retried(client, fake_market, monkeypatch):
    seed(currency="USD", fx_rate=1.30)
    calls = []

    def fx(base, target):
        calls.append(1)
        raise KeyError("down")

    monkeypatch.setattr(app_module, "get_fx_rate", fx)
    monkeypatch.setattr(app_module, "get_quote",
                        lambda s: make_quote(s, 150.0, 145.0, "USD"))
    body = client.get("/api/portfolio/summary").get_json()
    assert len(calls) == 1
    assert "AAPL" in body["unpriced"]


def test_summary_quote_usd_fallback_when_not_prefetched(client, fake_market, monkeypatch):
    # Stored CAD, live quote USD differs: sequential fallback fires once.
    seed(currency="CAD")
    calls = []
    monkeypatch.setattr(app_module, "get_fx_rate",
                        lambda b, t: calls.append(1) or 1.5)
    monkeypatch.setattr(app_module, "get_quote",
                        lambda s: make_quote(s, 150.0, 145.0, "USD"))
    body = client.get("/api/portfolio/summary").get_json()
    assert len(calls) == 1
    assert body["total_value"] == 10 * 150.0 * 1.5


# History barriers

def test_history_fx_overlaps_history(client, fake_market, monkeypatch):
    seed(date="2026-08-28", currency="USD", fx_rate=1.4)
    barrier = barrier_pair(monkeypatch)

    def hist(sym, period):
        barrier.wait()
        return {"2026-08-28": 110.0, "2026-08-31": 120.0}

    def fx(b, t):
        barrier.wait()
        return 1.5

    monkeypatch.setattr(app_module, "get_history", hist)
    monkeypatch.setattr(app_module, "get_fx_rate", fx)
    body = client.get("/api/portfolio/history?period=5D").get_json()
    assert body["values"][-1] == 1800.0


def test_history_cad_only_never_calls_fx(client, fake_market, monkeypatch):
    seed(date="2026-08-28", currency="CAD")
    calls = []
    monkeypatch.setattr(app_module, "get_fx_rate",
                        lambda b, t: calls.append(1) or 1.5)
    monkeypatch.setattr(app_module, "get_history",
                        lambda s, p: {"2026-08-28": 110.0})
    client.get("/api/portfolio/history?period=5D")
    assert calls == []


def test_history_failed_prefetched_fx_not_retried(client, fake_market, monkeypatch):
    seed(date="2026-08-28", currency="USD", fx_rate=1.4)
    calls = []

    def fx(b, t):
        calls.append(1)
        raise KeyError("down")

    monkeypatch.setattr(app_module, "get_fx_rate", fx)
    monkeypatch.setattr(app_module, "get_history",
                        lambda s, p: {"2026-08-28": 110.0})
    client.get("/api/portfolio/history?period=5D")
    assert len(calls) == 1


# Transactions barriers

def test_transactions_fx_overlaps_quote(client, fake_market, monkeypatch):
    seed(currency="USD", fx_rate=1.30)
    barrier = barrier_pair(monkeypatch)

    def q(s):
        barrier.wait()
        return make_quote(s, 150.0, 145.0, "USD")

    def fx(b, t):
        barrier.wait()
        return 1.5

    monkeypatch.setattr(app_module, "get_quote", q)
    monkeypatch.setattr(app_module, "get_fx_rate", fx)
    res = client.get("/api/transactions")
    assert res.status_code == 200


def test_transactions_cad_only_never_calls_fx(client, fake_market, monkeypatch):
    seed(ticker="RY.TO", currency="CAD")
    calls = []
    monkeypatch.setattr(app_module, "get_fx_rate",
                        lambda b, t: calls.append(1) or 1.5)
    monkeypatch.setattr(app_module, "get_quote",
                        lambda s: make_quote(s, 51.0, 50.0, "CAD"))
    client.get("/api/transactions")
    assert calls == []


def test_transactions_failed_prefetched_fx_not_retried(client, fake_market, monkeypatch):
    seed(currency="USD", fx_rate=1.30)
    calls = []

    def fx(b, t):
        calls.append(1)
        raise KeyError("down")

    monkeypatch.setattr(app_module, "get_fx_rate", fx)
    monkeypatch.setattr(app_module, "get_quote",
                        lambda s: make_quote(s, 150.0, 145.0, "USD"))
    client.get("/api/transactions")
    assert len(calls) == 1


# Allocation barrier (quote + profile + fx)

def test_allocation_quote_profile_fx_overlap(client, fake_market, monkeypatch):
    seed(currency="USD", fx_rate=1.30)
    barrier = threading.Barrier(3, timeout=5)

    def q(s):
        barrier.wait()
        return make_quote(s, 150.0, 145.0, "USD")

    def prof(s):
        barrier.wait()
        return make_profile()

    def fx(b, t):
        barrier.wait()
        return 1.30

    monkeypatch.setattr(app_module, "get_quote", q)
    monkeypatch.setattr(app_module, "get_profile", prof)
    monkeypatch.setattr(app_module, "get_fx_rate", fx)
    body = client.get("/api/portfolio/allocation?by=sector").get_json()
    assert body["slices"][0]["key"] == "Technology"


def test_allocation_currency_view_skips_profile(client, fake_market, monkeypatch):
    seed(currency="USD", fx_rate=1.30)
    calls = []
    monkeypatch.setattr(app_module, "get_profile",
                        lambda s: calls.append(s) or make_profile())
    monkeypatch.setattr(app_module, "get_quote",
                        lambda s: make_quote(s, 150.0, 145.0, "USD"))
    monkeypatch.setattr(app_module, "get_fx_rate", lambda b, t: 1.30)
    body = client.get("/api/portfolio/allocation?by=currency").get_json()
    assert calls == []
    assert body["slices"][0]["key"] == "USD"


# Watchlist / stock quote+name overlap

def test_watchlist_quote_and_name_overlap(client, fake_market, monkeypatch):
    db.add_symbol("AAPL", CLIENT_USER_ID)
    barrier = barrier_pair(monkeypatch)

    def q(s):
        barrier.wait()
        return make_quote(s, 150.0, 145.0, "USD")

    def n(s):
        barrier.wait()
        return "Apple Inc."

    monkeypatch.setattr(app_module, "get_quote", q)
    monkeypatch.setattr(app_module, "get_name", n)
    body = client.get("/api/watchlist").get_json()
    assert body["quotes"][0]["name"] == "Apple Inc."


def test_widget_watchlist_skips_name(client, fake_market, monkeypatch):
    db.add_symbol("AAPL", CLIENT_USER_ID)
    calls = []
    monkeypatch.setattr(app_module, "get_name",
                        lambda s: calls.append(s) or "Apple")
    monkeypatch.setattr(app_module, "get_quote",
                        lambda s: make_quote(s, 150.0, 145.0, "USD"))
    token = client.post("/api/widget/tokens",
                        json={"scope": "watchlist"}).get_json()["token"]
    res = client.get("/api/widget/watchlist",
                     headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 200
    assert calls == []
    assert "name" not in res.get_json()["quotes"][0]


def test_stock_quote_and_name_overlap(client, fake_market, monkeypatch):
    barrier = barrier_pair(monkeypatch)

    def q(s):
        barrier.wait()
        return make_quote(s, 150.0, 145.0, "USD")

    def n(s):
        barrier.wait()
        return "Apple Inc."

    monkeypatch.setattr(app_module, "get_quote", q)
    monkeypatch.setattr(app_module, "get_name", n)
    body = client.get("/api/stock/AAPL").get_json()
    assert body["name"] == "Apple Inc."


def test_stock_quote_404_on_quote_failure(client, fake_market, monkeypatch):
    def q(s):
        raise KeyError("nope")

    monkeypatch.setattr(app_module, "get_quote", q)
    monkeypatch.setattr(app_module, "get_name", lambda s: "Apple")
    assert client.get("/api/stock/NOPE").status_code == 404


# Gzip

def test_static_css_gzipped(client):
    res = client.get("/static/style.css",
                     headers={"Accept-Encoding": "gzip"})
    assert res.status_code == 200
    assert res.headers.get("Content-Encoding") == "gzip"
    assert "Accept-Encoding" in res.headers.get("Vary", "")
    raw = (ROOT / "static/style.css").read_bytes()
    assert gzip_module.decompress(res.data) == raw


def test_static_js_gzipped(client):
    res = client.get("/static/js/common.js",
                     headers={"Accept-Encoding": "gzip"})
    assert res.headers.get("Content-Encoding") == "gzip"
    assert "Accept-Encoding" in res.headers.get("Vary", "")


def test_json_large_gzipped(client, fake_market):
    for i in range(20):
        sym = f"S{i}.TO"
        db.add_symbol(sym, CLIENT_USER_ID)
        fake_market.quotes[sym] = make_quote(sym, 100.0, 99.0, "CAD")
        fake_market.names[sym] = f"Company Number {i}"
    res = client.get("/api/watchlist", headers={"Accept-Encoding": "gzip"})
    assert res.headers.get("Content-Encoding") == "gzip"
    data = json.loads(gzip_module.decompress(res.data))
    assert len(data["quotes"]) == 20


def test_small_response_not_gzipped(client, fake_market):
    fake_market.quotes["AAPL"] = make_quote("AAPL", 150.0, 145.0, "USD")
    res = client.get("/api/quote/AAPL", headers={"Accept-Encoding": "gzip"})
    assert "Content-Encoding" not in res.headers


def test_no_accept_encoding_not_gzipped(client):
    res = client.get("/static/style.css")
    assert "Content-Encoding" not in res.headers


def test_head_not_gzipped(client):
    res = client.head("/static/style.css", headers={"Accept-Encoding": "gzip"})
    assert "Content-Encoding" not in res.headers


def test_204_not_gzipped(client):
    db.add_symbol("AAPL", CLIENT_USER_ID)
    res = client.delete("/api/watchlist/AAPL",
                        headers={"Accept-Encoding": "gzip"})
    assert res.status_code == 204
    assert "Content-Encoding" not in res.headers


def test_304_not_gzipped(client):
    first = client.get("/static/style.css")
    etag = first.headers.get("ETag")
    if not etag:
        return
    res = client.get("/static/style.css",
                     headers={"Accept-Encoding": "gzip", "If-None-Match": etag})
    assert res.status_code == 304
    assert "Content-Encoding" not in res.headers


def test_gzip_q0_not_gzipped(client):
    res = client.get("/static/style.css",
                     headers={"Accept-Encoding": "gzip;q=0"})
    assert "Content-Encoding" not in res.headers


# Immutable

def _hash(rel):
    return hashlib.sha256((ROOT / "static" / rel).read_bytes()).hexdigest()[:12]


def test_immutable_with_correct_v(client):
    h = _hash("style.css")
    res = client.get(f"/static/style.css?v={h}")
    assert res.headers.get("Cache-Control") == "public, max-age=31536000, immutable"


def test_no_immutable_without_v(client):
    res = client.get("/static/style.css")
    assert "immutable" not in res.headers.get("Cache-Control", "")


def test_no_immutable_with_wrong_v(client):
    res = client.get("/static/style.css?v=deadbeefdead")
    assert "immutable" not in res.headers.get("Cache-Control", "")


def test_url_for_static_includes_v(client):
    html = client.get("/").get_data(as_text=True)
    assert f'/static/style.css?v={_hash("style.css")}' in html
    assert f'/static/js/common.js?v={_hash("js/common.js")}' in html


# Embedded portfolios

def test_embedded_portfolios_signed_in(client):
    html = client.get("/").get_data(as_text=True)
    assert 'id="initial-portfolios"' in html
    assert 'data-user-id="1"' in html
    m = re.search(r'id="initial-portfolios"[^>]*>(.*?)</script>', html, re.S)
    data = json.loads(m.group(1))
    assert data[0]["name"] == "Main"


def test_embedded_portfolios_absent_signed_out(fresh_db):
    web = app.test_client()
    html = web.get("/auth/login").get_data(as_text=True)
    assert 'id="initial-portfolios"' not in html
    assert "data-user-id" not in html


def test_embedded_portfolios_escapes_script_close(client):
    db.create_portfolio("</script><script>alert(1)</script>", CLIENT_USER_ID)
    html = client.get("/").get_data(as_text=True)
    assert "</script><script>alert(1)" not in html
    assert "\\u003c/script" in html.lower()


# Stale header + perf summary

def test_stale_header_set_when_scope_served_stale(client, fake_market, monkeypatch):
    seed(currency="CAD")

    def q(s):
        scope = app_module._stale_scope_var.get()
        if scope is not None:
            scope["served_stale"] = True
        return make_quote(s, 51.0, 50.0, "CAD")

    monkeypatch.setattr(app_module, "get_quote", q)
    res = client.get("/api/portfolio/summary")
    assert res.headers.get("X-Portfoliarr-Stale") == "1"


def test_perf_summary_counts_stale(caplog):
    perf.record("market.get_quote", 1.0, cache="hit")
    perf.record("market.get_quote", 2.0, cache="stale")
    perf.record("market.get_quote", 3.0, cache="stale")
    perf.record("market.get_quote", 4.0, cache="miss")
    with caplog.at_level(logging.INFO):
        app_module._log_perf_summary(0)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "stale=2" in text
    assert "hit=1" in text
