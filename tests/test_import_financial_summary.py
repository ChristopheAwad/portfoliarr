# tests/test_import_financial_summary.py
# =======================================
# Tests for the import preview's cost-basis financial summary.
#
# The preview shows how much cost basis (CAD) the valid rows will add.
# Each row uses ITS OWN stored transaction-date fx_rate. Possible
# duplicates count (commit writes them after confirmation); invalid and
# skipped rows do not. If ANY valid row has no honest CAD conversion,
# the total is null and the unconverted count is reported — never a
# partial sum dressed up as the total.

from pathlib import Path
from types import SimpleNamespace

import pytest

import app as app_module
import db


PASTE = "CM\t16 Mar 2026\t132.55\t1.296383"

SAMPLE = (
    "CAGE - CIBC Asset Management Inc. - Avantis CIBC All-equity Asset "
    "Allocation ETF: Bought 0.9167 shares at $23.17 per share "
    "(executed at 2026-10-05)"
)
CAGE_PARTS = (
    "CIBC Asset Management Inc.",
    "Avantis CIBC All-equity Asset Allocation ETF",
)
FBTC_LINE = (
    "FBTC - Fidelity Advantage Bitcoin ETF - Series L: Bought 2 "
    "shares at $30 per share (executed at 2026-09-14)"
)
FBTC_PARTS = ("Fidelity Advantage Bitcoin ETF", "Series L")

ROOT = Path(__file__).resolve().parent.parent
LEDGER_JS = (ROOT / "static" / "js" / "ledger.js").read_text()
STYLE_CSS = (ROOT / "static" / "style.css").read_text()


def make_quote(symbol, currency="USD"):
    return {
        "symbol": symbol,
        "price": 100.0,
        "previous_close": 95.0,
        "currency": currency,
        "change": 5.0,
        "change_pct": 5.263,
    }


@pytest.fixture
def fake_market(monkeypatch):
    quotes = {}
    fx_rates, fx_on = {}, {}
    monkeypatch.setattr(app_module, "get_quote", lambda symbol: quotes[symbol])
    monkeypatch.setattr(app_module, "get_fx_rate",
                        lambda base, target: fx_rates[f"{base}{target}"])
    monkeypatch.setattr(app_module, "get_fx_rate_on",
                        lambda base, target, date_iso:
                            fx_on[(f"{base}{target}", date_iso)])
    return SimpleNamespace(quotes=quotes, fx_rates=fx_rates, fx_on=fx_on)


@pytest.fixture
def fake_resolver(monkeypatch):
    results = {}
    monkeypatch.setattr(
        app_module, "resolve_ws_ticker",
        lambda source, name_parts: results[(source, name_parts)],
    )
    return results


# ── Pure helper ───────────────────────────────────────────────────────

def make_row(price=10.0, qty=2.0, currency="CAD", fx_rate=1.0,
             error=None, skipped=False):
    return {
        "price": price,
        "qty": qty,
        "currency": currency,
        "fx_rate": fx_rate,
        "error": error,
        "skipped": skipped,
    }


def test_helper_empty_returns_zero():
    assert app_module._import_cost_basis_summary([]) == (0.0, 0)


def test_helper_ignores_invalid_and_skipped_rows():
    rows = [
        make_row(price=10.0, qty=2.0),                 # 20 CAD
        make_row(price=99.0, qty=1.0, error="bad"),
        make_row(price=99.0, qty=1.0, skipped=True),
    ]
    assert app_module._import_cost_basis_summary(rows) == (20.0, 0)


def test_helper_uses_each_rows_fx_rate():
    rows = [
        make_row(price=10.0, qty=2.0, currency="USD", fx_rate=1.5),
        make_row(price=5.0, qty=4.0, currency="CAD", fx_rate=1.0),
    ]
    assert app_module._import_cost_basis_summary(rows) == (50.0, 0)


@pytest.mark.parametrize("rate", [None, 0, -1.0, float("inf"),
                                  float("-inf"), float("nan")])
def test_helper_rejects_unusable_fx_rates(rate):
    rows = [
        make_row(price=10.0, qty=2.0),
        make_row(price=10.0, qty=2.0, currency="USD", fx_rate=rate),
    ]
    assert app_module._import_cost_basis_summary(rows) == (None, 1)


