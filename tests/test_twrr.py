# tests/test_twrr.py — locks for the TIME-WEIGHTED RETURN (TWR)
# feature: the dashboard's "Performance" chart view.
#
# The math: per-bar chaining over the value series with
# cash flows removed.  Portfoliarr has no separate cash account, so
# transactions ARE the cash movements — a BUY injects cash (a positive
# contribution), a SELL withdraws it (a negative one).  The flow is
# folded in the SAME walk that applies shares to net_qty, so flow timing
# and share timing always agree.
#
#   r_i    = (V_i − F_i − V_{i−1}) / V_{i−1}      (flows at bar close)
#   index  = 100 × Π(1 + r_i);  twrr_pct = chained − 1, as a %.
#
# The honesty rules under test:
#   * a deposit at an unchanged price adds ZERO return (its flow exactly
#     cancels the value it brought in);
#   * a deposit AFTER a gain does NOT dilute that gain — the money-
#     weighted cost-basis % would read +33% where TWR honestly says
#     +100%;
#   * a withdrawal (sell) does not fake a loss;
#   * flows follow the SAME absorption rule as shares (a Saturday buy
#     lands on Monday's bar; the first bar's flow is part of the base);
#   * flows are measured in the value series' OWN units — the flat LIVE
#     rate for USD.  A stored-fx flow would leave a phantom FX gain on
#     the buy's bar (the COST side keeps using stored fx; the two sides
#     diverge on purpose, just like the summary strip);
#   * a tx whose value cannot enter the series (dead ticker, missing FX)
#     has its flow excluded too — the MIRROR RULE;
#   * a net-short or emptied base ends the chaining (truncation) — the
#     index is reported WHILE the portfolio had a real, positive base;
#   * nothing computable → index_values null + twrr_pct null (never 0/0).

import json
import math
from datetime import date, timedelta

import pytest

import db
import app as app_module


# ── Local helper ──────────────────────────────────────────────────────

def seed_transaction(ticker="AAPL", date="2026-08-01", price=100.0,
                     qty=10, tx_type="BUY", currency="USD", fx_rate=None):
    """Insert a ledger row through the db layer (never raw SQL)."""
    return db.add_transaction(ticker, date, price, qty, currency, tx_type,
                              fx_rate, portfolio_id=1)


# ── The shape of the reply ────────────────────────────────────────────

def test_empty_ledger_shape(client, fake_market):
    """An empty ledger returns the new TWR keys as NULL — "nothing to
    measure" — alongside the empty arrays the frontend already knows."""
    res = client.get("/api/portfolio/history")
    assert res.status_code == 200
    assert res.get_json() == {
        "labels": [], "values": [], "costs": [],
        "index_values": None, "twrr_pct": None,
    }


# ── The motivating cases ──────────────────────────────────────────────

def test_buy_at_unchanged_price_is_zero_twr(client, fake_market):
    """THE user's example: hold $1k of AAPL, buy ANOTHER $1k at an
    unchanged price. A contribution must add ZERO return — its flow
    exactly cancels the value the series added — while a naive
    (last−first)/first would scream 100% (a fake gain).
        08-28: buy 10 @ 100        V = 1000
        08-31: buy 10 @ 100 (flat) V = 2000, F = +1000
        r = (2000 − 1000 − 1000) / 1000 = 0 → index [100, 100]"""
    seed_transaction(ticker="AAPL", date="2026-08-28", qty=10,
                     currency="CAD")
    seed_transaction(ticker="AAPL", date="2026-08-31", qty=10,
                     currency="CAD")
    fake_market.histories["AAPL"] = {
        "2026-08-28": 100.0, "2026-08-31": 100.0,
    }

    body = client.get("/api/portfolio/history?period=5D").get_json()
    assert body["index_values"] == [100.0, 100.0]
    assert body["twrr_pct"] == 0.0


def test_deposit_after_gain_not_diluted(client, fake_market):
    """Deposits must NOT dilute a real run — the whole point of TWR.
    Buy $1k, watch it double, then inject $2k at the doubled price
    (flat thereafter). The money-weighted cost-basis % reads +33%
    (4000 value / 3000 cost); TWR honestly says +100%: the $2k never
    performed, but that must not drag the ORIGINAL gain down.
        08-28: buy 10 @ 100     V = 1000
        09-01: close 200        V = 2000, no flow  → r = +100%
        09-02: buy 10 @ 200     V = 4000, F = +2000 → r = 0
        09-03: flat 200         V = 4000            → r = 0
        index [100, 200, 200, 200], twrr = +100%"""
    seed_transaction(ticker="AAPL", date="2026-08-28", qty=10,
                     currency="CAD")
    seed_transaction(ticker="AAPL", date="2026-09-02", qty=10,
                     currency="CAD", price=200.0)
    fake_market.histories["AAPL"] = {
        "2026-08-28": 100.0, "2026-09-01": 200.0,
        "2026-09-02": 200.0, "2026-09-03": 200.0,
    }

    body = client.get("/api/portfolio/history?period=5D").get_json()
    assert body["index_values"] == [100.0, 200.0, 200.0, 200.0]
    assert body["twrr_pct"] == 100.0


def test_withdrawal_doesnt_look_like_loss(client, fake_market):
    """A withdrawal (sell) must not fake a loss. Selling shares whose
    price has not moved recovers cash that exactly cancels the value it
    removed — the productive base shrinks but the return stays 0%.
        08-28: buy 10 @ 100        V = 1000
        08-31: sell 5 @ 100 (flat) V = 500, F = −500
        09-01: flat               V = 500
        r1 = (500 + 500 − 1000) / 1000 = 0 → index flat 100"""
    seed_transaction(ticker="AAPL", date="2026-08-28", qty=10,
                     currency="CAD")
    seed_transaction(ticker="AAPL", date="2026-08-31", qty=5,
                     tx_type="SELL", currency="CAD")
    fake_market.histories["AAPL"] = {
        "2026-08-28": 100.0, "2026-08-31": 100.0, "2026-09-01": 100.0,
    }

    body = client.get("/api/portfolio/history?period=5D").get_json()
    assert body["index_values"] == [100.0, 100.0, 100.0]
    assert body["twrr_pct"] == 0.0


