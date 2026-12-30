# ---------------------------------------------------------------------------
# TRANSACTION LEDGER — log, list, edit, and delete BUY/SELL events.
#
# The database stores immutable FACTS ONLY: nothing in the
# ledger table depends on a live market price. Total Value / Gain $ / Gain %
# are computed fresh on every GET request, from live quotes — never persisted.
#
# The edit boundary (why PUT can't touch two columns): ticker is the row's
# IDENTITY and currency is the yfinance fact DERIVED from it at insert
# time. Edits rewrite what the user typed — never what Yahoo supplied. A
# ticker sent in a PUT body is ignored outright.
#
# One naming subtlety: the JSON API uses short keys ("date", "type") because
# the browser writes them; the DB uses explicit columns ("transaction_date",
# "transaction_type") because schema is read by humans years later. The
# route is the translator between the two vocabularies.
# ---------------------------------------------------------------------------

import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from flask import g, jsonify, request

import db


def validate_tx_fields(body):
    """Validate the ticker-independent fields of a transaction:
    date, price, qty, type, and optional fee.

    ONE validator for BOTH routes that write transactions — POST (log) and
    PUT (edit). If the two routes each had their own checks they could
    drift apart, and an edit could smuggle in a state that logging would
    have rejected (qty 0, a fake date...). Shared code = one set of rules.

    Returns (fields, None) on success — fields holds the NORMALIZED values
    under their DB-column names ("transaction_date", "transaction_type")
    because this function is the translator between the browser's short
    keys and the DB's explicit ones. Returns (None, (response, status)) on
    the first bad field, ready for the route to `return error` as-is.
    """
    # Date: fromisoformat is the whole validation — it raises ValueError for
    # anything that isn't a real calendar date in "YYYY-MM-DD" form (Feb 30,
    # "08/31/2026", "yesterday"...). .isoformat() then gives back canonical
    # text, so what we store is always uniform.
    try:
        transaction_date = date.fromisoformat(
            str(body.get("date", ""))).isoformat()
    except ValueError:
        return None, (jsonify(
            {"error": "date must be YYYY-MM-DD (a real calendar date)"}), 400)

    # Numbers: price and qty must be JSON numbers > 0. The isinstance guard
    # rejects strings ("10") and None outright — being lenient here would
    # let half-validated data into the ledger. The bool check looks odd but
    # matters: in Python, True/False ARE ints (bool is a subclass of int),
    # so without it, True would sneak through isinstance(x, int).
    def positive_number(value, field):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return jsonify({"error": f"{field} must be a number"}), 400
        if not math.isfinite(value):
            return jsonify({"error": f"{field} must be finite"}), 400
        if value <= 0:
            return jsonify({"error": f"{field} must be greater than 0"}), 400
        return None

    for field in ("price", "qty"):
        error = positive_number(body.get(field), field)
        if error:
            return None, error

    fee = body.get("fee")
    if fee is not None:
        if isinstance(fee, bool) or not isinstance(fee, (int, float)):
            return None, (jsonify(
                {"error": "fee must be a number or null"}), 400)
        if not math.isfinite(fee):
            return None, (jsonify({"error": "fee must be finite"}), 400)
        if fee < 0:
            return None, (jsonify({"error": "fee must be at least 0"}), 400)

    # Type: normalize, then allow only the two verbs a ledger knows.
    transaction_type = str(body.get("type", "")).strip().upper()
    if transaction_type not in ("BUY", "SELL"):
        return None, (jsonify({"error": "type must be BUY or SELL"}), 400)

    return {
        "transaction_date": transaction_date,
        "price": body["price"],
        "qty": body["qty"],
        "fee": fee,
        "transaction_type": transaction_type,
    }, None


def compute_trade_warnings(rows, *, ticker, transaction_date, qty, price,
                           transaction_type, exclude_id, today=None):
    """Return human-readable, NON-BLOCKING sanity warnings for one saved
    trade.

    `rows` is db.get_transactions(portfolio_id) — stored facts, newest
    first (order is irrelevant: the future check is per-field and the
    oversell fold is a sum). `exclude_id` is the row the route just wrote
    (POST) or updated (PUT): a row must never flag itself.

    Pure and side-effect free: no DB, no network. The route owns the fetch
    and the reply. Warnings never block a write — POST still stores and
    returns 201; PUT still stores and returns 200.

    Three warnings, always in this order:
      1. the date is in the future,
      2. a SELL exceeds the position held on that date (a shorting strategy
         warns by design — this is a notice, not a rule),
      3. a same-day duplicate (same ticker, date, type, qty AND price).
    """
    import app as _app_mod
    warnings = []
    today_iso = (today or date.today()).isoformat()

    if transaction_date > today_iso:
        warnings.append("date is in the future")

    if transaction_type == "SELL":
        # Net shares held ON that date, excluding the row being judged:
        # every earlier-or-same-day BUY adds, every earlier-or-same-day
        # SELL subtracts. Same-day rows count because no intraday order is
        # stored; a later-dated BUY cannot rescue an earlier oversell.
        held = 0.0
        for row in rows:
            if row["id"] == exclude_id:
                continue
            if row["ticker"] != ticker:
                continue
            if row["transaction_date"] > transaction_date:
                continue
            if row["transaction_type"] == "BUY":
                held += row["qty"]
            else:
                held -= row["qty"]
        if qty > held + _app_mod.FLAT_QTY_TOL:
            # Display only: a flat position's binary residue (0.1+0.2-0.3)
            # would otherwise print as "-5.55e-17 shares held". The
            # comparison above already treats it as flat.
            held_display = (
                0.0 if abs(held) <= _app_mod.FLAT_QTY_TOL else held)
            warnings.append(
                f"sell of {qty:g} exceeds the {held_display:g} shares held "
                f"on {transaction_date}"
            )

    for row in rows:
        if row["id"] == exclude_id:
            continue
        if (row["ticker"] == ticker
                and row["transaction_date"] == transaction_date
                and row["transaction_type"] == transaction_type
                and abs(row["qty"] - qty) <= _app_mod.FLAT_QTY_TOL
                and abs(row["price"] - price) <= _app_mod.FLAT_QTY_TOL):
            warnings.append(
                "duplicate: same ticker, date, type, quantity and price "
                "already logged"
            )
            break

    return warnings


