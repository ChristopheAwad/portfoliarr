# tests/test_widget_token.py
# ===========================
# Contract tests for feature #51 (Android home-screen widget): the scoped
# read-only token, its Preferences management endpoints, and the bearer-only
# /api/widget/summary route.
#
# The shape of the design under test:
#   * tokens are created by the phone (session-authenticated POST) and only
#     their SHA-256 hash is stored server-side;
#   * GET /api/widget/summary accepts exactly one Authorization: Bearer
#     token and nothing else — never the session cookie, never another route;
#   * a token names one portfolio, so no portfolio_id query can steer it;
#   * revoking a token, deleting its portfolio, or deleting its owner all
#     make the summary route answer 401;
#   * the payload is the small widget slice of the same math the dashboard
#     summary uses (no holdings, no cost basis).

import hashlib
import json
import sqlite3
import time
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import db
import market_data
import app as app_module
from app import app
from conftest import (CLIENT_USER_ID, main_portfolio_id, make_quote,
                      seed_user, sign_in)

ROOT = Path(__file__).resolve().parents[1]


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def create_token(client, portfolio_id=None):
    if portfolio_id is None:
        portfolio_id = main_portfolio_id()
    return client.post("/api/widget/tokens", json={"portfolio_id": portfolio_id})


def token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ── Table + token lifecycle ──────────────────────────────────────────────

def test_init_creates_widget_tokens_table(fresh_db):
    with sqlite3.connect(fresh_db) as conn:
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(widget_tokens)")
        }
    assert columns == {
        "id", "user_id", "portfolio_id", "scope", "token_hash", "created_at",
        "last_used_at",
    }


def test_create_stores_hash_not_plaintext(client, fresh_db):
    res = create_token(client)
    assert res.status_code == 201
    token = res.get_json()["token"]
    assert token and len(token) >= 20

    with sqlite3.connect(fresh_db) as conn:
        stored = conn.execute(
            "SELECT token_hash FROM widget_tokens").fetchone()[0]
    assert stored == token_hash(token)
    assert stored != token


@pytest.mark.parametrize("body", [
    {}, {"portfolio_id": "1"}, {"portfolio_id": True},
    {"portfolio_id": 0}, {"portfolio_id": -1}, {"portfolio_id": 1.5},
    {"portfolio_id": 2**63},  # past SQLite's signed-64-bit id range
])
def test_create_rejects_bad_portfolio_id(client, body):
    assert client.post("/api/widget/tokens", json=body).status_code == 400


def test_create_rejects_non_object_body(client):
    assert client.post("/api/widget/tokens", json=[1]).status_code == 400


def test_create_rejects_other_users_portfolio(client):
    seed_user("bob")
    bob_portfolio = db.get_portfolios(2)[0]["id"]
    assert create_token(client, bob_portfolio).status_code == 404


def test_create_returns_token_once_and_list_never_returns_it(client):
    payload = create_token(client).get_json()
    assert payload["portfolio_name"] == "Main"
    assert payload["created_at"]

    listed = client.get("/api/widget/tokens").get_json()
    assert len(listed) == 1
    text = json.dumps(listed)
    assert payload["token"] not in text
    assert "token_hash" not in text
    assert "token" not in listed[0]


def test_list_shows_portfolio_name_created_and_last_used(client):
    create_token(client)
    item = client.get("/api/widget/tokens").get_json()[0]
    assert set(item) == {
        "id", "portfolio_id", "portfolio_name", "scope", "created_at",
        "last_used_at",
    }
    assert item["portfolio_name"] == "Main"
    assert item["scope"] == "portfolio"
    assert item["created_at"]
    assert item["last_used_at"] is None


def test_last_used_at_set_after_successful_fetch(client, fake_market):
    token = create_token(client).get_json()["token"]
    assert client.get("/api/widget/tokens").get_json()[0]["last_used_at"] is None
    assert client.get("/api/widget/summary", headers=auth(token)).status_code == 200
    assert client.get("/api/widget/tokens").get_json()[0]["last_used_at"] is not None


def test_revoke_owned_returns_204_and_fetch_then_401(client, fake_market):
    created = create_token(client).get_json()
    token, token_id = created["token"], created["id"]
    assert client.get("/api/widget/summary", headers=auth(token)).status_code == 200
    assert client.delete(f"/api/widget/tokens/{token_id}").status_code == 204
    assert client.get("/api/widget/summary", headers=auth(token)).status_code == 401
    assert client.get("/api/widget/tokens").get_json() == []


