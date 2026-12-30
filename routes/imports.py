# ---------------------------------------------------------------------------
# TRANSACTION IMPORTER — bulk-load a pasted batch of transactions.
#
# Two source formats, chosen by the request's "format" value:
#   tsv (default): tab-separated rows, four columns each —
#       CM<TAB>16 Mar 2026<TAB>132.55<TAB>1.296383
#   ws: Wealthsimple-style sentences, one per line —
#       CAGE - CIBC Asset Management Inc. - Avantis CIBC All-equity Asset
#       Allocation ETF: Bought 0.9167 shares at $23.17 per share
#       (executed at 2026-10-05)
# No side column (every imported row is a BUY) and no currency (derived
# from yfinance, exactly as POST /api/transactions does for hand-logged
# rows). WS rows resolve their bare ticker to ONE Yahoo listing by matching
# the fund description; no match or an ambiguous match is an error.
#
# Two routes, one parse function:
#   preview — parse + resolve/quote-check, return the report, write NOTHING.
#             The user sees exactly what commit would store before agreeing.
#   commit  — re-parse the SAME text (the server trusts nothing the client
#             could have edited between the two calls), then write.
# Best-effort per row, matching this codebase's resilience philosophy
# (market overview, portfolio history): 50 rows shouldn't die because row 17
# has a typo — valid rows import, broken rows come back with reasons.
# ---------------------------------------------------------------------------

import math
import re
from datetime import date, datetime

from flask import g, jsonify, request

import db

IMPORT_FORMATS = ("tsv", "ws")
_WS_TAIL_RE = re.compile(
    r"^(?P<action>\S+) (?P<qty>\S+) shares at "
    r"\$(?P<price>\S+) per share \(executed at (?P<date>[^)]+)\)$"
)
_WS_NUMBER_RE = re.compile(r"^(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$")
_WS_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_WS_FORMAT_ERROR = (
    "expected WS format: TICKER - ISSUER - FUND NAME: Bought QTY shares "
    "at $PRICE per share (executed at YYYY-MM-DD)"
)
_WS_NON_TRADE_RE = re.compile(
    r"^(?:Money transfer (?:into|out of) the account|Deposit|Withdrawal)"
    r"(?: \(executed at \d{4}-\d{2}-\d{2}\))?$",
    re.IGNORECASE,
)


def _new_import_row(line_no, line):
    return {
        "line": line_no,
        "raw": line,
        "ticker": None,
        "transaction_date": None,
        "price": None,
        "qty": None,
        "transaction_type": None,
        "error": None,
    }


def _parse_tsv_import_rows(text):
    """Parse the original four-column tab-separated format."""
    rows = []
    # splitlines() handles both Unix (\n) and Windows (\r\n) endings, and
    # a trailing newline simply produces no extra element. Blank lines are
    # paste noise — skipped, but they still COUNT for line numbering, so
    # the report's line numbers match what the user sees in their editor.
    for line_no, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        # Every line gets a row dict up front — even one that fails at the
        # first check must appear in the report (with its reason).
        row = _new_import_row(line_no, line)
        rows.append(row)

        fields = line.split("\t")
        if len(fields) != 4:
            row["error"] = (
                f"expected 4 tab-separated columns, got {len(fields)}"
            )
            continue

        # .strip() per field: padded columns ("CM ␣␣\t16 Mar 2026 ␣") are
        # paste cosmetics, not a different format.
        ticker, date_text, price_text, qty_text = (
            field.strip() for field in fields
        )

        # Ticker: same trim + uppercase normalization as log_transaction —
        # "cm" and "CM" must land as the same ledger identity.
        row["ticker"] = ticker.upper()
        if not ticker:
            row["error"] = "ticker is required"
            continue

        # Date: strptime both VALIDATES ("16 Mar 2026" — day, abbreviated
        # English month, year) and PARSES it. The .date() matters: strptime
        # returns a DATETIME, and its isoformat() would smuggle a
        # "T00:00:00" tail into the ledger's date column. (A non-padded
        # day like "1 May 2026" parses fine.)
        try:
            row["transaction_date"] = datetime.strptime(
                date_text, "%d %b %Y"
            ).date().isoformat()
        except ValueError:
            row["error"] = f"date must be like '16 Mar 2026', got '{date_text}'"
            continue

        # Numbers: float() accepts everything the format promises, and a
        # fractional qty like 1.296383 is exactly why the qty column is
        # REAL. Strings like "10" never reach here as strings — the paste
        # is text, so EVERY value arrives as a string and gets converted.
        try:
            row["price"] = float(price_text)
        except ValueError:
            row["error"] = f"price must be a number, got '{price_text}'"
            continue
        try:
            row["qty"] = float(qty_text)
        except ValueError:
            row["error"] = f"qty must be a number, got '{qty_text}'"
            continue

        if not math.isfinite(row["price"]):
            row["error"] = f"price must be finite, got '{price_text}'"
            continue
        if not math.isfinite(row["qty"]):
            row["error"] = f"qty must be finite, got '{qty_text}'"
            continue

        # Same > 0 rule as validate_tx_fields: however well "0" or "-3"
        # parses, it's nonsense in a ledger.
        if row["price"] <= 0:
            row["error"] = f"price must be greater than 0, got '{price_text}'"
            continue
        if row["qty"] <= 0:
            row["error"] = f"qty must be greater than 0, got '{qty_text}'"
            continue

        # The format has no side column: every imported row is a BUY.
        # (Rework trigger: the day the source includes sells, this fixed
        # assignment becomes a column read.)
        row["transaction_type"] = "BUY"

    return rows


