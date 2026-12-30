import math
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError

from flask import g, jsonify, request

import db


def _portfolio_name(body):
    if not isinstance(body, dict) or not isinstance(body.get("name"), str):
        return None
    name = body["name"].strip()
    return name if 1 <= len(name) <= 60 else None


def portfolios_api():
    import app as _app_mod
    if request.method == "GET":
        # ONLY the signed-in user's own list — the base of the whole
        # ownership model: the browser's selection UI must never even
        # see another person's portfolio names, let alone ids.
        return jsonify(db.get_portfolios(g.user["id"]))
    name = _portfolio_name(request.get_json(silent=True))
    if name is None:
        return jsonify({"error": "name must contain 1 to 60 characters"}), 400
    try:
        pid = db.create_portfolio(name, g.user["id"])
    except sqlite3.IntegrityError:
        return jsonify({"error": "portfolio name already exists"}), 409
    _app_mod.app.logger.info("event=portfolio_created request_id=%s portfolio_id=%d",
                             g.request_id, pid)
    return jsonify(db.get_portfolio(pid, g.user["id"])), 201


def portfolio_api(portfolio_id):
    import app as _app_mod
    if request.method == "PATCH":
        name = _portfolio_name(request.get_json(silent=True))
        if name is None:
            return jsonify({"error": "name must contain 1 to 60 characters"}), 400
        try:
            changed = db.rename_portfolio(portfolio_id, g.user["id"], name)
        except sqlite3.IntegrityError:
            return jsonify({"error": "portfolio name already exists"}), 409
        if not changed:
            return jsonify({"error": "portfolio not found"}), 404
        _app_mod.app.logger.info("event=portfolio_renamed request_id=%s portfolio_id=%d",
                                 g.request_id, portfolio_id)
        return jsonify(db.get_portfolio(portfolio_id, g.user["id"]))
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("name"), str):
        return jsonify({"error": "type the portfolio name to confirm"}), 400
    outcome = db.delete_portfolio(portfolio_id, g.user["id"], body["name"])
    if outcome == "missing":
        return jsonify({"error": "portfolio not found"}), 404
    if outcome != "deleted":
        return jsonify({"error": "cannot delete the last portfolio" if outcome == "last"
                        else "portfolio name does not match"}), 409
    _app_mod.app.logger.info("event=portfolio_deleted request_id=%s portfolio_id=%d",
                             g.request_id, portfolio_id)
    return "", 204


def move_portfolio_api(portfolio_id):
    import app as _app_mod
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or body.get("direction") not in ("up", "down"):
        return jsonify({"error": "direction must be up or down"}), 400
    outcome = db.move_portfolio(portfolio_id, g.user["id"], body["direction"])
    if outcome is None:
        return jsonify({"error": "portfolio not found"}), 404
    if outcome is False:
        return jsonify({"error": "portfolio is already at the edge"}), 409
    _app_mod.app.logger.info("event=portfolio_moved request_id=%s portfolio_id=%d",
                             g.request_id, portfolio_id)
    return jsonify(db.get_portfolio(portfolio_id, g.user["id"]))


# ---------------------------------------------------------------------------
# PORTFOLIO SUMMARY — the dashboard header's live numbers: total value,
# today's move, and total return, computed from the ledger + live quotes.
# ---------------------------------------------------------------------------

def _cad_long_value(held, quote, live_rate):
    """The CAD value of one open long position, or `(None, reason)`.

    This is THE allocation-base valuation, shared by the summary's Ticker
    holdings and every allocation dimension. A position is usable only
    when it has a real quote, a supported USD/CAD currency, a live USD
    rate when needed, and a positive finite CAD value. Everything else is
    named in `excluded` instead of silently shrinking the pie's
    denominator.
    """
    import app as _app_mod
    if quote is None:
        return None, "couldn't be priced"
    currency = quote.get("currency")
    if currency not in ("USD", "CAD"):
        return None, f"unsupported currency: {currency}"
    if currency == "USD" and not _app_mod._usable_fx_rate(live_rate):
        return None, "USDCAD rate unavailable"
    price = quote.get("price")
    if (isinstance(price, bool) or not isinstance(price, (int, float))
            or not math.isfinite(price) or price <= 0):
        return None, "invalid price"
    value = held * price * (live_rate if currency == "USD" else 1.0)
    if not math.isfinite(value) or value <= 0:
        return None, "invalid value"
    return value, None