def test_revoke_other_users_token_is_404(client):
    seed_user("bob")
    bob_portfolio = db.get_portfolios(2)[0]["id"]
    token_id = db.create_widget_token(
        2, bob_portfolio, "deadbeef", "2026-01-01T00:00:00+00:00")
    assert client.delete(f"/api/widget/tokens/{token_id}").status_code == 404
    assert db.get_widget_token("deadbeef") is not None


def test_revoke_unknown_token_is_404(client):
    assert client.delete("/api/widget/tokens/9999").status_code == 404


def test_delete_portfolio_cascades_tokens(client, fake_market):
    created = create_token(client).get_json()
    token = created["token"]
    main_pid = main_portfolio_id()
    db.create_portfolio("Second", CLIENT_USER_ID)

    assert db.delete_portfolio(main_pid, CLIENT_USER_ID, "Main") == "deleted"
    assert db.get_widget_token(token_hash(token)) is None
    assert client.get("/api/widget/summary", headers=auth(token)).status_code == 401


def test_delete_user_cascades_tokens(client, fake_market):
    bob_id = seed_user("bob")
    bob = app.test_client()
    sign_in(bob, bob_id)
    token = create_token(bob, db.get_portfolios(bob_id)[0]["id"]).get_json()[
        "token"]
    assert db.delete_user(bob_id, "bob") == "deleted"
    assert db.get_widget_token(token_hash(token)) is None
    assert bob.get("/api/widget/summary", headers=auth(token)).status_code == 401


# ── /api/widget/summary auth surface ─────────────────────────────────────

@pytest.mark.parametrize("headers", [
    {},
    {"Authorization": "Basic abc"},
    {"Authorization": "Bearer"},
    {"Authorization": "Bearer "},
    {"Authorization": "Bearer not-a-real-token"},
])
def test_widget_summary_requires_a_valid_bearer(client, headers):
    assert client.get("/api/widget/summary", headers=headers).status_code == 401


def test_widget_summary_is_json_401_when_signed_out(fresh_db):
    res = app.test_client().get("/api/widget/summary")
    assert res.status_code == 401
    assert res.is_json


def test_signed_in_client_without_bearer_gets_401(client):
    assert client.get("/api/widget/summary").status_code == 401


def test_widget_token_cannot_access_other_endpoints(fresh_db):
    seed_user("tester")
    token = "widget-token-abcdefghijklmnopqrstuvwxyz"
    db.create_widget_token(
        CLIENT_USER_ID, main_portfolio_id(), token_hash(token),
        "2026-01-01T00:00:00+00:00")
    anon = app.test_client()
    for path in ("/api/portfolios", "/api/transactions",
                 "/api/portfolio/summary", "/api/watchlist"):
        assert anon.get(path, headers=auth(token)).status_code == 401


# ── /api/widget/summary payload ──────────────────────────────────────────

def test_widget_summary_empty_ledger(client, fake_market):
    token = create_token(client).get_json()["token"]
    res = client.get("/api/widget/summary", headers=auth(token))
    assert res.status_code == 200
    body = res.get_json()
    served_at = body.pop("served_at")
    stale = body.pop("stale")
    assert isinstance(served_at, int) and not isinstance(served_at, bool)
    assert abs(served_at - int(time.time())) <= 5
    assert stale is False
    assert body == {
        "portfolio_name": "Main",
        "currency": "CAD",
        "total_value": 0.0,
        "day_gain": 0.0,
        "day_gain_pct": None,
        "total_gain": 0.0,
        "total_gain_pct": None,
        "unpriced": [],
    }


def test_widget_summary_returns_cad_numbers(client, fake_market):
    pid = main_portfolio_id()
    db.add_transaction("AAPL", "2026-01-02", 100.0, 2.0, "USD", "BUY",
                       1.3, portfolio_id=pid)
    fake_market.quotes["AAPL"] = make_quote("AAPL", 105.0, 100.0, "USD")
    fake_market.fx_rates["USDCAD"] = 1.4

    token = create_token(client).get_json()["token"]
    body = client.get("/api/widget/summary", headers=auth(token)).get_json()
    assert body["portfolio_name"] == "Main"
    assert body["currency"] == "CAD"
    assert body["total_value"] == pytest.approx(2 * 105 * 1.4)
    assert body["day_gain"] == pytest.approx(2 * 5 * 1.4)
    assert body["day_gain_pct"] == pytest.approx(5.0)
    assert body["total_gain"] == pytest.approx(294.0 - 260.0)
    assert body["total_gain_pct"] == pytest.approx(34.0 / 260.0 * 100)