def test_helper_rejects_unsupported_or_missing_currency():
    rows = [
        make_row(price=10.0, qty=2.0, currency="EUR", fx_rate=1.2),
        {"price": 10.0, "qty": 2.0, "fx_rate": 1.0,
         "error": None, "skipped": False},
    ]
    assert app_module._import_cost_basis_summary(rows) == (None, 2)


def test_helper_treats_overflow_as_unavailable():
    rows = [
        make_row(price=10.0, qty=2.0),
        make_row(price=1e308, qty=1e308, currency="CAD", fx_rate=1.0),
    ]
    assert app_module._import_cost_basis_summary(rows) == (None, 1)


# ── Preview route ─────────────────────────────────────────────────────

def test_preview_reports_cad_cost_basis(client, fake_market):
    fake_market.quotes["CM.TO"] = make_quote("CM.TO", currency="CAD")
    res = client.post("/api/transactions/import/preview",
                      json={"text": "CM.TO\t16 Mar 2026\t51.20\t100"})
    body = res.get_json()
    assert res.status_code == 200
    assert body["cost_basis_added"] == pytest.approx(5120.0)
    assert body["cost_basis_unavailable_count"] == 0
    assert db.get_transactions(1) == []


def test_preview_sums_mixed_currencies_with_date_rates(client, fake_market):
    fake_market.quotes["CM"] = make_quote("CM", currency="USD")
    fake_market.quotes["CM.TO"] = make_quote("CM.TO", currency="CAD")
    fake_market.fx_on[("USDCAD", "2026-03-16")] = 1.3725
    fake_market.fx_on[("USDCAD", "2026-03-18")] = 1.40
    text = "\n".join([
        PASTE,
        "CM.TO\t17 Mar 2026\t51.20\t100",
        "CM\t18 Mar 2026\t10\t2",
    ])
    res = client.post("/api/transactions/import/preview", json={"text": text})
    body = res.get_json()
    assert res.status_code == 200
    assert body["valid_count"] == 3
    assert body["invalid_count"] == 0
    expected = (132.55 * 1.296383 * 1.3725) + 5120.0 + (10 * 2 * 1.40)
    assert body["cost_basis_added"] == pytest.approx(expected)
    assert body["cost_basis_unavailable_count"] == 0
    assert db.get_transactions(1) == []


def test_preview_includes_possible_duplicates_and_excludes_invalid(
        client, fake_market):
    fake_market.quotes["CM"] = make_quote("CM", currency="USD")
    fake_market.fx_on[("USDCAD", "2026-03-16")] = 1.3725
    db.add_transaction("CM", "2026-03-16", 132.55, 1.296383, "USD",
                       "BUY", 1.3725, fee=None, portfolio_id=1)
    text = PASTE + "\nCM\t2026-03-16\t132.55\t1"
    res = client.post("/api/transactions/import/preview", json={"text": text})
    body = res.get_json()
    assert body["valid_count"] == 1
    assert body["invalid_count"] == 1
    assert body["duplicate_count"] == 1
    assert body["cost_basis_added"] == pytest.approx(
        132.55 * 1.296383 * 1.3725)
    assert body["cost_basis_unavailable_count"] == 0


def test_preview_no_valid_rows_reports_zero(client, fake_market):
    res = client.post("/api/transactions/import/preview", json={"text": PASTE})
    body = res.get_json()
    assert body["valid_count"] == 0
    assert body["cost_basis_added"] == 0.0
    assert body["cost_basis_unavailable_count"] == 0


def test_preview_historical_miss_uses_live_fallback_rate(client, fake_market):
    fake_market.quotes["CM"] = make_quote("CM", currency="USD")
    fake_market.fx_rates["USDCAD"] = 1.50  # no historical entry
    res = client.post("/api/transactions/import/preview",
                      json={"text": PASTE})
    body = res.get_json()
    assert body["valid_count"] == 1
    assert body["rows"][0]["fx_rate"] == 1.50
    assert body["cost_basis_added"] == pytest.approx(
        132.55 * 1.296383 * 1.50)
    assert body["cost_basis_unavailable_count"] == 0


