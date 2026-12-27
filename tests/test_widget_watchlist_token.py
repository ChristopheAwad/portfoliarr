# tests/test_widget_watchlist_token.py
# =====================================
# Contract tests for roadmap #59 (Android watchlist widget): the generalized
# widget-token scope (portfolio | watchlist) and the bearer-only
# /api/widget/watchlist route.
#
# The shape under test:
#   * widget_tokens gains `scope`; a watchlist token has scope='watchlist'
#     and portfolio_id NULL, and pre-scope rows migrate to 'portfolio';
#   * POST /api/widget/tokens with {"scope":"watchlist"} mints a watchlist
#     token; a portfolio token is unchanged apart from a scope label;
#   * GET /api/widget/watchlist accepts exactly one Authorization: Bearer
#     watchlist token and serves the token owner's watchlist — capped at
#     200 symbols with truncated_count, and quotes carry no names (a
#     deliberate divergence from the session /api/watchlist route);
#   * each bearer route accepts only its own scope; revoking a token,
#     deleting its owner, or (for a portfolio token) deleting its portfolio
#     makes the route answer 401.

import hashlib
import json
import logging
import sqlite3
import time
from pathlib import Path

import pytest

import db
import app as app_module
from app import app
from conftest import (CLIENT_USER_ID, main_portfolio_id, make_quote,
                      seed_user, sign_in)

ROOT = Path(__file__).resolve().parents[1]


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_watchlist_token(client):
    return client.post("/api/widget/tokens", json={"scope": "watchlist"})


def create_portfolio_token(client, portfolio_id=None):
    if portfolio_id is None:
        portfolio_id = main_portfolio_id()
    return client.post("/api/widget/tokens", json={"portfolio_id": portfolio_id})


# ── Schema + migration ───────────────────────────────────────────────────

def test_init_columns_include_scope_and_nullable_portfolio(fresh_db):
    with sqlite3.connect(fresh_db) as conn:
        cols = {row[1]: row for row in conn.execute(
            "PRAGMA table_info(widget_tokens)")}
    assert "scope" in cols
    assert cols["portfolio_id"][3] == 0, "portfolio_id must be nullable"
    assert cols["scope"][3] == 1, "scope must be NOT NULL"


def test_old_table_migrates_to_portfolio_scope(fresh_db):
    seed_user("tester")  # creates user 1 + its Main portfolio, so the FK holds
    with sqlite3.connect(fresh_db) as conn:
        conn.execute("DROP TABLE widget_tokens")
        conn.execute("""CREATE TABLE widget_tokens (
            id           INTEGER PRIMARY KEY,
            user_id      INTEGER NOT NULL REFERENCES users(id),
            portfolio_id INTEGER NOT NULL REFERENCES portfolios(id),
            token_hash   TEXT NOT NULL UNIQUE,
            created_at   TEXT NOT NULL,
            last_used_at TEXT)""")
        conn.execute(
            "INSERT INTO widget_tokens (id, user_id, portfolio_id, token_hash,"
            " created_at) VALUES (1, 1, 1, 'legacyhash', '2026-01-01T00:00:00+00:00')")

    db.init()  # idempotent: must rebuild the pre-scope table in place

    with sqlite3.connect(fresh_db) as conn:
        cols = {row[1]: row for row in conn.execute(
            "PRAGMA table_info(widget_tokens)")}
        assert "scope" in cols
        assert cols["portfolio_id"][3] == 0
        row = conn.execute(
            "SELECT scope, portfolio_id, token_hash FROM widget_tokens"
        ).fetchone()
    assert row == ("portfolio", 1, "legacyhash")


def _table_sql(fresh_db):
    with sqlite3.connect(fresh_db) as conn:
        row = conn.execute(
            "SELECT sql FROM sqlite_master"
            " WHERE type = 'table' AND name = 'widget_tokens'").fetchone()
    return (row[0] or "") if row else ""


