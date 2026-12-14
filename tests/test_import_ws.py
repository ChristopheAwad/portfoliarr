# tests/test_import_ws.py
# ========================
# Tests for the WS import format: pure sentence parsing, Yahoo ticker
# resolution, both import routes, and the ledger UI wiring.
#
# Layered like tests/test_import.py:
#   - PARSER UNIT TESTS: the WS sentence becomes the normal import row
#     shape (plus the private fund name the resolver consumes). Bad lines
#     are data with a per-row error, never exceptions.
#   - ROUTE TESTS: the fake market supplies quotes/FX; the Yahoo lookup
#     is patched WHERE app.py USES IT (app_module.resolve_ws_ticker).
#   - UI SOURCE TESTS: selector markup, format in both fetch bodies,
#     stale-preview guards, and format-change resets.

from pathlib import Path
import time
from types import SimpleNamespace

import pytest

import app as app_module
import db


SAMPLE = (
    "CAGE - CIBC Asset Management Inc. - Avantis CIBC All-equity Asset "
    "Allocation ETF: Bought 0.9167 shares at $23.17 per share "
    "(executed at 2026-10-05)"
)
FUND = "Avantis CIBC All-equity Asset Allocation ETF"
CAGE_PARTS = ("CIBC Asset Management Inc.", FUND)
FBTC = (
    "FBTC - Fidelity Advantage Bitcoin ETF - Series L: Bought 1.9503 "
    "shares at $35.89 per share (executed at 2026-09-14)"
)
CGL_C = (
    "CGL.C - BlackRock Asset Management Canada Limited - iShares Gold "
    "Bullion ETF: Bought 0.4019 shares at $49.76 per share "
    "(executed at 2026-09-14)"
)

LEDGER_JS = Path("static/js/ledger.js").read_text()
LEDGER_HTML = Path("templates/ledger.html").read_text()
STYLE_CSS = Path("static/style.css").read_text()


def make_quote(symbol, currency="CAD"):
    return {
        "symbol": symbol,
        "price": 23.17,
        "previous_close": 23.0,
        "currency": currency,
        "change": 0.17,
        "change_pct": 0.739,
    }


def ws_line(source, fund="Some Fund", action="Bought", qty="1",
            price="10", date_="2026-10-05"):
    return (
        f"{source} - Some Issuer - {fund}: {action} {qty} shares at "
        f"${price} per share (executed at {date_})"
    )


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
    state = {"results": {}, "calls": []}

    def resolve(source, name_parts):
        state["calls"].append((source, name_parts))
        result = state["results"][(source, name_parts)]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(app_module, "resolve_ws_ticker", resolve)
    return state


# ── Pure WS parser ────────────────────────────────────────────────────

def test_parse_ws_sample():
    (row,) = app_module.parse_import_text(SAMPLE, "ws")
    assert row == {
        "line": 1,
        "raw": SAMPLE,
        "ticker": "CAGE",
        "transaction_date": "2026-10-05",
        "price": 23.17,
        "qty": 0.9167,
        "transaction_type": "BUY",
        "error": None,
        "_ws_name_parts": CAGE_PARTS,
    }


def test_parse_default_and_explicit_tsv_are_equal():
    text = "CM\t16 Mar 2026\t132.55\t1.296383"
    assert app_module.parse_import_text(text) == \
        app_module.parse_import_text(text, "tsv")


def test_parse_unknown_format_raises_value_error():
    with pytest.raises(ValueError):
        app_module.parse_import_text(SAMPLE, "bogus")


def test_parse_ws_normalizes_ticker_and_outer_space():
    (row,) = app_module.parse_import_text(
        "  cage - Issuer - Fund Name: Bought 1 shares at $10 per share "
        "(executed at 2026-10-05)  ", "ws")
    assert row["ticker"] == "CAGE"
    assert row["price"] == 10.0
    assert row["qty"] == 1.0
    assert row["error"] is None