def _derive_fx_rate(currency, transaction_date):
    """Derive a transaction's conversion FACT: how many CAD one unit of
    `currency` bought on `transaction_date`.

    THE LEDGER STORES THE HISTORICAL RATE, DELIBERATELY. The Price column
    and the cost basis describe the PAST — what the shares cost when they
    were bought — so they convert at the rate of the BUYING day (the
    USDCAD close on-or-before the transaction date) and freeze there
    forever. A rate change years later can never rewrite what a past
    trade cost. Current values (price_now, value, day gain) are a
    different story — they use the LIVE rate, because they answer "what
    would a sell bring in today?" (see list_transactions).

    Fallback ladder, best-effort like everything touching Yahoo:
      1. the date's historical close (the honest fact),
      2. the live rate (a visible approximation when the date's close is
         unavailable — the warning log is the audit trail),
      3. None ("rate unknown") — the ledger fact is still stored; the
         display layer falls back to the live rate per request, and
         editing the row later backfills the real date-based fact.
    """
    import app as _app_mod
    if currency == "CAD":
        return 1.0  # the true rate — CAD needs no conversion, ever
    if currency != "USD":
        # Only USD↔CAD is supported (the user's securities are CAD/USD).
        # Null is honest: display keeps such rows in their native currency.
        return None

    try:
        return _app_mod.get_fx_rate_on("USD", "CAD", transaction_date)
    except Exception as exc:
        # TIER 1 at warning: degraded-but-recovered (a live-rate fallback
        # follows). exc_info carries the actual cause — the thing a WIDE
        # catch exists for.
        _app_mod.app.logger.warning(
            "event=market_fx_degraded request_id=%s "
            "operation=transaction_fx_historical pair=USDCAD error_type=%s",
            _app_mod._request_id(), type(exc).__name__,
        )

    try:
        return _app_mod.get_fx_rate("USD", "CAD")
    except Exception as exc:
        _app_mod.app.logger.warning(
            "event=market_fx_degraded request_id=%s "
            "operation=transaction_fx_live pair=USDCAD error_type=%s",
            _app_mod._request_id(), type(exc).__name__,
        )
        return None


def _derive_fx_rates_for_rows(rows, quotes):
    """Decorate every VALID import row with its fx_rate, memoized per
    (currency, date) — a batch of 30 rows spanning 3 dates pays for 3
    history lookups, not 30.

    Shared by BOTH import routes. Preview uses it to SHOW what would be
    stored; commit uses it to STORE them (each route derives from the
    same paste independently — commit never trusts preview's work, only
    the same paste). Rows with no quote are skipped: the caller marks
    them failed separately, and a row without a currency has no
    conversion fact to derive.
    """
    memo = {}
    for row in rows:
        if row.get("skipped") or row["error"] is not None:
            continue
        quote = quotes[row["ticker"]]
        if quote is None:
            continue  # unquotable — the caller's verdict loop reports it
        key = (quote["currency"], row["transaction_date"])
        if key not in memo:
            memo[key] = _derive_fx_rate(
                quote["currency"], row["transaction_date"]
            )
        row["fx_rate"] = memo[key]