def _parse_ws_number(value, field_name):
    if not _WS_NUMBER_RE.fullmatch(value):
        return None, f"{field_name} must be a positive number, got '{value}'"
    number = float(value.replace(",", ""))
    if not math.isfinite(number):
        return None, f"{field_name} must be finite, got '{value}'"
    if number <= 0:
        return None, f"{field_name} must be greater than 0, got '{value}'"
    return number, None


def _parse_ws_import_rows(text):
    """Parse Wealthsimple-style sentence rows; pure (no network)."""
    rows = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        row = _new_import_row(line_no, line)
        rows.append(row)

        # Cash-account activity can appear in the same pasted field. It is
        # not a security trade, so keep the line visible as skipped instead
        # of flagging it as a broken transaction.
        if _WS_NON_TRADE_RE.fullmatch(line):
            row["skipped"] = True
            row["skip_reason"] = "non-transaction line"
            continue

        # Split at the LAST ": " before matching the fixed sentence tail.
        # A greedy regex head followed by a free-form date is quadratic on
        # long malformed lines; rpartition is linear and still preserves
        # colons inside the issuer/fund name.
        head, sep, tail = line.rpartition(": ")
        match = _WS_TAIL_RE.fullmatch(tail) if sep else None
        if not match:
            row["error"] = _WS_FORMAT_ERROR
            continue

        parts = head.split(" - ", 2)
        if len(parts) != 3:
            row["error"] = _WS_FORMAT_ERROR
            continue
        ticker, issuer, fund_name = (part.strip() for part in parts)
        if not ticker or not issuer or not fund_name:
            row["error"] = _WS_FORMAT_ERROR
            continue

        row["ticker"] = ticker.upper()
        row["_ws_name_parts"] = (issuer, fund_name)

        action = match.group("action")
        if action == "Sold":
            row["error"] = "only Bought rows are supported, got 'Sold'"
            continue
        if action != "Bought":
            row["error"] = (
                f"action must be Bought, got '{action}'")
            continue

        qty_text = match.group("qty")
        price_text = match.group("price")
        row["qty"], qty_error = _parse_ws_number(qty_text, "qty")
        if qty_error:
            row["error"] = qty_error
            continue
        row["price"], price_error = _parse_ws_number(price_text, "price")
        if price_error:
            row["error"] = price_error
            continue

        date_text = match.group("date")
        if not _WS_DATE_RE.fullmatch(date_text):
            row["error"] = (
                f"date must be like '2026-10-05', got '{date_text}'")
            continue
        try:
            row["transaction_date"] = date.fromisoformat(date_text).isoformat()
        except ValueError:
            row["error"] = f"date must be a valid date, got '{date_text}'"
            continue

        row["transaction_type"] = "BUY"

    return rows


def parse_import_text(text, fmt="tsv"):
    """Parse a paste of transaction rows into report dicts.

    `fmt` is "tsv" (default, original format) or "ws" (Wealthsimple
    sentences). Unknown formats raise ValueError; routes validate first.
    Returns a list where every item describes ONE line of the paste:
      * a valid row: normalized fields with error=None
      * a broken row: error="<human-readable reason>" — partial fields stay
    Both shapes carry "line" and "raw". Broken rows are DATA, never
    exceptions: one bad line must not abort the batch. WS rows also carry
    private `_ws_name_parts` for the resolver; `_resolve_ws_rows` removes it
    before any response is serialized. Known account-activity lines in WS
    input (deposits/transfers) carry skipped=True and no error.
    """
    if fmt == "tsv":
        return _parse_tsv_import_rows(text)
    if fmt == "ws":
        return _parse_ws_import_rows(text)
    raise ValueError(f"unknown import format: {fmt!r}")


