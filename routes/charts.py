# ---------------------------------------------------------------------------
# PORTFOLIO VALUE CHART — the dashboard's line chart, computed from the
# transaction ledger + historical prices.
# ---------------------------------------------------------------------------

import math
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

from flask import g, jsonify, request

import db


def _time_weighted_return(values, flows):
    """Chain per-bar returns into a growth-of-$100 TWR index.

    THE two portfolio questions, one line apart:
      * VALUE line (money-weighted cost basis) — "all the money I ever put
        in vs. what it's worth now". A deposit grows it; a deposit after a
        good run DILUTES the cost-basis % it headlines.
      * THIS index (time-weighted) — "how well did the picks do?" Cash
        flows are removed so deposits can neither fake nor dilute a gain.

    The method is the fund industry's "daily valuation" chaining: each
    bar's return is measured against the PREVIOUS bar's value, then the
    bars multiply together (compounding), the way real money grows.

        r_i    = (V_i − F_i − V_{i−1}) / V_{i−1}     (flows at bar close)
        index  = 100 × Π(1 + r_i);  twrr_pct = chained − 1, as a %.

    `flows` is the net cash CONTRIBUTION absorbed at each bar (buys minus
    sells) — portfoliarr has no separate cash account, so transactions ARE
    the cash movements. The BASE bar's flow is DELIBERATELY ignored: it
    was already inside that base value (the route trims the axis to the
    first logged investment, so the first buy is normally bar 0, and its
    flow is part of V_0 — removing it again would double-report the first
    bar's return). The base bar is bar 0, or the first bar with a positive
    value when leading bars are $0 (see below).

    Honest degradation — never a confident-looking fake:
      * Fewer than two bars → (None, None): nothing to compare.
      * Leading bars priced at $0 are SKIPPED. The first held ticker can
        print no bar on the chart's first date (a cross-market holiday:
        the date came from the other market), so V_0 is 0 with no base to
        measure against. The chain starts at the first bar with a positive
        value; that bar's own flow is part of its base, exactly like bar 0,
        and any flow recorded before it is likewise ignored (it belongs to
        a base that never entered the series). Those skipped bars stay in
        the returned list as `None`, so the index aligns 1:1 with the
        labels/values arrays the chart draws.
      * A bar whose BASE (the previous value) is ≤ 0 ends the chain:
        that is the ledger's oversell fold gone net-short, a fully
        withdrawn portfolio, or nothing priced. The index is TRUNCATED to
        the bars that had a real, positive base — performance is reported
        while the portfolio was worth measuring.
      * A bar whose value-minus-flow is ≤ 0 (the position turned short
        THAT bar) also ends it — 1 + r would flip the index's sign and
        report a gain as a loss.
      * If not one pair survives → (None, None), never a 0/0 NaN.
    """
    if len(values) < 2:
        return None, None
    # Skip leading $0 bars: the first positive value is the base.
    start = next((i for i, value in enumerate(values) if value > 0), None)
    if start is None or start == len(values) - 1:
        return None, None
    chained = [100.0]
    for i in range(start + 1, len(values)):
        prev = values[i - 1]
        post_flow_value = values[i] - flows[i]
        if prev <= 0 or post_flow_value <= 0:
            break
        r = (post_flow_value - prev) / prev
        chained.append(chained[-1] * (1 + r))
    # The length guard runs BEFORE padding: a shifted base whose next bar
    # breaks the chain has nothing to report and stays (None, None), not
    # a fake [None, ..., 100.0] / 0.0%.
    if len(chained) < 2:
        return None, None
    return (
        [None] * start + chained,
        (chained[-1] / 100.0 - 1.0) * 100.0,
    )


def _parse_compare_symbols(raw):
    """Normalize an ordered, comma-separated comparison list."""
    symbols = []
    for part in raw.split(","):
        symbol = part.strip().upper()
        if symbol and symbol not in symbols:
            symbols.append(symbol)
    if len(symbols) > 3:
        raise ValueError("at most 3 benchmark symbols")
    return symbols


def _usable_fx_rate(rate):
    """True when a live USD→CAD rate can honestly convert a USD close.

    None (the lookup failed) is unusable, and so is a non-finite or
    non-positive number — the same "no honest CAD number" rule the walk
    applies when it skips an unconvertible holding.
    """
    return rate is not None and math.isfinite(rate) and rate > 0


def _rebase_series(labels, closes):
    """Forward-fill closes onto labels and rebase the first close to 100."""
    values = []
    base = None
    last = None
    for label in labels:
        close = closes.get(label)
        if close is not None and math.isfinite(close) and close > 0:
            last = close
        if last is None:
            values.append(None)
            continue
        if base is None:
            base = last
        values.append(100.0 * last / base)
    return values


