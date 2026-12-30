# tests/test_app_modules.py
# ==========================
# Contract tests for the slim app.py and its extracted route/CLI modules.

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

import app as app_module
import db
from app import app
from conftest import CLIENT_USER_ID, main_portfolio_id, make_quote


ROOT = Path(__file__).resolve().parent.parent

EXPECTED_ROUTES = [
    ("/", ["GET"], "index"),
    ("/api/auth/password", ["POST"], "change_own_password_api"),
    ("/api/auth/signup-toggle", ["GET", "POST"], "signup_toggle_api"),
    ("/api/fund-classification/<symbol>", ["DELETE"], "delete_fund_classification"),
    ("/api/fund-classification/<symbol>", ["GET"], "get_fund_classification"),
    ("/api/fund-classification/<symbol>", ["PUT"], "put_fund_classification"),
    ("/api/indices", ["GET"], "index_quotes"),
    ("/api/market/volume-leaders", ["GET"], "volume_leaders"),
    ("/api/perf", ["GET"], "perf_api"),
    ("/api/perf/client", ["POST"], "perf_client"),
    ("/api/portfolio/allocation", ["GET"], "portfolio_allocation"),
    ("/api/portfolio/history", ["GET"], "portfolio_history"),
    ("/api/portfolio/position", ["GET"], "portfolio_position"),
    ("/api/portfolio/realized", ["GET"], "portfolio_realized"),
    ("/api/portfolio/summary", ["GET"], "portfolio_summary"),
    ("/api/portfolios", ["GET", "POST"], "portfolios_api"),
    ("/api/portfolios/<int:portfolio_id>", ["DELETE", "PATCH"], "portfolio_api"),
    ("/api/portfolios/<int:portfolio_id>/move", ["PATCH"], "move_portfolio_api"),
    ("/api/quote/<symbol>", ["GET"], "quote"),
    ("/api/search", ["GET"], "ticker_search"),
    ("/api/stock/<symbol>", ["GET"], "stock_quote"),
    ("/api/stock/<symbol>/events", ["GET"], "stock_events"),
    ("/api/stock/<symbol>/financials", ["GET"], "stock_financials"),
    ("/api/stock/<symbol>/history", ["GET"], "stock_history"),
    ("/api/stock/<symbol>/stats", ["GET"], "stock_stats"),
    ("/api/telemetry/client", ["POST"], "telemetry_client"),
    ("/api/telemetry/report", ["GET"], "telemetry_report"),
    ("/api/telemetry/settings", ["GET", "PUT"], "telemetry_settings"),
    ("/api/transactions", ["GET"], "list_transactions"),
    ("/api/transactions", ["POST"], "log_transaction"),
    ("/api/transactions/<int:tx_id>", ["DELETE"], "remove_transaction"),
    ("/api/transactions/<int:tx_id>", ["PUT"], "edit_transaction"),
    ("/api/transactions/import/commit", ["POST"], "import_commit"),
    ("/api/transactions/import/preview", ["POST"], "import_preview"),
    ("/api/transactions/ticker/<symbol>", ["DELETE"], "remove_ticker_transactions"),
    ("/api/transactions/ticker/<symbol>", ["GET"], "list_ticker_transactions"),
    ("/api/users", ["GET"], "list_users_api"),
    ("/api/users", ["POST"], "create_user_api"),
    ("/api/users/<int:user_id>", ["DELETE"], "delete_user_api"),
    ("/api/watchlist", ["GET"], "watchlist_quotes"),
    ("/api/watchlist", ["POST"], "add_to_watchlist"),
    ("/api/watchlist/<symbol>", ["DELETE"], "remove_from_watchlist"),
    ("/api/widget/summary", ["GET"], "widget_summary"),
    ("/api/widget/tokens", ["GET", "POST"], "widget_tokens_api"),
    ("/api/widget/tokens/<int:token_id>", ["DELETE"], "widget_token_api"),
    ("/api/widget/watchlist", ["GET"], "widget_watchlist"),
    ("/auth/login", ["GET", "POST"], "auth_login"),
    ("/auth/logout", ["POST"], "auth_logout"),
    ("/auth/setup", ["GET", "POST"], "auth_setup"),
    ("/auth/signup", ["GET", "POST"], "auth_signup"),
    ("/ledger", ["GET"], "ledger_page"),
    ("/preferences", ["GET"], "preferences_page"),
    ("/stock/<symbol>", ["GET"], "stock_page"),
]


def test_url_map_matches_baseline():
    actual = sorted(
        (
            rule.rule,
            sorted(m for m in rule.methods if m not in ("HEAD", "OPTIONS")),
            rule.endpoint,
        )
        for rule in app.url_map.iter_rules()
        if rule.endpoint != "static"
    )
    assert actual == EXPECTED_ROUTES
    assert not any("." in rule.endpoint for rule in app.url_map.iter_rules())