def _portfolio_summary_data(portfolio_id, request_id):
    """Return the portfolio header's headline numbers as raw floats, in
    CAD.

    Shared by the dashboard route below and the Android widget's
    GET /api/widget/summary (#51), so the two can never disagree. The
    caller has already resolved WHICH portfolio this is (the session hook
    or a widget token); this helper makes no ownership decision and logs
    under the caller's request id.

    No parameters: the ledger decides WHAT is held; live quotes decide
    what it's worth; the live USDCAD rate converts it. Shape of the reply:
        total_value     Σ net_qty × live price × rate (priced tickers)
        day_gain        Σ net_qty × quote.change × rate (today's move)
        day_gain_pct    day_gain ÷ yesterday's value (null if no base)
        total_gain      total_value − cost_basis (realized + unrealized)
        total_gain_pct  total_gain ÷ cost_basis (null if no base)
        cost_basis      Σ (±price × qty + fee) × tx fx — buys paid
                        minus sells recouped, each at ITS day's rate
        unpriced        tickers excluded from ALL sums: quote failed, FX
                        unavailable for a USD holding, or a currency the
                        CAD display doesn't support. A FLAT ticker (net
                        qty ~0) needs no quote and is NOT unpriced: its
                        realized cost still feeds cost_basis/total_gain —
                        unless its transactions are in an unsupported
                        currency, or its unrated USD cost has no live FX
        currency        "CAD" — declared so the frontend can label it
        holdings        the allocation donut's By Ticker slice: one
                        {ticker, value, weight} per priced ticker with a
                        NET-LONG position and a usable positive CAD value,
                        sorted value-DESCENDING; weight is value ÷ (sum of
                        the usable long values), so the wedges close the
                        circle; a short (net qty < 0) counts in total_value
                        but gets NO wedge (it's a bet against, not an
                        allocation); [] when nothing is priced, held long,
                        or held at all
        allocation_coverage
                        {priced_value, classified_weight, unknown_weight,
                        not_applicable_weight} for the Ticker view: the same
                        CAD base the other allocation views use. Ticker is
                        always fully classified, so the last three are
                        1/0/0 when the base is positive and null at zero.
        allocation_excluded
                        one {ticker, reason} per open LONG without a usable
                        CAD value. Flat/short positions are never listed;
                        the headline `unpriced` list keeps its old meaning.
    """
    import app as _app_mod
    # The ledger is the source of truth for what is held. Order doesn't
    # matter here — everything below is sums, not a forward walk.
    transactions = db.get_transactions(portfolio_id)

    # Pass 1 — FACTS ONLY (no network): fold every transaction into per-
    # ticker figures.
    net_qty = {}
    cost_stored = {}
    cost_unrated = {}
    unsupported_tx_currency = {}
    for tx in transactions:
        symbol = tx["ticker"]
        sign = 1 if tx["transaction_type"] == "BUY" else -1
        net_qty[symbol] = net_qty.get(symbol, 0) + sign * tx["qty"]
        if tx["currency"] not in ("USD", "CAD"):
            unsupported_tx_currency.setdefault(symbol, tx["currency"])
        if tx["currency"] == "USD" \
                and not _app_mod._usable_fx_rate(tx["fx_rate"]):
            cost_unrated[symbol] = (
                cost_unrated.get(symbol, 0.0)
                + sign * tx["price"] * tx["qty"] + (tx["fee"] or 0)
            )
        else:
            # USD rows use their stored rate; every other currency uses 1
            # (CAD rows store exactly that; non-USD/CAD rows never reach a
            # cost that matters — they're excluded from all sums below).
            rate = tx["fx_rate"] if tx["currency"] == "USD" else 1.0
            cost_stored[symbol] = (
                cost_stored.get(symbol, 0.0)
                + (sign * tx["price"] * tx["qty"]
                   + (tx["fee"] or 0)) * rate
            )

    def fetch_summary_quote(symbol):
        try:
            return symbol, _app_mod.get_quote(symbol), None
        except Exception as exc:
            # Wide catch on purpose: yfinance fails in many ways, and
            # the ledger's facts still stand — degrade, never 500.
            return symbol, None, type(exc).__name__

    # Flat tickers need no quote (Pass 2 states their realized cost from
    # ledger facts alone), so only open positions are fetched/logged.
    fetch_symbols = [
        symbol for symbol, held in net_qty.items()
        if abs(held) > _app_mod.FLAT_QTY_TOL
    ]
    quotes = {}
    quote_failures = []
    _fx_needed_summary = any(
        tx["currency"] == "USD"
        and tx["ticker"] not in unsupported_tx_currency
        for tx in transactions
    )
    live_rate = None
    _fx_error_summary = None
    _fx_prefetched_summary = False
    _deadline = time.monotonic() + _app_mod._UPSTREAM_DEADLINE_SECONDS
    if fetch_symbols or _fx_needed_summary:
        _workers = min(8, len(fetch_symbols) + (1 if _fx_needed_summary else 0))
        pool = ThreadPoolExecutor(max_workers=max(1, _workers))
        try:
            _fx_fut = (_app_mod._submit(pool, _app_mod._fetch_live_fx)
                       if _fx_needed_summary else None)
            if _fx_needed_summary:
                _fx_prefetched_summary = True
            _futures = {
                s: _app_mod._submit(pool, fetch_summary_quote, s)
                for s in fetch_symbols}
            for symbol, _fut in _futures.items():
                try:
                    _sym, quote, error_type = _app_mod._result_before_deadline(
                        _fut, _deadline)
                except (TimeoutError, FuturesTimeoutError):
                    quotes[symbol] = None
                    quote_failures.append((symbol, "TimeoutError"))
                    continue
                quotes[_sym] = quote
                if error_type is not None:
                    quote_failures.append((symbol, error_type))
            if _fx_fut is not None:
                try:
                    live_rate, _fx_error_summary = _app_mod._result_before_deadline(
                        _fx_fut, _deadline)
                except (TimeoutError, FuturesTimeoutError):
                    live_rate, _fx_error_summary = None, "TimeoutError"
        finally:
            # wait=False: a stalled worker must not hold this request thread
            # past the deadline (the context-manager exit would block).
            pool.shutdown(wait=False, cancel_futures=True)
    if _fx_prefetched_summary:
        _app_mod._log_fx_degraded(
            "portfolio_summary", request_id, _fx_error_summary)

    _app_mod._log_aggregate_degradation(
        "market_quotes_degraded", "portfolio_summary", len(fetch_symbols),
        len(fetch_symbols) - len(quote_failures), quote_failures,
    )

    def _snapped_unrated_cost(symbol):
        value = cost_unrated.get(symbol, 0.0)
        return 0.0 if abs(value) <= _app_mod.FLAT_QTY_TOL else value

    needs_live_rate = any(
        _snapped_unrated_cost(symbol) != 0.0
        for symbol in net_qty if symbol not in unsupported_tx_currency
    ) or any(
        quote is not None and quote["currency"] == "USD"
        for symbol, quote in quotes.items()
        if symbol not in unsupported_tx_currency
    )
    if needs_live_rate and not _fx_prefetched_summary:
        # Quote currency differed from stored and was not prefetched.
        # Bound by the same overall deadline as the main pool above.
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            _fx_fut = _app_mod._submit(pool, _app_mod._fetch_live_fx)
            try:
                live_rate, _fx_err = _app_mod._result_before_deadline(
                    _fx_fut, _deadline)
            except (TimeoutError, FuturesTimeoutError):
                live_rate, _fx_err = None, "TimeoutError"
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        _app_mod._log_fx_degraded("portfolio_summary", request_id, _fx_err)
    elif needs_live_rate and _fx_prefetched_summary:
        pass  # never retry a failed prefetched FX call

    # Pass 2 — price the priced slice in CAD. held == 0 (fully-sold
    # ticker) contributes 0 to value and day move, but its net cost still
    # feeds cost_basis — which is exactly how a realized gain (bought
    # low, sold high, nothing left) shows up in total_gain.
    total_value = 0.0
    day_gain = 0.0
    cost_basis = 0.0
    unpriced = []
    holdings = []
    allocation_excluded = []
    for symbol, held in net_qty.items():
        if abs(held) <= _app_mod.FLAT_QTY_TOL:
            # Flat: no quote was fetched and none is needed — the realized
            # gain is a ledger fact. Unsupported tx currency, or an unrated
            # cost with no usable live rate, leaves no honest CAD cost.
            if symbol in unsupported_tx_currency:
                unpriced.append(symbol)
                continue
            unrated = _snapped_unrated_cost(symbol)
            if unrated != 0.0 and not _app_mod._usable_fx_rate(live_rate):
                unpriced.append(symbol)
                continue
            flat_cost = (
                cost_stored.get(symbol, 0.0)
                + (unrated * live_rate if unrated else 0.0)
            )
            if not math.isfinite(flat_cost):
                unpriced.append(symbol)
                continue
            cost_basis += flat_cost
            continue
        if symbol in unsupported_tx_currency:
            # The transaction currency is the root cause whatever the
            # quote side would have said — name it, consistently.
            unpriced.append(symbol)
            if held > _app_mod.FLAT_QTY_TOL:
                reason = ("unsupported currency: "
                          f"{unsupported_tx_currency[symbol]}")
                allocation_excluded.append({"ticker": symbol,
                                            "reason": reason})
            continue
        quote = quotes[symbol]
        if quote is None:
            unpriced.append(symbol)
            if held > _app_mod.FLAT_QTY_TOL:
                _, reason = _cad_long_value(held, quote, live_rate)
                allocation_excluded.append({"ticker": symbol,
                                            "reason": reason})
            continue
        # The QUOTE's currency is the live truth (it's the same source the
        # ledger's currency was derived from at insert time). Only USD↔CAD
        # conversion is supported: anything else is excluded, not faked.
        currency = quote["currency"]
        if currency not in ("USD", "CAD"):
            _app_mod.app.logger.warning(
                "event=market_currency_unsupported request_id=%s "
                "operation=portfolio_summary symbol=%r currency=%r",
                request_id, symbol, currency,
            )
            unpriced.append(symbol)
            if held > _app_mod.FLAT_QTY_TOL:
                _, reason = _cad_long_value(held, quote, live_rate)
                allocation_excluded.append({"ticker": symbol,
                                            "reason": reason})
            continue
        if currency == "USD" and not _app_mod._usable_fx_rate(live_rate):
            unpriced.append(symbol)   # no FX → no honest CAD number
            if held > _app_mod.FLAT_QTY_TOL:
                _, reason = _cad_long_value(held, quote, live_rate)
                allocation_excluded.append({"ticker": symbol,
                                            "reason": reason})
            continue
        unrated = cost_unrated.get(symbol, 0.0)
        if abs(unrated) <= _app_mod.FLAT_QTY_TOL:
            unrated = 0.0
        # An unrated USD cost still needs a usable live rate even when the
        # QUOTE says CAD (the quote's currency decides the VALUE side, not
        # which cost rows are unrated). Without one there is no honest CAD
        # cost, so the whole symbol joins "unpriced" — the same
        # all-or-nothing rule as the quote/FX gates above.
        if currency != "USD" and unrated != 0.0 \
                and not _app_mod._usable_fx_rate(live_rate):
            unpriced.append(symbol)
            if held > _app_mod.FLAT_QTY_TOL:
                allocation_excluded.append(
                    {"ticker": symbol, "reason": "USDCAD rate unavailable"})
            continue
        value_rate = live_rate if currency == "USD" else 1.0
        # The headline uses this native multiplication. The Ticker wedge
        # below reuses the SAME quote and rate through _cad_long_value, so
        # the two agree for a normal position while the allocation base can
        # still reject a nonpositive/nonfinite CAD value.
        # One value per ticker, computed ONCE: the headline total and the
        # donut's wedge must come from the same number, or a wedge could
        # disagree with the total it claims to be a fraction of.
        try:
            position_value = held * quote["price"] * value_rate
            day_contribution = held * quote["change"] * value_rate
        except (TypeError, ValueError):
            position_value = day_contribution = float("nan")
        cost_contribution = (
            cost_stored.get(symbol, 0.0)
            + (unrated * live_rate if unrated else 0.0)
        )
        # Defense-in-depth (L2): never let a non-finite quote/FX product
        # reach the totals — Flask would emit invalid JSON Infinity/NaN.
        if not (math.isfinite(position_value)
                and math.isfinite(day_contribution)
                and math.isfinite(cost_contribution)):
            _app_mod.app.logger.warning(
                "event=market_quote_nonfinite request_id=%s "
                "operation=portfolio_summary symbol=%r",
                request_id, symbol,
            )
            unpriced.append(symbol)
            if held > _app_mod.FLAT_QTY_TOL:
                allocation_excluded.append({"ticker": symbol,
                                             "reason": "non-finite quote value"})
            continue
        total_value += position_value
        day_gain += day_contribution
        # The donut's per-ticker slice, accumulated in the SAME pass (same
        # quotes, same rate — no refetch). LONG positions only: the donut
        # plots what you HOLD, and a short (net qty < 0 — the ledger's
        # oversell fold opens one deliberately) is a bet AGAINST, not an
        # allocation. A fully-sold ticker (net qty 0) gets NO entry either:
        # a zero-value wedge is invisible clutter at best and a 0/0 weight
        # NaN at worst. The allocation base also requires a usable CAD
        # value (positive, finite, supported currency, FX when needed) so
        # the Ticker view and every other view partition one base.
        if held > 0:
            alloc_value, reason = _cad_long_value(held, quote, live_rate)
            if alloc_value is None:
                allocation_excluded.append({"ticker": symbol,
                                            "reason": reason})
            else:
                holdings.append({"ticker": symbol, "value": alloc_value})
        # Cost: stored-rate amounts pass through; legacy unrated amounts
        # (USD rows with fx_rate NULL) convert at the live rate.
        cost_basis += cost_contribution

    unpriced.sort()  # stable, human-readable order for the tooltip
    allocation_excluded.sort(key=lambda e: e["ticker"])

    # THE DONUT SLICE — weights over the PRICED, LONG-ONLY total.
    holdings.sort(key=lambda entry: entry["value"], reverse=True)
    long_total = sum(entry["value"] for entry in holdings)
    for entry in holdings:
        entry["weight"] = entry["value"] / long_total

    # The Ticker view always classifies every usable long: the ticker IS
    # the key. Coverage still uses the shared object shape so the frontend
    # can paint one component for Ticker and the six dimension views.
    if long_total > 0:
        allocation_coverage = {
            "priced_value": long_total,
            "classified_weight": 1.0,
            "unknown_weight": 0.0,
            "not_applicable_weight": 0.0,
        }
    else:
        allocation_coverage = {
            "priced_value": 0.0,
            "classified_weight": None,
            "unknown_weight": None,
            "not_applicable_weight": None,
        }

    # Percentages need a meaningful BASE to divide by.
    yesterdays_value = total_value - day_gain
    day_gain_pct = (
        day_gain / yesterdays_value * 100 if yesterdays_value > 0 else None
    )
    total_gain = total_value - cost_basis
    total_gain_pct = (
        total_gain / cost_basis * 100 if cost_basis > 0 else None
    )

    return {
        "total_value": total_value,
        "day_gain": day_gain,
        "day_gain_pct": day_gain_pct,
        "total_gain": total_gain,
        "total_gain_pct": total_gain_pct,
        "cost_basis": cost_basis,
        "unpriced": unpriced,
        "currency": "CAD",
        "holdings": holdings,
        "allocation_coverage": allocation_coverage,
        "allocation_excluded": allocation_excluded,
    }


