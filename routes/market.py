"""Market overview, watchlist and stock-detail routes.

Extracted from app.py. Shared application helpers are resolved through the
``app`` module inside each view so this module has no import-time dependency
on app.py (avoiding circular imports).
"""

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from datetime import date

from flask import g, jsonify, render_template, request


# The dashboard's market overview is TABBED: one category on screen at a
# time, so /api/indices fetches only that category. This is a product
# decision (which markets each tab tracks), so it lives in the route
# layer, not in the generic data module. Insertion order here IS the
# display order of tabs and instruments. The template renders tabs,
# panels, labels and links straight from this dict (one source of truth);
# INDEX_SYMBOLS below is a DERIVED flat list kept only for code that
# needs "every supported symbol" (the comparison tests).
MARKET_CATEGORIES = {
    "north-america": {
        "label": "North America",
        "instruments": [
            {"symbol": "^GSPC", "label": "S&P 500"},
            {"symbol": "^IXIC", "label": "Nasdaq"},
            {"symbol": "^GSPTSE", "label": "TSX"},
            {"symbol": "^RUT", "label": "Russell 2000"},
        ],
    },
    "europe": {
        "label": "Europe",
        "instruments": [
            {"symbol": "^STOXX", "label": "STOXX Europe 600"},
            {"symbol": "^FTSE", "label": "FTSE 100"},
            {"symbol": "^GDAXI", "label": "DAX"},
            {"symbol": "^FCHI", "label": "CAC 40"},
        ],
    },
    "asia-pacific": {
        "label": "Asia-Pacific",
        "instruments": [
            {"symbol": "^N225", "label": "Nikkei 225"},
            {"symbol": "^HSI", "label": "Hang Seng"},
            {"symbol": "000001.SS", "label": "Shanghai Composite"},
            {"symbol": "^NSEI", "label": "Nifty 50"},
            {"symbol": "^AXJO", "label": "ASX 200"},
        ],
    },
    "crypto": {
        "label": "Crypto",
        "instruments": [
            {"symbol": "BTC-USD", "label": "Bitcoin"},
            {"symbol": "ETH-USD", "label": "Ethereum"},
            {"symbol": "SOL-USD", "label": "Solana"},
            {"symbol": "XRP-USD", "label": "XRP"},
        ],
    },
    "commodities": {
        "label": "Commodities",
        "instruments": [
            {"symbol": "GC=F", "label": "Gold"},
            {"symbol": "CL=F", "label": "WTI Oil"},
            {"symbol": "HG=F", "label": "Copper"},
            {"symbol": "NG=F", "label": "Natural Gas"},
        ],
    },
    "currencies": {
        "label": "Currencies",
        "instruments": [
            {"symbol": "USDCAD=X", "label": "USD/CAD"},
            {"symbol": "EURCAD=X", "label": "EUR/CAD"},
            {"symbol": "GBPCAD=X", "label": "GBP/CAD"},
            {"symbol": "JPYCAD=X", "label": "JPY/CAD"},
        ],
    },
}

# Flat, ordered list of every configured symbol (category order preserved).
# DERIVED — never edit this by hand; add symbols in MARKET_CATEGORIES above.
INDEX_SYMBOLS = [
    inst["symbol"]
    for cat in MARKET_CATEGORIES.values()
    for inst in cat["instruments"]
]

# The category served when ?category= is missing or empty: the live-smoke
# URL /api/indices (no query) must keep returning a real payload.
DEFAULT_MARKET_CATEGORY = "north-america"