def test_preview_missing_all_fx_nulls_whole_total(client, fake_market):
    fake_market.quotes["CM"] = make_quote("CM", currency="USD")
    fake_market.quotes["CM.TO"] = make_quote("CM.TO", currency="CAD")
    text = PASTE + "\nCM.TO\t17 Mar 2026\t51.20\t100"
    res = client.post("/api/transactions/import/preview", json={"text": text})
    body = res.get_json()
    assert res.status_code == 200
    assert body["valid_count"] == 2
    assert body["rows"][0]["fx_rate"] is None
    assert body["cost_basis_added"] is None
    assert body["cost_basis_unavailable_count"] == 1
    assert db.get_transactions(1) == []


def test_preview_unsupported_currency_nulls_total(client, fake_market):
    fake_market.quotes["CM"] = make_quote("CM", currency="EUR")
    res = client.post("/api/transactions/import/preview",
                      json={"text": PASTE})
    body = res.get_json()
    assert body["valid_count"] == 1
    assert body["rows"][0]["currency"] == "EUR"
    assert body["cost_basis_added"] is None
    assert body["cost_basis_unavailable_count"] == 1


def test_preview_ws_skips_cash_lines_and_sums_mixed_currencies(
        client, fake_market, fake_resolver):
    fake_resolver[("CAGE", CAGE_PARTS)] = "CAGE.TO"
    fake_resolver[("FBTC", FBTC_PARTS)] = "FBTC"
    fake_market.quotes["CAGE.TO"] = make_quote("CAGE.TO", currency="CAD")
    fake_market.quotes["FBTC"] = make_quote("FBTC", currency="USD")
    fake_market.fx_on[("USDCAD", "2026-09-14")] = 1.35
    text = "\n".join([
        "Deposit",
        SAMPLE,
        FBTC_LINE,
    ])
    res = client.post("/api/transactions/import/preview",
                      json={"text": text, "format": "ws"})
    body = res.get_json()
    assert res.status_code == 200
    assert body["valid_count"] == 2
    assert body["skipped_count"] == 1
    assert body["cost_basis_added"] == pytest.approx(
        23.17 * 0.9167 + 30 * 2 * 1.35)
    assert body["cost_basis_unavailable_count"] == 0


def test_preview_bad_body_has_no_summary_fields(client):
    res = client.post("/api/transactions/import/preview",
                      json={"text": "   "})
    assert res.status_code == 400
    assert "cost_basis_added" not in res.get_json()


# ── Commit unchanged ──────────────────────────────────────────────────

def test_commit_reply_has_no_summary_fields_and_still_writes(
        client, fake_market):
    fake_market.quotes["CM"] = make_quote("CM", currency="USD")
    res = client.post("/api/transactions/import/commit",
                      json={"text": PASTE})
    body = res.get_json()
    assert res.status_code == 200
    assert body == {"imported": 1, "failed": []}
    assert "cost_basis_added" not in body
    assert "cost_basis_unavailable_count" not in body
    assert len(db.get_transactions(1)) == 1


# ── Frontend source contracts ─────────────────────────────────────────

def function_body(js, signature):
    start = js.find(signature)
    assert start != -1, f"{signature} not found"
    end = js.find("\n}", start)
    assert end != -1, f"{signature} has no closing brace"
    return js[start:end]


def test_render_import_report_has_exact_summary_guard():
    body = function_body(LEDGER_JS, "function renderImportReport")
    assert '"cost_basis_added" in payload' in body
    assert "payload.valid_count > 0" in body
    assert "import-financial-summary" in body
    assert "formatNumber(payload.cost_basis_added)" in body
    assert "Cost basis added:" in body
    assert "CAD" in body
    assert "\u2014" in body
    assert "cost_basis_unavailable_count" in body
    assert "cannot be converted to CAD" in body


def test_commit_receipt_does_not_render_financial_summary():
    success = function_body(LEDGER_JS, "function showImportSuccess")
    assert "cost_basis" not in success


def test_css_has_financial_summary_rule():
    needle = ".import-financial-summary"
    i = STYLE_CSS.find(needle)
    assert i != -1
    start = STYLE_CSS.find("{", i)
    end = STYLE_CSS.find("}", i)
    rule = STYLE_CSS[start:end + 1]
    assert "font-weight: 600" in rule
    assert "color: var(--text-secondary)" in rule