def portfolio_summary():
    """The dashboard header's data. Thin wrapper over the shared helper:
    the session hook resolved g.portfolio_id against the signed-in user."""
    import app as _app_mod
    return jsonify(_app_mod._portfolio_summary_data(g.portfolio_id, g.request_id))


# ---------------------------------------------------------------------------
# GET /api/portfolio/realized — the "Closed sales" table's data source.
# ---------------------------------------------------------------------------

def portfolio_realized():
    """Return one row per SELL with its realized CAD result, newest first.

    Shape of the reply:
        currency        "CAD" — declared so the frontend can label it
        total_realized  the fold's full realized sum in CAD — including
                        short-cover gains no row carries. null when ANY
                        row is degraded (never a partial sum).
        rows[]          newest-first, one per SELL transaction:
            id               the SELL transaction's id
            ticker / name    identity (name null when Yahoo can't say)
            transaction_date the SELL's date
            qty              shares sold (the FULL sell, even when only
                             part was covered)
            currency         the security's native currency
            price            native sell price
            avg_cost         native average cost of the covered shares
            avg_cost_fx      fx-weighted average CAD rate of those shares
            realized         CAD gain (proceeds − basis); null = degraded
            realized_pct     realized ÷ basis × 100; null when basis ≤ 0
            degraded         null, or a human-readable reason
    """
    import app as _app_mod
    include_names, _err = _app_mod._parse_bool_param(
        request.args.get("include_names"), "include_names")
    if _err is not None:
        return _err

    transactions = db.get_transactions(g.portfolio_id)
    transactions.reverse()  # the replay runs oldest-first

    def stored_rate(tx):
        """The transaction's STORED CAD conversion fact, or None when it
        is genuinely unknowable. CAD rows carry fx_rate 1.0 by convention;
        USD rows carry the USDCAD close of their day (or NULL for legacy
        rows); anything else was never supported — None, not a fake 1:1."""
        if tx["currency"] == "CAD":
            return 1.0
        if tx["currency"] == "USD":
            return tx["fx_rate"]
        return None

    def unrated_reason(tx):
        """Why a leg's CAD rate is unknowable — surfaced verbatim in the
        degraded row's tooltip, so the ledger can be fixed at the source."""
        if tx["currency"] == "USD":
            return (f"missing fx_rate on {tx['transaction_date']} "
                    f"{tx['transaction_type']}")
        return f"unsupported currency: {tx['currency']}"

    # Per-ticker replay state. rated/reason: whether the CAD pool's value
    # is exactly known (an unrated leg entering the pool flips it False
    # until the position goes flat — degradation follows the lifecycle).
    positions = {}
    rows = []
    fold_total = 0.0
    # An unrated leg whose gain is unknowable even in principle (an
    # unrated BUY covering a short) can't degrade any row — it books no
    # row at all — but it makes the TOTAL unverifiable. This flag nulls it.
    total_uncertain = False

    for tx in transactions:
        pos = positions.setdefault(tx["ticker"], {
            "qty": 0.0, "cost_native": 0.0, "cost_cad": 0.0,
            "rated": True, "reason": None,
        })
        q = tx["qty"]
        price = tx["price"]
        fee_per_share = (tx["fee"] or 0) / q
        buy_unit = price + fee_per_share
        sell_unit = price - fee_per_share
        rate = stored_rate(tx)
        is_buy = tx["transaction_type"] == "BUY"
        qty_before = pos["qty"]

        if is_buy:
            # Covering an existing short first: the covered shares realize
            # (short basis − buy price). Buys emit no row, so this gain
            # lives only in fold_total — or, when the rate is unknown,
            # nowhere we can vouch for.
            if qty_before < 0:
                covered = min(q, -qty_before)
                if rate is not None and pos["rated"]:
                    fold_total += covered * (
                        pos["cost_cad"] / qty_before - buy_unit * rate
                    )
                else:
                    total_uncertain = True
                if pos["rated"]:
                    # The CAD side of the short shrinks only when its
                    # basis is exactly known — an unrated pool's CAD
                    # value is garbage and stays untouched until the
                    # flat wipe.
                    pos["cost_cad"] += covered * (
                        pos["cost_cad"] / qty_before
                    )
                # The NATIVE side shrinks UNCONDITIONALLY: currency
                # purity makes it exact even when the CAD pool is not.
                ps_native = pos["cost_native"] / qty_before
                pos["cost_native"] += covered * ps_native
                pos["qty"] = qty_before + covered
                q -= covered
            # Any remainder (or the whole buy, when no short existed)
            # joins — or opens — the long pool.
            if q > 0:
                pos["qty"] += q
                pos["cost_native"] += q * buy_unit
                if rate is not None:
                    pos["cost_cad"] += q * buy_unit * rate
                else:
                    # Unrated cost entering the pool: the pool's CAD value
                    # is no longer exactly known until it goes flat.
                    pos["rated"] = False
                    pos["reason"] = unrated_reason(tx)
        else:
            # ---- SELL: emit one row (this IS the closed sale) ----
            row = {
                "id": tx["id"],
                "ticker": tx["ticker"],
                "name": None,          # attached after the fold
                "transaction_date": tx["transaction_date"],
                "qty": q,
                "currency": tx["currency"],
                "price": price,
                "avg_cost": sell_unit,  # short-opening fallback
                "avg_cost_fx": rate,
                "realized": None,
                "realized_pct": None,
                "degraded": None,
            }
            if qty_before > 0:
                covered = min(q, qty_before)
                ps_native = pos["cost_native"] / qty_before
                ps_cad = (
                    pos["cost_cad"] / qty_before if pos["rated"] else None
                )
                row["avg_cost"] = ps_native
                row["avg_cost_fx"] = (
                    pos["cost_cad"] / pos["cost_native"]
                    if pos["rated"] and pos["cost_native"] != 0 else None
                )
                if pos["rated"] and rate is not None:
                    basis_cad = covered * ps_cad
                    realized = covered * sell_unit * rate - basis_cad
                    fold_total += realized
                    row["realized"] = realized
                    # A percentage needs a meaningful base to divide by
                    # (same rule as the summary route's gain pcts).
                    row["realized_pct"] = (
                        realized / basis_cad * 100 if basis_cad > 0 else None
                    )
                else:
                    row["degraded"] = (
                        pos["reason"] if not pos["rated"]
                        else unrated_reason(tx)
                    )
                # Pool bookkeeping is independent of the row's degradation:
                # the covered shares leave at their KNOWN average, so the
                # remaining pool stays exactly known (rated pools stay
                # rated even when THIS sell's proceeds were unrated).
                pos["qty"] = qty_before - covered
                pos["cost_native"] -= covered * ps_native
                if pos["rated"]:
                    pos["cost_cad"] -= covered * ps_cad
                q -= covered
            else:
                # Nothing held: the whole sell opens/extends a short. It
                # realizes NOTHING at this moment (the short's basis is
                # its own price) — zero is an exact answer, not a gap.
                if pos["rated"] and rate is not None:
                    row["realized"] = 0.0
                else:
                    row["degraded"] = (
                        pos["reason"] if not pos["rated"]
                        else unrated_reason(tx)
                    )
            # Everything beyond the held shares (or the whole sell, when
            # nothing was held) opens/extends a short: basis = sell price.
            # The pools go negative with the qty — the uniform
            # "average = pool ÷ qty" identity keeps working.
            if q > 0:
                pos["qty"] -= q
                pos["cost_native"] -= q * sell_unit
                if rate is not None:
                    pos["cost_cad"] -= q * sell_unit * rate
                else:
                    pos["rated"] = False
                    pos["reason"] = unrated_reason(tx)
            rows.append(row)

        # Going flat wipes the ancestry: a fresh position is judged fresh.
        if abs(pos["qty"]) <= _app_mod.FLAT_QTY_TOL:
            pos["qty"] = 0.0
            pos["cost_native"] = 0.0
            pos["cost_cad"] = 0.0
            pos["rated"] = True
            pos["reason"] = None

    # Names come from the process-lifetime name cache.
    sold_tickers = sorted({row["ticker"] for row in rows})
    names = {}
    if sold_tickers and include_names:

        def fetch_name(ticker):
            try:
                return ticker, _app_mod.get_name(ticker)
            except Exception:
                return ticker, None

        with ThreadPoolExecutor(
            max_workers=min(len(sold_tickers), 4)
        ) as pool:
            for ticker, name in pool.map(fetch_name, sold_tickers):
                names[ticker] = name

    for row in rows:
        row["name"] = names.get(row["ticker"])

    rows.reverse()  # replay was oldest-first; display newest-first

    return jsonify({
        "currency": "CAD",
        "names_included": include_names,
        "total_realized": (
            None if total_uncertain
            or any(row["degraded"] for row in rows)
            else fold_total
        ),
        "rows": rows,
    })


def register_routes(flask_app) -> None:
    flask_app.add_url_rule(
        "/api/portfolios", endpoint="portfolios_api",
        view_func=portfolios_api, methods=["GET", "POST"])
    flask_app.add_url_rule(
        "/api/portfolios/<int:portfolio_id>", endpoint="portfolio_api",
        view_func=portfolio_api, methods=["PATCH", "DELETE"])
    flask_app.add_url_rule(
        "/api/portfolios/<int:portfolio_id>/move", endpoint="move_portfolio_api",
        view_func=move_portfolio_api, methods=["PATCH"])
    flask_app.add_url_rule(
        "/api/portfolio/summary", endpoint="portfolio_summary",
        view_func=portfolio_summary, methods=["GET"])
    flask_app.add_url_rule(
        "/api/portfolio/realized", endpoint="portfolio_realized",
        view_func=portfolio_realized, methods=["GET"])