def _install_table_without_check(fresh_db):
    """Replace widget_tokens with the pre-CHECK schema (scope present,
    portfolio_id nullable, but no scope/pid CHECK) — the shape a database
    written before the CHECK constraint exists in."""
    with sqlite3.connect(fresh_db) as conn:
        conn.execute("DROP TABLE widget_tokens")
        conn.execute("""CREATE TABLE widget_tokens (
            id           INTEGER PRIMARY KEY,
            user_id      INTEGER NOT NULL REFERENCES users(id),
            portfolio_id INTEGER REFERENCES portfolios(id),
            scope        TEXT NOT NULL DEFAULT 'portfolio',
            token_hash   TEXT NOT NULL UNIQUE,
            created_at   TEXT NOT NULL,
            last_used_at TEXT)""")


def test_fresh_table_has_scope_check_constraint(fresh_db):
    sql = _table_sql(fresh_db).upper()
    assert "CHECK_SCOPE_PID" in sql
    assert "CHECK" in sql


def test_table_without_check_rebuilds_preserving_watchlist_row(fresh_db):
    seed_user("tester")  # user 1 + Main portfolio 1, so the FKs hold
    _install_table_without_check(fresh_db)
    with sqlite3.connect(fresh_db) as conn:
        conn.execute(
            "INSERT INTO widget_tokens VALUES"
            " (10, 1, NULL, 'watchlist', 'wlhash', '2026-01-01T00:00:00+00:00', NULL),"
            " (11, 1, 1, 'portfolio', 'pfhash', '2026-01-01T00:00:00+00:00', NULL)")
    db.init()
    assert "CHECK_SCOPE_PID" in _table_sql(fresh_db).upper()
    with sqlite3.connect(fresh_db) as conn:
        rows = conn.execute(
            "SELECT id, scope, portfolio_id, token_hash FROM widget_tokens"
            " ORDER BY id").fetchall()
    assert rows == [(10, "watchlist", None, "wlhash"),
                    (11, "portfolio", 1, "pfhash")]


def test_migration_drops_orphan_and_invalid_rows(fresh_db, caplog):
    seed_user("tester")
    bob_id = seed_user("bob")
    bob_pid = db.get_portfolios(bob_id)[0]["id"]
    _install_table_without_check(fresh_db)
    # Raw sqlite3.connect has FK enforcement OFF, so orphan rows can be
    # planted exactly as a hand-edited/corrupt database would hold them.
    with sqlite3.connect(fresh_db) as conn:
        conn.execute("INSERT INTO widget_tokens VALUES"
                     " (1, 1, 1, 'portfolio', 'goodpf', '2026-01-01T00:00:00+00:00', NULL),"
                     " (2, 1, NULL, 'watchlist', 'goodwl', '2026-01-01T00:00:00+00:00', NULL),"
                     " (3, 999, 1, 'portfolio', 'nouser', '2026-01-01T00:00:00+00:00', NULL),"
                     f" (4, 1, {bob_pid}, 'portfolio', 'crosspf', '2026-01-01T00:00:00+00:00', NULL),"
                     " (5, 1, 1, 'watchlist', 'badwl', '2026-01-01T00:00:00+00:00', NULL),"
                     " (6, 1, NULL, 'portfolio', 'badpf', '2026-01-01T00:00:00+00:00', NULL)")
    with caplog.at_level(logging.WARNING, logger="db"):
        db.init()
    with sqlite3.connect(fresh_db) as conn:
        kept = {row[0] for row in conn.execute(
            "SELECT token_hash FROM widget_tokens")}
    assert kept == {"goodpf", "goodwl"}
    assert any("widget_tokens_migration_dropped" in r.getMessage()
               and "dropped=4" in r.getMessage() for r in caplog.records)


def test_migration_tolerates_leftover_shadow_table(fresh_db):
    seed_user("tester")
    _install_table_without_check(fresh_db)
    with sqlite3.connect(fresh_db) as conn:
        conn.execute(
            "INSERT INTO widget_tokens VALUES"
            " (1, 1, NULL, 'watchlist', 'wlhash', '2026-01-01T00:00:00+00:00', NULL)")
        conn.execute("CREATE TABLE widget_tokens_scoped (junk TEXT)")
        conn.execute("INSERT INTO widget_tokens_scoped VALUES ('leftover')")
    db.init()  # drops the bogus shadow first, then rebuilds cleanly
    with sqlite3.connect(fresh_db) as conn:
        rows = conn.execute(
            "SELECT scope, token_hash FROM widget_tokens").fetchall()
        shadow = conn.execute(
            "SELECT name FROM sqlite_master"
            " WHERE type = 'table' AND name = 'widget_tokens_scoped'"
        ).fetchall()
    assert rows == [("watchlist", "wlhash")]
    assert shadow == []
    assert "CHECK_SCOPE_PID" in _table_sql(fresh_db).upper()