def test_widget_summary_matches_shared_fixture(client, fake_market):
    """tests/fixtures/widget_summary.json is the exact body the Android
    JVM contract test (WidgetSummaryContractTest) parses. Seeding the same
    trade/quote/FX as test_widget_summary_returns_cad_numbers must produce
    byte-for-byte the same JSON values, or the Kotlin fixture is lying."""
    pid = main_portfolio_id()
    db.add_transaction("AAPL", "2026-01-02", 100.0, 2.0, "USD", "BUY",
                       1.3, portfolio_id=pid)
    fake_market.quotes["AAPL"] = make_quote("AAPL", 105.0, 100.0, "USD")
    fake_market.fx_rates["USDCAD"] = 1.4

    token = create_token(client).get_json()["token"]
    body = client.get("/api/widget/summary", headers=auth(token)).get_json()
    fixture = json.loads(
        (ROOT / "tests/fixtures/widget_summary.json").read_text())
    # served_at/stale are dynamic freshness fields (H9): strip them here so
    # the shared Android fixture stays byte-stable; their presence/types are
    # asserted in test_widget_summary_empty_ledger / _serves_stale_and_fresh.
    assert isinstance(body.pop("served_at"), int)
    assert body.pop("stale") is False
    # widget_summary.json stays byte-stable: it carries no dynamic fields.
    assert "served_at" not in fixture and "stale" not in fixture
    assert body == fixture


def test_widget_summary_unpriced_matches_shared_fixture(client, fake_market):
    """tests/fixtures/widget_summary_unpriced.json is the exact body when
    a held ticker has no quote ("CM" absent from the fake market): the
    Android contract test asserts WidgetSummary.readPayload on it is null
    (non-empty unpriced). served_at/stale are dynamic: their presence and
    types are asserted, their epoch value is ignored."""
    pid = main_portfolio_id()
    db.add_transaction("CM", "2026-01-02", 100.0, 1.0, "USD", "BUY",
                       1.2, portfolio_id=pid)
    token = create_token(client).get_json()["token"]
    body = client.get("/api/widget/summary", headers=auth(token)).get_json()
    fixture = json.loads(
        (ROOT / "tests/fixtures/widget_summary_unpriced.json").read_text())
    for source in (body, fixture):
        served_at = source.pop("served_at")
        stale = source.pop("stale")
        assert isinstance(served_at, int) and not isinstance(served_at, bool)
        assert isinstance(stale, bool)
    assert body == fixture
    assert body["unpriced"] == ["CM"]
    assert body["day_gain_pct"] is None
    assert body["total_gain_pct"] is None


def test_widget_summary_matches_portfolio_summary(client, fake_market):
    pid = main_portfolio_id()
    db.add_transaction("AAPL", "2026-01-02", 100.0, 2.0, "USD", "BUY",
                       1.3, portfolio_id=pid)
    fake_market.quotes["AAPL"] = make_quote("AAPL", 105.0, 100.0, "USD")
    fake_market.fx_rates["USDCAD"] = 1.4

    token = create_token(client).get_json()["token"]
    widget = client.get("/api/widget/summary", headers=auth(token)).get_json()
    dashboard = client.get(
        f"/api/portfolio/summary?portfolio_id={pid}").get_json()
    for key in ("currency", "total_value", "day_gain", "day_gain_pct",
                "total_gain", "total_gain_pct", "unpriced"):
        assert widget[key] == dashboard[key], key


def test_widget_summary_has_no_holdings_or_cost_basis(client, fake_market):
    pid = main_portfolio_id()
    db.add_transaction("AAPL", "2026-01-02", 100.0, 1.0, "CAD", "BUY",
                       1.0, portfolio_id=pid)
    fake_market.quotes["AAPL"] = make_quote("AAPL", 110.0, 100.0, "CAD")
    token = create_token(client).get_json()["token"]
    body = client.get("/api/widget/summary", headers=auth(token)).get_json()
    assert "holdings" not in body
    assert "cost_basis" not in body