# ── Flow timing = share timing (the absorption rules) ─────────────────

def test_first_bar_flow_absorbed_into_base(client, fake_market):
    """A flow absorbed at the FIRST bar is part of the base — the series
    starts at the first transaction date, so its value already carries
    the deposit. Removing it again would double-report the return.
        08-28: buy 10 @ 100 → closes 100→110 → V [1000, 1100]
        F_0 ignored → r = (1100 − 1000)/1000 = +10% → index [100, 110]"""
    seed_transaction(ticker="AAPL", date="2026-08-28", qty=10,
                     currency="CAD")
    fake_market.histories["AAPL"] = {
        "2026-08-28": 100.0, "2026-08-31": 110.0,
    }

    body = client.get("/api/portfolio/history?period=5D").get_json()
    assert body["index_values"] == pytest.approx([100.0, 110.0])
    assert body["twrr_pct"] == pytest.approx(10.0)


def test_weekend_buy_flow_lands_next_bar(client, fake_market):
    """A Saturday buy lands on MONDAY's bar for its flow AND its shares
    (the same pointer rule the qty fold uses) — a weekend contribution
    cannot leak into Friday's return.
        08-27 buy 5 @ 100; 08-29 (Sat) buy 5 @ 100
        labels 08-28, 08-31; V [500, 1000]; F_31 = +500
        r = (1000 − 500 − 500)/500 = 0 → flat index"""
    seed_transaction(ticker="AAPL", date="2026-08-27", qty=5,
                     currency="CAD")
    seed_transaction(ticker="AAPL", date="2026-08-29", qty=5,
                     currency="CAD")
    fake_market.histories["AAPL"] = {
        "2026-08-28": 100.0, "2026-08-31": 100.0,
    }

    body = client.get("/api/portfolio/history?period=5D").get_json()
    assert body["index_values"] == [100.0, 100.0]
    assert body["twrr_pct"] == 0.0


# ── The FX divergence (flows vs costs, live vs stored) ─────────────────

def test_usd_flow_uses_live_rate_not_stored_fx(client, fake_market):
    """THE differentiator: flows are measured in the value series' OWN
    units — the flat LIVE rate — so removing a USD buy's principal
    exactly cancels what the series added. The COST side keeps its
    stored frozen rate. Both are correct; they answer different
    questions, and the divergence is under test.
        stored fx = 1.4 (the frozen fact, for COSTS), live USDCAD = 1.5
        08-28 buy 10 @ 100: value 10×100×1.5 = 1500, cost 10×100×1.4 = 1400
        08-31 buy 10 @ 100: value 20×100×1.5 = 3000, cost 2800,
                            F = +10×100×1.5 = 1500 (LIVE)
        r = (3000 − 1500 − 1500)/1500 = 0 → flat index, twrr = 0
        (a stored-fx flow of 1400 would compute r = +6.7% — the phantom
        FX gain this test exists to forbid.)"""
    seed_transaction(ticker="AAPL", date="2026-08-28", qty=10,
                     currency="USD", fx_rate=1.4)
    seed_transaction(ticker="AAPL", date="2026-08-31", qty=10,
                     currency="USD", fx_rate=1.4)
    fake_market.histories["AAPL"] = {
        "2026-08-28": 100.0, "2026-08-31": 100.0,
    }
    fake_market.fx_rates["USDCAD"] = 1.5

    body = client.get("/api/portfolio/history?period=5D").get_json()
    assert body["values"] == [1500.0, 3000.0]   # live rate
    assert body["costs"] == [1400.0, 2800.0]    # stored rate
    assert body["index_values"] == [100.0, 100.0]
    assert body["twrr_pct"] == 0.0


# ── The mirror rule (no value in the series → no flow out) ─────────────

def test_usd_flow_excluded_when_no_live_rate(client, fake_market):
    """No live USDCAD answer → the USD ticker's value cannot enter the
    series, so its flow must NOT be removed either (removing a principal
    that never entered would fake a loss). All-zero values → no positive
    base → null index, null pct. Never 0/0. (Costs still count the
    stored fact — that side is unaffected by FX availability.)"""
    seed_transaction(ticker="AAPL", date="2026-08-28", qty=10,
                     currency="USD", fx_rate=1.4)
    fake_market.histories["AAPL"] = {
        "2026-08-28": 110.0, "2026-08-31": 120.0,
    }
    # No fx_rates["USDCAD"] → live_rate unavailable

    body = client.get("/api/portfolio/history?period=5D").get_json()
    assert body["values"] == [0.0, 0.0]          # value side: 0
    assert body["costs"] == [1400.0, 1400.0]     # cost side: frozen fact
    assert body["index_values"] is None
    assert body["twrr_pct"] is None


def test_dead_ticker_flow_excluded_mirror_rule(client, monkeypatch):
    """The mirror rule against a dead ticker: BAD's history fetch raises
    → it contributes 0 to values AND its buy contributes 0 to flows.
    Removing a flow for value that never entered the series would fake a
    loss. TWR therefore computes over AAPL alone.
        AAPL: values [1100, 1200]; BAD: value 0 AND flow 0
        r = (1200 − 1100)/1100 ≈ 9.09% → index ≈ [100, 109.09]"""
    seed_transaction(ticker="AAPL", date="2026-08-28", qty=10,
                     currency="CAD")
    seed_transaction(ticker="BAD", date="2026-08-28", qty=10,
                     currency="CAD")

    def fake_get_history(symbol, period):
        if symbol == "BAD":
            raise ValueError("delisted (fake)")
        return {"2026-08-28": 110.0, "2026-08-31": 120.0}

    monkeypatch.setattr(app_module, "get_history", fake_get_history)

    body = client.get("/api/portfolio/history?period=5D").get_json()
    assert body["values"] == [1100.0, 1200.0]
    assert body["costs"] == [2000.0, 2000.0]     # cost keeps BAD — a fact
    assert body["index_values"] == pytest.approx(
        [100.0, 100.0 + 100.0 / 11.0])
    assert body["twrr_pct"] == pytest.approx(100.0 / 11.0)


