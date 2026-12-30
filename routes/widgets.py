"""Widget token endpoints and bearer-only widget data routes (#51, #59).

Extracted from app.py so the route module can be registered by
register_routes(flask_app) without a top-level import of app.
"""

import hashlib
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from flask import g, jsonify, request

import db


def _hash_widget_token(token):
    """SHA-256 hex of a bearer token. One-way: the DB holds only this."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _now_iso_utc():
    """Second-resolution ISO-8601 UTC — the tokens table's timestamp text
    (SQLite has no datetime type). Timezone-aware on purpose: display can
    format it without guessing whether a naive value was local or UTC."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _widget_no_store(response):
    """Mark a widget-route response non-cacheable (tokens/payloads)."""
    import app as _app_mod

    if isinstance(response, tuple):
        response = _app_mod.app.make_response(response)
    response.headers["Cache-Control"] = "no-store"
    return response


def _widget_origin_denied():
    """True when an Origin header names a different origin than this host.

    Same comparison as _read_telemetry_json; a MISSING Origin is fine
    (the Android widget sends none, and a non-browser client cannot be
    a confused deputy the way a cross-site browser form can).
    """
    origin = request.headers.get("Origin")
    return origin is not None and origin != request.host_url.rstrip("/")


def _touch_widget_token_safely(row):
    """Record last_used_at at most once an hour, never failing the fetch.

    A naive or malformed stored timestamp counts as stale (touch it);
    an aware one younger than an hour is left alone — a widget polls
    often, and a write per poll is wasted disk. A failed touch only
    logs (token id ONLY — never the credential or the header).
    """
    import app as _app_mod

    token_id = row["id"]
    last_used = row.get("last_used_at") if hasattr(row, "get") else None
    parsed = None
    if isinstance(last_used, str) and last_used:
        try:
            parsed = datetime.fromisoformat(last_used)
        except ValueError:
            parsed = None
    if parsed is not None and parsed.tzinfo is not None:
        age = datetime.now(timezone.utc) - parsed
        # 0 <= age < 1h is fresh. A FUTURE timestamp (age < 0, e.g. clock
        # skew) counts as stale too, so it refreshes instead of freezing.
        if timedelta(0) <= age < timedelta(hours=1):
            return
    try:
        db.touch_widget_token(token_id, _now_iso_utc())
    except Exception:
        _app_mod.app.logger.warning(
            "event=widget_token_touch_failed request_id=%s token_id=%s",
            getattr(g, "request_id", "none"), token_id)


def _widget_freshness_fields():
    """Additive H9 freshness fields for widget payloads: when served and
    whether _stale_scope observed any stale cache hit during this request."""
    import app as _app_mod

    scope = getattr(g, "_stale_scope", None) or _app_mod._stale_scope_var.get()
    stale = bool(scope.get("served_stale")) if isinstance(scope, dict) else False
    return {"served_at": int(time.time()), "stale": stale}


def _widget_create_error(exc):
    """Map db.create_widget_token's cap/replace refusals to HTTP."""
    if isinstance(exc, sqlite3.IntegrityError):
        # e.g. the portfolio was deleted between the ownership check and
        # the insert (FK violation) — a 404, not a 500.
        return _widget_no_store(
            (jsonify({"error": "not found"}), 404))
    if str(exc) == "widget_token_cap":
        return _widget_no_store((jsonify({
            "error": "widget token limit reached;"
                     " revoke a token in Preferences first"}), 409))
    if str(exc) == "replace_not_owned":
        return _widget_no_store(
            (jsonify({"error": "token not found"}), 404))
    raise exc


def _widget_portfolio_id(body):
    """A positive integer portfolio_id from a JSON body, or None.

    bool is checked FIRST because `isinstance(True, int)` is True in
    Python — without it, `{"portfolio_id": true}` would be read as id 1.
    The 2**63-1 bound keeps SQLite's signed-64-bit integer binding safe.
    """
    if not isinstance(body, dict):
        return None
    pid = body.get("portfolio_id")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid < 1 \
            or pid > 2**63 - 1:
        return None
    return pid