def _import_text_or_error():
    """Shared body check for both import routes.

    Returns (text, format, None) on success. Returns (None, None,
    (response, status)) when the body is missing/not JSON/not a dict, the
    text is not a nonblank string, or the format is not exactly "tsv" or
    "ws". Missing format defaults to "tsv" for old clients.
    """
    body = request.get_json(silent=True)
    text = body.get("text") if isinstance(body, dict) else None
    if not isinstance(text, str) or not text.strip():
        return None, None, (
            jsonify({"error": "expected JSON body like {\"text\": \"<pasted rows>\"}"}),
            400,
        )
    fmt = body.get("format", "tsv")
    if not isinstance(fmt, str) or fmt not in IMPORT_FORMATS:
        return None, None, (
            jsonify({"error": "format must be 'tsv' or 'ws'"}),
            400,
        )
    return text, fmt, None


def _resolve_ws_rows(rows):
    """Resolve WS source tickers to unique Yahoo listings.

    Returns the set of line numbers whose resolution failed. Memoizes by
    (uppercased source ticker, description parts) per request, caching both
    successes and failures. Removes `_ws_name_parts` from every WS row on
    every path so it never leaks into a response or database call. Skipped
    rows and TSV rows are untouched and return an empty failure set.
    """
    import app as _app_mod

    failed_lines = set()
    memo = {}
    for row in rows:
        if row.get("skipped") or "_ws_name_parts" not in row:
            continue
        source = row["ticker"]
        name_parts = row.pop("_ws_name_parts")
        if row["error"] is not None:
            continue
        key = (source, name_parts)
        if key not in memo:
            try:
                memo[key] = (_app_mod.resolve_ws_ticker(source, name_parts), None)
            except ValueError as exc:
                memo[key] = (None, str(exc) or (
                    f"could not resolve WS ticker {source} to a unique "
                    "Yahoo listing"))
            except Exception as exc:
                _app_mod.app.logger.warning(
                    "event=ws_ticker_resolution_failed request_id=%s "
                    "line=%s error_type=%s",
                    _app_mod._request_id(), row["line"], type(exc).__name__,
                )
                memo[key] = (
                    None,
                    f"could not resolve WS ticker {source} to a unique "
                    "Yahoo listing",
                )
        resolved, error = memo[key]
        if error is not None:
            row["error"] = error
            failed_lines.add(row["line"])
        else:
            row["ticker"] = resolved
    return failed_lines


def _quote_unique_tickers(rows, include_failures=False):
    """One get_quote per UNIQUE ticker among the parseable rows.

    Same dedup idea as list_transactions: a batch of 30 CM trades pays for
    exactly ONE quote. Unquotable tickers map to None rather than raising —
    the caller decides what "can't be priced" means for its row (here: the
    row can't be stored, because currency comes FROM the quote).
    """
    import app as _app_mod

    quotes = {}
    failures = []
    for row in rows:
        if (row.get("skipped") or row["error"] is not None
                or row["ticker"] in quotes):
            continue
        try:
            quotes[row["ticker"]] = _app_mod.get_quote(row["ticker"])
        except Exception as exc:
            # Wide catch on purpose: yfinance fails in many ways, and a
            # dead ticker is data (a report line), not a crash.
            quotes[row["ticker"]] = None
            failures.append((row["ticker"], type(exc).__name__))
    return (quotes, failures) if include_failures else quotes


def mark_import_duplicates(rows, existing):
    """Mark each valid preview row that matches an existing transaction.

    The match rule is the same five fields as compute_trade_warnings
    (#45): ticker, transaction_date, transaction_type, qty and price
    must all match, with qty/price compared within FLAT_QTY_TOL. FEE IS
    DELIBERATELY NOT COMPARED: the paste format has no fee column, so an
    existing row logged with a fee must still flag as a possible
    duplicate.

    `existing` is db.get_transactions(g.portfolio_id) — the caller
    scopes it to ONE portfolio. The first match wins, so one row never
    counts twice. Every row gets a boolean "duplicate" key; rows already
    carrying an error (parse or quote) are skipped: they cannot be
    imported, so there is nothing to warn about.

    Pure and side-effect free apart from stamping the rows: no DB, no
    network. Returns the number of flagged rows. The write routes never
    call this — duplicates are a preview warning, not a rule.
    """
    import app as _app_mod

    count = 0
    for row in rows:
        row["duplicate"] = False
        if row.get("skipped") or row["error"] is not None:
            continue
        for tx in existing:
            if (tx["ticker"] == row["ticker"]
                    and tx["transaction_date"] == row["transaction_date"]
                    and tx["transaction_type"] == row["transaction_type"]
                    and abs(tx["qty"] - row["qty"]) <= _app_mod.FLAT_QTY_TOL
                    and abs(tx["price"] - row["price"]) <= _app_mod.FLAT_QTY_TOL):
                row["duplicate"] = True
                count += 1
                break
    return count