def test_delisted_before_window_flow_excluded(client, fake_market):
    """The mirror rule, second hole: a ticker whose history is NON-EMPTY
    but entirely BEFORE the label window (delisted before the chart
    starts; another holding anchors the labels). Its bars are all trimmed
    away, so it contributes 0 to values — its buy must contribute 0 to
    flows too, or the "returned" money fakes a loss (measured −40% on a
    true +10% portfolio against the buggy build).
        AAPL: buy 10 @ 100 on 09-01, price 100 → 110
        DEAD: buy 10 @ 50  on 09-03, delisted 08-26 (pre-window history)
        buggy: r_09-03 = (1100 − 500 − 1100)/1100 → index dips to 60
        fixed: DEAD never flowable → index [100, 110, 110, 110] = +10%"""
    seed_transaction(ticker="AAPL", date="2026-09-01", qty=10,
                     currency="CAD")
    seed_transaction(ticker="DEAD", date="2026-09-03", price=50.0, qty=10,
                     currency="CAD")
    fake_market.histories["AAPL"] = {
        "2026-09-01": 100.0, "2026-09-02": 110.0,
        "2026-09-03": 110.0, "2026-09-04": 110.0,
    }
    # Non-empty history — but every bar predates the window's first
    # label (09-01, the first transaction's date).
    fake_market.histories["DEAD"] = {
        "2026-08-25": 60.0, "2026-08-26": 60.0,
    }

    body = client.get("/api/portfolio/history?period=5D").get_json()
    assert body["labels"] == ["2026-09-01", "2026-09-02",
                              "2026-09-03", "2026-09-04"]
    assert body["values"] == [1000.0, 1100.0, 1100.0, 1100.0]
    assert body["costs"] == [1000.0, 1000.0, 1500.0, 1500.0]  # paid = fact
    assert body["index_values"] == pytest.approx(
        [100.0, 110.0, 110.0, 110.0])
    assert body["twrr_pct"] == pytest.approx(10.0)


def test_flow_deferred_until_symbol_first_prices(client, fake_market):
    """Roadmap #14: MSFT's first in-window bar (09-01) lands AFTER its
    buy's absorption label (08-31). Its flow must NOT be removed on
    08-31 while MSFT still contributes 0 — that removal would drive r to
    −100% and truncate the whole index (the buggy build returns None).
    The pending flow flushes on 09-01, the first bar MSFT prices.

        08-28 buy AAPL 10 @ 100 (CAD)  AAPL closes 100
        08-31 buy MSFT 10 @ 100 (CAD)  AAPL 100; MSFT has no bar → 0
        09-01                          AAPL 100 + MSFT 100 = 2000
        values [1000, 1000, 2000]; flows [1000, 0, 1000]
        r1 = (1000 − 0 − 1000)/1000 = 0
        r2 = (2000 − 1000 − 1000)/1000 = 0 → index [100, 100, 100]"""
    seed_transaction(ticker="AAPL", date="2026-08-28", qty=10,
                     currency="CAD")
    seed_transaction(ticker="MSFT", date="2026-08-31", qty=10,
                     currency="CAD")
    fake_market.histories["AAPL"] = {
        "2026-08-28": 100.0, "2026-08-31": 100.0, "2026-09-01": 100.0,
    }
    fake_market.histories["MSFT"] = {"2026-09-01": 100.0}

    body = client.get("/api/portfolio/history?period=5D").get_json()
    assert body["labels"] == ["2026-08-28", "2026-08-31", "2026-09-01"]
    assert body["values"] == [1000.0, 1000.0, 2000.0]
    assert body["costs"] == [1000.0, 2000.0, 2000.0]
    assert body["index_values"] == [100.0, 100.0, 100.0]
    assert body["twrr_pct"] == 0.0


def test_deferred_flow_flushed_once_on_first_price(client, fake_market):
    """The pending flow must be removed exactly once, at the first measured
    price, and must not leave a permanent phantom. Non-zero return so a
    missing flush or a double flush both change the answer.

        08-28 buy AAPL 10 @ 100 (CAD); AAPL 100
        08-31 buy MSFT 10 @ 100 (CAD); AAPL 110; MSFT no bar → 0
        09-01 AAPL 121 + MSFT 110 = 2310; MSFT's +1000 flow flushes
        r1 = (1100 − 0 − 1000)/1000       = 0.10   → index 110
        r2 = (2310 − 1000 − 1100)/1100    = 0.1909 → index 131 = +31%"""
    seed_transaction(ticker="AAPL", date="2026-08-28", qty=10,
                     currency="CAD")
    seed_transaction(ticker="MSFT", date="2026-08-31", qty=10,
                     currency="CAD")
    fake_market.histories["AAPL"] = {
        "2026-08-28": 100.0, "2026-08-31": 110.0, "2026-09-01": 121.0,
    }
    fake_market.histories["MSFT"] = {"2026-09-01": 110.0}

    body = client.get("/api/portfolio/history?period=5D").get_json()
    assert body["values"] == [1000.0, 1100.0, 2310.0]
    assert body["index_values"] == pytest.approx([100.0, 110.0, 131.0])
    assert body["twrr_pct"] == pytest.approx(31.0)