def log_transaction():
    """Record one transaction. The browser POSTs JSON like:
        {"ticker": "AAPL", "date": "2026-08-31", "price": 229.50,
         "qty": 10, "type": "BUY"}
    """
    import app as _app_mod
    _app_mod._start_telemetry_action("save_create")
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({
            "error": "expected JSON body with ticker, date, price, qty, "
                     "type, optional fee"
        }), 400

    # --- Ticker: same trim + uppercase normalization as the watchlist add
    # route — one canonical form everywhere ("aapl" and "AAPL" must match).
    # (The other four fields share validate_tx_fields with the PUT route.)
    # A non-string value must not be stringified into a fake symbol
    # ("TRUE", "123", "NONE", "[]", "{}"): require a real string.
    raw_ticker = body.get("ticker")
    if not isinstance(raw_ticker, str):
        return jsonify({"error": "ticker is required"}), 400
    ticker = raw_ticker.strip().upper()
    if not ticker:
        return jsonify({"error": "ticker is required"}), 400

    fields, error = validate_tx_fields(body)
    if error:
        return error

    # Prove the ticker is real BEFORE storing it (same rule as the watchlist
    # add route: unknown tickers get 404, never a row). The successful call
    # doubles as the currency source: the quote knows the security's trading
    # currency, so the user never types it — and the price cache gets warmed
    # for the ledger UI's later gain calculations.
    try:
        quote = _app_mod.get_quote(ticker)
    except Exception as exc:
        # TIER 1 at INFO — same expected-client-behavior rule as the
        # watchlist add route: a bad ticker is a typo, not a malfunction.
        _app_mod.app.logger.info(
            "event=transaction_ticker_rejected request_id=%s ticker=%r "
            "reason=unquotable",
            g.request_id, ticker,
        )
        g.telemetry_outcome = ("failed", "unquotable")
        return jsonify({"error": f"unknown or unquotable symbol: {ticker}"}), 404
    currency = quote["currency"]

    # Derive the conversion FACT (see _derive_fx_rate): the USDCAD close
    # on the transaction's date, stored once and never recomputed.
    fx_rate = _derive_fx_rate(currency, fields["transaction_date"])

    # All checks passed — write the immutable facts.
    tx_id = db.add_transaction(
        ticker=ticker,
        transaction_date=fields["transaction_date"],
        price=fields["price"],
        qty=fields["qty"],
        currency=currency,
        transaction_type=fields["transaction_type"],
        fx_rate=fx_rate,
        fee=fields["fee"],
        portfolio_id=g.portfolio_id,
    )
    _app_mod.app.logger.info(
        "event=transaction_created request_id=%s tx_id=%d ticker=%r type=%r",
        g.request_id, tx_id, ticker, fields["transaction_type"],
    )

    # Non-blocking sanity warnings (#45). The row is already stored; these
    # only tell the form what looks off (future date, oversell, duplicate).
    warnings = compute_trade_warnings(
        db.get_transactions(g.portfolio_id),
        ticker=ticker,
        transaction_date=fields["transaction_date"],
        qty=fields["qty"],
        price=fields["price"],
        transaction_type=fields["transaction_type"],
        exclude_id=tx_id,
    )

    # 201 Created, echoing the stored row (note the DB's explicit column
    # names in the reply — the browser now learns the ledger's vocabulary).
    return jsonify({
        "id": tx_id,
        "ticker": ticker,
        "transaction_date": fields["transaction_date"],
        "price": fields["price"],
        "qty": fields["qty"],
        "fee": fields["fee"],
        "currency": currency,
        "fx_rate": fx_rate,
        "transaction_type": fields["transaction_type"],
        "portfolio_id": g.portfolio_id,
        "warnings": warnings,
    }), 201


def _parse_bool_param(raw, param_name):
    """Parse a 0/1/true/false query param (default True when absent).

    Returns (value, None) or (None, error_response)."""
    if raw is None:
        return True, None
    value = raw.strip().lower()
    if value in ("1", "true"):
        return True, None
    if value in ("0", "false"):
        return False, None
    return None, (jsonify({
        "error": f"{param_name} must be one of: 0, 1, true, false"}), 400)


_STRICT_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _strict_iso_date(value):
    """Return value only when it is a strict YYYY-MM-DD real-calendar
    date with year 1000-9999; otherwise None."""
    if not isinstance(value, str) or not _STRICT_ISO_DATE_RE.match(value):
        return None
    if int(value[:4]) < 1000:
        return None
    try:
        date.fromisoformat(value)
    except ValueError:
        return None
    return value


def _net_qty_by_ticker(transactions):
    """Signed quantity per ticker (BUY +, SELL -), first-seen order."""
    net = {}
    for tx in transactions:
        signed = tx["qty"] if tx["transaction_type"] == "BUY" else -tx["qty"]
        net[tx["ticker"]] = net.get(tx["ticker"], 0) + signed
    return net


def _build_summary_payload(transactions, display, quotes, include_closed):
    """Compact per-ticker summary from decorated rows (view=summary)."""
    import app as _app_mod
    total_transactions = len(transactions)
    latest_buy_date = None
    for tx in transactions:
        if tx["transaction_type"] != "BUY":
            continue
        valid = _strict_iso_date(tx["transaction_date"])
        if valid is not None and (latest_buy_date is None
                                  or valid > latest_buy_date):
            latest_buy_date = valid

    groups = {}
    for tx in transactions:
        groups.setdefault(tx["ticker"], []).append(tx)

    net_by_ticker = _net_qty_by_ticker(transactions)
    summary_groups = []
    for ticker, rows in groups.items():
        if (not include_closed
                and abs(net_by_ticker[ticker]) <= _app_mod.FLAT_QTY_TOL):
            continue
        quote = quotes.get(ticker)
        quoted = quote is not None
        first = rows[0]
        summary_groups.append({
            "ticker": ticker,
            "tx_count": len(rows),
            "net_qty": net_by_ticker[ticker],
            "currency": quote["currency"] if quoted else first["currency"],
            "display_currency": first.get("display_currency",
                                          first["currency"]),
            "avg_cost": first.get("group_avg_cost"),
            "quoted": quoted,
            "price_now": quote["price"] if quoted else None,
            "value": first.get("group_value") if quoted else None,
            "cost_basis": first.get("group_cost_basis") if quoted else None,
            "total_gain": first.get("group_total_gain") if quoted else None,
            "total_gain_pct": (first.get("group_total_gain_pct")
                               if quoted else None),
            "day_gain": first.get("group_day_gain") if quoted else None,
            "day_gain_pct": (first.get("group_day_gain_pct")
                             if quoted else None),
        })

    return {
        "currency": display,
        "latest_buy_date": latest_buy_date,
        "total_transactions": total_transactions,
        "groups": summary_groups,
    }


