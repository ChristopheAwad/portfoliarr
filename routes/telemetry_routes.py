"""Telemetry settings, local telemetry reports, and browser perf beacons."""

from contextlib import contextmanager
import json
import math
import re
import secrets
import sqlite3
import threading
import time

from flask import g, jsonify, request
from werkzeug.exceptions import RequestEntityTooLarge

import db
import perf
import telemetry


# The beacon is untrusted, so its endpoint strings are mapped to a bounded
# allowlist before they become metric tags. Unknown paths are dropped: a
# hand-rolled beacon must not be able to grow the aggregate per-symbol.
_CLIENT_STATIC_ENDPOINTS = frozenset({
    "/api/portfolios", "/api/auth/signup-toggle", "/api/auth/password",
    "/api/users", "/api/widget/tokens", "/api/indices", "/api/watchlist",
    "/api/market/volume-leaders", "/api/portfolio/summary",
    "/api/portfolio/history", "/api/portfolio/allocation",
    "/api/portfolio/realized", "/api/portfolio/position",
    "/api/transactions", "/api/search", "/api/perf", "/api/perf/client",
    "/api/transactions/import/preview", "/api/transactions/import/commit",
})
_CLIENT_DYNAMIC_ENDPOINTS = (
    (re.compile(r"/api/quote/[^/]+"), "/api/quote/:symbol"),
    (re.compile(r"/api/fund-classification/[^/]+$"),
     "/api/fund-classification/:symbol"),
    (re.compile(r"/api/stock/[^/]+$"), "/api/stock/:symbol"),
    (re.compile(r"/api/stock/[^/]+/stats$"), "/api/stock/:symbol/stats"),
    (re.compile(r"/api/stock/[^/]+/history$"), "/api/stock/:symbol/history"),
    (re.compile(r"/api/stock/[^/]+/financials$"),
     "/api/stock/:symbol/financials"),
    (re.compile(r"/api/stock/[^/]+/events$"), "/api/stock/:symbol/events"),
    (re.compile(r"/api/transactions/ticker/[^/]+$"),
     "/api/transactions/ticker/:symbol"),
    (re.compile(r"/api/transactions/\d+$"), "/api/transactions/:id"),
    (re.compile(r"/api/watchlist/[^/]+$"), "/api/watchlist/:symbol"),
    (re.compile(r"/api/portfolios/\d+/move$"), "/api/portfolios/:id/move"),
    (re.compile(r"/api/portfolios/\d+$"), "/api/portfolios/:id"),
    (re.compile(r"/api/widget/tokens/\d+$"), "/api/widget/tokens/:id"),
    (re.compile(r"/api/users/\d+$"), "/api/users/:id"),
)

_telemetry_lock = threading.Lock()
_telemetry_warning_lock = threading.Lock()


def _client_endpoint(path):
    """Normalize a beacon path to a bounded template, or None if unknown.

    Query strings and fragments are stripped first, so even a hand-rolled
    beacon cannot smuggle them into a tag or break the path match.
    """
    clean = path.split("?", 1)[0].split("#", 1)[0]
    if clean in _CLIENT_STATIC_ENDPOINTS:
        return clean
    for pattern, template in _CLIENT_DYNAMIC_ENDPOINTS:
        if pattern.fullmatch(clean):
            return template
    return None


@contextmanager
def _telemetry_guard():
    """Acquire at the outer boundary only; no application work inside."""
    if not _telemetry_lock.acquire(timeout=telemetry.TIMEOUT):
        raise TimeoutError("Telemetry is busy")
    try:
        yield
    finally:
        _telemetry_lock.release()


def _telemetry_generation_locked():
    value = db.get_setting(telemetry.SETTING, timeout=telemetry.TIMEOUT)
    return value if telemetry.is_generation(value) else None


def _telemetry_warning():
    import app as _app_mod
    with _telemetry_warning_lock:
        now = time.monotonic()
        if now - _app_mod._telemetry_last_warning < 60:
            return
        _app_mod._telemetry_last_warning = now
    _app_mod.app.logger.warning("event=local_telemetry_unavailable")