def test_sell_to_zero_flow_removed_on_zero_bar(client, fake_market):
    """REGRESSION LOCK (passes before and after #14): when a sell takes the
    position to 0, the symbol contributes no value that bar but DOES have a
    carried-forward close, so its negative flow must still be removed — a
    full withdrawal reads 0%, then the empty base truncates the chain.

        08-28 buy 10 @ 100        V = 1000
        08-31 sell 10 @ 100       V = 0, F = −1000
        r1 = (0 + 1000 − 1000)/1000 = 0 → index [100, 100], then V=0 stops."""
    seed_transaction(ticker="AAPL", date="2026-08-28", qty=10,
                     currency="CAD")
    seed_transaction(ticker="AAPL", date="2026-08-31", qty=10,
                     tx_type="SELL", currency="CAD")
    fake_market.histories["AAPL"] = {
        "2026-08-28": 100.0, "2026-08-31": 100.0, "2026-09-01": 100.0,
    }

    body = client.get("/api/portfolio/history?period=5D").get_json()
    assert body["values"] == [1000.0, 0.0, 0.0]
    assert body["index_values"] == [100.0, 100.0]
    assert len(body["index_values"]) < len(body["labels"])
    assert body["twrr_pct"] == 0.0


def test_1d_deferred_flow_flushes_at_symbol_first_bar(client, fake_market):
    """REGRESSION LOCK for the intraday (1D) branch of the #14 fix. Both
    buys absorb at today's FIRST bar (the intraday rule), but MSFT prints
    no 09:30 bar — its first bar is 10:00. Its flow must stay pending and
    flush at 10:00, the bar its value enters. The old build released every
    1D flow onto the ignored bar 0, so it never removed MSFT's entry where
    its value arrived — the whole $1000 read as a fake intraday gain.

        (both bought today @ 100)   AAPL 10, MSFT 10
        AAPL history: 09:30=100, 09:35=110; MSFT history: 10:00=100
        V [1000, 1100, 2100]; F [2000, 0, 1000]
        r1 = (1100 − 0 − 1000)/1000     = 0.10 → index 110
        r2 = (2100 − 1000 − 1100)/1100  = 0    → index [100, 110, 110]
        (the old build removes no flow on 10:00 → index 210, a fake +110%)"""
    today = date.today().isoformat()
    seed_transaction(ticker="AAPL", date=today, qty=10, currency="CAD")
    seed_transaction(ticker="MSFT", date=today, qty=10, currency="CAD")
    fake_market.histories["AAPL"] = {
        f"{today} 09:30": 100.0, f"{today} 09:35": 110.0,
    }
    fake_market.histories["MSFT"] = {f"{today} 10:00": 100.0}

    body = client.get("/api/portfolio/history?period=1D").get_json()
    assert body["labels"] == [
        f"{today} 09:30", f"{today} 09:35", f"{today} 10:00",
    ]
    assert body["values"] == [1000.0, 1100.0, 2100.0]
    assert body["costs"] == [2000.0, 2000.0, 2000.0]
    assert body["index_values"] == pytest.approx([100.0, 110.0, 110.0])
    assert body["twrr_pct"] == pytest.approx(10.0)


# ── Truncation (honest degradation) ───────────────────────────────────

def test_short_truncates_index(client, fake_market):
    """An oversell opens a short (negative net qty) → the series turns
    negative → chaining STOPS at the first non-positive base, leaving a
    TRUNCATED index (shorter than labels). Performance is reported WHILE
    the portfolio had a real, positive base — never a sign-flipped fake.
        08-28 buy  5 @ 100          V = 500
        09-01 sell 10 @ 100         V = −500, F = −1000
        r_09-01 = (−500 + 1000 − 500)/500 = 0  (base still 500 > 0)
        next base −500 ≤ 0 → STOP. index [100, 100, 100] over 4 labels."""
    seed_transaction(ticker="AAPL", date="2026-08-28", qty=5,
                     currency="CAD")
    seed_transaction(ticker="AAPL", date="2026-09-01", qty=10,
                     tx_type="SELL", currency="CAD")
    fake_market.histories["AAPL"] = {
        "2026-08-28": 100.0, "2026-08-31": 100.0,
        "2026-09-01": 100.0, "2026-09-02": 100.0,
    }

    body = client.get("/api/portfolio/history?period=5D").get_json()
    assert body["labels"] == ["2026-08-28", "2026-08-31",
                              "2026-09-01", "2026-09-02"]
    assert body["index_values"] == [100.0, 100.0, 100.0]  # truncated
    assert len(body["index_values"]) < len(body["labels"])
    assert body["twrr_pct"] == 0.0


def test_all_unpriced_nulls_index(client, monkeypatch):
    """The ONLY ticker's history fetch fails → the label union is empty,
    so the route returns EMPTY arrays (same shape as an empty ledger) and
    the TWR keys are null — nothing to measure, never a 0/0 NaN."""
    seed_transaction(ticker="AAPL", date="2026-08-28", qty=10,
                     currency="CAD")

    def fake_get_history(symbol, period):
        raise ValueError("delisted (fake)")

    monkeypatch.setattr(app_module, "get_history", fake_get_history)

    res = client.get("/api/portfolio/history?period=5D")
    assert res.status_code == 200
    assert res.get_json() == {
        "labels": [], "values": [], "costs": [],
        "index_values": None, "twrr_pct": None,
        # No market axis + a transaction on/before today = unavailable.
        "valuation_status": "unavailable",
    }
    assert res.headers["Cache-Control"] == "no-store"