def _decorate_transactions(transactions, display, quote_symbols):
    """Decorate transaction rows in place (price_display, live math,
    group aggregates); return the per-ticker quotes dict.
    quote_symbols lists the tickers to fetch a live quote for;
    every other ticker is treated as unquoted (facts only).
    Shared by list_transactions and list_ticker_transactions so
    both routes share one decoration implementation."""
    import app as _app_mod
    # One quote per UNIQUE ticker — the same dedup as before (30 trades in
    # one ticker pay for exactly one quote), but fetched in parallel.
    _quote_set = set(quote_symbols)
    unique_symbols = []
    seen = set()
    for tx in transactions:
        _ticker = tx["ticker"]
        if _ticker in _quote_set and _ticker not in seen:
            seen.add(_ticker)
            unique_symbols.append(_ticker)

    def fetch_tx_quote(symbol):
        try:
            return symbol, _app_mod.get_quote(symbol), None
        except Exception as exc:
            # Same per-symbol resilience as everywhere else: a dead ticker
            # (delisted, Yahoo hiccup) must not sink the whole response.
            # None marks "couldn't quote" — its rows stay facts-only.
            return symbol, None, type(exc).__name__

    quotes = {tx["ticker"]: None for tx in transactions}
    quote_failures = []
    _fx_needed_tx = display == "CAD" and any(
        tx["currency"] == "USD" and tx["ticker"] in _quote_set
        for tx in transactions)
    live_rate = None
    _fx_error_tx = None
    _fx_prefetched_tx = False
    if unique_symbols or _fx_needed_tx:
        _workers_tx = min(8, len(unique_symbols) + (1 if _fx_needed_tx else 0))
        with ThreadPoolExecutor(max_workers=max(1, _workers_tx)) as pool:
            _fx_fut_tx = (
                _app_mod._submit(pool, _app_mod._fetch_live_fx)
                if _fx_needed_tx else None)
            if _fx_needed_tx:
                _fx_prefetched_tx = True
            _futures_tx = [
                _app_mod._submit(pool, fetch_tx_quote, s)
                for s in unique_symbols
            ]
            for _fut_tx in _futures_tx:
                symbol, quote, error_type = _fut_tx.result()
                quotes[symbol] = quote
                if quote is None:
                    quote_failures.append((symbol, error_type))
            if _fx_fut_tx is not None:
                live_rate, _fx_error_tx = _fx_fut_tx.result()
    if _fx_prefetched_tx:
        _app_mod._log_fx_degraded(
            "transaction_list", g.request_id, _fx_error_tx)
    if quote_failures:
        _app_mod._log_aggregate_degradation(
            "market_quotes_degraded", "transaction_list",
            len(unique_symbols), len(unique_symbols) - len(quote_failures),
            quote_failures,
        )
    if display == "CAD" and not _fx_prefetched_tx and any(
        quote is not None and quote["currency"] == "USD"
        for quote in quotes.values()
    ):
        live_rate, _fx_err_tx = _app_mod._fetch_live_fx()
        _app_mod._log_fx_degraded(
            "transaction_list", g.request_id, _fx_err_tx)

    for tx in transactions:
        quote = quotes[tx["ticker"]]
        # The row's LIVE currency truth: the quote's, or (when the ticker
        # couldn't be quoted) the stored fact. They agree by construction;
        # the quote merely wins when both exist.
        row_currency = quote["currency"] if quote else tx["currency"]

        # CAN this row display in CAD?
        #   Native mode: never (that's the whole point of the toggle).
        #   Non-USD row: never needs to — native CAD display IS the CAD
        #     display, and other currencies aren't supported (honesty
        #     beats a fake 1:1 rate).
        #   USD row, quoted: needs the live rate (the value side).
        #   USD row, unquoted: needs only its STORED rate (the price is a
        #     past fact — it converts without any live data).
        if display == "CAD" and row_currency == "USD":
            # A quoted row converts only with a USABLE live rate; an
            # unquoted row needs only its stored fact (the price is a past
            # fact — it converts without live data). NaN/Inf/<=0 is the
            # same as no rate.
            converts = (
                _app_mod._usable_fx_rate(live_rate) if quote is not None
                else _app_mod._usable_fx_rate(tx["fx_rate"])
            )
        else:
            converts = False

        if converts:
            # The row's cost-side rate: its own stored fact when usable,
            # else the live rate (a quoted row proved it usable above).
            row_rate = (
                tx["fx_rate"] if _app_mod._usable_fx_rate(tx["fx_rate"])
                else live_rate
            )
            tx["display_currency"] = "CAD"
            tx["price_display"] = tx["price"] * row_rate
        else:
            tx["display_currency"] = tx["currency"]
            tx["price_display"] = tx["price"]

        if quote is None:
            continue  # undecorated row; the frontend gap-fills with "—"

        live_price = quote["price"]
        bought_at = tx["price"]  # the stored fact, NOT the live price
        tx["price_now"] = live_price  # native — a fact, never displayed

        if converts:
            # CAD display: value and day move scale by the LIVE rate;
            # the gain compares today's CAD value against the original
            # gross trade and fee at the stored rate.
            cad_cost = (bought_at * tx["qty"] + (tx["fee"] or 0)) * row_rate
            tx["value"] = live_price * tx["qty"] * live_rate
            tx["total_gain"] = tx["value"] - cad_cost
            # cad_cost > 0: price, qty and rates are all validated > 0.
            tx["total_gain_pct"] = tx["total_gain"] / cad_cost * 100
            tx["day_gain"] = quote["change"] * tx["qty"] * live_rate
        else:
            # Native display: today's math, unchanged by this feature.
            tx["value"] = live_price * tx["qty"]

            # TOTAL gain — accumulated since the transaction date. For a BUY
            # row this is the position's unrealized gain: what it's worth now
            # vs what was paid. (Its % is this position's return since purchase
            # — qty matters, 100 shares "gained" more dollars than 1.)
            tx["total_gain"] = ((live_price - bought_at) * tx["qty"]
                                - (tx["fee"] or 0))
            # bought_at > 0 is enforced at insert time, so this division is safe.
            basis = bought_at * tx["qty"] + (tx["fee"] or 0)
            tx["total_gain_pct"] = tx["total_gain"] / basis * 100

            # DAILY gain — TODAY's market move applied to the position. The
            # quote already carries the move (change = live − previous close,
            # both validated inside get_quote), so this is just that move
            # scaled by the position size.
            tx["day_gain"] = quote["change"] * tx["qty"]

        # Day % companion — both branches: a % move is a property of the
        # PRICE, not the position or the currency — identical for 1 share
        # or 1000, in USD or CAD.
        #
        # Fun edge case: a transaction dated TODAY shows total ≈ day gain
        # (bought today, so its whole lifetime IS today). Correct, not a bug.
        tx["day_gain_pct"] = quote["change_pct"]

    # --- GROUP AGGREGATES — the numbers the ledger's collapsed summary
    # rows (and its sorter) display. Each row also carries its TICKER's
    # group-level fields, so the frontend renders aggregates instead of
    # re-deriving them: one holdings formula, one implementation.
    #
    # THE MATH MIRRORS /api/portfolio/summary exactly (app.py, Pass 1/2
    # there) — same netting, same two-rate contract, same guards:
    #   group_value          = net_qty × live price × value-rate
    #   group_cost_basis     = Σ (±price × qty + fee) × display rate — buys
    #                          paid minus net proceeds from sells
    #   group_total_gain     = value − cost (realized + unrealized in ONE
    #                          formula, like the summary)
    #   group_total_gain_pct = gain ÷ cost, NULL when cost ≤ 0 (a ≤ 0
    #                          basis is no honest denominator)
    #   group_day_gain       = net_qty × quote.change × value-rate
    #   group_day_gain_pct   = the ticker's daily move (price-level)
    # A SELL therefore moves everything EXCEPT nothing: value, day move
    # and cost basis all shrink by the shares sold — which is what makes
    # the ledger's ticker rows agree with the portfolio header.
    #
    # SEPARATE FROM THOSE LIVE FIELDS: group_avg_cost is the CURRENT open
    # position's average acquisition price — an oldest-first average-cost
    # replay of stored facts (price_display, so it follows the CAD/native
    # toggle and each row's stored FX). It answers a different question
    # than group_cost_basis / net_qty: a partial sale removes shares at
    # the pool's EXISTING average, so sale proceeds never reprice the
    # shares that remain (BUY 10@100, SELL 4@110 → still 100, not
    # 560/6 = 93.33). Crossing through flat opens the opposite side at
    # the crossing transaction's price; a flat position is NULL. Because
    # it needs no quote, it is attached even when the live quote failed —
    # the parent Price cell stays honest while Value/Gain show "—".
    #
    # Oversold positions (net qty < 0, e.g. a SELL-only group) display
    # honestly negative — the summary route does the same; no clamping.
    # Their group_avg_cost is the short's weighted average OPENING price
    # (positive — a price, not a signed quantity).
    #
    # WHY EVERY ROW CARRIES THEM: the reply is a JSON array of
    # transactions (the frontend's render contract — see the tests in
    # tests/test_ledger_groups.py). All rows of one ticker share the same
    # quote and the same rate situation (quotes are fetched per UNIQUE
    # ticker above), so the group's fields are identical across its rows
    # and the frontend reads them off the group's first row.
    groups = {}
    for tx in transactions:
        groups.setdefault(tx["ticker"], []).append(tx)

    for ticker, rows in groups.items():
        # --- Average-cost replay (stored facts; quote-independent). ---
        # rows arrive newest-first (db.get_transactions order); the pool
        # must fold oldest-first, so walk reversed(rows).
        # Flat checks use the module-level FLAT_QTY_TOL (same epsilon as
        # the realized-gain fold): a remainder inside it is a closed
        # position, never a huge average from dividing by dust.
        pos_qty = 0.0
        pos_cost = 0.0
        for tx in reversed(rows):
            signed = (
                tx["qty"] if tx["transaction_type"] == "BUY" else -tx["qty"]
            )
            px = tx["price_display"]
            fee_per_share = ((tx["fee"] or 0) / tx["qty"]
                             * px / tx["price"])
            opening_price = (
                px + fee_per_share if signed > 0 else px - fee_per_share)

            if abs(pos_qty) <= _app_mod.FLAT_QTY_TOL:
                # Flat (or dust): this transaction opens the pool at its
                # own price — long for BUY, short for SELL.
                pos_qty = signed
                pos_cost = abs(signed) * opening_price
                continue

            if (pos_qty > 0) == (signed > 0):
                # Same side: grow the pool; the weighted average follows.
                pos_qty += signed
                pos_cost += abs(signed) * opening_price
                continue

            # Opposite side: close at the pool's CURRENT average first.
            # The closing transaction's price must not reprice the shares
            # it covers — that is the whole product rule.
            pool_avg = pos_cost / abs(pos_qty)
            if abs(signed) <= abs(pos_qty):
                pos_qty += signed
                pos_cost = abs(pos_qty) * pool_avg
                if abs(pos_qty) <= _app_mod.FLAT_QTY_TOL:
                    pos_qty = 0.0
                    pos_cost = 0.0
            else:
                # Crosses through flat: only the EXCESS opens the
                # opposite-side pool, at this transaction's own price.
                excess = abs(signed) - abs(pos_qty)
                if excess <= _app_mod.FLAT_QTY_TOL:
                    pos_qty = 0.0
                    pos_cost = 0.0
                else:
                    pos_qty = excess if signed > 0 else -excess
                    pos_cost = excess * opening_price

        avg_cost = (
            pos_cost / abs(pos_qty)
            if abs(pos_qty) > _app_mod.FLAT_QTY_TOL
            else None
        )
        # Mixed display currencies inside ONE ticker (an unquoted USD
        # group where a stored-rate row converts to CAD but a legacy
        # fx_rate=None row stays native): folding both price scales into
        # one pool would invent a blended number with no real currency.
        # Unavailable → NULL → the parent Price renders "—"; each detail
        # row keeps its own honest price_display / display_currency.
        if len({tx["display_currency"] for tx in rows}) > 1:
            avg_cost = None
        # Attach BEFORE the quote guard below: average price is facts-
        # only, so a dead ticker still shows its parent-row Price.
        for tx in rows:
            tx["group_avg_cost"] = avg_cost

        quote = quotes[ticker]
        if quote is None:
            # Unquoted ticker: attach NOTHING MORE. The rows keep their
            # fact-derived group_avg_cost, and the frontend's existing
            # hasLive / "—" gap-fill (which keys on the live fields'
            # absence) renders the live cells degraded.
            continue

        # The group's conversion decision — the SAME expression the
        # per-row loop uses for quoted rows (display CAD + USD quote +
        # live rate available). All rows of a ticker share it because
        # they share the quote, so the group's numbers are internally
        # consistent: one currency, one value-side rate.
        converts = (
            display == "CAD"
            and quote["currency"] == "USD"
            and _app_mod._usable_fx_rate(live_rate)
        )
        value_rate = live_rate if converts else 1.0

        # Pass A — facts: net shares and the net cost basis. price_display
        # is already in display currency (stored-rate CAD or native), so
        # the cost side needs no further conversion — buys paid, sells
        # recouped, each at ITS day's rate.
        net_qty = 0
        cost = 0.0
        for tx in rows:
            sign = 1 if tx["transaction_type"] == "BUY" else -1
            net_qty += sign * tx["qty"]
            cost += (sign * tx["price_display"] * tx["qty"]
                     + (tx["fee"] or 0) * tx["price_display"] / tx["price"])

        # Pass B — live math: value and day move apply to the NET
        # position (sold shares no longer move with the market).
        value = net_qty * quote["price"] * value_rate
        day_gain = net_qty * quote["change"] * value_rate
        total_gain = value - cost
        # Same denominator guard as the summary: only a POSITIVE cost
        # basis backs a percentage. Fully-sold-at-profit and SELL-only
        # groups land here — their pct is None, which the frontend
        # renders as "—" (and sorts last).
        total_gain_pct = total_gain / cost * 100 if cost > 0 else None

        for tx in rows:
            tx["group_value"] = value
            tx["group_cost_basis"] = cost
            tx["group_total_gain"] = total_gain
            tx["group_total_gain_pct"] = total_gain_pct
            tx["group_day_gain"] = day_gain
            # The % is the price's move — position- and currency-
            # independent, identical to the per-row day_gain_pct.
            tx["group_day_gain_pct"] = quote["change_pct"]

    return quotes