# ── Token creation ───────────────────────────────────────────────────────

def test_create_watchlist_token_201(client):
    res = create_watchlist_token(client)
    assert res.status_code == 201
    body = res.get_json()
    assert body["scope"] == "watchlist"
    assert body["token"] and len(body["token"]) >= 20
    assert body["created_at"]
    assert "portfolio_id" not in body


def test_create_watchlist_token_stores_hash_and_null_portfolio(client, fresh_db):
    token = create_watchlist_token(client).get_json()["token"]
    with sqlite3.connect(fresh_db) as conn:
        row = conn.execute(
            "SELECT scope, portfolio_id, token_hash FROM widget_tokens").fetchone()
    assert row[0] == "watchlist"
    assert row[1] is None
    assert row[2] == token_hash(token)
    assert row[2] != token


def test_create_rejects_unknown_scope(client):
    assert client.post(
        "/api/widget/tokens", json={"scope": "nonsense"}).status_code == 400


def test_create_rejects_ambiguous_body(client):
    body = {"scope": "watchlist", "portfolio_id": main_portfolio_id()}
    assert client.post("/api/widget/tokens", json=body).status_code == 400


def test_portfolio_token_reply_has_scope(client):
    res = create_portfolio_token(client)
    assert res.status_code == 201
    body = res.get_json()
    assert body["scope"] == "portfolio"
    assert body["portfolio_name"] == "Main"


def test_create_accepts_explicit_portfolio_scope(client):
    body = {"scope": "portfolio", "portfolio_id": main_portfolio_id()}
    res = client.post("/api/widget/tokens", json=body)
    assert res.status_code == 201
    assert res.get_json()["scope"] == "portfolio"


def test_list_includes_scope_for_both(client):
    create_portfolio_token(client)
    create_watchlist_token(client)
    listed = client.get("/api/widget/tokens").get_json()
    assert len(listed) == 2
    by_scope = {item["scope"]: item for item in listed}
    assert set(by_scope) == {"portfolio", "watchlist"}
    assert by_scope["portfolio"]["portfolio_name"] == "Main"
    assert by_scope["watchlist"]["portfolio_name"] is None


# ── Bearer /api/widget/watchlist ─────────────────────────────────────────

def test_watchlist_bearer_returns_symbols_and_quotes(client, fake_market):
    db.add_symbol("AAPL", CLIENT_USER_ID)
    db.add_symbol("SHOP.TO", CLIENT_USER_ID)
    fake_market.quotes["AAPL"] = make_quote("AAPL", 105.0, 100.0, "USD")
    fake_market.names["AAPL"] = "Apple Inc."
    fake_market.quotes["SHOP.TO"] = make_quote("SHOP.TO", 120.0, 118.0, "CAD")
    fake_market.names["SHOP.TO"] = "Shopify"

    token = create_watchlist_token(client).get_json()["token"]
    res = client.get("/api/widget/watchlist", headers=auth(token))
    assert res.status_code == 200
    body = res.get_json()
    assert body["symbols"] == ["AAPL", "SHOP.TO"]
    quotes = {q["symbol"]: q for q in body["quotes"]}
    assert set(quotes) == {"AAPL", "SHOP.TO"}
    assert quotes["AAPL"]["price"] == 105.0
    assert quotes["AAPL"]["currency"] == "USD"
    # Widget quotes deliberately carry NO company name (the session
    # /api/watchlist route is the one that serves names; its name assert
    # lives in test_routes.py).
    assert all("name" not in q for q in body["quotes"])
    assert body["truncated_count"] == 0
    assert quotes["AAPL"]["change"] == pytest.approx(5.0)
    assert quotes["AAPL"]["change_pct"] == pytest.approx(5.0)