def test_all_unpriced_intraday_returns_empty_shape(client, monkeypatch):
    """The 1D path must handle an empty label union just like daily paths."""
    seed_transaction(ticker="AAPL", date=date.today().isoformat(), qty=10,
                     currency="CAD")

    def fake_get_history(symbol, period):
        raise ValueError("delisted (fake)")

    monkeypatch.setattr(app_module, "get_history", fake_get_history)
    res = client.get("/api/portfolio/history?period=1D")
    assert res.status_code == 200
    assert res.get_json() == {
        "labels": [], "values": [], "costs": [],
        "index_values": None, "twrr_pct": None,
        # No market axis + a transaction on/before today = unavailable.
        "valuation_status": "unavailable",
    }
    assert res.headers["Cache-Control"] == "no-store"


# ── Intraday (1D) degenerates naturally ───────────────────────────────

def test_1d_degenerates_to_simple_return(client, fake_market):
    """Intraday (1D): every transaction applies at today's FIRST bar, so
    all flows land on bar 0 and are absorbed into the base — TWR
    degenerates to the simple rebased return with ZERO special-casing.
        10 @ 100 today; intraday closes 100→110 → index [100, 110]"""
    today = date.today().isoformat()
    seed_transaction(ticker="AAPL", date=today, qty=10, currency="CAD")
    fake_market.histories["AAPL"] = {
        f"{today} 09:30": 100.0, f"{today} 09:35": 110.0,
    }

    body = client.get("/api/portfolio/history?period=1D").get_json()
    assert body["index_values"] == pytest.approx([100.0, 110.0])
    assert body["twrr_pct"] == pytest.approx(10.0)


# ── Regression: the shipped value/cost math is undisturbed ────────────

def test_values_and_costs_unchanged(client, fake_market):
    """The TWR work must NOT disturb the shipped value and cost
    arithmetic — two tickers, exact floats, as a multi-ticker base the
    index chains over.
        AAPL 10 @ 100, MSFT 5 @ 200 (both 08-28, absorbed into bar 0)
        values [2000, 2150]; costs [2000, 2000]
        r = (2150 − 2000)/2000 = +7.5% → index [100, 107.5]"""
    seed_transaction(ticker="AAPL", date="2026-08-28", qty=10,
                     currency="CAD")
    seed_transaction(ticker="MSFT", date="2026-08-28", qty=5,
                     currency="CAD", price=200.0)
    fake_market.histories["AAPL"] = {
        "2026-08-28": 100.0, "2026-08-31": 110.0,
    }
    fake_market.histories["MSFT"] = {
        "2026-08-28": 200.0, "2026-08-31": 210.0,
    }

    body = client.get("/api/portfolio/history?period=5D").get_json()
    assert body["values"] == [2000.0, 2150.0]
    assert body["costs"] == [2000.0, 2000.0]
    assert body["index_values"] == [100.0, 107.5]
    assert body["twrr_pct"] == pytest.approx(7.5)


# ── Leading zero bars: the chain starts at the first positive base ─────

def twr(values, flows):
    """Direct access to the pure chaining helper."""
    return app_module._time_weighted_return(values, flows)


def test_first_positive_base_skips_leading_zero_bars():
    """A leading $0 bar (a cross-market holiday: the first held ticker
    printed no bar, so only the OTHER market's date exists) must not null
    the whole index. The chain starts at the first bar with a positive
    value; that bar's flow is the base, exactly like bar 0's. The skipped
    bars stay in the series as `None`, so the index aligns 1:1 with the
    labels/values arrays the chart draws."""
    index, pct = twr([0.0, 100.0, 110.0], [0.0, 100.0, 0.0])
    assert index[0] is None
    assert index[1:] == pytest.approx([100.0, 110.0])
    assert pct == pytest.approx(10.0)


def test_first_positive_base_can_start_later():
    index, pct = twr([0.0, 0.0, 100.0, 110.0], [0.0, 0.0, 100.0, 0.0])
    assert index[:2] == [None, None]
    assert index[2:] == pytest.approx([100.0, 110.0])
    assert pct == pytest.approx(10.0)


def test_all_zero_values_are_still_null():
    assert twr([0.0, 0.0, 0.0], [0.0, 0.0, 0.0]) == (None, None)


def test_flows_before_the_base_bar_are_ignored():
    """A flow recorded before the first positive base belongs to a base
    that never entered the series; it must not affect the chain."""
    index, pct = twr([0.0, 100.0, 110.0], [50.0, 100.0, 0.0])
    assert index[0] is None
    assert index[1:] == pytest.approx([100.0, 110.0])
    assert pct == pytest.approx(10.0)


def test_one_positive_bar_leaves_nothing_to_chain():
    assert twr([0.0, 5.0], [0.0, 5.0]) == (None, None)


def test_shifted_base_without_two_bars_is_still_null():
    """The `len(chained) < 2` guard runs BEFORE any leading padding: a
    shifted base whose very next bar breaks the chain has nothing to
    report and must stay (None, None), not [None, None]."""
    assert twr([0.0, 0.0, 100.0, 0.0],
               [0.0, 0.0, 100.0, 0.0]) == (None, None)


def test_truncation_still_applies_after_a_shifted_base():
    """A later withdrawal that empties the base still truncates: only the
    prices measured while the portfolio had a positive base are reported,
    with the skipped leading bar still padded as `None`."""
    index, pct = twr([0.0, 100.0, 110.0, 120.0], [0.0, 100.0, 0.0, 500.0])
    assert index[0] is None
    assert index[1:] == pytest.approx([100.0, 110.0])
    assert pct == pytest.approx(10.0)


def test_bar_zero_base_behavior_is_unchanged():
    index, pct = twr([100.0, 110.0], [100.0, 0.0])
    assert index == pytest.approx([100.0, 110.0])
    assert pct == pytest.approx(10.0)