def test_parse_ws_skips_blank_lines_but_counts_them():
    rows = app_module.parse_import_text("\n\n" + SAMPLE, "ws")
    assert len(rows) == 1
    assert rows[0]["line"] == 3


def test_parse_ws_handles_windows_line_endings():
    rows = app_module.parse_import_text(
        SAMPLE + "\r\n" + ws_line("AAPL", "Apple Inc."), "ws")
    assert len(rows) == 2
    assert rows[1]["ticker"] == "AAPL"
    assert rows[1]["error"] is None


def test_parse_ws_preserves_extra_separator_and_colon_in_fund_name():
    text = (
        "CAGE - Issuer - Avantis: All-Equity - Asset ETF: Bought 1 shares "
        "at $10 per share (executed at 2026-10-05)"
    )
    (row,) = app_module.parse_import_text(text, "ws")
    assert row["_ws_name_parts"] == (
        "Issuer", "Avantis: All-Equity - Asset ETF")
    assert row["error"] is None


def test_parse_ws_fbtc_preserves_all_description_parts():
    (row,) = app_module.parse_import_text(FBTC, "ws")
    assert row["ticker"] == "FBTC"
    assert row["_ws_name_parts"] == (
        "Fidelity Advantage Bitcoin ETF", "Series L")
    assert row["price"] == 35.89
    assert row["qty"] == 1.9503
    assert row["transaction_date"] == "2026-09-14"


def test_parse_ws_dotted_ticker_preserves_parts():
    (row,) = app_module.parse_import_text(CGL_C, "ws")
    assert row["ticker"] == "CGL.C"
    assert row["_ws_name_parts"] == (
        "BlackRock Asset Management Canada Limited",
        "iShares Gold Bullion ETF",
    )
    assert row["error"] is None


@pytest.mark.parametrize("line", [
    "Money transfer into the account (executed at 2026-09-16)",
    "Deposit",
    "Deposit (executed at 2026-09-16)",
    "Withdrawal",
    "Money transfer out of the account (executed at 2026-09-16)",
])
def test_parse_ws_skips_known_account_activity_lines(line):
    (row,) = app_module.parse_import_text(line, "ws")
    assert row["skipped"] is True
    assert row["skip_reason"] == "non-transaction line"
    assert row["error"] is None
    assert row["ticker"] is None


def test_parse_ws_unknown_text_is_not_skipped():
    (row,) = app_module.parse_import_text("Some random note", "ws")
    assert row.get("skipped") is not True
    assert row["error"] is not None


@pytest.mark.parametrize("text", [
    "just a plain line",
    "CAGE - Issuer: Bought 1 shares at $10 per share (executed at 2026-10-05)",
    "CAGE - Fund: Bought 1 shares at $10 per share (executed at 2026-10-05)",
    " - Issuer - Fund: Bought 1 shares at $10 per share (executed at 2026-10-05)",
    "CAGE -  - Fund: Bought 1 shares at $10 per share (executed at 2026-10-05)",
    "CAGE - Issuer - : Bought 1 shares at $10 per share (executed at 2026-10-05)",
    SAMPLE + " trailing",
    SAMPLE + " (fee $1)",
])
def test_parse_ws_rejects_bad_structure(text):
    (row,) = app_module.parse_import_text(text, "ws")
    assert row["error"] is not None
    assert row["ticker"] is None


def test_parse_ws_long_malformed_line_stays_fast():
    text = (
        "CAGE - Issuer - Fund"
        + ": Bought 1 shares at $10 per share (executed at " * 20000
    )
    started = time.perf_counter()
    rows = app_module.parse_import_text(text, "ws")
    assert time.perf_counter() - started < 2.0
    assert len(rows) == 1
    assert rows[0]["error"] is not None


def test_parse_ws_rejects_sold_with_clear_error():
    (row,) = app_module.parse_import_text(
        ws_line("CAGE", action="Sold"), "ws")
    assert row["error"] is not None
    assert "Bought" in row["error"]
    assert "Sold" in row["error"]