def test_watchlist_matches_shared_fixture(client, fake_market):
    """tests/fixtures/widget_watchlist.json is the exact body the Android
    JVM contract tests parse. Seeding the fixture's world (AAPL + SHOP.TO
    priced, DEAD failed/omitted from quotes, filler symbols up to 201 so
    truncated_count is 1) must reproduce it exactly. served_at/stale are
    dynamic: presence/types asserted, epoch value ignored."""
    symbols = (["AAPL", "DEAD", "SHOP.TO"]
               + [f"S{i:03d}" for i in range(3, 201)])  # 201 total
    for symbol in symbols:
        db.add_symbol(symbol, CLIENT_USER_ID)
    fake_market.quotes["AAPL"] = make_quote("AAPL", 105.0, 100.0, "USD")
    fake_market.quotes["SHOP.TO"] = make_quote("SHOP.TO", 120.0, 118.0, "CAD")
    # DEAD and the filler symbols are deliberately absent: DEAD proves a
    # failed symbol is omitted from quotes but kept in symbols; the
    # fillers only push the list past the 200 cap (truncated_count == 1).

    token = create_watchlist_token(client).get_json()["token"]
    body = client.get(
        "/api/widget/watchlist", headers=auth(token)).get_json()
    fixture = json.loads(
        (ROOT / "tests/fixtures/widget_watchlist.json").read_text())
    for source in (body, fixture):
        served_at = source.pop("served_at")
        stale = source.pop("stale")
        assert isinstance(served_at, int) and not isinstance(served_at, bool)
        assert isinstance(stale, bool)
    assert body == fixture
    assert body["truncated_count"] == 1
    assert len(body["symbols"]) == 200
    assert "DEAD" in body["symbols"]
    assert [q["symbol"] for q in body["quotes"]] == ["AAPL", "SHOP.TO"]
    assert body["quotes"][0]["previous_close"] == 100.0
    assert body["quotes"][1]["previous_close"] == 118.0
    assert all("name" not in q for q in body["quotes"])


def test_watchlist_bearer_empty_is_200(client, fake_market):
    token = create_watchlist_token(client).get_json()["token"]
    res = client.get("/api/widget/watchlist", headers=auth(token))
    assert res.status_code == 200
    body = res.get_json()
    served_at = body.pop("served_at")
    stale = body.pop("stale")
    assert isinstance(served_at, int) and not isinstance(served_at, bool)
    assert abs(served_at - int(time.time())) <= 5
    assert stale is False
    assert body == {"symbols": [], "quotes": [], "truncated_count": 0}


def test_watchlist_bearer_omits_failed_symbols(client, fake_market):
    db.add_symbol("AAPL", CLIENT_USER_ID)
    db.add_symbol("DEAD", CLIENT_USER_ID)  # deliberately absent from fake market
    fake_market.quotes["AAPL"] = make_quote("AAPL", 105.0, 100.0, "USD")
    fake_market.names["AAPL"] = "Apple Inc."

    token = create_watchlist_token(client).get_json()["token"]
    body = client.get(
        "/api/widget/watchlist", headers=auth(token)).get_json()
    assert body["symbols"] == ["AAPL", "DEAD"]
    assert [q["symbol"] for q in body["quotes"]] == ["AAPL"]


def test_watchlist_bearer_rejects_portfolio_token(client, fake_market):
    token = create_portfolio_token(client).get_json()["token"]
    assert client.get(
        "/api/widget/watchlist", headers=auth(token)).status_code == 401


def test_summary_rejects_watchlist_token(client, fake_market):
    token = create_watchlist_token(client).get_json()["token"]
    assert client.get(
        "/api/widget/summary", headers=auth(token)).status_code == 401


@pytest.mark.parametrize("headers", [
    {},
    {"Authorization": "Basic abc"},
    {"Authorization": "Bearer"},
    {"Authorization": "Bearer "},
    {"Authorization": "Bearer not-a-real-token"},
])
def test_watchlist_bearer_requires_valid_bearer(client, fake_market, headers):
    assert client.get("/api/widget/watchlist", headers=headers).status_code == 401