# JSON endpoint that powers the dashboard's tabbed market overview. The
# browser's JavaScript fetches this URL for the ACTIVE category only.
# Returns a JSON *list* of quote dicts (successes only).
def index_quotes():
    """Return live quotes for ONE market category (the active tab).

    ?category= selects the tab; missing/empty = North America, so the
    no-query live-smoke URL keeps returning a real payload. An unknown
    category is a 400 BEFORE any quote call. Per-symbol resilience: one
    dead symbol is skipped (its cell shows "—") and only an ALL-dead
    category earns a 503.
    """
    import app as _app_mod

    category = request.args.get("category", "").strip() or DEFAULT_MARKET_CATEGORY
    if category not in MARKET_CATEGORIES:
        # Client error before any quote call — no Yahoo traffic for a
        # request the server will refuse.
        return jsonify({"error": "invalid market category"}), 400

    symbols = [inst["symbol"] for inst in MARKET_CATEGORIES[category]["instruments"]]

    # Fetch the category's quotes in parallel — each is an independent
    # yfinance call, so threading cuts wall time from N×sequential to
    # ~1×slowest. Same pattern as portfolio_history's history fetch.
    def fetch_index_quote(symbol):
        try:
            return symbol, _app_mod.get_quote(symbol), None
        except Exception as exc:
            # Boundary rule: catch WIDE at the edge of the system (yfinance
            # can fail in many ways) and degrade gracefully, per symbol.
            # On screen the cell just shows "—" — this log line IS the
            # reason, and it names the CATEGORY so a panel-wide blank is
            # diagnosable from server output alone.
            return symbol, None, type(exc).__name__

    quotes_map = {}
    failures = []
    with ThreadPoolExecutor(max_workers=min(len(symbols), 8)) as pool:
        # _submit futures (not pool.map) so contextvars — the stale scope —
        # propagates into workers and SWR stale serves set the header.
        _index_futs = [_app_mod._submit(pool, fetch_index_quote, s) for s in symbols]
        for symbol, quote, error_type in [f.result() for f in _index_futs]:
            if quote is not None:
                quotes_map[symbol] = quote
            else:
                failures.append((symbol, error_type))

    if failures:
        _app_mod._log_aggregate_degradation(
            "market_quotes_degraded", "indices", len(symbols),
            len(quotes_map), failures, category=category,
        )

    # Only when EVERY symbol in this category fails is the endpoint sick:
    # 503 = "Service Unavailable — it's me, not you, try again later."
    if len(quotes_map) == 0:
        return jsonify({"error": "quote service unavailable"}), 503

    # Successes only in configured order: failed symbols are absent. The
    # frontend infers which cells to mark unavailable ("—").
    quotes = [quotes_map[s] for s in symbols if s in quotes_map]
    return jsonify(quotes)


# JSON payload powering the live watchlist. One shape, two consumers:
#   "symbols" — the full stored list (source of truth for which rows exist)
#   "quotes"  — per-symbol quote dicts, successes only
# Why send both? The market overview's cells are fixed in HTML, so the
# browser already knows which symbols exist. Watchlist rows are dynamic, so
# the browser learns the list from THIS response — including rows whose
# quote failed this cycle (those render as "—", mirroring the market
# overview's gap-fill).
#
# Shared by the session route below and the widget bearer route
# (`/api/widget/watchlist`, #59). `operation` only labels the degradation
# log line. The widget DELIBERATELY diverges: it is capped at the first
# 200 symbols (with `truncated_count`) and skips company names entirely —
# a home-screen list needs neither a 201st row nor a second Yahoo call
# per symbol. The session payload is unchanged (full list, names, no cap).
def _watchlist_quotes_payload(user_id, request_id, operation, for_widget=False):
    import app as _app_mod

    # The DB read is the source of truth for what should be displayed —
    # and of WHOM: every read below belongs to the passed-in user.
    all_symbols = _app_mod.db.get_symbols(user_id)
    symbols = all_symbols[:200] if for_widget else all_symbols
    truncated_count = len(all_symbols) - len(symbols)
    if not all_symbols:
        payload = {"symbols": [], "quotes": []}
        if for_widget:
            payload["truncated_count"] = 0
        return payload

    # Fetch all watchlist symbols in parallel — each needs a quote + name,
    # both independent yfinance calls. Threading cuts wall time from
    # N×(quote+name) sequential to ~1×slowest pair.
    def fetch_quote_only(symbol):
        try:
            return symbol, dict(_app_mod.get_quote(symbol)), None
        except Exception as exc:
            return symbol, None, type(exc).__name__

    def fetch_name_only(symbol):
        try:
            return symbol, _app_mod.get_name(symbol), None
        except Exception as exc:
            return symbol, None, type(exc).__name__

    quotes_map = {}
    quote_failures = []
    name_failures = []
    _tasks = len(symbols) if for_widget else len(symbols) * 2
    pool = ThreadPoolExecutor(max_workers=min(8, _tasks))
    try:
        _deadline = time.monotonic() + _app_mod._UPSTREAM_DEADLINE_SECONDS
        _q_futs = {}
        _n_futs = {}
        for symbol in symbols:
            _q_futs[symbol] = _app_mod._submit(pool, fetch_quote_only, symbol)
            if not for_widget:
                _n_futs[symbol] = _app_mod._submit(pool, fetch_name_only, symbol)
        _name_results = {}
        for symbol, _nf in _n_futs.items():
            try:
                _name_results[symbol] = _app_mod._result_before_deadline(_nf, _deadline)
            except (TimeoutError, FuturesTimeoutError):
                _name_results[symbol] = (symbol, None, "TimeoutError")
        for symbol, _qf in _q_futs.items():
            try:
                _sym, quote, quote_error = _app_mod._result_before_deadline(
                    _qf, _deadline)
            except (TimeoutError, FuturesTimeoutError):
                # Timed out: omit the symbol from quotes (widget) — the
                # same degradation as any other quote failure.
                quote_failures.append((symbol, "TimeoutError"))
                continue
            if quote_error is not None:
                quote_failures.append((_sym, quote_error))
                continue
            if not for_widget:
                _nsym, name_value, name_error = _name_results.get(symbol, (symbol, None, None))
                if name_error is not None:
                    name_failures.append((_nsym, name_error))
                    quote["name"] = None
                else:
                    quote["name"] = name_value
            quotes_map[_sym] = quote
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    _app_mod._log_aggregate_degradation(
        "market_quotes_degraded", operation, len(symbols), len(quotes_map),
        quote_failures,
    )
    for symbol, error_type in name_failures:
        _app_mod.app.logger.debug(
            "event=market_name_unavailable request_id=%s operation=%s "
            "symbol=%r error_type=%s",
            request_id, operation, symbol, error_type,
        )

    # Preserve original symbol order for deterministic output.
    quotes = [quotes_map[s] for s in symbols if s in quotes_map]

    # An empty watchlist is a normal state, not an error — the frontend
    # shows a friendly "nothing here yet" message.
    payload = {"symbols": symbols, "quotes": quotes}
    if for_widget:
        payload["truncated_count"] = truncated_count
    return payload