def list_transactions():
    """Return every transaction, newest first: facts + display math.

    Each row's stored facts (date, price, qty, currency, fx_rate, type)
    come straight from the DB and NEVER change shape — the edit form
    prefills from them, so a converted number here could never be allowed
    to flow back into a PUT. On top, this route attaches the display
    numbers the ledger UI needs — computed HERE, per request. This is the
    facts-only rule working as designed: the numbers exist for exactly
    one response, then vanish. Nothing stale is ever persisted.

    DISPLAY CURRENCY (?currency=): "CAD" (the default) or "NATIVE" —
    this param is what the dashboard's "Show USD in USD" toggle flips.
    The dashboard's totals (summary, chart) are ALWAYS CAD; this is the
    only endpoint the toggle touches. The reply's display contract:
        display_currency  the currency the DISPLAY fields are in — "CAD"
                          when this row was converted, the stored code
                          otherwise (so an unconvertible row never lies)
        price_display     the price in display_currency — for a converted
                          USD row, price × its STORED fx_rate (a frozen
                          past fact, never the live rate)
        value/total_gain/day_gain (+ pcts) — the live math, in
                          display_currency

    THE TWO-RATE CONTRACT in CAD mode (why one row has two rates):
        price_display & cost side  → the row's STORED fx_rate (what the
                                     trade cost in CAD back then)
        value & day_gain side      → the LIVE rate (what a sell brings
                                     in TODAY)
        total_gain                 = CAD value − CAD cost, so its %
                                     includes currency movement — the
                                     honest CAD return for a Canadian.
    A row converts only when it CAN: a USD row needs its stored rate
    (or, for legacy NULL rows, the live rate) AND — when quoted — a live
    rate for the value side. Anything unconvertible displays native;
    nothing is ever faked with a 1:1 rate.

    Why decorate server-side? The ledger can hold tickers the user never
    added to the watchlist, so the browser has no other way to price them —
    and this keeps main.js a pure renderer (numbers in, text out), matching
    the architecture rule in AGENTS.md.
    """
    import app as _app_mod
    transactions = db.get_transactions(g.portfolio_id)

    # Validate the display-currency key BEFORE doing any work — the same
    # contract as the chart's ?period= (a named 400 listing the options).
    display = request.args.get("currency", "CAD").strip().upper()
    if display not in ("CAD", "NATIVE"):
        return jsonify({"error": "currency must be one of: CAD, NATIVE"}), 400

    include_closed, _err = _parse_bool_param(
        request.args.get("include_closed"), "include_closed")
    if _err is not None:
        return _err

    view = request.args.get("view", "rows").strip().lower()
    if view not in ("rows", "summary"):
        return jsonify({"error": "view must be one of: rows, summary"}), 400

    if include_closed:
        quote_symbols = list(dict.fromkeys(tx["ticker"]
                                           for tx in transactions))
    else:
        _net = _net_qty_by_ticker(transactions)
        quote_symbols = [ticker for ticker, net_qty in _net.items()
                         if abs(net_qty) > _app_mod.FLAT_QTY_TOL]

    quotes = _decorate_transactions(transactions, display, quote_symbols)

    if view == "summary":
        return jsonify(_build_summary_payload(
            transactions, display, quotes, include_closed))
    return jsonify(transactions)