def test_cross_market_holiday_leading_bar_is_trimmed(client, fake_market):
    """End to end: AAPL has no bar on the first date (its market was closed;
    the date came from RY.TO's market), so pricing that label would show a
    partial portfolio worth 0 and then jump to the real value. The axis
    must start on the first fully-priced bar instead — no leading drop."""
    seed_transaction(ticker="AAPL", date="2026-11-27", qty=10,
                     currency="CAD")
    seed_transaction(ticker="RY.TO", date="2026-11-30", qty=10,
                     currency="CAD", price=50.0)
    fake_market.histories["AAPL"] = {
        "2026-11-30": 100.0, "2026-12-01": 110.0,
    }
    fake_market.histories["RY.TO"] = {
        "2026-11-27": 50.0, "2026-11-30": 52.0, "2026-12-01": 53.0,
    }

    body = client.get("/api/portfolio/history?period=1M").get_json()
    assert body["labels"] == ["2026-11-30", "2026-12-01"]
    assert body["values"] == pytest.approx([1520.0, 1630.0])
    assert body["index_values"] == pytest.approx([100.0, 1630 / 1520 * 100])
    assert body["twrr_pct"] == pytest.approx(110 / 1520 * 100)


# ── The leading trim must not blank a chart on a data gap ─────────────

def test_sparse_daily_history_does_not_blank_the_chart(client, fake_market):
    """REGRESSION: a held ticker whose DAILY history starts only on the
    window's last date (a stale/renamed symbol, a thin-data provider gap)
    is not a market holiday. Waiting for it must not trim the whole series
    away — a one-point (or empty) daily chart reads as blank and makes TWR
    null, while the same ticker's hourly data kept 1M healthy.

        AAPL prints Aug 10/11/12 and Nov 9; SPARSE only Nov 9.
        Start at Aug 10 (old forward-fill/0 behavior); the last bar still
        prices SPARSE, and TWR stays computable.
    """
    seed_transaction(ticker="AAPL", date="2026-01-01", qty=10,
                     currency="CAD")
    seed_transaction(ticker="SPARSE", date="2026-01-01", qty=10,
                     currency="CAD", price=50.0)
    fake_market.histories["AAPL"] = {
        "2026-08-10": 100.0, "2026-08-11": 101.0,
        "2026-08-12": 102.0, "2026-11-09": 110.0,
    }
    fake_market.histories["SPARSE"] = {"2026-11-09": 50.0}

    body = client.get("/api/portfolio/history?period=3M").get_json()
    assert body["labels"] == [
        "2026-08-10", "2026-08-11", "2026-08-12", "2026-11-09",
    ]
    assert body["values"] == pytest.approx([1000.0, 1010.0, 1020.0, 1600.0])
    assert body["twrr_pct"] is not None


def test_leading_trim_keeps_at_least_two_points(client, fake_market):
    """The trim must stop rather than leave a single plotted point. A
    ticker that first prices on the second-to-last label (inside the
    holiday grace) is allowed to shift the start by one bar, never to
    collapse the chart."""
    seed_transaction(ticker="AAPL", date="2026-01-01", qty=10,
                     currency="CAD")
    seed_transaction(ticker="LATE", date="2026-01-01", qty=10,
                     currency="CAD", price=50.0)
    fake_market.histories["AAPL"] = {
        "2026-08-10": 100.0, "2026-08-11": 101.0, "2026-08-12": 102.0,
    }
    fake_market.histories["LATE"] = {"2026-08-12": 50.0}

    body = client.get("/api/portfolio/history?period=3M").get_json()
    assert body["labels"] == ["2026-08-11", "2026-08-12"]
    assert body["twrr_pct"] is not None


@pytest.mark.parametrize("first_bar,expected_first", [
    ("2026-08-17", "2026-08-17"),   # exactly 7 days later: inside grace, wait
    ("2026-08-18", "2026-08-10"),   # 8 days later: data gap, start at once
])
def test_leading_trim_grace_boundary(client, fake_market, first_bar,
                                     expected_first):
    """The 7-day grace is inclusive: a first bar exactly a week after the
    axis start still counts as a holiday gap, and 8+ days falls back to
    the old contributes-0 behavior (no trim)."""
    seed_transaction(ticker="AAPL", date="2026-01-01", qty=10,
                     currency="CAD")
    seed_transaction(ticker="LATE", date="2026-01-01", qty=10,
                     currency="CAD", price=50.0)
    labels = ["2026-08-10", "2026-08-11", "2026-08-12", "2026-08-13",
              "2026-08-14", "2026-08-17", "2026-08-18"]
    fake_market.histories["AAPL"] = {label: 100.0 for label in labels}
    fake_market.histories["LATE"] = {first_bar: 50.0}

    body = client.get("/api/portfolio/history?period=3M").get_json()
    assert body["labels"][0] == expected_first
    assert body["twrr_pct"] is not None


# ── State transitions: fractional closes, reopens, trapped flows ──────

def test_fractional_close_does_not_blow_up_twr(client, fake_market):
    """A position sold to a zero quantity with fractional trades can leave
    a floating-point crumb: 0.1 + 0.2 − 0.3 ≈ 5.6e-17 shares. That crumb
    is not a holding. The closed bar must be worth exactly $0, and the
    next day's real $100 position must not be measured against a crumb
    (the +180-quadrillion-percent blow-up).
        A: BUY 0.1 @ 100, BUY 0.2 @ 100, SELL 0.3 @ 120  → flat, $0
        B: BUY 10 @ 10 next day, then 11 → values [0, 100, 110]"""
    seed_transaction(ticker="A", date="2026-08-28", price=100.0, qty=0.1,
                     currency="CAD")
    seed_transaction(ticker="A", date="2026-08-28", price=100.0, qty=0.2,
                     currency="CAD")
    seed_transaction(ticker="A", date="2026-08-28", price=120.0, qty=0.3,
                     tx_type="SELL", currency="CAD")
    seed_transaction(ticker="B", date="2026-08-31", price=10.0, qty=10.0,
                     currency="CAD")
    fake_market.histories["A"] = {"2026-08-28": 100.0}
    fake_market.histories["B"] = {
        "2026-08-31": 10.0, "2026-09-01": 11.0,
    }

    body = client.get("/api/portfolio/history?period=1M").get_json()
    assert body["values"][0] == 0.0
    assert body["values"] == pytest.approx([0.0, 100.0, 110.0])
    assert body["index_values"] is not None
    assert body["index_values"][0] is None
    assert body["index_values"][1:] == pytest.approx([100.0, 110.0])
    assert body["twrr_pct"] == pytest.approx(10.0)
    # The sell's recouped cash stays a ledger fact at zero quantity
    # (+10 +20 −36 = −6), so the cost line keeps the realized trade.
    assert body["costs"] == pytest.approx([-6.0, 94.0, 94.0])
    # A closed position that prints no later bar is not unpriced.
    assert "valuation_status" not in body
    assert "unpriced_symbols" not in body