def watchlist_quotes():
    return jsonify(_watchlist_quotes_payload(
        g.user["id"], g.request_id, "watchlist"))


# Add a ticker to the watchlist. The browser POSTs JSON like {"symbol": "aapl"}.
def add_to_watchlist():
    import app as _app_mod

    # request.get_json parses the request body as JSON. silent=True makes it
    # return None on malformed JSON instead of raising — we handle that as
    # our own 400 instead of an ugly crash page.
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or "symbol" not in body:
        return jsonify({"error": "expected JSON body like {\"symbol\": \"AAPL\"}"}), 400

    # Normalize: trim stray spaces and uppercase ("aapl" and "AAPL" are the
    # same ticker to Yahoo — storing one canonical form keeps 409-duplicate
    # detection honest).
    symbol = str(body["symbol"]).strip().upper()
    if not symbol:
        return jsonify({"error": "symbol is required"}), 400

    # Validate BEFORE storing: is this a real, quotable ticker? get_quote
    # raises for unknown/dead symbols, and as a bonus the successful call
    # warms the price cache so the new row can render instantly.
    try:
        _app_mod.get_quote(symbol)
    except Exception as exc:
        # 404 Not Found: the ticker doesn't exist (or Yahoo can't quote it).
        # TIER 1 at INFO — expected client behavior (typos happen), so no
        # traceback: the symbol string IS the story.
        _app_mod.app.logger.info(
            "event=watchlist_symbol_rejected request_id=%s symbol=%r "
            "reason=unquotable",
            g.request_id, symbol,
        )
        return jsonify({"error": f"unknown or unquotable symbol: {symbol}"}), 404

    try:
        _app_mod.db.add_symbol(symbol, g.user["id"])
    except sqlite3.IntegrityError:
        # The (user_id, symbol) pair is the watchlist's primary key, so
        # this specific database error means THIS USER already watches
        # the normalized ticker. Operational
        # failures (locked/full/unwritable DB) must escape to the JSON 500
        # handler instead of being mislabeled as a harmless duplicate.
        return jsonify({"error": f"{symbol} is already on the watchlist"}), 409

    _app_mod.app.logger.info(
        "event=watchlist_added request_id=%s symbol=%r", g.request_id, symbol
    )
    # 201 Created: standard status for "a new resource now exists".
    return jsonify({"symbol": symbol}), 201