def _telemetry_snapshot():
    with _telemetry_guard():
        return _telemetry_generation_locked()


def _telemetry_path():
    return db.DB_PATH.with_name("telemetry.db")


def _telemetry_write(generation, events):
    with _telemetry_guard():
        if generation == _telemetry_generation_locked():
            telemetry.record(_telemetry_path(), events)


def _telemetry_page_state():
    try:
        generation = _telemetry_snapshot()
        return generation, generation is not None
    except (OSError, sqlite3.Error):
        _telemetry_warning()
        return None, None


def _start_telemetry_action(metric):
    try:
        generation = _telemetry_snapshot()
        if generation is not None:
            g.telemetry_action = (generation, metric)
    except Exception:
        _telemetry_warning()


def _finish_telemetry_action(status):
    try:
        action = g.get("telemetry_action")
        if action is None:
            return
        generation, metric = action
        outcome, reason = g.get("telemetry_outcome", (None, None))
        if status >= 500:
            outcome, reason = "failed", "internal"
        elif outcome is None:
            if 200 <= status < 300:
                outcome = "success"
            else:
                outcome = "failed"
                reason = {400: "validation", 404: "not_found"}.get(status, "rejected")
        _telemetry_write(generation, [(metric, outcome, reason, None, None)])
    except Exception:
        # A committed transaction must never fail in the client's eyes
        # because this optional measurement could not be written.
        _telemetry_warning()


def _record_import_outcome(accepted, reasons):
    if not reasons and accepted:
        g.telemetry_outcome = ("success", None)
        return
    reason = next((value for value in ("write", "unquotable", "format")
                   if value in reasons), "no_eligible_rows")
    g.telemetry_outcome = ("partial" if accepted else "failed", reason)


def _note_completed_request():
    """Count one request and emit a durable perf_summary at the interval."""
    import app as _app_mod
    total = perf.request_completed()
    with _app_mod._perf_summary_lock:
        if total - _app_mod._perf_last_summary_total < _app_mod.PERF_SUMMARY_EVERY:
            return
        _app_mod._perf_last_summary_total = total
    _log_perf_summary(total)


def _log_perf_summary(total):
    """Log the slowest endpoints and cache hit rates as INFO key=value lines.

    This is the durable record: the aggregate itself dies with the
    process, so `docker logs` is where trends over time live.
    """
    import app as _app_mod
    snapshot = perf.snapshot()
    _app_mod.app.logger.info(
        "event=perf_summary requests=%d uptime_s=%.0f",
        total, snapshot["uptime_s"],
    )
    http_by_name = {}
    for row in snapshot["metrics"]:
        if not row["name"].startswith("http.") or row["count"] == 0:
            continue
        name = row["name"][len("http."):]
        existing = http_by_name.get(name)
        if existing is None:
            http_by_name[name] = {
                "name": name, "count": row["count"],
                "p50_ms": row["p50_ms"], "p95_ms": row["p95_ms"],
                "max_ms": row["max_ms"],
            }
            continue
        existing["count"] += row["count"]
        existing["p50_ms"] = max(existing["p50_ms"], row["p50_ms"])
        existing["p95_ms"] = max(existing["p95_ms"], row["p95_ms"])
        existing["max_ms"] = max(existing["max_ms"], row["max_ms"])
    http_rows = sorted(http_by_name.values(),
                       key=lambda row: row["p95_ms"], reverse=True)
    for row in http_rows[:3]:
        _app_mod.app.logger.info(
            "event=perf_summary endpoint=%s count=%d p50_ms=%.1f "
            "p95_ms=%.1f max_ms=%.1f",
            row["name"], row["count"],
            row["p50_ms"], row["p95_ms"], row["max_ms"],
        )
    by_name = {}
    for row in snapshot["metrics"]:
        by_name.setdefault(row["name"], []).append(row)
    for name in ("market.get_quote", "market.get_history",
                 "market.get_name", "market.get_profile",
                 "market.get_financials", "market.get_events",
                 "market.get_volume_leaders"):
        rows = by_name.get(name)
        if not rows:
            continue
        counts = {"hit": 0, "miss": 0, "wait": 0, "stale": 0}
        miss_p95 = 0.0
        for row in rows:
            outcome = row["tags"].get("cache")
            if outcome in counts:
                counts[outcome] += row["count"]
            if outcome == "miss":
                miss_p95 = max(miss_p95, row["p95_ms"])
        calls = (counts["hit"] + counts["miss"] + counts["wait"]
                 + counts["stale"])
        cached = counts["hit"] + counts["stale"]
        hit_rate = cached / calls if calls else 0.0
        _app_mod.app.logger.info(
            "event=perf_summary cache=%s hit=%d miss=%d wait=%d stale=%d "
            "hit_rate=%.2f miss_p95_ms=%.1f",
            name, counts["hit"], counts["miss"], counts["wait"],
            counts["stale"], hit_rate, miss_p95,
        )