def edit_transaction(tx_id):
    """Correct the user-typed facts of ONE existing transaction. The
    browser PUTs JSON like:
        {"date": "2026-08-30", "price": 231.10, "qty": 12, "type": "BUY"}

    The body has those required fields plus an optional fee. Ticker and
    currency are NOT editable (see the section banner above: identity and
    its yfinance-derived fact). If a client sends a "ticker" anyway it is
    ignored outright — the route never reads it.

    The ONE extra thing PUT does beyond POST: re-derive fx_rate from the
    (possibly corrected) date. The rate is a yfinance fact derived from
    the DATE, not the ticker — correcting the date while keeping the old
    rate would store a wrong fact.
    """
    import app as _app_mod
    # 404 BEFORE validation: when the id is the wrong part, "no transaction
    # with that id" is the useful answer — field-checking a nonexistent row
    # would just confuse. (Flask's <int:tx_id> converter 404s non-numeric
    # ids before this code even runs.) The row itself is kept: its
    # (non-editable) currency feeds the fx_rate re-derivation below.
    _app_mod._start_telemetry_action("save_edit")
    row = db.get_transaction(tx_id, g.portfolio_id)
    if row is None:
        return jsonify({"error": f"no transaction with id {tx_id}"}), 404

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({
            "error": "expected JSON body with date, price, qty, type, "
                     "optional fee"
        }), 400

    # Same validator as POST — one set of rules, no drift (see its docstring).
    fields, error = validate_tx_fields(body)
    if error:
        return error

    # update_transaction's SET list names the editable facts PLUS
    # the date-derived fx_rate, so ticker/currency physically cannot
    # change here. A False return means the row vanished between the
    # existence check and the UPDATE (deleted in another window) — same
    # 404 as above.
    if not db.update_transaction(
        tx_id,
        transaction_date=fields["transaction_date"],
        price=fields["price"],
        qty=fields["qty"],
        transaction_type=fields["transaction_type"],
        fx_rate=_derive_fx_rate(row["currency"], fields["transaction_date"]),
        fee=fields["fee"],
        portfolio_id=g.portfolio_id,
    ):
        return jsonify({"error": f"no transaction with id {tx_id}"}), 404

    # 200 with the truth, RE-READ from the DB: the reply shows exactly what
    # is now on disk (including the untouched ticker/currency), not what we
    # think we wrote.
    stored = db.get_transaction(tx_id, g.portfolio_id)
    _app_mod.app.logger.info(
        "event=transaction_updated request_id=%s tx_id=%d ticker=%r type=%r",
        g.request_id, tx_id, stored["ticker"], stored["transaction_type"],
    )
    # Same non-blocking warnings as POST (#45); exclude_id keeps the edited
    # row from flagging itself as its own duplicate/oversell.
    stored["warnings"] = compute_trade_warnings(
        db.get_transactions(g.portfolio_id),
        ticker=stored["ticker"],
        transaction_date=fields["transaction_date"],
        qty=fields["qty"],
        price=fields["price"],
        transaction_type=fields["transaction_type"],
        exclude_id=tx_id,
    )
    return jsonify(stored)