# Remove a ticker. Flask passes the <symbol> part of the URL in as an argument.
def remove_from_watchlist(symbol):
    import app as _app_mod

    # Same normalization as add, so lookups match what we stored.
    symbol = symbol.strip().upper()
    if not _app_mod.db.remove_symbol(symbol, g.user["id"]):
        return jsonify({"error": f"{symbol} is not on the watchlist"}), 404
    _app_mod.app.logger.info(
        "event=watchlist_removed request_id=%s symbol=%r", g.request_id, symbol
    )
    # 204 No Content: success with nothing to say — the row is just gone.
    return "", 204


# ---------------------------------------------------------------------------
# STOCK DETAIL PAGE — /stock/<symbol> plus the JSON endpoints that feed it.
#
# The dashboard prices a PORTFOLIO (ledger facts + live quotes); this page
# prices ONE SECURITY. Same visual shell, simpler math: a stock has no
# ledger behind it, so there is no cost basis — and therefore no total
# return, the one dashboard number this page deliberately lacks.
#
# Four endpoints, sized to their data's weight and refresh rhythm:
#   /api/stock/<symbol>              light  (fast_info)  — polled every 60s
#   /api/stock/<symbol>/stats        heavy  (Ticker.info) — once per page load
#   /api/stock/<symbol>/financials   heavy  (income_stmt) — once per page load
#   /api/stock/<symbol>/history      medium (bar closes)  — per button click
#
# ERROR CONVENTION (differs from the dashboard's multi-symbol endpoints on
# purpose): an unquotable symbol here is 404, not graceful degradation —
# when ONE symbol is the entire request there is nothing left to degrade
# to. Same verdict as watchlist-add and transaction-log.
#
# /api/search lives in this section too: it exists to feed the navbar's
# suggestion dropdown, whose whole job is navigating to this page.
# ---------------------------------------------------------------------------


def stock_page(symbol):
    """Render the detail-page shell. Rendering NEVER touches the network:
    the template ships blank placeholders and stock.js fills them from the
    JSON endpoints below — the same "browser does all rendering" rule as
    the dashboard. The uppercased symbol rides into the template so it can
    stamp <body data-symbol> (stock.js's identity hook) and <title>.

    One DB read rides along (never Yahoo): whether this symbol is already
    on the SESSION USER's watchlist. Stamping the answer into the HTML
    (data-watched) lets stock.js paint the button's check mark at load —
    the alternative, a fetch on boot, would flicker and put a network call
    on the critical path. The symbol is uppercased FIRST so the lookup
    matches what the watchlist routes stored."""
    import app as _app_mod

    symbol = symbol.strip().upper()
    return render_template(
        "stock.html", symbol=symbol,
        watched=_app_mod.db.is_watched(symbol, g.user["id"])
    )


def ticker_search():
    """Turn a free-text query into ticker suggestions for the navbar.

    ?q=apple  ->  {"results": [{symbol, name, exchange, type}, ...]}

    An empty/missing q is a 400 BEFORE any network call (nothing to
    search). Empty results are a normal 200 with an empty list — the
    dropdown shows "No matches". A failed Yahoo search is a 503: the
    SEARCH service is unavailable and the dropdown says so, but the page
    keeps working — search is an entry point, not the page's data.
    """
    import app as _app_mod

    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({"error": "query parameter q is required"}), 400

    try:
        results = _app_mod.search_tickers(query)
    except Exception as exc:
        # Wide catch on purpose: yfinance fails in many ways. TIER 1 at
        # warning WITH the traceback — a dead search is a degraded app
        # (everything else still works), and the cause is not knowable
        # from the outside.
        _app_mod.app.logger.warning(
            "event=search_failed request_id=%s query_length=%d error_type=%s",
            g.request_id, len(query), type(exc).__name__,
        )
        return jsonify({"error": "search service unavailable"}), 503

    return jsonify({"results": results})


def volume_leaders():
    """Top 10 highest-volume stocks today, top 1 per market sector.

    Scans hardcoded sector leaders (2-3 liquid tickers per sector) and
    picks the highest-volume stock per sector, then returns the top 10
    overall by volume. Cached server-side for 5 minutes.

    Reply shape: {"leaders": [{symbol, name, price, change, change_pct,
                                volume}, ...]}

    Never a 500 — partial data is fine. If everything fails, the list
    is empty and the frontend shows a graceful empty state.
    """
    import app as _app_mod

    try:
        leaders = _app_mod.get_volume_leaders()
    except Exception as exc:
        # Wide catch on purpose: volume leaders are a convenience feature,
        # not core data. A total failure degrades to an empty list — the
        # tab shows "No data available" rather than breaking the page.
        _app_mod.app.logger.warning(
            "event=volume_leaders_failed request_id=%s error_type=%s",
            g.request_id, type(exc).__name__,
        )
        leaders = []

    return jsonify({"leaders": leaders})