def test_widget_summary_scoped_to_token_portfolio(client, fake_market):
    main_pid = main_portfolio_id()
    db.add_transaction("AAPL", "2026-01-02", 100.0, 1.0, "CAD", "BUY",
                       1.0, portfolio_id=main_pid)
    second = db.create_portfolio("Second", CLIENT_USER_ID)
    db.add_transaction("MSFT", "2026-01-02", 50.0, 10.0, "CAD", "BUY",
                       1.0, portfolio_id=second)
    fake_market.quotes["AAPL"] = make_quote("AAPL", 110.0, 100.0, "CAD")
    fake_market.quotes["MSFT"] = make_quote("MSFT", 60.0, 50.0, "CAD")

    token = create_token(client, second).get_json()["token"]
    body = client.get("/api/widget/summary", headers=auth(token)).get_json()
    assert body["portfolio_name"] == "Second"
    assert body["total_value"] == pytest.approx(600.0)


def test_widget_summary_ignores_query_portfolio_id(client, fake_market):
    second = db.create_portfolio("Second", CLIENT_USER_ID)
    token = create_token(client).get_json()["token"]
    body = client.get(
        f"/api/widget/summary?portfolio_id={second}",
        headers=auth(token)).get_json()
    assert body["portfolio_name"] == "Main"
    assert body["total_value"] == 0.0


def test_widget_summary_all_quotes_fail(client, fake_market):
    pid = main_portfolio_id()
    db.add_transaction("CM", "2026-01-02", 100.0, 1.0, "USD", "BUY",
                       1.2, portfolio_id=pid)
    # "CM" deliberately absent from the fake market.
    token = create_token(client).get_json()["token"]
    res = client.get("/api/widget/summary", headers=auth(token))
    assert res.status_code == 200
    body = res.get_json()
    assert body["unpriced"] == ["CM"]
    assert body["total_value"] == 0.0
    assert body["day_gain"] == 0.0
    assert body["day_gain_pct"] is None
    assert body["total_gain_pct"] is None


# ── ID bounds / touch throttle / owner join / cap+replace / headers ─────

def _seed_token_rows(count, user_id=CLIENT_USER_ID, start=0):
    """Seed `count` token rows directly at the db layer (fast cap setup;
    route-level creation is exercised separately at the boundary)."""
    ids = []
    for i in range(start, start + count):
        ids.append(db.create_widget_token(
            user_id, main_portfolio_id(), token_hash(f"seed-{user_id}-{i}"),
            "2026-01-01T00:00:00+00:00"))
    return ids


def test_delete_huge_token_id_is_404_without_db_bind(client, monkeypatch):
    calls = []

    def spy_delete(token_id, user_id):
        calls.append(token_id)
        return False

    monkeypatch.setattr(db, "delete_widget_token", spy_delete)
    res = client.delete("/api/widget/tokens/9223372036854775808")  # 2**63
    assert res.status_code == 404
    assert calls == [], "an out-of-range id must never reach SQLite binding"


def test_touch_within_hour_leaves_last_used_unchanged(client, fake_market):
    created = create_token(client).get_json()
    token, token_id = created["token"], created["id"]
    recent = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(
        timespec="seconds")
    db.touch_widget_token(token_id, recent)
    assert client.get(
        "/api/widget/summary", headers=auth(token)).status_code == 200
    assert db.get_widget_token(token_hash(token))["last_used_at"] == recent

    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(
        timespec="seconds")
    db.touch_widget_token(token_id, old)
    assert client.get(
        "/api/widget/summary", headers=auth(token)).status_code == 200
    assert db.get_widget_token(token_hash(token))["last_used_at"] != old


@pytest.mark.parametrize("stored", [
    "not-a-timestamp",
    # naive (no tzinfo) counts as stale even when recent
    datetime.now(timezone.utc).replace(tzinfo=None).isoformat(
        timespec="seconds"),
], ids=["malformed", "naive"])
def test_touch_malformed_or_naive_last_used_is_touched(
        client, fake_market, stored):
    created = create_token(client).get_json()
    token, token_id = created["token"], created["id"]
    db.touch_widget_token(token_id, stored)
    assert client.get(
        "/api/widget/summary", headers=auth(token)).status_code == 200
    assert db.get_widget_token(token_hash(token))["last_used_at"] != stored