def remove_transaction(tx_id):
    """Delete one transaction permanently. 204 = gone. 404 = it never
    existed or was already deleted (double click, or another tab got there
    first) — the frontend refreshes either way and shows the stored truth,
    same rule as watchlist removal.
    """
    import app as _app_mod
    if not db.delete_transaction(tx_id, g.portfolio_id):
        return jsonify({"error": f"no transaction with id {tx_id}"}), 404
    _app_mod.app.logger.info(
        "event=transaction_deleted request_id=%s tx_id=%d", g.request_id, tx_id
    )
    # 204 No Content: success with nothing to say — the row is just gone.
    return "", 204


def list_ticker_transactions(symbol):
    """Return one ticker's decorated rows in THIS portfolio, newest first.

    Same row shape and decoration as GET /api/transactions, fetched with
    exactly one get_quote call for the requested ticker (zero calls when
    the ticker has no rows here)."""
    ticker = symbol.strip().upper()
    if not ticker:
        return jsonify({"error": "ticker is required"}), 400

    display = request.args.get("currency", "CAD").strip().upper()
    if display not in ("CAD", "NATIVE"):
        return jsonify({"error": "currency must be one of: CAD, NATIVE"}), 400

    transactions = db.get_transactions_for_ticker(g.portfolio_id, ticker)
    if transactions:
        _decorate_transactions(transactions, display, [ticker])
    return jsonify(transactions)