def quote(symbol):
    """One security's live price — the LIGHTWEIGHT slice of
    /api/stock/<symbol> that the ledger's Ticker field calls to prefill the
    Price input when a symbol is picked (from the suggestion dropdown or the
    stock page's deep-link).

    Why a separate endpoint instead of reusing /api/stock/<symbol>: that
    route also fetches the display NAME via get_name (the heavy `Ticker.info`
    endpoint — process-lifetime cached, but slow on a cold process). The form
    only needs the number, so this route ships the get_quote dict alone and
    never touches get_name — picking a symbol on the ledger must feel instant,
    not like a company-profile lookup.

    Reply shape: exactly the get_quote dict (symbol, price, previous_close,
    currency, change, change_pct). Same contract as the other single-symbol
    routes: case-normalized, and an unquotable symbol is a plain 404 — the
    prefill silently leaves the price empty and the user types it (the POST
    route re-validates the ticker anyway).

    Optional `?date=YYYY-MM-DD` asks for the recorded close ON-OR-BEFORE
    that date instead of the live quote — the ledger uses it to price a
    past transaction by the selected Date. Its reply shape is narrower
    (symbol, price, date) because a historical close has no change fields.
    A malformed date is a 400; a date with no covered bar is a 404.
    """
    import app as _app_mod

    # Same normalize-to-canonical-form rule as every symbol route.
    symbol = symbol.strip().upper()

    date_arg = request.args.get("date")
    if date_arg is not None:
        # Reject impossible calendar days (2026-02-30) here: the client
        # only ever sends a real date, so a bad one is a bug, not data.
        try:
            date_iso = date.fromisoformat(date_arg).isoformat()
        except ValueError:
            return jsonify({"error": "date must be YYYY-MM-DD (a real calendar date)"}), 400

        try:
            price = _app_mod.get_price_on(symbol, date_iso)
        except Exception:
            # TIER 1 at INFO — a date before the symbol existed needs no
            # stack trace; the form just leaves the price empty.
            _app_mod.app.logger.info(
                "event=historical_price_unavailable request_id=%s symbol=%r "
                "date=%r",
                g.request_id, symbol, date_iso,
            )
            return jsonify({"error": f"no price for {symbol} on {date_iso}"}), 404

        return jsonify({"symbol": symbol, "price": price, "date": date_iso})

    try:
        # Keep the route's response object independent from the data-layer
        # result, matching the decoration pattern used by stock_quote.
        return jsonify(dict(_app_mod.get_quote(symbol)))
    except Exception:
        # TIER 1 at INFO — same expected-client-behavior rule as stock_quote:
        # an unquotable symbol is usually a typo, not a malfunction.
        _app_mod.app.logger.info(
            "event=quote_unavailable request_id=%s operation=quote symbol=%r",
            g.request_id, symbol,
        )
        return jsonify({"error": f"unknown or unquotable symbol: {symbol}"}), 404