def test_touch_failure_still_serves_200(client, fake_market, monkeypatch,
                                        caplog):
    token = create_token(client).get_json()["token"]

    def boom(token_id, used_at):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(db, "touch_widget_token", boom)
    with caplog.at_level("WARNING"):
        res = client.get("/api/widget/summary", headers=auth(token))
    assert res.status_code == 200
    assert res.get_json()["portfolio_name"] == "Main"
    assert any("event=widget_token_touch_failed" in r.getMessage()
               for r in caplog.records)
    assert token not in "".join(r.getMessage() for r in caplog.records)


def test_token_for_other_users_portfolio_has_no_name_and_401(
        client, fake_market):
    bob_id = seed_user("bob")
    bob_pid = db.get_portfolios(bob_id)[0]["id"]
    plain = "cross-token-abcdefghijklmnopqrstuvwxyz"
    token_id = db.create_widget_token(
        CLIENT_USER_ID, bob_pid, token_hash(plain),
        "2026-01-01T00:00:00+00:00")
    row = db.get_widget_token(token_hash(plain))
    assert row["portfolio_name"] is None
    listed = {item["id"]: item
              for item in client.get("/api/widget/tokens").get_json()}
    assert listed[token_id]["portfolio_name"] is None
    assert client.get(
        "/api/widget/summary", headers=auth(plain)).status_code == 401


def test_21st_token_at_cap_is_409(client):
    _seed_token_rows(20)
    res = create_token(client)
    assert res.status_code == 409
    assert res.get_json() == {
        "error": "widget token limit reached;"
                 " revoke a token in Preferences first"}
    assert res.headers.get("Cache-Control") == "no-store"
    assert len(client.get("/api/widget/tokens").get_json()) == 20


def test_create_with_replace_at_cap_succeeds_and_old_token_dies(
        client, fake_market):
    created = create_token(client).get_json()
    old_token, old_id = created["token"], created["id"]
    _seed_token_rows(19, start=100)  # 20 total, at the cap
    res = client.post("/api/widget/tokens", json={
        "portfolio_id": main_portfolio_id(), "replace_token_id": old_id})
    assert res.status_code == 201
    new_token = res.get_json()["token"]
    listed = client.get("/api/widget/tokens").get_json()
    assert len(listed) == 20
    assert old_id not in {item["id"] for item in listed}
    assert client.get(
        "/api/widget/summary", headers=auth(old_token)).status_code == 401
    assert client.get(
        "/api/widget/summary", headers=auth(new_token)).status_code == 200


def test_replace_other_users_token_is_404(client):
    bob_id = seed_user("bob")
    bob_pid = db.get_portfolios(bob_id)[0]["id"]
    bob_token_id = db.create_widget_token(
        bob_id, bob_pid, token_hash("bob-token"),
        "2026-01-01T00:00:00+00:00")
    res = client.post("/api/widget/tokens", json={
        "portfolio_id": main_portfolio_id(),
        "replace_token_id": bob_token_id})
    assert res.status_code == 404
    assert res.get_json() == {"error": "token not found"}
    assert client.get("/api/widget/tokens").get_json() == []


@pytest.mark.parametrize("raw", [True, "1", 0, -1, 1.5, None, 2**63],
                         ids=["bool", "str", "zero", "neg", "float",
                              "null", "huge"])
def test_create_rejects_invalid_replace_token_id(client, raw):
    res = client.post("/api/widget/tokens", json={
        "portfolio_id": main_portfolio_id(), "replace_token_id": raw})
    assert res.status_code == 400
    assert res.get_json() == {
        "error": "replace_token_id must be a positive integer"}


def test_widget_summary_flat_dead_ticker_returns_realized_gain(
        client, fake_market):
    """A fully-sold ticker needs no quote: its realized gain is reported
    and it is NOT listed unpriced, even though the quote would fail."""
    pid = main_portfolio_id()
    db.add_transaction("DEAD", "2026-01-02", 100.0, 5.0, "CAD", "BUY",
                       1.0, portfolio_id=pid)
    db.add_transaction("DEAD", "2026-01-03", 110.0, 5.0, "CAD", "SELL",
                       1.0, portfolio_id=pid)
    # "DEAD" deliberately absent from the fake market
    token = create_token(client).get_json()["token"]
    res = client.get("/api/widget/summary", headers=auth(token))
    assert res.status_code == 200
    body = res.get_json()
    assert body["unpriced"] == []
    assert body["total_value"] == 0.0
    assert body["total_gain"] == pytest.approx(50.0)