def test_reopened_position_ignores_stale_pre_close_price(client, fake_market):
    """Closing a position must forget its carried-forward close. When it
    is re-bought later on a label where it prints no fresh bar, it
    contributes 0 — it must NOT be valued at the stale close from before
    the sale (which would fake a fresh $1,000 position and a distorted
    TWR). B keeps printing so the labels keep coming."""
    seed_transaction(ticker="A", date="2026-08-28", price=100.0, qty=10.0,
                     currency="CAD")
    seed_transaction(ticker="A", date="2026-08-31", price=200.0, qty=10.0,
                     tx_type="SELL", currency="CAD")
    seed_transaction(ticker="A", date="2026-09-02", price=300.0, qty=10.0,
                     currency="CAD")
    seed_transaction(ticker="B", date="2026-08-28", price=10.0, qty=10.0,
                     currency="CAD")
    fake_market.histories["A"] = {
        "2026-08-28": 100.0, "2026-08-31": 200.0,
    }
    fake_market.histories["B"] = {
        day: 10.0 for day in (
            "2026-08-28", "2026-08-31", "2026-09-01",
            "2026-09-02", "2026-09-03",
        )
    }

    body = client.get("/api/portfolio/history?period=1M").get_json()
    assert body["values"] == pytest.approx([1100.0, 100.0, 100.0,
                                            100.0, 100.0])
    # The sale is a withdrawal on its own bar: +100% on A's $1,000 in a
    # $1,100 base = +90.9%. The re-buy (flow pending, no fresh price) must
    # leave that chain flat, not truncate it.
    assert body["index_values"][0] == pytest.approx(100.0)
    assert body["index_values"][1:] == pytest.approx([2100.0 / 11.0] * 4)
    assert body["twrr_pct"] == pytest.approx(2100.0 / 11.0 - 100.0)


def test_same_day_round_trip_does_not_trap_pending_flows(client, fake_market):
    """A BUY and SELL that net to zero on a ticker with no bar that day
    must not leave cash flows waiting for a later price. Otherwise the
    round-trip's flows flush on the future BUY's bar and fake a return.
    B keeps the portfolio priced while A is flat."""
    seed_transaction(ticker="B", date="2026-08-28", price=10.0, qty=10.0,
                     currency="CAD")
    seed_transaction(ticker="A", date="2026-08-31", price=100.0, qty=10.0,
                     currency="CAD")
    seed_transaction(ticker="A", date="2026-08-31", price=120.0, qty=10.0,
                     tx_type="SELL", currency="CAD")
    seed_transaction(ticker="A", date="2026-09-02", price=110.0, qty=10.0,
                     currency="CAD")
    fake_market.histories["A"] = {
        "2026-09-02": 110.0, "2026-09-03": 121.0,
    }
    fake_market.histories["B"] = {
        day: 10.0 for day in (
            "2026-08-28", "2026-08-31", "2026-09-01",
            "2026-09-02", "2026-09-03",
        )
    }

    body = client.get("/api/portfolio/history?period=1M").get_json()
    assert body["values"] == pytest.approx([100.0, 100.0, 100.0,
                                            1200.0, 1310.0])
    # Only the later BUY at the ticker's first price is a real flow: the
    # re-buy is flat, then A rises 10% inside a $1,000 portfolio base.
    assert body["index_values"] == pytest.approx(
        [100.0, 100.0, 100.0, 100.0, 1310.0 * 100.0 / 1200.0]
    )
    assert body["twrr_pct"] == pytest.approx(1310.0 / 1200.0 * 100.0 - 100.0)


# ── Leading-trimmed labels must not keep phantom flow/price state ─────

def test_trimmed_bar_round_trip_does_not_distort_twr(client, fake_market):
    """AAPL was bought before the axis start and its first bar is one day
    later, inside the holiday grace, so label L is trimmed while it waits.
    MSFT round-trips on that trimmed L and is re-bought on the first kept
    bar; its first price prints later. The trimmed round-trip's flows must
    be forgotten, not dumped onto the future bar."""
    seed_transaction(ticker="AAPL", date="2026-08-07", price=100.0,
                     qty=10.0, currency="CAD")
    seed_transaction(ticker="MSFT", date="2026-08-10", price=50.0, qty=10.0,
                     currency="CAD")
    seed_transaction(ticker="MSFT", date="2026-08-10", price=60.0, qty=10.0,
                     tx_type="SELL", currency="CAD")
    seed_transaction(ticker="MSFT", date="2026-08-11", price=55.0, qty=10.0,
                     currency="CAD")
    fake_market.histories["AAPL"] = {
        "2026-08-11": 100.0, "2026-08-12": 101.0, "2026-08-13": 102.0,
    }
    fake_market.histories["MSFT"] = {
        "2026-08-10": 50.0, "2026-08-13": 70.0,
    }

    body = client.get("/api/portfolio/history?period=3M").get_json()
    # L (08-10) was trimmed: the kept axis proves it.
    assert body["labels"] == ["2026-08-11", "2026-08-12", "2026-08-13"]
    assert body["labels"][0] == "2026-08-11"
    # MSFT prices 0 on the first two kept bars, then 10 @ 70 = $700 on the
    # last: values 1000 → 1010 → 1720.
    assert body["values"] == pytest.approx([1000.0, 1010.0, 1720.0])
    # Only the re-buy flow (+$550) belongs to MSFT's first priced bar:
    # (1720 − 550 − 1010) / 1010 = +15.84%, after +1% = +17% total.
    # The trimmed round-trip (−$100) must not add to that flow.
    assert body["index_values"] == pytest.approx([100.0, 101.0, 117.0])
    assert body["twrr_pct"] == pytest.approx(17.0)