@pytest.mark.parametrize("action", ["bought", "BOUGHT", "Action", "Boughts"])
def test_parse_ws_rejects_non_exact_actions(action):
    (row,) = app_module.parse_import_text(
        ws_line("CAGE", action=action), "ws")
    assert row["error"] is not None


def test_parse_ws_accepts_comma_thousands():
    (row,) = app_module.parse_import_text(
        ws_line("CAGE", qty="1,234.5", price="1,004.25"), "ws")
    assert row["qty"] == 1234.5
    assert row["price"] == 1004.25
    assert row["error"] is None


@pytest.mark.parametrize("value", [
    "1,23", ",123", "1,234,56", "1.2.3", ".5", "1e3", "NaN", "Inf",
    "inf", "-inf", "1.2.3.4",
])
def test_parse_ws_rejects_malformed_numbers(value):
    for column in ("qty", "price"):
        kwargs = {"qty": value} if column == "qty" else {"price": value}
        (row,) = app_module.parse_import_text(
            ws_line("CAGE", **kwargs), "ws")
        assert row["error"] is not None
        assert column in row["error"]


@pytest.mark.parametrize("value", ["0", "-1"])
def test_parse_ws_rejects_non_positive_numbers(value):
    for column in ("qty", "price"):
        kwargs = {"qty": value} if column == "qty" else {"price": value}
        (row,) = app_module.parse_import_text(
            ws_line("CAGE", **kwargs), "ws")
        assert row["error"] is not None
        assert column in row["error"]


def test_parse_ws_rejects_overflow_to_infinity():
    for column in ("qty", "price"):
        kwargs = {"qty": "9" * 400} if column == "qty" else {
            "price": "9" * 400}
        (row,) = app_module.parse_import_text(
            ws_line("CAGE", **kwargs), "ws")
        assert row["error"] is not None
        assert "finite" in row["error"]


def test_parse_ws_accepts_leap_day():
    (row,) = app_module.parse_import_text(
        ws_line("CAGE", date_="2024-02-29"), "ws")
    assert row["transaction_date"] == "2024-02-29"
    assert row["error"] is None


@pytest.mark.parametrize("value", [
    "2026-02-30", "20261005", "2026-W41-1", "05 Oct 2026", "2026-1-5",
    "2026-10-05T00:00:00",
])
def test_parse_ws_rejects_non_date_iso(value):
    (row,) = app_module.parse_import_text(
        ws_line("CAGE", date_=value), "ws")
    assert row["error"] is not None
    assert "date" in row["error"].lower()


def test_parse_ws_bad_line_does_not_abort_neighbour():
    rows = app_module.parse_import_text(
        ws_line("CAGE", action="Sold") + "\n" + SAMPLE, "ws")
    assert rows[0]["error"] is not None
    assert rows[1]["error"] is None
    assert rows[1]["ticker"] == "CAGE"


def test_cross_format_texts_fail_as_rows_not_exceptions():
    ws_as_tsv = app_module.parse_import_text(SAMPLE, "tsv")
    tsv_as_ws = app_module.parse_import_text(
        "CM\t16 Mar 2026\t132.55\t1.296383", "ws")
    assert ws_as_tsv[0]["error"] is not None
    assert "4 tab-separated columns" in ws_as_tsv[0]["error"]
    assert tsv_as_ws[0]["error"] is not None


# ── Routes: preview and commit ────────────────────────────────────────