def test_widget_responses_are_no_store(client, fake_market):
    created = create_token(client)
    assert created.status_code == 201
    assert created.headers.get("Cache-Control") == "no-store"
    token, token_id = created.get_json()["token"], created.get_json()["id"]

    listed = client.get("/api/widget/tokens")
    assert listed.status_code == 200
    assert listed.headers.get("Cache-Control") == "no-store"

    ok = client.get("/api/widget/summary", headers=auth(token))
    assert ok.status_code == 200
    assert ok.headers.get("Cache-Control") == "no-store"

    unauth = client.get("/api/widget/summary")
    assert unauth.status_code == 401
    assert unauth.headers.get("Cache-Control") == "no-store"

    revoked = client.delete(f"/api/widget/tokens/{token_id}")
    assert revoked.status_code == 204
    assert revoked.headers.get("Cache-Control") == "no-store"


def test_origin_mismatch_post_is_403_and_creates_nothing(client):
    res = client.post("/api/widget/tokens",
                      json={"portfolio_id": main_portfolio_id()},
                      headers={"Origin": "http://evil.example"})
    assert res.status_code == 403
    assert res.get_json() == {"error": "forbidden origin"}
    assert res.headers.get("Cache-Control") == "no-store"
    assert client.get("/api/widget/tokens").get_json() == []


def test_same_origin_post_ok(client):
    res = client.post("/api/widget/tokens",
                      json={"portfolio_id": main_portfolio_id()},
                      headers={"Origin": "http://localhost"})
    assert res.status_code == 201


def test_no_origin_post_ok(client):
    # The Android widget sends no Origin at all.
    assert create_token(client).status_code == 201


def test_origin_mismatch_delete_is_403_and_token_survives(
        client, fake_market):
    created = create_token(client).get_json()
    res = client.delete(f"/api/widget/tokens/{created['id']}",
                        headers={"Origin": "http://evil.example"})
    assert res.status_code == 403
    assert client.get(
        "/api/widget/summary",
        headers=auth(created["token"])).status_code == 200


def test_bearer_get_is_exempt_from_origin_check(client, fake_market):
    token = create_token(client).get_json()["token"]
    res = client.get("/api/widget/summary",
                     headers={**auth(token),
                              "Origin": "http://evil.example"})
    assert res.status_code == 200


# ── Preferences UI source pins (creation is native; web lists/revokes) ───

def test_preferences_has_widget_card():
    prefs = (ROOT / "templates/preferences.html").read_text()
    for hook in ("widget-card", "widget-list", "widget-error"):
        assert hook in prefs, f"preferences.html is missing {hook}"


def test_preferences_js_lists_and_revokes_only():
    js = (ROOT / "static/js/preferences.js").read_text()
    assert "manageWidgetTokens" in js
    segment = js.split("manageWidgetTokens", 1)[1]
    assert "/api/widget/tokens" in segment
    assert "DELETE" in segment
    assert "POST" not in segment, "the web UI must not create widget tokens"
    assert "localStorage" not in segment, "tokens never touch localStorage"


def test_preferences_js_revoke_confirm_and_states():
    js = (ROOT / "static/js/preferences.js").read_text()
    segment = js.split("manageWidgetTokens", 1)[1]
    # showConfirm resolves true/false (never null): Cancel must abort.
    assert "showConfirm" in segment
    assert "if (!confirmed) return;" in segment
    assert "showPrompt" not in segment
    # In-flight guard, loading + empty states, local-day dates.
    assert "target.disabled = true" in segment
    assert "Loading widgets..." in segment
    assert "No widgets connected yet..." in segment
    assert "getFullYear" in segment and "getDate" in segment
    assert "slice(0, 10)" not in segment
    # Password change (server revokes tokens) refreshes the widget list.
    assert "portfoliarr:widgets-reload" in js
    prefs = (ROOT / "templates/preferences.html").read_text()
    assert "Changing your password also disconnects all widgets." in prefs
    assert "Changing your password disconnects your phone widgets;" in prefs


# ── H8/H9/L2 hardening ───────────────────────────────────────────────────