def stock_quote(symbol):
    """One security's live quote + display name — the detail page's polled
    endpoint (every 60s, like the dashboard's sections).

    Reply shape: the get_quote dict (symbol, price, previous_close,
    currency, change, change_pct) plus "name" — None when Yahoo's heavier
    name endpoint flakes, so the header falls back to the bare symbol
    (same degrade rule as the watchlist rows).
    """
    import app as _app_mod

    # Same normalize-to-canonical-form rule as every route that takes a
    # symbol from the URL: "aapl" and "AAPL" must hit the same cache slot.
    symbol = symbol.strip().upper()

    def _sq_quote():
        try:
            return dict(_app_mod.get_quote(symbol)), None
        except Exception as exc:
            return None, type(exc).__name__

    def _sq_name():
        try:
            return _app_mod.get_name(symbol), None
        except Exception as exc:
            return None, type(exc).__name__

    # Explicit pool (not `with`): on the 404 path the name fetch is useless
    # and must not block the reply — shutdown(wait=False, cancel_futures=True).
    pool = ThreadPoolExecutor(max_workers=2)
    _quote_fut = _app_mod._submit(pool, _sq_quote)
    _name_fut = _app_mod._submit(pool, _sq_name)
    quote, _quote_err = _quote_fut.result()
    if quote is None:
        _app_mod.app.logger.info(
            "event=quote_unavailable request_id=%s operation=stock_quote "
            "symbol=%r",
            g.request_id, symbol,
        )
        pool.shutdown(wait=False, cancel_futures=True)
        return jsonify({"error": f"unknown or unquotable symbol: {symbol}"}), 404
    try:
        name_value, name_error = _name_fut.result()
    finally:
        pool.shutdown(wait=True)
    if name_error is not None:
        _app_mod.app.logger.debug(
            "event=market_name_unavailable request_id=%s operation=stock_quote "
            "symbol=%r error_type=%s",
            g.request_id, symbol, name_error,
        )
        quote["name"] = None
    else:
        quote["name"] = name_value
    return jsonify(quote)


def stock_stats(symbol):
    """The detail page's stats grid, fetched ONCE per page load (not
    polled): these numbers reset daily, and the endpoint behind them
    (Ticker.info) is the heaviest one yfinance offers."""
    import app as _app_mod

    symbol = symbol.strip().upper()

    try:
        return jsonify(_app_mod.get_stats(symbol))
    except Exception as exc:
        # The quote worked (the page rendered) but stats didn't — degraded,
        # not dead. TIER 1 at warning with traceback: on screen the grid
        # just gap-fills to "—" and this log line is the reason.
        _app_mod.app.logger.warning(
            "event=stock_data_degraded request_id=%s operation=stats "
            "symbol=%r error_type=%s",
            g.request_id, symbol, type(exc).__name__,
        )
        return jsonify({"error": f"no stats available for {symbol}"}), 404


def portfolio_position():
    """The signed-in person's holding in ONE security, in NATIVE money.

    The stock detail page's "your stake" card: net qty, average cost
    (the same oldest-first replay the ledger group rows use), cost
    basis, live worth, profit $/%, and the day move. Native currency
    only — no FX call, so a USD holding never needs a rate.

    A symbol not held returns {"symbol", "held": false} (the frontend
    hides the card). A held symbol whose quote fails returns facts
    only (qty, avg_cost, cost_basis); live keys are omitted so the
    frontend gap-fills "—" instead of a fake number.
    """
    import app as _app_mod

    symbol = (request.args.get("symbol") or "").strip().upper()
    if not symbol:
        return jsonify({"error": "symbol is required"}), 400

    # One-ticker scoped read: the ledger can hold thousands of unrelated
    # rows, and the position card only ever replays this symbol.
    rows = _app_mod.db.get_transactions_for_ticker(g.portfolio_id, symbol)
    if not rows:
        return jsonify({"symbol": symbol, "held": False})

    pos_qty = 0.0
    pos_cost = 0.0
    for tx in reversed(rows):
        signed = tx["qty"] if tx["transaction_type"] == "BUY" else -tx["qty"]
        px = tx["price"]
        # Legacy-zero guard (same rule as the other two replays).
        fee_per_share = ((tx["fee"] or 0) / tx["qty"] * px / tx["price"]
                         if tx["qty"] and tx["price"] else 0)
        opening_price = px + fee_per_share if signed > 0 else px - fee_per_share
        if abs(pos_qty) <= _app_mod.FLAT_QTY_TOL:
            pos_qty = signed
            pos_cost = abs(signed) * opening_price
            continue
        if (pos_qty > 0) == (signed > 0):
            pos_qty += signed
            pos_cost += abs(signed) * opening_price
            continue
        pool_avg = pos_cost / abs(pos_qty)
        if abs(signed) <= abs(pos_qty):
            pos_qty += signed
            pos_cost = abs(pos_qty) * pool_avg
            if abs(pos_qty) <= _app_mod.FLAT_QTY_TOL:
                pos_qty = 0.0
                pos_cost = 0.0
        else:
            excess = abs(signed) - abs(pos_qty)
            if excess <= _app_mod.FLAT_QTY_TOL:
                pos_qty = 0.0
                pos_cost = 0.0
            else:
                pos_qty = excess if signed > 0 else -excess
                pos_cost = excess * opening_price

    avg_cost = (
        pos_cost / abs(pos_qty) if abs(pos_qty) > _app_mod.FLAT_QTY_TOL else None
    )

    net_qty = 0.0
    cost = 0.0
    for tx in rows:
        sign = 1 if tx["transaction_type"] == "BUY" else -1
        net_qty += sign * tx["qty"]
        cost += sign * tx["price"] * tx["qty"] + (tx["fee"] or 0)

    if abs(net_qty) <= _app_mod.FLAT_QTY_TOL or avg_cost is None:
        return jsonify({"symbol": symbol, "held": False})

    currency = rows[0]["currency"]
    facts = {
        "symbol": symbol,
        "currency": currency,
        "qty": net_qty,
        "avg_cost": avg_cost,
        "cost_basis": cost,
        "held": True,
    }

    try:
        quote = _app_mod.get_quote(symbol)
    except Exception as exc:
        _app_mod.app.logger.warning(
            "event=stock_data_degraded request_id=%s operation=position "
            "symbol=%r error_type=%s",
            g.request_id, symbol, type(exc).__name__,
        )
        return jsonify(facts)

    value = net_qty * quote["price"]
    gain = value - cost
    return jsonify({
        **facts,
        "price": quote["price"],
        "previous_close": quote["previous_close"],
        "value": value,
        "gain": gain,
        "gain_pct": gain / cost * 100 if cost > 0 else None,
        "day_gain": net_qty * quote["change"],
        "day_gain_pct": quote["change_pct"],
    })