def _import_cost_basis_summary(rows):
    """Summarize the CAD cost basis that the preview's valid rows add.

    Pure and read-only: no DB or network. Returns
    (cost_basis_added, unavailable_count). Every valid import row is a
    BUY with no fee, so its cost is price * qty * its own stored fx_rate
    — the same formula the dashboard's cost basis uses. Possible
    duplicates count because commit writes them after confirmation;
    skipped and errored rows do not count.

    A row converts only when its currency is USD or CAD and its fx_rate
    is usable. If ANY valid row cannot convert, cost_basis_added is None
    (never a partial sum that looks complete) and unavailable_count says
    how many valid rows lacked a conversion. With no valid rows, the
    total is 0.0 and the count is 0. Preview's rate comes from its own
    derivation (including the live-rate fallback), so a later commit can
    derive a different live rate for the same row.
    """
    import app as _app_mod

    total = 0.0
    unavailable_count = 0
    for row in rows:
        if row.get("skipped") or row["error"] is not None:
            continue
        rate = row.get("fx_rate")
        if (row.get("currency") not in ("USD", "CAD")
                or not _app_mod._usable_fx_rate(rate)):
            unavailable_count += 1
            continue
        product = row["price"] * row["qty"] * rate
        new_total = total + product
        if not math.isfinite(product) or not math.isfinite(new_total):
            unavailable_count += 1
            continue
        total = new_total
    if unavailable_count:
        return None, unavailable_count
    return total, 0


def import_preview():
    """Parse the paste and quote-check its tickers. Writes NOTHING.

    Body {"text": ..., "format": "tsv" | "ws"}; missing format means "tsv".
    Returns {"rows": [...], "valid_count": n, "invalid_count": m,
    "skipped_count": s, "duplicate_count": k, "cost_basis_added": x,
    "cost_basis_unavailable_count": u}, where valid rows are decorated
    with their yfinance-derived "currency", the date-derived "fx_rate"
    (the USDCAD close on that row's own date) AND the boolean "duplicate"
    flag from mark_import_duplicates — so the user sees exactly what
    commit will store, conversion fact included, plus which rows already
    exist in the ledger. cost_basis_added is the CAD cost basis all valid
    rows add (possible duplicates included), or null with u = the number
    of valid rows lacking an honest CAD conversion. WS account-activity
    rows are counted as skipped and excluded from valid/invalid. The
    zero-writes rule is what makes the preview trustworthy: the ledger
    is untouched, so previewing is always safe.
    """
    import app as _app_mod

    _app_mod._start_telemetry_action("import_preview")
    text, fmt, error = _app_mod._import_text_or_error()
    if error:
        g.telemetry_outcome = ("failed", "format")
        return error

    rows = parse_import_text(text, fmt)
    resolution_failed_lines = _resolve_ws_rows(rows)
    quotes, quote_failures = _quote_unique_tickers(rows, include_failures=True)
    _app_mod._log_aggregate_degradation(
        "market_quotes_degraded", "import_preview", len(quotes),
        len(quotes) - len(quote_failures), quote_failures,
    )

    reasons = set()
    for row in rows:
        if row.get("skipped"):
            continue  # cash-account line, not a trade
        if row["error"] is not None:
            reasons.add(
                "unquotable" if row["line"] in resolution_failed_lines
                else "format")
            continue  # already broken at parse time — leave that reason
        quote = quotes[row["ticker"]]
        if quote is None:
            # Same rule as log_transaction's 404: the ticker isn't proven
            # real, and with no quote there is no currency — no row.
            row["error"] = "unknown or unquotable ticker"
            reasons.add("unquotable")
        else:
            row["currency"] = quote["currency"]

    # Same decoration as the currency, one fact deeper: each valid row
    # shows the conversion rate of ITS OWN date (memoized per date).
    _app_mod._derive_fx_rates_for_rows(rows, quotes)

    # The ledger is READ, never written: preview stays zero-writes. The
    # comparison is scoped to the caller's portfolio by the hook.
    duplicate_count = mark_import_duplicates(
        rows, _app_mod.db.get_transactions(g.portfolio_id))

    skipped_count = sum(1 for row in rows if row.get("skipped"))
    valid_count = sum(1 for row in rows
                      if not row.get("skipped") and row["error"] is None)
    invalid_count = len(rows) - valid_count - skipped_count
    cost_basis_added, cost_basis_unavailable_count = (
        _import_cost_basis_summary(rows))
    _app_mod._record_import_outcome(valid_count, reasons)
    return jsonify({
        "rows": rows,
        "valid_count": valid_count,
        "invalid_count": invalid_count,
        "skipped_count": skipped_count,
        "duplicate_count": duplicate_count,
        "cost_basis_added": cost_basis_added,
        "cost_basis_unavailable_count": cost_basis_unavailable_count,
    })