def test_watchlist_bearer_is_json_401_when_signed_out(fresh_db):
    res = app.test_client().get("/api/widget/watchlist")
    assert res.status_code == 401
    assert res.is_json


def test_watchlist_bearer_touches_last_used(client, fake_market):
    token = create_watchlist_token(client).get_json()["token"]
    listed = client.get("/api/widget/tokens").get_json()[0]
    assert listed["last_used_at"] is None
    assert client.get(
        "/api/widget/watchlist", headers=auth(token)).status_code == 200
    after = client.get("/api/widget/tokens").get_json()[0]
    assert after["last_used_at"] is not None


def test_watchlist_bearer_401_after_revoke(client, fake_market):
    created = create_watchlist_token(client).get_json()
    token, token_id = created["token"], created["id"]
    assert client.get(
        "/api/widget/watchlist", headers=auth(token)).status_code == 200
    assert client.delete(f"/api/widget/tokens/{token_id}").status_code == 204
    assert client.get(
        "/api/widget/watchlist", headers=auth(token)).status_code == 401


def test_watchlist_token_cascades_on_user_delete(client, fake_market):
    bob_id = seed_user("bob")
    bob = app.test_client()
    sign_in(bob, bob_id)
    token = create_watchlist_token(bob).get_json()["token"]
    assert db.delete_user(bob_id, "bob") == "deleted"
    assert db.get_widget_token(token_hash(token)) is None
    assert bob.get(
        "/api/widget/watchlist", headers=auth(token)).status_code == 401


def test_watchlist_token_survives_portfolio_delete(client, fake_market):
    token = create_watchlist_token(client).get_json()["token"]
    second = db.create_portfolio("Second", CLIENT_USER_ID)
    assert db.delete_portfolio(second, CLIENT_USER_ID, "Second") == "deleted"
    assert client.get(
        "/api/widget/watchlist", headers=auth(token)).status_code == 200


def test_watchlist_token_cannot_access_session_watchlist(client, fake_market):
    token = create_watchlist_token(client).get_json()["token"]
    anon = app.test_client()
    assert anon.get("/api/watchlist", headers=auth(token)).status_code == 401


# ── Widget cap: 200 symbols, truncated_count, no names ───────────────────

def _seed_watchlist(fake_market, count):
    symbols = [f"S{i:03d}" for i in range(count)]
    for symbol in symbols:
        db.add_symbol(symbol, CLIENT_USER_ID)
        fake_market.quotes[symbol] = make_quote(symbol, 10.0, 9.0, "CAD")
        fake_market.names[symbol] = f"Name {symbol}"
    return symbols


def test_watchlist_bearer_truncates_at_200(client, fake_market):
    symbols = _seed_watchlist(fake_market, 201)
    token = create_watchlist_token(client).get_json()["token"]
    body = client.get(
        "/api/widget/watchlist", headers=auth(token)).get_json()
    assert body["truncated_count"] == 1
    assert len(body["symbols"]) == 200
    assert body["symbols"] == symbols[:200]
    quoted = {q["symbol"] for q in body["quotes"]}
    assert quoted <= set(body["symbols"])
    assert all("name" not in q for q in body["quotes"])


def test_watchlist_bearer_exactly_200_not_truncated(client, fake_market):
    _seed_watchlist(fake_market, 200)
    token = create_watchlist_token(client).get_json()["token"]
    body = client.get(
        "/api/widget/watchlist", headers=auth(token)).get_json()
    assert body["truncated_count"] == 0
    assert len(body["symbols"]) == 200
    assert len(body["quotes"]) == 200


def test_watchlist_create_with_replace_at_cap(client):
    first_id = None
    for i in range(20):
        # Replace must match scope (L2): seed watchlist-scope rows here.
        token_id = db.create_widget_token(
            CLIENT_USER_ID, None,
            token_hash(f"seed-wl-{i}"), "2026-01-01T00:00:00+00:00",
            scope="watchlist")
        if first_id is None:
            first_id = token_id
    res = client.post("/api/widget/tokens", json={
        "scope": "watchlist", "replace_token_id": first_id})
    assert res.status_code == 201
    assert res.get_json()["scope"] == "watchlist"
    listed = client.get("/api/widget/tokens").get_json()
    assert len(listed) == 20
    assert first_id not in {item["id"] for item in listed}