def stock_financials(symbol):
    """The detail page's annual income statement, fetched ONCE per page
    load (not polled): yearly figures from Yahoo's heaviest statement
    endpoint — same refresh rhythm as the stats grid, for the same
    reason. Securities with no statement (ETFs, crypto, indices) get a
    404 and the frontend hides the table; that absence is normal, not
    an error worth a traceback."""
    import app as _app_mod

    symbol = symbol.strip().upper()

    try:
        return jsonify(_app_mod.get_financials(symbol))
    except Exception as exc:
        # A missing statement must not sink the page — degraded, not
        # dead. TIER 1 at warning WITHOUT a traceback: on screen the
        # card just stays hidden and this log line is the reason.
        _app_mod.app.logger.warning(
            "event=stock_data_degraded request_id=%s operation=financials "
            "symbol=%r error_type=%s",
            g.request_id, symbol, type(exc).__name__,
        )
        return jsonify({"error": f"no financials available for {symbol}"}), 404


def stock_events(symbol):
    """The detail page's earnings/dividend Events card, fetched ONCE per
    page load (not polled): event dates reset at most daily, and the
    calendar endpoint is heavy — same refresh rhythm as the stats grid,
    for the same reason. Securities with no calendar or dividends
    (crypto, many growth ETFs) get a 404 and the frontend hides the
    card; that absence is normal, not an error worth a traceback."""
    import app as _app_mod

    symbol = symbol.strip().upper()

    try:
        return jsonify(_app_mod.get_events(symbol))
    except Exception as exc:
        # A missing calendar must not sink the page — degraded, not
        # dead. TIER 1 at warning WITHOUT a traceback: on screen the
        # card just stays hidden and this log line is the reason.
        _app_mod.app.logger.warning(
            "event=stock_data_degraded request_id=%s operation=events "
            "symbol=%r error_type=%s",
            g.request_id, symbol, type(exc).__name__,
        )
        return jsonify({"error": f"no events available for {symbol}"}), 404