def test_widget_summary_serves_stale_and_fresh_fields(client, fake_market,
                                                     monkeypatch):
    pid = main_portfolio_id()
    db.add_transaction("AAPL", "2026-01-02", 100.0, 1.0, "CAD", "BUY",
                       1.0, portfolio_id=pid)
    seen_allow_stale = []

    def q(symbol):
        scope = app_module._stale_scope_var.get()
        seen_allow_stale.append(
            scope.get("allow_stale") if isinstance(scope, dict) else None)
        if isinstance(scope, dict):
            scope["served_stale"] = True
        return make_quote(symbol, 110.0, 100.0, "CAD")

    monkeypatch.setattr(app_module, "get_quote", q)
    token = create_token(client).get_json()["token"]
    body = client.get("/api/widget/summary", headers=auth(token)).get_json()
    assert seen_allow_stale == [True], "widget routes must allow stale (SWR)"
    assert body["stale"] is True
    assert isinstance(body["served_at"], int)


def test_widget_summary_upstream_deadline_marks_slow_unpriced(
        client, fake_market, monkeypatch):
    pid = main_portfolio_id()
    db.add_transaction("SLOW", "2026-01-02", 100.0, 1.0, "CAD", "BUY",
                       1.0, portfolio_id=pid)
    db.add_transaction("AAPL", "2026-01-02", 100.0, 1.0, "CAD", "BUY",
                       1.0, portfolio_id=pid)

    def q(symbol):
        if symbol == "SLOW":
            time.sleep(2)
        return make_quote(symbol, 110.0, 100.0, "CAD")

    monkeypatch.setattr(app_module, "get_quote", q)
    monkeypatch.setattr(app_module, "_UPSTREAM_DEADLINE_SECONDS", 0.2)
    token = create_token(client).get_json()["token"]
    started = time.monotonic()
    res = client.get("/api/widget/summary", headers=auth(token))
    elapsed = time.monotonic() - started
    assert res.status_code == 200
    assert elapsed < 1.5, "request thread must free at the deadline"
    body = res.get_json()
    assert body["unpriced"] == ["SLOW"]
    assert body["total_value"] == pytest.approx(110.0)


def test_widget_summary_fallback_fx_deadline_marks_slow_unpriced(
        client, fake_market, monkeypatch):
    """Regression: a CAD-stored tx whose quote reports USD was not
    prefetched for FX, so the fallback live-FX fetch must still obey the
    overall upstream deadline instead of blocking until it returns."""
    pid = main_portfolio_id()
    db.add_transaction("AAPL", "2026-01-02", 100.0, 1.0, "CAD", "BUY",
                       1.0, portfolio_id=pid)
    fake_market.quotes["AAPL"] = make_quote("AAPL", 110.0, 100.0, "USD")

    def slow_fx(base, target):
        time.sleep(2)
        return 1.4

    monkeypatch.setattr(app_module, "get_fx_rate", slow_fx)
    monkeypatch.setattr(app_module, "_UPSTREAM_DEADLINE_SECONDS", 0.2)
    token = create_token(client).get_json()["token"]
    started = time.monotonic()
    res = client.get("/api/widget/summary", headers=auth(token))
    elapsed = time.monotonic() - started
    assert res.status_code == 200
    assert elapsed < 1.5, "fallback FX fetch must free at the deadline"
    body = res.get_json()
    assert body["unpriced"] == ["AAPL"]
    assert body["total_value"] == 0.0


@pytest.mark.parametrize("mutate", [
    lambda q: q.update(price=float("inf"), change=float("inf")),
    lambda q: q.update(change=float("nan")),
    lambda q: q.update(price=float("nan"), change=float("nan")),
], ids=["inf-price", "nan-change", "nan-price"])
def test_widget_summary_nonfinite_quote_is_unpriced_not_infinity(
        client, fake_market, mutate):
    pid = main_portfolio_id()
    db.add_transaction("AAPL", "2026-01-02", 100.0, 1.0, "CAD", "BUY",
                       1.0, portfolio_id=pid)
    quote = make_quote("AAPL", 110.0, 100.0, "CAD")
    mutate(quote)
    fake_market.quotes["AAPL"] = quote
    token = create_token(client).get_json()["token"]
    res = client.get("/api/widget/summary", headers=auth(token))
    assert res.status_code == 200
    assert "Infinity" not in res.get_data(as_text=True)
    assert "NaN" not in res.get_data(as_text=True)
    body = res.get_json()
    assert body["unpriced"] == ["AAPL"]
    assert body["total_value"] == 0.0