def test_preview_ws_sample_resolves_ticker_and_writes_nothing(
        client, fake_market, fake_resolver):
    fake_resolver["results"][("CAGE", CAGE_PARTS)] = "CAGE.TO"
    fake_market.quotes["CAGE.TO"] = make_quote("CAGE.TO", currency="CAD")

    res = client.post("/api/transactions/import/preview",
                      json={"text": SAMPLE, "format": "ws"})
    body = res.get_json()
    assert res.status_code == 200
    assert body["valid_count"] == 1
    assert body["invalid_count"] == 0
    assert body["duplicate_count"] == 0
    row = body["rows"][0]
    assert row["ticker"] == "CAGE.TO"
    assert row["transaction_date"] == "2026-10-05"
    assert row["price"] == 23.17
    assert row["qty"] == 0.9167
    assert row["transaction_type"] == "BUY"
    assert row["currency"] == "CAD"
    assert row["fx_rate"] == 1.0
    assert "_ws_name_parts" not in row
    assert fake_resolver["calls"] == [("CAGE", CAGE_PARTS)]
    assert db.get_transactions(1) == []


def test_commit_ws_sample_stores_resolved_row(
        client, fake_market, fake_resolver):
    fake_resolver["results"][("CAGE", CAGE_PARTS)] = "CAGE.TO"
    fake_market.quotes["CAGE.TO"] = make_quote("CAGE.TO", currency="CAD")

    res = client.post("/api/transactions/import/commit",
                      json={"text": SAMPLE, "format": "ws"})
    body = res.get_json()
    assert res.status_code == 200
    assert body == {"imported": 1, "failed": []}
    (row,) = db.get_transactions(1)
    assert row["ticker"] == "CAGE.TO"
    assert row["transaction_date"] == "2026-10-05"
    assert row["price"] == 23.17
    assert row["qty"] == 0.9167
    assert row["currency"] == "CAD"
    assert row["fx_rate"] == 1.0
    assert row["transaction_type"] == "BUY"
    assert row["fee"] is None


def test_explicit_tsv_and_missing_format_keep_old_path(
        client, fake_market, fake_resolver):
    fake_market.quotes["CM"] = make_quote("CM", currency="USD")
    text = "CM\t16 Mar 2026\t132.55\t1.296383"
    for payload in ({"text": text}, {"text": text, "format": "tsv"}):
        res = client.post("/api/transactions/import/preview", json=payload)
        assert res.status_code == 200
        assert res.get_json()["valid_count"] == 1
        assert fake_resolver["calls"] == []


@pytest.mark.parametrize("value", [
    None, "", "  ", "TSV", "WS", 1, True, [],
])
@pytest.mark.parametrize("route", ["preview", "commit"])
def test_bad_format_is_400(client, route, value):
    res = client.post(f"/api/transactions/import/{route}",
                      json={"text": SAMPLE, "format": value})
    assert res.status_code == 400
    assert res.get_json()["error"] == "format must be 'tsv' or 'ws'"


def test_text_error_is_checked_before_format_error(client):
    res = client.post("/api/transactions/import/preview",
                      json={"text": "   ", "format": "bogus"})
    assert res.status_code == 400
    assert "pasted rows" in res.get_json()["error"]


def test_cross_format_requests_return_row_errors(client, fake_market):
    res = client.post("/api/transactions/import/preview",
                      json={"text": SAMPLE, "format": "tsv"})
    assert res.status_code == 200
    assert res.get_json()["valid_count"] == 0
    assert res.get_json()["invalid_count"] == 1

    res = client.post("/api/transactions/import/preview", json={
        "text": "CM\t16 Mar 2026\t132.55\t1.296383", "format": "ws"})
    assert res.status_code == 200
    assert res.get_json()["valid_count"] == 0
    assert res.get_json()["invalid_count"] == 1