def widget_tokens_api():
    """List (GET) or create (POST) widget tokens for the signed-in user.

    Creation takes either `{"portfolio_id": N}` (the portfolio widget) or
    `{"scope": "watchlist"}` (the watchlist widget, #59). The ownership
    check for a portfolio is explicit because this path sits outside the
    portfolio hook's scope. The reply carries the plaintext token ONCE —
    the list endpoint never repeats it.
    """
    import app as _app_mod

    if request.method == "GET":
        return _widget_no_store(jsonify(db.list_widget_tokens(g.user["id"])))
    if _widget_origin_denied():
        return _widget_no_store(
            (jsonify({"error": "forbidden origin"}), 403))

    body = request.get_json(silent=True)
    # Optional replace: the phone reconfiguring a widget replaces its
    # CURRENT token in the same write, so creation at the cap still fits
    # and exactly one credential per widget stays live. Absent = create.
    replace_token_id = None
    if isinstance(body, dict) and "replace_token_id" in body:
        raw_replace = body["replace_token_id"]
        if isinstance(raw_replace, bool) or not isinstance(raw_replace, int) \
                or raw_replace < 1 or raw_replace > 2**63 - 1:
            return _widget_no_store((jsonify({
                "error": "replace_token_id must be a positive integer"}), 400))
        replace_token_id = raw_replace

    scope = body.get("scope") if isinstance(body, dict) else None
    if scope == "watchlist":
        if "portfolio_id" in body:
            # Ambiguous: a watchlist token names no portfolio.
            return _widget_no_store((jsonify(
                {"error": "watchlist tokens take no portfolio_id"}), 400))
        token = secrets.token_urlsafe(32)
        created_at = _now_iso_utc()
        try:
            token_id = db.create_widget_token(
                g.user["id"], None, _hash_widget_token(token), created_at,
                scope="watchlist", replace_token_id=replace_token_id)
        except (ValueError, sqlite3.IntegrityError) as exc:
            return _widget_create_error(exc)
        _app_mod.app.logger.info(
            "event=widget_token_created request_id=%s scope=watchlist"
            " token_id=%d", g.request_id, token_id)
        return _widget_no_store((jsonify({
            "id": token_id,
            "token": token,
            "scope": "watchlist",
            "created_at": created_at,
        }), 201))

    # An explicit "portfolio" scope is accepted as a synonym for the
    # portfolio_id path below; any other value is an unknown scope.
    if scope is not None and scope != "portfolio":
        return _widget_no_store((jsonify({"error": "unknown scope"}), 400))

    portfolio_id = _widget_portfolio_id(body)
    if portfolio_id is None:
        return _widget_no_store((jsonify(
            {"error": "portfolio_id must be a positive integer"}), 400))
    portfolio = db.get_portfolio(portfolio_id, g.user["id"])
    if portfolio is None:
        return _widget_no_store(
            (jsonify({"error": "portfolio not found"}), 404))

    token = secrets.token_urlsafe(32)
    created_at = _now_iso_utc()
    try:
        token_id = db.create_widget_token(
            g.user["id"], portfolio["id"], _hash_widget_token(token),
            created_at, replace_token_id=replace_token_id)
    except (ValueError, sqlite3.IntegrityError) as exc:
        return _widget_create_error(exc)
    # Audit without the credential: ids and the portfolio only.
    _app_mod.app.logger.info(
        "event=widget_token_created request_id=%s portfolio_id=%d token_id=%d",
        g.request_id, portfolio["id"], token_id)
    return _widget_no_store((jsonify({
        "id": token_id,
        "token": token,
        "scope": "portfolio",
        "portfolio_id": portfolio["id"],
        "portfolio_name": portfolio["name"],
        "created_at": created_at,
    }), 201))


def widget_token_api(token_id):
    """Revoke one token. Another user's token reads as a 404, the same
    rule as every other owned row in this file."""
    import app as _app_mod

    if _widget_origin_denied():
        return _widget_no_store(
            (jsonify({"error": "forbidden origin"}), 403))
    if token_id > 2**63 - 1:
        # Outside SQLite's signed-64-bit range: no such row can exist,
        # and binding it would raise OverflowError instead of a 404.
        return _widget_no_store(
            (jsonify({"error": "token not found"}), 404))
    if not db.delete_widget_token(token_id, g.user["id"]):
        return _widget_no_store(
            (jsonify({"error": "token not found"}), 404))
    _app_mod.app.logger.info("event=widget_token_revoked request_id=%s token_id=%d",
                             g.request_id, token_id)
    return _widget_no_store(("", 204))