def test_get_widget_token_orphan_user_fails_closed(client, fake_market,
                                                   fresh_db):
    plain = "orphan-token-abcdefghijklmnopqrstuvwxyz"
    with sqlite3.connect(fresh_db) as conn:
        conn.execute(
            "INSERT INTO widget_tokens (user_id, portfolio_id, scope,"
            " token_hash, created_at) VALUES (999, ?, 'portfolio', ?,"
            " '2026-01-01T00:00:00+00:00')",
            (main_portfolio_id(), token_hash(plain)))
        conn.commit()
    assert db.get_widget_token(token_hash(plain)) is None
    assert client.get(
        "/api/widget/summary", headers=auth(plain)).status_code == 401


def test_create_widget_token_replace_scope_mismatch_refused(client):
    created = create_token(client).get_json()
    with pytest.raises(ValueError, match="replace_not_owned"):
        db.create_widget_token(
            CLIENT_USER_ID, None, token_hash("replaced-by-wrong-scope"),
            "2026-01-01T00:00:00+00:00", scope="watchlist",
            replace_token_id=created["id"])
    # Original token survives the refused replace.
    listed = client.get("/api/widget/tokens").get_json()
    assert [item["id"] for item in listed] == [created["id"]]


def test_replace_scope_mismatch_via_route_is_404(client):
    created = create_token(client).get_json()
    res = client.post("/api/widget/tokens", json={
        "scope": "watchlist", "replace_token_id": created["id"]})
    assert res.status_code == 404
    assert res.get_json() == {"error": "token not found"}


def test_create_widget_token_integrity_error_is_404_not_500(
        client, monkeypatch):
    def boom(*args, **kwargs):
        raise sqlite3.IntegrityError("FOREIGN KEY constraint failed")

    monkeypatch.setattr(db, "create_widget_token", boom)
    res = create_token(client)
    assert res.status_code == 404
    assert res.get_json() == {"error": "not found"}
    assert res.headers.get("Cache-Control") == "no-store"


def test_touch_future_last_used_refreshes(client, fake_market):
    created = create_token(client).get_json()
    token, token_id = created["token"], created["id"]
    future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(
        timespec="seconds")
    db.touch_widget_token(token_id, future)
    assert client.get(
        "/api/widget/summary", headers=auth(token)).status_code == 200
    assert db.get_widget_token(token_hash(token))["last_used_at"] != future


def test_touch_runs_after_payload_computed(client, fake_market, monkeypatch):
    token = create_token(client).get_json()["token"]
    order = []
    real_summary = app_module._portfolio_summary_data

    def tracked_summary(portfolio_id, request_id):
        order.append("summary")
        return real_summary(portfolio_id, request_id)

    def tracked_touch(token_id, used_at):
        order.append("touch")

    monkeypatch.setattr(app_module, "_portfolio_summary_data", tracked_summary)
    monkeypatch.setattr(db, "touch_widget_token", tracked_touch)
    res = client.get("/api/widget/summary", headers=auth(token))
    assert res.status_code == 200
    assert order == ["summary", "touch"]


def test_market_data_single_flight_waiter_times_out(monkeypatch):
    monkeypatch.setattr(
        market_data, "_SINGLE_FLIGHT_WAIT_TIMEOUT_SECONDS", 0.2)
    stalled = Future()
    with market_data._market_lock:
        market_data._cache.pop("ZZWAIT1", None)
        market_data._inflight_quotes["ZZWAIT1"] = stalled
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            market_data.get_quote("ZZWAIT1")
        assert time.monotonic() - started < 1.5
    finally:
        with market_data._market_lock:
            market_data._inflight_quotes.pop("ZZWAIT1", None)


def test_preferences_js_rename_delete_and_load_guards():
    js = (ROOT / "static/js/preferences.js").read_text()
    rename = js.split('action === "rename"', 1)[1].split(
        'action === "delete"', 1)[0]
    assert "window.dispatchEvent" in rename
    assert "portfoliarr:widgets-reload" in rename
    delete = js.split('action === "delete"', 1)[1].split(
        "document.addEventListener", 1)[0]
    assert "window.dispatchEvent" in delete
    assert "portfoliarr:widgets-reload" in delete
    segment = js.split("manageWidgetTokens", 1)[1]
    assert "loadSequence" in segment
    assert "Array.isArray(tokens)" in segment