def test_watchlist_create_rejects_invalid_replace_token_id(client):
    res = client.post("/api/widget/tokens", json={
        "scope": "watchlist", "replace_token_id": 0})
    assert res.status_code == 400
    assert res.get_json() == {
        "error": "replace_token_id must be a positive integer"}


def test_watchlist_create_at_cap_is_409(client):
    for i in range(20):
        db.create_widget_token(
            CLIENT_USER_ID, main_portfolio_id(),
            token_hash(f"seed-wlcap-{i}"), "2026-01-01T00:00:00+00:00")
    res = create_watchlist_token(client)
    assert res.status_code == 409
    assert res.headers.get("Cache-Control") == "no-store"


def test_watchlist_post_origin_mismatch_is_403(client):
    res = client.post("/api/widget/tokens", json={"scope": "watchlist"},
                      headers={"Origin": "http://evil.example"})
    assert res.status_code == 403
    assert res.get_json() == {"error": "forbidden origin"}


def test_watchlist_bearer_no_store_and_origin_exempt(client, fake_market):
    token = create_watchlist_token(client).get_json()["token"]
    res = client.get("/api/widget/watchlist",
                     headers={**auth(token),
                              "Origin": "http://evil.example"})
    assert res.status_code == 200
    assert res.headers.get("Cache-Control") == "no-store"


# ── Preferences UI source pins ───────────────────────────────────────────

def test_preferences_card_copy_mentions_both_widgets():
    prefs = (ROOT / "templates/preferences.html").read_text()
    assert "widget-card" in prefs
    assert "Watchlist" in prefs


def test_preferences_js_labels_watchlist_scope():
    js = (ROOT / "static/js/preferences.js").read_text()
    segment = js.split("manageWidgetTokens", 1)[1]
    assert "scope" in segment
    assert "Watchlist" in segment
    assert "POST" not in segment
    assert "localStorage" not in segment


# ── H8/H9 hardening (watchlist half) ─────────────────────────────────────

def test_watchlist_bearer_serves_stale_and_fresh_fields(
        client, fake_market, monkeypatch):
    db.add_symbol("AAPL", CLIENT_USER_ID)
    seen_allow_stale = []

    def q(symbol):
        scope = app_module._stale_scope_var.get()
        seen_allow_stale.append(
            scope.get("allow_stale") if isinstance(scope, dict) else None)
        if isinstance(scope, dict):
            scope["served_stale"] = True
        return make_quote(symbol, 110.0, 100.0, "CAD")

    monkeypatch.setattr(app_module, "get_quote", q)
    token = create_watchlist_token(client).get_json()["token"]
    body = client.get("/api/widget/watchlist", headers=auth(token)).get_json()
    assert seen_allow_stale == [True]
    assert body["stale"] is True
    assert isinstance(body["served_at"], int)


def test_watchlist_bearer_upstream_deadline_omits_slow_symbol(
        client, fake_market, monkeypatch):
    db.add_symbol("SLOW", CLIENT_USER_ID)
    db.add_symbol("AAPL", CLIENT_USER_ID)

    def q(symbol):
        if symbol == "SLOW":
            time.sleep(2)
        return make_quote(symbol, 110.0, 100.0, "CAD")

    monkeypatch.setattr(app_module, "get_quote", q)
    monkeypatch.setattr(app_module, "_UPSTREAM_DEADLINE_SECONDS", 0.2)
    token = create_watchlist_token(client).get_json()["token"]
    started = time.monotonic()
    res = client.get("/api/widget/watchlist", headers=auth(token))
    elapsed = time.monotonic() - started
    assert res.status_code == 200
    assert elapsed < 1.5
    body = res.get_json()
    assert body["symbols"] == ["SLOW", "AAPL"]
    assert [quote["symbol"] for quote in body["quotes"]] == ["AAPL"]