def _read_telemetry_json(limit):
    origin = request.headers.get("Origin")
    fetch_site = request.headers.get("Sec-Fetch-Site")
    if ((origin is not None and origin != request.host_url.rstrip("/"))
            or (fetch_site is not None and fetch_site != "same-origin")):
        return None, (jsonify(error="same-origin request required"), 403)
    if request.mimetype != "application/json":
        return None, (jsonify(error="application/json required"), 415)
    request.max_content_length = limit if request.content_length is not None else limit + 1
    try:
        raw = request.get_data(cache=False)
    except RequestEntityTooLarge:
        raw = None
    if raw is None or len(raw) > limit:
        return None, (jsonify(error="payload too large"), 413)

    def unique_object(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate JSON key")
        return obj

    try:
        return json.loads(raw, object_pairs_hook=unique_object), None
    except (ValueError, RecursionError):
        return None, (jsonify(error="invalid JSON"), 400)


def telemetry_settings():
    import app as _app_mod
    denied = _app_mod._require_owner()
    if denied:
        return denied
    desired = None
    if request.method == "PUT":
        body, error = _read_telemetry_json(256)
        if error:
            return error
        if not isinstance(body, dict) or set(body) != {"enabled"} or type(body["enabled"]) is not bool:
            return jsonify(error="expected an enabled boolean"), 400
        desired = body["enabled"]
    try:
        with _telemetry_guard():
            enabled = _telemetry_generation_locked() is not None
            if desired is not None and desired != enabled:
                db.set_setting(telemetry.SETTING, secrets.token_hex(16) if desired else "off",
                               timeout=telemetry.TIMEOUT)
                enabled = desired
    except (OSError, sqlite3.Error):
        _telemetry_warning()
        return jsonify(error="telemetry settings unavailable"), 503
    return jsonify(enabled=enabled)


def telemetry_report():
    import app as _app_mod
    denied = _app_mod._require_owner()
    if denied:
        return denied
    try:
        generation = _telemetry_snapshot()
        if generation is None:
            return jsonify(error="local telemetry is off"), 404
        data = telemetry.report(_telemetry_path())
        current = _telemetry_snapshot()
        if current is None:
            return jsonify(error="local telemetry is off"), 404
        if current != generation:
            return jsonify(error="telemetry setting changed; try again"), 503
    except (OSError, sqlite3.Error, KeyError):
        _telemetry_warning()
        return jsonify(error="weekly report unavailable"), 503
    return jsonify(data)


def telemetry_client():
    body, error = _read_telemetry_json(2048)
    if error:
        return error
    batch = telemetry.parse_batch(body)
    if batch is None:
        return jsonify(error="invalid telemetry batch"), 400
    try:
        _telemetry_write(*batch)
    except (OSError, sqlite3.Error):
        _telemetry_warning()
    return "", 204


def perf_api():
    """Return the process-memory performance snapshot (signed in).

    Keys are bounded operation/endpoint names — never per-symbol — so the
    payload stays small no matter how many tickers the ledger holds.
    """
    return jsonify(perf.snapshot())


def _client_ms(value):
    """A beacon duration as a clean float in [0, 600000], else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if math.isnan(value) or math.isinf(value):
        return None
    if value < 0 or value > 600000:
        return None
    return round(float(value), 1)


def perf_client():
    """Accept one browser performance beacon (auth-exempt, strictly capped).

    The payload is UNTRUSTED: size-capped, JSON-object-only, allowlisted
    page names, bounded numbers, capped fetch list. Invalid parts are
    DROPPED, never rejected — a malformed beacon must not cost the page
    anything. No query strings, symbols, or financial data are ever
    logged from here (paths are not logged at all; only the count).
    """
    import app as _app_mod
    request.max_content_length = (
        _app_mod.CLIENT_PERF_MAX_BYTES
        if request.content_length is not None
        else _app_mod.CLIENT_PERF_MAX_BYTES + 1
    )
    try:
        raw = request.get_data(cache=False)
    except RequestEntityTooLarge:
        return jsonify({"error": "payload too large"}), 413
    if len(raw) > _app_mod.CLIENT_PERF_MAX_BYTES:
        return jsonify({"error": "payload too large"}), 413
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return jsonify({"error": "invalid json"}), 400
    if not isinstance(payload, dict):
        return jsonify({"error": "invalid json"}), 400

    page = payload.get("page")
    if not isinstance(page, str) or page.lower() not in _app_mod.CLIENT_PERF_PAGES:
        page = "other"

    ttfb = _client_ms(payload.get("ttfb_ms"))
    dom = _client_ms(payload.get("dom_ms"))
    load = _client_ms(payload.get("load_ms"))
    lcp = _client_ms(payload.get("lcp_ms"))
    for phase, value in (("ttfb", ttfb), ("dom", dom),
                         ("load", load), ("lcp", lcp)):
        if value is not None:
            perf.record("client.page_phase", value, page=page, phase=phase)
    if load is not None:
        perf.record("client.page_load", load, page=page)

    fetches = payload.get("fetches")
    accepted = 0
    if isinstance(fetches, list):
        for item in fetches[:_app_mod.CLIENT_PERF_MAX_FETCHES]:
            if not isinstance(item, dict):
                continue
            raw_endpoint = item.get("endpoint")
            endpoint = _client_endpoint(raw_endpoint) \
                if isinstance(raw_endpoint, str) else None
            if endpoint is None:
                continue
            ms = _client_ms(item.get("ms"))
            if ms is None:
                continue
            perf.record("client.fetch", ms, endpoint=endpoint)
            server_ms = _client_ms(item.get("server_ms"))
            if server_ms is not None:
                perf.record("client.server", server_ms, endpoint=endpoint)
            accepted += 1

    _app_mod.app.logger.info(
        "event=client_perf request_id=%s page=%s ttfb_ms=%s load_ms=%s "
        "lcp_ms=%s fetches=%d",
        _app_mod._request_id(), page, ttfb if ttfb is not None else "-",
        load if load is not None else "-",
        lcp if lcp is not None else "-", accepted,
    )
    return "", 204


def register_routes(flask_app) -> None:
    """Register the telemetry and perf endpoints on the Flask app."""
    flask_app.add_url_rule(
        "/api/telemetry/settings", "telemetry_settings", telemetry_settings,
        methods=["GET", "PUT"],
    )
    flask_app.add_url_rule(
        "/api/telemetry/report", "telemetry_report", telemetry_report,
        methods=["GET"],
    )
    flask_app.add_url_rule(
        "/api/telemetry/client", "telemetry_client", telemetry_client,
        methods=["POST"],
    )
    flask_app.add_url_rule(
        "/api/perf", "perf_api", perf_api, methods=["GET"],
    )
    flask_app.add_url_rule(
        "/api/perf/client", "perf_client", perf_client, methods=["POST"],
    )