def test_trimmed_bar_close_and_reopen_does_not_reuse_stale_close(
        client, fake_market):
    """A position priced on a trimmed bar L, sold to zero on trimmed L+1,
    then re-bought on the first kept bar L+2 with no fresh bar must NOT be
    valued at the stale close from L. It contributes 0 and the chart is
    marked partial (B still prices)."""
    seed_transaction(ticker="A", date="2026-08-07", price=100.0, qty=10.0,
                     currency="CAD")
    seed_transaction(ticker="A", date="2026-08-11", price=110.0, qty=10.0,
                     tx_type="SELL", currency="CAD")
    seed_transaction(ticker="A", date="2026-08-12", price=200.0, qty=10.0,
                     currency="CAD")
    seed_transaction(ticker="B", date="2026-08-07", price=10.0, qty=10.0,
                     currency="CAD")
    fake_market.histories["A"] = {
        "2026-08-10": 100.0, "2026-08-11": 110.0,
    }
    fake_market.histories["B"] = {
        "2026-08-12": 10.0, "2026-08-13": 10.0, "2026-08-14": 10.0,
    }

    body = client.get("/api/portfolio/history?period=3M").get_json()
    # L (08-10) and L+1 (08-11) were trimmed; the first kept bar is L+2.
    assert body["labels"] == ["2026-08-12", "2026-08-13", "2026-08-14"]
    assert body["labels"][0] == "2026-08-12"
    # A is held again but has no fresh bar: only B's $100 is priced.
    assert body["values"] == pytest.approx([100.0, 100.0, 100.0])
    assert body.get("valuation_status") in ("partial", "unavailable")
    assert "A" in body.get("unpriced_symbols", [])


# ── Unusable FX rates never reach the JSON payload ───────────────────

BAD_FX_RATES = [
    pytest.param(float("nan"), id="nan"),
    pytest.param(float("inf"), id="inf"),
    pytest.param(0.0, id="zero"),
    pytest.param(-1.0, id="negative"),
]


def _assert_payload_is_strict_json(response):
    body = json.loads(response.data)
    # json.dumps(..., allow_nan=False) raises on NaN/Infinity, which
    # Flask's default encoder happily emits even though JSON forbids it.
    json.dumps(body, allow_nan=False)
    assert b"NaN" not in response.data
    assert b"Infinity" not in response.data
    return body


@pytest.mark.parametrize("rate", BAD_FX_RATES)
def test_unusable_live_fx_rate_contributes_zero(client, fake_market, rate):
    """A live USDCAD rate that is NaN, infinite, or ≤ 0 cannot honestly
    convert a USD holding. The stored rate is NULL so the COST side falls
    back to that same live rate: both costs and values must contribute 0
    instead of leaking NaN/Infinity into the JSON."""
    seed_transaction(ticker="U", date="2026-08-28", price=100.0, qty=10.0,
                     currency="USD", fx_rate=None)
    fake_market.histories["U"] = {
        "2026-08-28": 100.0, "2026-08-31": 110.0,
    }
    fake_market.fx_rates["USDCAD"] = rate

    response = client.get("/api/portfolio/history?period=1M")
    body = _assert_payload_is_strict_json(response)
    assert body["values"] == [0.0, 0.0]
    assert body["costs"] == [0.0, 0.0]
    assert all(math.isfinite(value) for value in body["values"])
    assert all(math.isfinite(cost) for cost in body["costs"])


@pytest.mark.parametrize("rate", BAD_FX_RATES)
def test_unusable_stored_fx_rate_contributes_zero(client, fake_market,
                                                  monkeypatch, rate):
    """A stored transaction rate that is NaN, infinite, or ≤ 0 is not a
    frozen fact we can use: that transaction's cost contributes 0. The
    value side still uses the (valid) live rate.

    SQLite turns a NaN REAL into NULL on insert, so inject the rate into
    the row the route reads to exercise the non-finite path faithfully.
    """
    seed_transaction(ticker="U", date="2026-08-28", price=100.0, qty=10.0,
                     currency="USD", fx_rate=1.2)
    real_get_transactions = db.get_transactions

    def with_bad_stored_rate(portfolio_id):
        rows = real_get_transactions(portfolio_id)
        for row in rows:
            if row["ticker"] == "U":
                row["fx_rate"] = rate
        return rows

    monkeypatch.setattr(db, "get_transactions", with_bad_stored_rate)
    fake_market.histories["U"] = {
        "2026-08-28": 100.0, "2026-08-31": 110.0,
    }
    fake_market.fx_rates["USDCAD"] = 1.25

    response = client.get("/api/portfolio/history?period=1M")
    body = _assert_payload_is_strict_json(response)
    assert body["values"] == pytest.approx([1250.0, 1375.0])
    assert body["costs"] == [0.0, 0.0]
    assert all(math.isfinite(value) for value in body["values"])
    assert all(math.isfinite(cost) for cost in body["costs"])