def test_reexported_contract_names_exist():
    expected_attributes = [
        # constants and shared mutable state
        "AUTH_EXEMPT_ENDPOINTS", "FLAT_QTY_TOL", "LEADING_TRIM_GRACE_DAYS",
        "PERIOD_MAP", "SLOW_REQUEST_MS", "PERF_SUMMARY_EVERY",
        "CLIENT_PERF_MAX_BYTES", "CLIENT_PERF_MAX_FETCHES",
        "CLIENT_PERF_PAGES", "_LOGIN_FAILS", "_LOGIN_WINDOW_S",
        "_LOGIN_MAX_FAILS", "SIGNUP_KEY", "PASSWORD_MIN", "PASSWORD_MAX",
        "USERNAME_MAX", "_UPSTREAM_DEADLINE_SECONDS",
        "_perf_last_summary_total", "_perf_summary_lock",
        "_telemetry_last_warning", "_stale_scope_var",
        # re-exports from route modules
        "ALLOCATION_DIMENSIONS", "_OVERRIDE_DIM",
        "MARKET_CATEGORIES", "DEFAULT_MARKET_CATEGORY", "INDEX_SYMBOLS",
        "_watchlist_quotes_payload",
        "_require_owner", "signup_allowed",
        "_client_endpoint", "_telemetry_page_state",
        "_start_telemetry_action", "_finish_telemetry_action",
        "_record_import_outcome", "_note_completed_request",
        "_log_perf_summary",
        "_cad_long_value", "_portfolio_summary_data",
        "_time_weighted_return", "_parse_compare_symbols",
        "_usable_fx_rate", "_rebase_series",
        "validate_tx_fields", "compute_trade_warnings", "_derive_fx_rate",
        "_derive_fx_rates_for_rows", "_parse_bool_param",
        "parse_import_text", "mark_import_duplicates",
        "_import_cost_basis_summary", "_import_text_or_error",
        "_quote_unique_tickers", "_resolve_ws_rows",
        # re-exports from cli
        "perform_password_reset", "run_reset_password_command",
        "run_assign_owner_command", "run_rotate_session_secret_command",
        "perform_fx_backfill", "run_backfill_fx_command", "main", "_dispatch",
    ]
    missing = [name for name in expected_attributes
               if not hasattr(app_module, name)]
    assert missing == []


def test_monkeypatched_market_helpers_propagate(client, monkeypatch):
    pid = main_portfolio_id()
    db.add_transaction(
        "AAPL", "2026-01-01", 100.0, 2.0, "USD", "BUY", 1.0,
        portfolio_id=pid,
    )

    quote_calls = []
    fx_calls = []

    def fake_quote(symbol):
        quote_calls.append(symbol)
        return make_quote(symbol, 110.0, 108.0, "USD")

    def fake_fx(base, target):
        fx_calls.append((base, target))
        return 1.35

    monkeypatch.setattr(app_module, "get_quote", fake_quote)
    monkeypatch.setattr(app_module, "get_fx_rate", fake_fx)

    res = client.get("/api/quote/AAPL")
    assert res.status_code == 200
    assert res.get_json()["price"] == 110.0

    res = client.get("/api/portfolio/summary")
    assert res.status_code == 200

    token = "widget-test-token"
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    db.create_widget_token(
        CLIENT_USER_ID, pid, token_hash, "2026-01-01T00:00:00+00:00")
    res = client.get(
        "/api/widget/summary",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert res.status_code == 200

    assert quote_calls.count("AAPL") >= 3
    assert fx_calls, "portfolio summary must use the patched FX helper"


def test_app_py_size_guard():
    lines = (ROOT / "app.py").read_text().splitlines()
    assert len(lines) < 1000


def test_main_alias_and_assign_owner_dispatch(tmp_path):
    script = f"""
import runpy
import sys
from pathlib import Path

import db

db.DB_PATH = Path({str(tmp_path)!r}) / "cli_test.db"
sys.argv = ["app.py", "assign-owner", ""]
alias_ok = False
real_exit = sys.exit


def fake_exit(code=0):
    global alias_ok
    alias_ok = sys.modules.get("app") is sys.modules.get("__main__")
    raise SystemExit(code)


sys.exit = fake_exit
try:
    runpy.run_path("app.py", run_name="__main__")
except SystemExit as exc:
    code = exc.code
finally:
    sys.exit = real_exit
assert code == 2, code
assert alias_ok is True, alias_ok
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        timeout=15,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"stdout={result.stdout!r} stderr={result.stderr!r}")


def test_unknown_cli_command_exits_nonzero_without_traceback(tmp_path):
    script = f"""
import runpy
import sys
from pathlib import Path

import db

db.DB_PATH = Path({str(tmp_path)!r}) / "cli_unknown.db"
sys.argv = ["app.py", "unknown-cmd"]
runpy.run_path("app.py", run_name="__main__")
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        timeout=15,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "Traceback" not in result.stderr


def test_unknown_route_returns_404(client):
    res = client.get("/api/does-not-exist")
    assert res.status_code == 404


def test_unauthenticated_api_returns_401_when_users_exist(fresh_db):
    db.create_first_user("tester", "unused-hash")
    anon = app.test_client()
    res = anon.get("/api/portfolio/summary")
    assert res.status_code == 401