def test_mixed_ws_batch_is_best_effort_in_preview_and_commit(
        client, fake_market, fake_resolver):
    fake_resolver["results"][("CAGE", CAGE_PARTS)] = "CAGE.TO"
    fake_resolver["results"][
        ("BROKEN", ("Some Issuer", "Missing Fund"))
    ] = ValueError(
        "WS ticker BROKEN matches no Yahoo listing for 'Missing Fund'")
    fake_resolver["results"][
        ("GONE", ("Some Issuer", "Gone Fund"))
    ] = "GONE.TO"
    fake_market.quotes["CAGE.TO"] = make_quote("CAGE.TO", currency="CAD")

    text = "\n".join([
        SAMPLE,
        ws_line("CAGE", fund=FUND, action="Sold"),
        "not a ws line",
        ws_line("BROKEN", fund="Missing Fund"),
        ws_line("GONE", fund="Gone Fund"),
    ])

    preview = client.post("/api/transactions/import/preview",
                          json={"text": text, "format": "ws"})
    pbody = preview.get_json()
    assert preview.status_code == 200
    assert pbody["valid_count"] == 1
    assert pbody["invalid_count"] == 4
    assert pbody["rows"][0]["error"] is None
    assert "Bought" in pbody["rows"][1]["error"]
    assert pbody["rows"][2]["error"] is not None
    assert "BROKEN" in pbody["rows"][3]["error"]
    assert pbody["rows"][4]["error"] == "unknown or unquotable ticker"
    assert all("_ws_name_parts" not in row for row in pbody["rows"])
    assert db.get_transactions(1) == []

    commit = client.post("/api/transactions/import/commit",
                         json={"text": text, "format": "ws"})
    cbody = commit.get_json()
    assert commit.status_code == 200
    assert cbody["imported"] == 1
    assert len(cbody["failed"]) == 4
    assert all("_ws_name_parts" not in row for row in cbody["failed"])
    assert [tx["ticker"] for tx in db.get_transactions(1)] == ["CAGE.TO"]


def test_preview_and_commit_skip_account_activity_lines(
        client, fake_market, fake_resolver):
    fake_resolver["results"][("CAGE", CAGE_PARTS)] = "CAGE.TO"
    fake_market.quotes["CAGE.TO"] = make_quote("CAGE.TO", currency="CAD")
    text = "\n".join([
        "Money transfer into the account (executed at 2026-09-16)",
        "Deposit",
        SAMPLE,
    ])

    preview = client.post("/api/transactions/import/preview",
                          json={"text": text, "format": "ws"})
    body = preview.get_json()
    assert preview.status_code == 200
    assert body["valid_count"] == 1
    assert body["invalid_count"] == 0
    assert body["skipped_count"] == 2
    assert len(body["rows"]) == 3
    assert body["rows"][0]["skipped"] is True
    assert body["rows"][0]["duplicate"] is False
    assert body["rows"][1]["skipped"] is True
    assert body["rows"][2]["error"] is None
    assert all("_ws_name_parts" not in row for row in body["rows"])
    assert db.get_transactions(1) == []

    commit = client.post("/api/transactions/import/commit",
                         json={"text": text, "format": "ws"})
    assert commit.get_json() == {"imported": 1, "failed": []}
    assert [tx["ticker"] for tx in db.get_transactions(1)] == ["CAGE.TO"]


def test_preview_duplicate_matches_resolved_ticker(
        client, fake_market, fake_resolver):
    fake_resolver["results"][("CAGE", CAGE_PARTS)] = "CAGE.TO"
    fake_market.quotes["CAGE.TO"] = make_quote("CAGE.TO", currency="CAD")
    db.add_transaction("CAGE.TO", "2026-10-05", 23.17, 0.9167, "CAD",
                       "BUY", 1.0, fee=None, portfolio_id=1)

    res = client.post("/api/transactions/import/preview",
                      json={"text": SAMPLE, "format": "ws"})
    body = res.get_json()
    assert body["duplicate_count"] == 1
    assert body["rows"][0]["duplicate"] is True