def portfolio_history():
    """Return the portfolio's value over time as
    {labels, values, costs, index_values, twrr_pct}.

    Query param `period` is a PERIOD_MAP key ("5D", "1M"...); defaults
    to "5D" (the chart's default view, matching the 5D button's `active`
    class in index.html). Anything else gets a 400.

    The first three keys: labels/values (the CAD value line) and costs
    (the netted cost basis) — see the section comment in this module.
    The last two power the TWR "Performance" chart view:
      index_values — a growth-of-$100 index aligned 1:1 with labels,
        chained from per-bar returns with cash flows removed (see
        _time_weighted_return). Leading bars before the first positive
        base are `None` (never counted as $0 growth); the chain may be
        TRUNCATED at the END when a base turns non-positive, so the list
        can be SHORTER than labels. null when nothing is computable.
      twrr_pct     — the time-weighted % over the SAME span the index
        covers (= index end as a %). null when the index is null.

    Availability: a 200 reply can still be an INCOMPLETE chart. When a
    held position cannot be priced at a retained point (missing history,
    no CAD conversion), the payload also carries `valuation_status`:
      "partial"     — at least one relevant position still priced
      "unavailable" — no relevant position priced anywhere in the window
    The key is ABSENT for a complete chart and for a genuinely empty one
    (empty ledger, future-only ledger). A degraded reply WITH a label axis
    also lists the tickers that could not be priced as `unpriced_symbols`
    (sorted), so the UI can name the holding instead of saying "some
    holdings"; the empty-axis unavailable reply omits the list. Degraded
    replies are sent with Cache-Control: no-store so a transient gap is
    never cached.

    Algorithm: walk every trading day in the range forward, keeping a
    running "net quantity held" per ticker (buys add, sells subtract),
    and at each day multiply that quantity by the ticker's close price
    that day. Sum across tickers = portfolio value that day. The daily
    axis STARTS at the earliest logged transaction: Yahoo's "max" period
    reaches back to each ticker's IPO (an index to 1973...), and the flat
    zero before your first buy is pre-history — not your portfolio — so
    those labels are dropped. Before a ticker's first buy its quantity
    is 0, so it contributes nothing until you own it. A day where a held
    ticker printed no bar (a holiday on its market, Yahoo's unfinalized
    current-day bar) prices the position at its last KNOWN close —
    carried forward, never at zero, because a holding doesn't evaporate
    between closes.
    """
    import app as _app_mod

    # Validate the timeframe key BEFORE doing any work. get_history()
    # indexes PERIOD_MAP directly, so a bad key would KeyError mid-loop;
    # catching it here (and returning the valid options) is friendlier.
    period = request.args.get("period", "5D").upper()
    if period not in _app_mod.PERIOD_MAP:
        options = ", ".join(sorted(_app_mod.PERIOD_MAP))
        return jsonify({"error": f"period must be one of: {options}"}), 400

    try:
        benchmark_symbols = _parse_compare_symbols(
            request.args.get("benchmark", "")
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    def empty_history_response(benchmark_errors=None, valuation_status=None):
        """Return the empty portfolio shape plus requested comparisons.

        Comparisons cannot create a portfolio axis. A successfully fetched
        benchmark therefore gets an empty values list; a known failure keeps
        its error and null values so the frontend can explain the difference.

        `valuation_status` is passed ONLY when the empty chart is not
        trustworthy (no market axis even though a transaction exists), so
        a genuine empty ledger keeps exactly its old shape and headers.
        """
        errors = benchmark_errors or {}
        payload = {"labels": [], "values": [], "costs": [],
                   "index_values": None, "twrr_pct": None}
        if valuation_status:
            payload["valuation_status"] = valuation_status
        if benchmark_symbols:
            payload["benchmarks"] = [
                {
                    "symbol": symbol,
                    "values": None if symbol in errors else [],
                    "error": errors.get(symbol),
                }
                for symbol in benchmark_symbols
            ]
        response = jsonify(payload)
        if valuation_status:
            response.headers["Cache-Control"] = "no-store"
        return response

    def load_benchmark_histories(held_histories):
        """Fetch comparisons separately from the portfolio's held histories."""
        benchmark_histories = {}
        benchmark_errors = {}
        missing_benchmarks = [
            symbol for symbol in benchmark_symbols
            if symbol not in held_histories
        ]

        def fetch_benchmark_history(symbol):
            try:
                return symbol, _app_mod.get_history(symbol, period), None
            except Exception as exc:
                return symbol, None, type(exc).__name__

        failures = []
        if missing_benchmarks:
            with ThreadPoolExecutor(
                max_workers=min(len(missing_benchmarks), 8)
            ) as pool:
                _futures = [_app_mod._submit(pool, fetch_benchmark_history, s)
                            for s in missing_benchmarks]
                for _fut in _futures:
                    symbol, history, error_type = _fut.result()
                    if not history:
                        benchmark_errors[symbol] = (
                            f"no history available for {symbol}"
                        )
                        failures.append((symbol,
                                         error_type or "EmptyHistory"))
                    else:
                        benchmark_histories[symbol] = history

        _app_mod._log_aggregate_degradation(
            "market_history_degraded", "comparison_history",
            len(missing_benchmarks),
            len(benchmark_histories), failures, period=period,
        )

        for symbol in benchmark_symbols:
            if symbol in held_histories:
                if held_histories[symbol]:
                    benchmark_histories[symbol] = held_histories[symbol]
                else:
                    benchmark_errors[symbol] = (
                        f"no history available for {symbol}"
                    )
        return benchmark_histories, benchmark_errors

    # The ledger's default sort is newest-first; we need the opposite to
    # walk history forward, so sort ascending here.
    transactions = sorted(
        db.get_transactions(g.portfolio_id),
        key=lambda tx: (tx["transaction_date"], tx["id"]),
    )

    # Empty-chart triage needs "has anything happened yet?" against the
    # wall clock, not against the fetched axis: a provider gap is only
    # untrustworthy when a real transaction is on/before today.
    today_iso = date.today().isoformat()

    # An empty ledger is a normal state, not an error — the frontend
    # shows "No transactions yet" and leaves the chart blank.
    if not transactions:
        _, benchmark_errors = load_benchmark_histories({})
        return empty_history_response(benchmark_errors)

    # Fetch each ticker's price history once — but IN PARALLEL. The
    # serial version paid "sum of every Yahoo call" before the chart
    # could draw (six tickers ≈ six seconds); a thread pool pays only
    # the SLOWEST single call, because fetching is network WAIT, not CPU
    # work — while a thread sits blocked on Yahoo's response it holds no
    # CPU, so eight threads overlap eight waits almost for free.
    #
    # UNIQUE symbols first (a dict-as-set would work, but a list keeps
    # the ledgers' first-appearance order): the old loop's `if symbol in
    # histories: continue` dedupe moves here, so two AAPL transactions
    # still cost ONE fetch.
    unique_symbols = []
    seen = set()
    for tx in transactions:
        if tx["ticker"] not in seen:
            seen.add(tx["ticker"])
            unique_symbols.append(tx["ticker"])

    def fetch_history(symbol):
        """One worker's job: fetch one ticker, or report it dead.

        Per-ticker resilience, the same rule as the market overview: a
        dead/delisted ticker is skipped, its contribution is 0 for the
        whole period — never a 503 for the whole chart. The try/except
        lives INSIDE the worker (not around the pool) so one ticker's
        failure degrades only that ticker; returning a (symbol, {})
        pair instead of raising keeps the pool.map walk below uniform.
        Logging from a worker thread is safe — the logging module is
        thread-safe by design, and app.logger needs no request context.
        """
        try:
            return symbol, _app_mod.get_history(symbol, period), None
        except Exception as exc:
            # TIER 1: without a record, a dead ticker is indistinguishable
            # from "the user never traded it" — both contribute 0 and
            # flatten the line. The log separates the two.
            return symbol, {}, type(exc).__name__

    currency_by_symbol = {}
    for tx in transactions:
        currency_by_symbol.setdefault(tx["ticker"], tx["currency"])
    _fx_needed_hist = any(c == "USD" for c in currency_by_symbol.values())
    histories = {}
    history_failures = []
    live_rate = None
    _fx_error_hist = None
    _fx_prefetched_hist = False
    _hist_workers = min(8, len(unique_symbols) + (1 if _fx_needed_hist else 0))
    with ThreadPoolExecutor(max_workers=max(1, _hist_workers)) as pool:
        _fx_fut_hist = (
            _app_mod._submit(pool, _app_mod._fetch_live_fx)
            if _fx_needed_hist else None
        )
        if _fx_needed_hist:
            _fx_prefetched_hist = True
        _futures = [
            _app_mod._submit(pool, fetch_history, s) for s in unique_symbols
        ]
        for _fut in _futures:
            symbol, history, error_type = _fut.result()
            histories[symbol] = history
            if error_type is not None:
                history_failures.append((symbol, error_type))
        if _fx_fut_hist is not None:
            live_rate, _fx_error_hist = _fx_fut_hist.result()
    if _fx_prefetched_hist:
        _app_mod._log_fx_degraded(
            "portfolio_history", g.request_id, _fx_error_hist
        )

    _app_mod._log_aggregate_degradation(
        "market_history_degraded", "portfolio_history", len(unique_symbols),
        len(unique_symbols) - len(history_failures), history_failures,
        period=period,
    )

    # Keep comparisons separate from the portfolio histories. Adding a
    # benchmark must not add labels and therefore change the portfolio line.
    benchmark_histories, benchmark_errors = load_benchmark_histories(histories)

    # DISPLAY CURRENCY — the chart is ALWAYS CAD (the dashboard's ledger
    # toggle never touches it: this line IS the portfolio total). Each
    # ticker's currency comes from the LEDGER FACTS (stored at insert
    # time) — no quotes needed here, this route deliberately prices from
    # historical closes alone.
    # live_rate was prefetched alongside histories above (USD rows only);
    # a failed prefetched call is never retried.
    usd_tickers = sorted(
        symbol for symbol, currency in currency_by_symbol.items()
        if currency == "USD"
    )

    # The x-axis = the union of every ticker's trading days, ascending.
    # Build a set first (O(1) membership), then sort once.
    all_labels = set()
    for history in histories.values():
        all_labels.update(history)
    labels = sorted(all_labels)
    if not labels:
        # No market axis at all: every history fetch failed or returned
        # empty. If a transaction has already happened, we cannot judge
        # the window — say so. A future-only ledger is genuinely empty.
        has_recent_tx = any(
            tx["transaction_date"] <= today_iso for tx in transactions
        )
        return empty_history_response(
            benchmark_errors,
            "unavailable" if has_recent_tx else None,
        )

    # Every label now carries a DATE: intraday series (1D's 5-minute, 5D's
    # 30-minute bars) use "YYYY-MM-DD HH:MM", daily/weekly/monthly use
    # "YYYY-MM-DD" (see get_history). So "which label applies which
    # transaction" is ONE rule for every period: a transaction applies at
    # the FIRST bar whose date is on-or-before... i.e. at its own day's
    # bar. A date-only ledger can't know the minute of a trade, so a
    # same-day trade prices into that day's first intraday bar, and a
    # weekend/holiday trade lands on the next trading bar (the pointer
    # below). Lexicographic compare IS date compare, because a date string
    # is a prefix of a datetime string ("2026-09-03" <= "2026-09-03 09:30").
    # The old code treated 1D specially — it applied every transaction
    # "on-or-before today" at the fetched session's first bar. That broke
    # whenever the fetched session was NOT today (pre-open, weekends,
    # holidays: Yahoo returns the previous session), stamping today's and
    # the weekend's trades onto a day they did not happen. The dated
    # labels removed the need for that branch entirely.

    # START THE AXIS AT THE FIRST LOGGED INVESTMENT — not at the far edge
    # of the fetch. Yahoo's "max" period reaches back to each ticker's IPO
    # (an index bar to 1973...), and before the first buy the portfolio is
    # genuinely worth 0 — plotting that pre-history stretched the MAX
    # chart into decades of flat nothing before the real story begins.
    # Every label is date-bearing and the transaction list is sorted
    # ascending (its first element carries the earliest date), so the
    # lexicographic keep is a date keep. A first transaction dated in the
    # FUTURE drops every bar and yields the empty "200" shape (nothing has
    # happened yet), the same as the empty ledger above.
    first_tx_date = transactions[0]["transaction_date"]
    labels = [label for label in labels if label >= first_tx_date]
    if not labels:
        # Healthy bars exist but every one predates the first investment.
        # That is genuinely empty UNLESS a MISSING history belongs to a
        # ticker with a transaction on/before today: then we cannot tell
        # whether the missing bars would have covered the window.
        missing_has_recent_tx = any(
            tx["transaction_date"] <= today_iso
            and not histories.get(tx["ticker"])
            for tx in transactions
        )
        return empty_history_response(
            benchmark_errors,
            "unavailable" if missing_has_recent_tx else None,
        )

    # A held ticker's first bar can be LATER than the axis start when its
    # market was closed on an earlier label's date (a cross-market holiday:
    # the date came from another exchange), or when an intraday series
    # simply begins after the first bar another ticker printed that day.
    # Forward-fill has no earlier close to carry at the window's leading
    # edge, so pricing that label would value the position at 0 and
    # understate the whole portfolio — the visible leading drop. Record
    # each ticker's first BAR inside the trimmed window; the walk below
    # skips leading labels until every held ticker with in-window data has
    # reached it. The full label (not just its date) matters for intraday
    # series: a 10:30 first bar must not be compared as "same day" and
    # silently kept unpriced at 09:30.
    first_bar_label = {}
    first_bar_date = {}
    for symbol, history in histories.items():
        in_range = [label for label in history if label >= first_tx_date]
        if in_range:
            first_bar_label[symbol] = min(in_range)
            first_bar_date[symbol] = first_bar_label[symbol][:10]
    # Each ticker's first logged DATE. A position bought BEFORE the label
    # was already carried into it, so it must have an earlier close to
    # forward-fill; a position bought ON the label enters at its first bar
    # (its flow is deferred), so it only blocks when nothing prices yet.
    first_tx_by_symbol = {}
    for tx in transactions:       # already sorted ascending
        first_tx_by_symbol.setdefault(tx["ticker"], tx["transaction_date"])

    def same_day_deferral(symbol, label):
        """True when an unpriced position is only DEFERRED, not degraded.

        A position first bought ON this label's date may price at a later
        bar on that SAME date (the intraday case). That is the walk's
        intentional new-position deferral, so the availability check must
        not flag it — provided the later same-date bar exists and its
        currency can be converted.
        """
        if first_tx_by_symbol.get(symbol, "")[:10] != label[:10]:
            return False
        currency = currency_by_symbol.get(symbol)
        if currency == "USD":
            if not _usable_fx_rate(live_rate):
                return False
        elif currency != "CAD":
            return False
        return any(
            bar > label and bar[:10] == label[:10]
            and close is not None and math.isfinite(close)
            for bar, close in histories.get(symbol, {}).items()
        )

    # Applying transactions is date-driven, and a transaction's date may
    # NOT be a trading-day label (it was a weekend/holiday — e.g. the
    # user logs a "Saturday" buy). So we use a POINTER into the
    # sorted-by-date transaction list: at each label we apply every
    # transaction whose date is on-or-before it that we haven't applied
    # yet. A Saturday buy therefore lands on the NEXT trading day's bar,
    # which is the honest approximation available to us.
    #
    # Walk each label forward, maintaining quantity per ticker. This is
    # the heart of the chart: buying shares must push the line up from
    # that point on; selling must pull it down. We only add/sell, never
    # average cost — the history chart uses net cash paid, not open basis.
    #
    # Alongside quantity we fold a COST accumulator — the chart's hover
    # shows what was PAID at each point (netted cost basis), not just
    # what it's worth. The rule mirrors /api/portfolio/summary (app.py):
    # a buy adds what was paid, a sell subtracts what was recouped, and
    # the per-transaction rate is the one true divergence from the value
    # side by design:
    #   VALUE side  → the FLAT LIVE rate (a potential sell today).
    #   COST side   → each transaction's STORED fx_rate (a frozen fact,
    #                 captured at its own date; USD rows with a NULL rate
    #                 — pre-feature rows — fall back to the live rate, 0
    #                 when even that is unavailable, never a fake 1:1).
    #   Dead/delisted tickers: their VALUE freezes at the last close or
    #   contributes 0 (above), but their COST stays a ledger fact — money
    #   genuinely paid is real regardless of pricing. The gap the tooltip
    #   shows is therefore the honest, blended gain-to-date.
    # The cost side includes trade fees; the price-only TWR flow below
    # stays gross. With no cash account, TWR cannot model fee drag.
    # The cost side needs no network — it is all stored facts, so it
    # rides this existing walk for free.
    def tx_cad_cost(tx):
        """This transaction's CAD cost contribution (negative for a sell
        = money recouped). CAD rows carry rate 1.0; unsupported
        currencies contribute 0, the same exclusion the value side
        applies, so the line never mints a currency that doesn't exist."""
        if tx["currency"] == "CAD":
            rate = 1.0
        elif tx["currency"] == "USD":
            rate = tx["fx_rate"] if tx["fx_rate"] is not None else live_rate
            if not _usable_fx_rate(rate):
                return 0.0   # unconvertible — contributes 0 (see above)
        else:
            return 0.0       # unsupported currency — contributes 0
        sign = 1 if tx["transaction_type"] == "BUY" else -1
        # Fees change the money paid or recovered, but not the shares or
        # the price-only performance flow below.
        return (sign * tx["price"] * tx["qty"] + (tx["fee"] or 0)) * rate

    # THE TWR FLOW — the walk's third accumulator. The cost side answers
    # "what did I pay"; the flow side removes the CASH that moved in/out,
    # turning the value line into a PERFORMANCE line (see
    # _time_weighted_return). A BUY injects (positive flow), a SELL
    # withdraws (negative) — there is no separate cash account, so
    # transactions ARE the cash movements.
    #
    # THE MIRROR RULE: a transaction's flow is removed ONLY at a bar where
    # its symbol's value is actually measured. A dead ticker (get_history
    # raised → empty dict) contributes 0 to values, so removing its buy
    # would "return" money that never arrived — that would fake a LOSS.
    # Same for a USD row with no live rate, or an unsupported currency.
    #
    # The mirror is PER-BAR, not per-symbol (roadmap #14). A ticker's
    # first bar inside the window can land AFTER its transaction's
    # absorption label (a Yahoo data gap, or a MAX window whose history
    # starts later than a logged buy). On those gap bars the ticker still
    # contributes 0: removing its flow anyway would fake a one-bar loss
    # (and, when the flow is large, truncate the whole index). So each
    # symbol's flows wait in `pending_flows` and flush at the FIRST label
    # where that symbol has a measured price — the exact bar its value
    # enters the series. A symbol that never prices in the window keeps
    # its flows pending forever, so they are never removed (no value, no
    # flow). The set below gates CURRENCY only; the pending/flush walk
    # gates timing.
    flow_eligible_symbols = {
        symbol for symbol, currency in currency_by_symbol.items()
        if currency == "CAD"
        or (currency == "USD" and _usable_fx_rate(live_rate))
    }

    def tx_flow(tx):
        """This transaction's cash contribution to TWR (BUY positive,
        SELL negative), in the series' OWN units — the flat live rate
        for USD, 1.0 for CAD. DELIBERATELY not the stored fx_rate: a
        flow must be measured in the same units as the value it's
        removed from, or a USD buy would leave a phantom FX gain on its
        own bar. (The COST side above keeps the stored rate — that's a
        frozen fact about the past; this is a removal amount in today's
        units, and the two must match or the books don't close.)"""
        if tx["ticker"] not in flow_eligible_symbols:
            return 0.0   # mirror rule — no value in the series, no flow
        if tx["currency"] == "USD":
            # The flowable gate already proves live_rate exists for a
            # USD-CLASSIFIED ticker — but a first-seen-CAD symbol can
            # still carry a stray USD row (classification is per first
            # tx, app-created data never mixes). Degrade to 0 like the
            # cost side above rather than multiply by None.
            rate = live_rate
            if not _usable_fx_rate(rate):
                return 0.0   # unconvertible — contributes no flow
        else:
            rate = 1.0
        sign = 1 if tx["transaction_type"] == "BUY" else -1
        return sign * tx["price"] * tx["qty"] * rate

    net_qty = {}
    net_cost = {}  # symbol → netted CAD cost, folded with net_qty below
    last_closes = {}  # symbol → its most recent known close (forward-fill)
    values = []
    costs = []
    flows_by_label = {}  # label → net CAD cash contribution absorbed there
    pending_flows = {}   # symbol → flows absorbed BEFORE it first prices
    tx_index = 0        # next un-applied transaction (advances through
                        # the date-sorted list)
    series_labels = []  # labels actually plotted (leading partials dropped)
    started = False     # has the first fully-priced bar been found?
    any_position_priced = False   # any relevant position priced at a kept bar?
    valuation_degraded = False    # any relevant position stayed unpriced?
    valuation_unpriced = set()    # the tickers that caused the degradation
    for label_index, label in enumerate(labels):
        # Choose which transactions this label should absorb, then apply
        # them BEFORE pricing (a trade dated this bar's day prices at this
        # bar). The list is sorted by date and every label carries a date,
        # so the pointer applies each transaction at the first bar whose
        # date is on-or-before it and never looks back: a Saturday buy
        # lands on the next trading bar, a future-dated trade is never
        # reached, and same-day trades apply at that day's first intraday
        # bar. Order within a day does not matter (quantities and costs are
        # netted before any bar is priced).
        while tx_index < len(transactions) \
                and transactions[tx_index]["transaction_date"] <= label:
            tx = transactions[tx_index]
            tx_index += 1
            net_qty[tx["ticker"]] = net_qty.get(tx["ticker"], 0) + (
                tx["qty"] if tx["transaction_type"] == "BUY" else -tx["qty"]
            )
            net_cost[tx["ticker"]] = (
                net_cost.get(tx["ticker"], 0.0) + tx_cad_cost(tx)
            )
            pending_flows[tx["ticker"]] = (
                pending_flows.get(tx["ticker"], 0.0) + tx_flow(tx)
            )

        # Snap fractional residue to an exact flat. 0.1 + 0.2 − 0.3 is
        # 5.55e-17 shares, not a holding: left alone it would price as a
        # phantom position (a donut wedge, a bogus gain, a crushed TWR
        # base). Snap ONLY the quantity — net_cost keeps the realized
        # cost basis of the closed trade.
        for symbol in net_qty:
            if abs(net_qty[symbol]) <= _app_mod.FLAT_QTY_TOL:
                net_qty[symbol] = 0.0

        # Sum each ticker's held quantity × its close price at this label
        # (× the live rate for USD tickers — one CAD line). Non-USD/CAD
        # ledger currencies are treated like an unavailable rate: their
        # holdings contribute 0 rather than a wrong currency's number.
        total = 0.0
        label_priced = False
        label_unpriced = []   # relevant symbols this label could not price
        for symbol, held in net_qty.items():
            if held == 0:
                continue
            # FORWARD-FILL for days the ticker printed no bar: a holiday
            # on its market, or the unfinalized current-day bar (whose
            # NaN close get_history already drops). A position you still
            # hold is worth its last known close — pricing the gap at 0
            # painted a cliff at the chart's end (and dipped every
            # one-market holiday), implying the holding lost its whole
            # value when the truth is "no fresh price printed yet".
            # Labels walk forward, so last_closes always holds THIS
            # label's most recent known close. A ticker with NO bar at
            # all (dead/delisted — get_history raised) has nothing to
            # carry and contributes 0 as before; one that delists
            # mid-period freezes at its last price — the ledger stays
            # the truth for what is held.
            close = histories[symbol].get(label)
            if close is not None:
                last_closes[symbol] = close
            else:
                close = last_closes.get(symbol)
                if close is None:
                    label_unpriced.append(symbol)
                    continue   # never traded in range → contributes 0
            # A real, finite close (fresh or carried) plus a supported
            # currency is a PRICED input. Anything else is recorded as
            # unpriced AND contributes nothing to the total, so a
            # non-finite or unconvertible value can never reach `values`.
            close_priced = math.isfinite(close)
            currency = currency_by_symbol.get(symbol)
            if currency == "USD":
                # An unusable live rate (None, non-finite, or <= 0) cannot
                # honestly convert a USD close. Leave the holding unpriced
                # and contribute 0 — never multiply by 0/NaN/Inf and add
                # that as if it were a CAD value.
                if not _usable_fx_rate(live_rate):
                    label_unpriced.append(symbol)
                    continue
                close *= live_rate
            elif currency != "CAD":
                label_unpriced.append(symbol)
                continue       # unsupported currency — contributes 0
            if not close_priced:
                label_unpriced.append(symbol)
                continue
            label_priced = True
            total += held * close

        # Never START the line on a partial total. A position carried into
        # the window has no earlier close to forward-fill, so if its first
        # bar is on a later label (its market was closed, or its intraday
        # series simply starts later that day), this label cannot price it.
        # Skip leading labels until every carried-in ticker with in-window
        # data has started trading. A ticker bought ON this label is a new
        # position (its flow waits for its first price), so it blocks only
        # while nothing else prices — that keeps a new same-day buy from
        # hiding the morning line. The comparison uses the FULL label, not
        # just its date, so a 10:30 intraday first bar also trims the
        # earlier same-day bars instead of keeping them unpriced; a ticker
        # with no bars at all (dead/delisted) still contributes 0 and never
        # blocks the start.
        #
        # BOUND the wait twice, so a DATA gap can never be mistaken for a
        # market holiday:
        #   * only wait while the missing bar is within LEADING_TRIM_GRACE_DAYS
        #     — a CAD/USD holiday cannot hide a price for longer than a long
        #     weekend, so a ticker whose history starts weeks later (a
        #     stale/renamed symbol, a thin-data provider gap) must fall
        #     back to the old "contributes 0" behavior instead of trimming
        #     the whole chart away.
        #   * keep at least two plotted points — a one-point daily series
        #     reads as a blank chart and makes TWR null.
        if not started:
            label_date = label[:10]
            grace_end = (
                date.fromisoformat(label_date)
                + timedelta(days=_app_mod.LEADING_TRIM_GRACE_DAYS)
            ).isoformat()
            labels_after = len(labels) - 1 - label_index
            priced_anything = any(
                held != 0 and symbol in last_closes
                for symbol, held in net_qty.items()
            )
            if labels_after >= 2 and any(
                held != 0
                and symbol not in last_closes
                and label < first_bar_label.get(symbol, "")
                and first_bar_date.get(symbol, "") <= grace_end
                and (
                    not priced_anything
                    or first_tx_by_symbol.get(symbol, "") < label_date
                )
                for symbol, held in net_qty.items()
            ):
                # This label is discarded, so nothing here can be priced or
                # flushed. Forget a flat symbol's stale close and trapped
                # flows now: a round-trip or close on a trimmed bar must
                # not leak into a later reopen (neither a months-old close
                # to price against nor a net flow dumped onto a future
                # bar).
                for symbol in net_qty:
                    if net_qty.get(symbol, 0.0) == 0.0:
                        last_closes.pop(symbol, None)
                        pending_flows.pop(symbol, None)
                continue
            started = True

        # This label is KEPT, so its pricing inputs now count toward the
        # response's availability. Discarded leading labels (above) never
        # reach here — their gaps are the existing leading trim, not a
        # degraded valuation. A same-day new position whose later bar on
        # that date resolves is deferred, not degraded.
        if label_priced:
            any_position_priced = True
        for symbol in label_unpriced:
            if not same_day_deferral(symbol, label):
                valuation_degraded = True
                # Keep every culprit, not just the first: the notice names
                # them so the user knows which holding to fix.
                valuation_unpriced.add(symbol)
        series_labels.append(label)
        values.append(total)

        # Netted cost basis at this LABEL = the sum of every ticker's
        # fold so far. Flat between transactions, steps at each buy/sell
        # — a buy pushes it up, a sell pulls it down. A short's cost can
        # go negative (recouped more than paid); that's honest, matching
        # the summary strip's own negative-cost-basis semantics.
        costs.append(sum(net_cost.values()))

        # Flush every held symbol's pending flows at the first label where
        # that symbol has a measured price (a bar now, or a carried-forward
        # last close). `last_closes` is the same "this symbol's value is
        # real at this label" marker the value walk used just above, so a
        # flow is removed on exactly the bar its value enters — no earlier.
        # A symbol that never prices here stays in `pending_flows` forever,
        # so its flows are never removed (the mirror rule, now per-bar).
        for symbol in [s for s in pending_flows if s in last_closes]:
            flow = pending_flows.pop(symbol)
            if flow:
                flows_by_label[label] = (
                    flows_by_label.get(label, 0.0) + flow
                )

        # A snapped-flat symbol has no value at this label. Forget its
        # carried-forward close so a later reopen cannot price against a
        # stale one, and drop any flows still pending for a symbol that
        # never priced at all (a round-trip on an unpriced ticker). The
        # flush above already ran for every symbol that had a close, so
        # popping both is safe and simple.
        for symbol in net_qty:
            if net_qty.get(symbol, 0.0) == 0.0:
                last_closes.pop(symbol, None)
                pending_flows.pop(symbol, None)

    # The plotted series may start later than the fetched axis (see the
    # leading-edge guard above). Values, costs, flows and every consumer
    # below (TWR, comparisons) must share that same trimmed label list.
    labels = series_labels

    # Time-weighted return: chain the value line with each bar's cash
    # flow removed. Label-keyed flows are aligned to the label order,
    # then the pure helper does the chaining — bar 0's flow is the
    # BASE and is ignored by design. index_values may be SHORTER than
    # labels (truncation) or null (nothing computable) — honest states,
    # never a 0/0 NaN.
    flows = [flows_by_label.get(label, 0.0) for label in labels]
    index_values, twrr_pct = _time_weighted_return(values, flows)

    # The TWR index starts at the first bar with a positive base and pads
    # earlier bars with None. Benchmarks must share that axis: None before
    # twr_start, rebased to 100 exactly at twr_start (a carried-forward
    # close anchors a benchmark whose market was closed that day). When
    # the index is null there is no TWR start, so the benchmark keeps the
    # full-label rebase (twr_start = 0).
    twr_start = 0
    if index_values is not None:
        twr_start = next(
            (i for i, value in enumerate(index_values) if value is not None),
            0,
        )

    def benchmark_values(symbol):
        """Rebase one comparison onto the TWR index's own starting bar."""
        closes = benchmark_histories.get(symbol, {})
        if twr_start == 0:
            return _rebase_series(labels, closes)
        series = _rebase_series(labels, closes)
        anchor = next(
            (value for value in reversed(series[:twr_start + 1])
             if value is not None),
            None,
        )
        if anchor is not None:
            return [None] * twr_start + [
                100.0 * value / anchor if value is not None else None
                for value in series[twr_start:]
            ]
        # No close on or before twr_start: start the benchmark at 100 on
        # its first available bar after twr_start.
        return [None] * twr_start + _rebase_series(
            labels[twr_start:], closes
        )

    payload = {
        "labels": labels, "values": values, "costs": costs,
        "index_values": index_values, "twrr_pct": twrr_pct,
    }
    # Only a degraded chart gets the additive keys: absent means complete.
    valuation_status = None
    if valuation_degraded:
        valuation_status = "partial" if any_position_priced else "unavailable"
        payload["valuation_status"] = valuation_status
        if valuation_unpriced:
            payload["unpriced_symbols"] = sorted(valuation_unpriced)
    if benchmark_symbols:
        payload["benchmarks"] = [
            {
                "symbol": symbol,
                "values": (
                    None if symbol in benchmark_errors
                    else benchmark_values(symbol)
                ),
                "error": benchmark_errors.get(symbol),
            }
            for symbol in benchmark_symbols
        ]
    response = jsonify(payload)
    if valuation_status:
        response.headers["Cache-Control"] = "no-store"
    return response


def register_routes(flask_app) -> None:
    flask_app.add_url_rule(
        "/api/portfolio/history",
        endpoint="portfolio_history",
        view_func=portfolio_history,
        methods=["GET"],
    )