def widget_summary():
    """The portfolio widget's data: one bearer token in, the CAD payload out.

    This route is in AUTH_EXEMPT_ENDPOINTS because a widget has no
    session; the token check below IS the authentication. Only a
    `scope='portfolio'` token is accepted here (#59's watchlist token is
    401). The reply is a
    deliberate SUBSET of the dashboard summary — only what the widget
    paints (no holdings, no cost basis) — and the numbers come from the
    same `_portfolio_summary_data` helper, so the two can never drift.
    An explicit ?portfolio_id= query is ignored: the token names its
    portfolio, and nothing may steer it.
    """
    import app as _app_mod

    header = request.headers.get("Authorization", "")
    token = header[len("Bearer "):].strip() if header.startswith("Bearer ") else ""
    row = db.get_widget_token(_hash_widget_token(token)) if token else None
    if (row is None or row["scope"] != "portfolio"
            or row["portfolio_name"] is None):
        # Fail closed: a portfolio token whose portfolio row is gone (only
        # reachable by editing the DB by hand) must not serve zeros.
        return _widget_no_store(
            (jsonify({"error": "authentication required"}), 401))

    data = _app_mod._portfolio_summary_data(row["portfolio_id"], g.request_id)
    response = jsonify({
        "portfolio_name": row["portfolio_name"],
        "currency": data["currency"],
        "total_value": data["total_value"],
        "day_gain": data["day_gain"],
        "day_gain_pct": data["day_gain_pct"],
        "total_gain": data["total_gain"],
        "total_gain_pct": data["total_gain_pct"],
        "unpriced": data["unpriced"],
        **_widget_freshness_fields(),
    })
    # Touch runs after payload assembly, so it cannot delay computing the
    # payload above; it still runs on this request thread, so a locked DB
    # can add wait here.
    _touch_widget_token_safely(row)
    return _widget_no_store(response)


def widget_watchlist():
    """The watchlist widget's data (#59): one bearer token in, the
    watchlist quotes out.

    Same exemption and same self-check as widget_summary. Only a
    `scope='watchlist'` token is accepted here; a portfolio token is 401.
    The reply DELIBERATELY diverges from the session /api/watchlist
    route: through the shared `_watchlist_quotes_payload` helper with
    `for_widget=True` it is capped at 200 symbols (`truncated_count`)
    and quotes carry no company names. The token names its owner, so
    no query can steer it.
    """
    import app as _app_mod

    header = request.headers.get("Authorization", "")
    token = header[len("Bearer "):].strip() if header.startswith("Bearer ") else ""
    row = db.get_widget_token(_hash_widget_token(token)) if token else None
    if row is None or row["scope"] != "watchlist":
        return _widget_no_store(
            (jsonify({"error": "authentication required"}), 401))

    payload = _app_mod._watchlist_quotes_payload(
        row["user_id"], g.request_id, "widget_watchlist", for_widget=True)
    payload.update(_widget_freshness_fields())
    response = jsonify(payload)
    # Touch runs after payload assembly (see widget_summary): it cannot
    # delay computing the payload, but it still runs on this thread.
    _touch_widget_token_safely(row)
    return _widget_no_store(response)


def register_routes(flask_app) -> None:
    flask_app.add_url_rule(
        "/api/widget/tokens", endpoint="widget_tokens_api",
        view_func=widget_tokens_api, methods=["GET", "POST"])
    flask_app.add_url_rule(
        "/api/widget/tokens/<int:token_id>", endpoint="widget_token_api",
        view_func=widget_token_api, methods=["DELETE"])
    flask_app.add_url_rule(
        "/api/widget/summary", endpoint="widget_summary",
        view_func=widget_summary, methods=["GET"])
    flask_app.add_url_rule(
        "/api/widget/watchlist", endpoint="widget_watchlist",
        view_func=widget_watchlist, methods=["GET"])