def test_repeated_pair_resolves_once_per_request(
        client, fake_market, fake_resolver):
    fake_resolver["results"][("CAGE", CAGE_PARTS)] = "CAGE.TO"
    fake_market.quotes["CAGE.TO"] = make_quote("CAGE.TO", currency="CAD")
    text = SAMPLE + "\n" + SAMPLE

    client.post("/api/transactions/import/preview",
                json={"text": text, "format": "ws"})
    assert fake_resolver["calls"] == [("CAGE", CAGE_PARTS)]

    client.post("/api/transactions/import/commit",
                json={"text": text, "format": "ws"})
    assert fake_resolver["calls"] == [
        ("CAGE", CAGE_PARTS), ("CAGE", CAGE_PARTS)]


def test_repeated_failing_pair_resolves_once_per_request(
        client, fake_resolver):
    fake_resolver["results"][
        ("BROKEN", ("Some Issuer", "Missing Fund"))
    ] = ValueError(
        "WS ticker BROKEN matches no Yahoo listing for 'Missing Fund'")
    text = ws_line("BROKEN", fund="Missing Fund") + "\n" + \
        ws_line("BROKEN", fund="Missing Fund")

    res = client.post("/api/transactions/import/preview",
                      json={"text": text, "format": "ws"})
    body = res.get_json()
    assert body["valid_count"] == 0
    assert body["invalid_count"] == 2
    assert fake_resolver["calls"] == [
        ("BROKEN", ("Some Issuer", "Missing Fund"))]


def test_empty_value_error_uses_fixed_message(monkeypatch):
    def fail_resolution(source, fund_name):
        raise ValueError("")

    monkeypatch.setattr(app_module, "resolve_ws_ticker", fail_resolution)
    rows = [{
        "line": 1, "ticker": "CAGE", "error": None,
        "_ws_name_parts": CAGE_PARTS,
    }]
    failed = app_module._resolve_ws_rows(rows)
    assert failed == {1}
    assert "could not resolve WS ticker CAGE" in rows[0]["error"]
    assert "_ws_name_parts" not in rows[0]


def test_unexpected_resolver_error_uses_fixed_message(
        client, fake_resolver, caplog):
    fake_resolver["results"][("CAGE", CAGE_PARTS)] = RuntimeError(
        "secret upstream detail")
    res = client.post("/api/transactions/import/preview",
                      json={"text": SAMPLE, "format": "ws"})
    body = res.get_json()
    assert res.status_code == 200
    assert body["valid_count"] == 0
    error = body["rows"][0]["error"]
    assert "CAGE" in error
    assert "secret" not in error
    assert "event=ws_ticker_resolution_failed" in caplog.text
    assert "secret" not in caplog.text


# ── Ledger UI wiring ──────────────────────────────────────────────────

def test_ledger_import_panel_has_format_selector(client):
    html = client.get("/ledger").get_data(as_text=True)
    assert 'for="import-format"' in html
    assert 'id="import-format"' in html
    assert 'value="tsv" selected' in html
    assert 'value="ws"' in html
    assert "Possible Duplicate" in html


def test_import_js_sends_format_and_guards_stale_preview():
    assert "FORMAT_COPY" in LEDGER_JS
    assert "import-format" in LEDGER_JS
    assert "previewFormat" in LEDGER_JS
    assert "format !== importFormatSelect.value" in LEDGER_JS
    assert "JSON.stringify({ text, format })" in LEDGER_JS
    assert "JSON.stringify({ text, format: previewFormat })" in LEDGER_JS
    assert "row.transaction_type" in LEDGER_JS
    assert "Line ${row.line}: BUY " not in LEDGER_JS
    assert "Possible Duplicate" in LEDGER_JS
    assert "import-row-skipped" in LEDGER_JS
    assert "skipped_count" in LEDGER_JS


def test_import_format_has_base_and_phone_css():
    html = LEDGER_HTML
    assert "import-format" in html
    assert ".import-format" in STYLE_CSS
    start = STYLE_CSS.find("@media (max-width: 600px)")
    end = STYLE_CSS.find("@media", start + 10)
    block = STYLE_CSS[start:end if end != -1 else len(STYLE_CSS)]
    assert ".import-format" in block