def import_commit():
    """Write the paste's valid rows into the ledger. Best-effort per row.

    Body {"text": ..., "format": "tsv" | "ws"} AGAIN — the same text and
    format preview saw (missing format means "tsv"). Re-parsing and
    re-resolving server-side (instead of trusting a client-sent row list)
    means the ledger only ever stores what THIS parse says; the browser had
    no opportunity to edit anything in between.

    Returns {"imported": n, "failed": [...]} at 200 even when imported
    is 0 — the request succeeded; the report IS the answer. A 400 would
    claim the request was malformed, when the honest story is "nothing
    qualified".
    """
    import app as _app_mod

    _app_mod._start_telemetry_action("import_commit")
    text, fmt, error = _app_mod._import_text_or_error()
    if error:
        g.telemetry_outcome = ("failed", "format")
        return error

    rows = parse_import_text(text, fmt)
    resolution_failed_lines = _resolve_ws_rows(rows)
    quotes, quote_failures = _quote_unique_tickers(rows, include_failures=True)
    _app_mod._log_aggregate_degradation(
        "market_quotes_degraded", "import_commit", len(quotes),
        len(quotes) - len(quote_failures), quote_failures,
    )

    # Derive every valid row's conversion fact up front (memoized per
    # currency+date) — the commit-side twin of preview's decoration.
    _app_mod._derive_fx_rates_for_rows(rows, quotes)

    imported_count = 0
    failed = []
    reasons = set()
    for row in rows:
        if row.get("skipped"):
            continue
        if row["error"] is not None:
            reasons.add(
                "unquotable" if row["line"] in resolution_failed_lines
                else "format")
            failed.append(row)  # parse-stage failure: report it, skip it
            continue

        quote = quotes[row["ticker"]]
        if quote is None:
            # Quotable at preview but dead by commit (Yahoo hiccup) is the
            # same verdict as any other bad ticker: skip, report, never
            # fatal to the rest of the batch.
            row["error"] = "unknown or unquotable ticker"
            reasons.add("unquotable")
            failed.append(row)
            continue

        # All checks passed — write the immutable facts (BUY forced by the
        # parser; currency from the quote; fx_rate from the row's OWN
        # date — commit trusts the re-parse, never the preview).
        row["currency"] = quote["currency"]
        try:
            row["id"] = _app_mod.db.add_transaction(
                ticker=row["ticker"],
                transaction_date=row["transaction_date"],
                price=row["price"],
                qty=row["qty"],
                currency=quote["currency"],
                transaction_type=row["transaction_type"],
                fx_rate=row["fx_rate"],
                fee=None,
                portfolio_id=g.portfolio_id,
            )
        except Exception:
            _app_mod.app.logger.warning(
                "event=import_database_write_failed request_id=%s line=%s",
                g.request_id, row["line"],
                exc_info=True,
            )
            row["error"] = "database write failed"
            reasons.add("write")
            failed.append(row)
            continue
        imported_count += 1

    # TIER 1 at INFO: a batch with failures is normal client behavior (a
    # paste with typos), fully visible in the response — this line is the
    # audit trail, not a cry for help.
    _app_mod.app.logger.info(
        "event=transaction_import_completed request_id=%s imported_count=%d "
        "failed_count=%d",
        g.request_id, imported_count, len(failed),
    )
    _app_mod._record_import_outcome(imported_count, reasons)
    return jsonify({"imported": imported_count, "failed": failed})


def register_routes(flask_app) -> None:
    flask_app.add_url_rule(
        "/api/transactions/import/preview",
        endpoint="import_preview",
        view_func=import_preview,
        methods=["POST"],
    )
    flask_app.add_url_rule(
        "/api/transactions/import/commit",
        endpoint="import_commit",
        view_func=import_commit,
        methods=["POST"],
    )