def remove_ticker_transactions(symbol):
    """Delete EVERY transaction of one ticker — the ledger's BULK verb,
    what the frontend's group row (one summary row per ticker) deletes.

    No collision with the per-row route above: its <int:tx_id> converter
    only matches digits, so the literal "ticker" path segment can never
    be mistaken for an id (and this route needs TWO segments after
    /api/transactions anyway).

    The reply shape mirrors the per-row verb exactly: 204 = gone,
    404 = nothing matched (unknown ticker, empty ledger, or another
    window already got there first). Watchlist membership is deliberately
    NOT touched — the watchlist is a separate list; watching a ticker and
    holding it are independent decisions.

    Deliberately no market data here: this route acts purely on stored
    facts, so it works even for a delisted ticker Yahoo can no longer
    quote — often exactly the ledger you WANT to wipe.
    """
    import app as _app_mod
    # Same trim + uppercase normalization as every route that takes a
    # symbol from a URL: "aapl" in the path must hit the stored "AAPL".
    ticker = symbol.strip().upper()

    deleted = db.delete_transactions_for_ticker(ticker, g.portfolio_id)
    if deleted == 0:
        # TIER 1 at INFO: expected client behavior (stale UI, typo, double
        # click) — no traceback; the ticker string IS the story.
        _app_mod.app.logger.info(
            "event=ticker_delete_rejected request_id=%s ticker=%r "
            "reason=no_transactions",
            g.request_id, ticker,
        )
        return jsonify(
            {"error": f"no transactions for ticker {ticker}"}
        ), 404

    # TIER 1 at INFO: an audit trail for a bulk destructive action — the
    # one line that says how many immutable facts this request erased.
    _app_mod.app.logger.info(
        "event=ticker_transactions_deleted request_id=%s ticker=%r "
        "deleted_count=%d",
        g.request_id, ticker, deleted,
    )
    return "", 204


def register_routes(flask_app) -> None:
    flask_app.route("/api/transactions", methods=["POST"])(log_transaction)
    flask_app.route("/api/transactions", methods=["GET"])(list_transactions)
    flask_app.route(
        "/api/transactions/<int:tx_id>", methods=["PUT"]
    )(edit_transaction)
    flask_app.route(
        "/api/transactions/<int:tx_id>", methods=["DELETE"]
    )(remove_transaction)
    flask_app.route(
        "/api/transactions/ticker/<symbol>", methods=["GET"]
    )(list_ticker_transactions)
    flask_app.route(
        "/api/transactions/ticker/<symbol>", methods=["DELETE"]
    )(remove_ticker_transactions)