def stock_history(symbol):
    """One security's close prices over a timeframe — the raw line the
    chart plots. Same ?period= contract as /api/portfolio/history
    (validated against the same PERIOD_MAP), but no ledger math: the
    values ARE the closes.

    Without comparisons, get_history returns {label: close} and this route
    preserves the original raw-price reply. With `benchmark`, the primary
    symbol and every benchmark are rebased to growth-of-$100 on their union
    axis; failed benchmarks degrade independently while a failed primary
    remains a 404.
    """
    import app as _app_mod

    symbol = symbol.strip().upper()

    period = request.args.get("period", "5D").upper()
    if period not in _app_mod.PERIOD_MAP:
        # Identical validation to the portfolio route — same dict, same
        # "here are the valid options" reply.
        options = ", ".join(sorted(_app_mod.PERIOD_MAP))
        return jsonify({"error": f"period must be one of: {options}"}), 400

    try:
        benchmark_symbols = _app_mod._parse_compare_symbols(
            request.args.get("benchmark", "")
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    # The primary cannot be its own comparison. Keep this defensive rule at
    # the route boundary even though the picker also blocks it.
    benchmark_symbols = [
        benchmark for benchmark in benchmark_symbols if benchmark != symbol
    ]
    symbols = [symbol] + benchmark_symbols
    results = {}
    errors = {}

    def fetch_one(history_symbol):
        try:
            return history_symbol, _app_mod.get_history(history_symbol, period), None
        except Exception as exc:
            return history_symbol, None, type(exc).__name__

    failures = []
    with ThreadPoolExecutor(max_workers=min(len(symbols), 8)) as pool:
        # _submit futures (not pool.map) so the stale scope propagates.
        _hist_futs = [_app_mod._submit(pool, fetch_one, s) for s in symbols]
        for history_symbol, history, error_type in [f.result() for f in _hist_futs]:
            if history is None or (history_symbol != symbol and not history):
                errors[history_symbol] = (
                    f"no history available for {history_symbol}"
                )
                failures.append((history_symbol, error_type or "EmptyHistory"))
            else:
                results[history_symbol] = history

    _app_mod._log_aggregate_degradation(
        "market_history_degraded", "stock_history", len(symbols),
        len(results), failures, period=period,
    )

    if symbol in errors:
        return jsonify({"error": f"no history available for {symbol}"}), 404

    primary = results[symbol]
    if not benchmark_symbols:
        labels = sorted(primary)
        return jsonify({
            "labels": labels,
            "values": [primary[label] for label in labels],
        })

    all_labels = set(primary)
    for benchmark in benchmark_symbols:
        if benchmark in results:
            all_labels.update(results[benchmark])
    labels = sorted(all_labels)

    return jsonify({
        "labels": labels,
        "values": _app_mod._rebase_series(labels, primary),
        "normalized": True,
        "benchmarks": [
            {
                "symbol": benchmark,
                "values": (
                    None if benchmark in errors
                    else _app_mod._rebase_series(labels, results[benchmark])
                ),
                "error": errors.get(benchmark),
            }
            for benchmark in benchmark_symbols
        ],
    })


def register_routes(flask_app) -> None:
    flask_app.add_url_rule(
        "/api/indices", endpoint="index_quotes",
        view_func=index_quotes, methods=["GET"])
    flask_app.add_url_rule(
        "/api/watchlist", endpoint="watchlist_quotes",
        view_func=watchlist_quotes, methods=["GET"])
    flask_app.add_url_rule(
        "/api/watchlist", endpoint="add_to_watchlist",
        view_func=add_to_watchlist, methods=["POST"])
    flask_app.add_url_rule(
        "/api/watchlist/<symbol>", endpoint="remove_from_watchlist",
        view_func=remove_from_watchlist, methods=["DELETE"])
    flask_app.add_url_rule(
        "/stock/<symbol>", endpoint="stock_page",
        view_func=stock_page, methods=["GET"])
    flask_app.add_url_rule(
        "/api/search", endpoint="ticker_search",
        view_func=ticker_search, methods=["GET"])
    flask_app.add_url_rule(
        "/api/market/volume-leaders", endpoint="volume_leaders",
        view_func=volume_leaders, methods=["GET"])
    flask_app.add_url_rule(
        "/api/quote/<symbol>", endpoint="quote",
        view_func=quote, methods=["GET"])
    flask_app.add_url_rule(
        "/api/stock/<symbol>", endpoint="stock_quote",
        view_func=stock_quote, methods=["GET"])
    flask_app.add_url_rule(
        "/api/stock/<symbol>/stats", endpoint="stock_stats",
        view_func=stock_stats, methods=["GET"])
    flask_app.add_url_rule(
        "/api/portfolio/position", endpoint="portfolio_position",
        view_func=portfolio_position, methods=["GET"])
    flask_app.add_url_rule(
        "/api/stock/<symbol>/financials", endpoint="stock_financials",
        view_func=stock_financials, methods=["GET"])
    flask_app.add_url_rule(
        "/api/stock/<symbol>/events", endpoint="stock_events",
        view_func=stock_events, methods=["GET"])
    flask_app.add_url_rule(
        "/api/stock/<symbol>/history", endpoint="stock_history",
        view_func=stock_history, methods=["GET"])
