import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from flask import g, jsonify, request

import db


# Product decision: which allocation dimensions the donut carousel offers.
# Each key maps to a human-readable label (frontend reads, never re-derives)
# and the profile field it groups by. "ticker" is deliberately excluded —
# that view is served by the summary's holdings slice; two sources for one
# view would drift. By Industry and By Exchange were CUT from the product
# (Industry restates By Ticker with noisier labels at small-portfolio scale;
# Exchange shows raw Yahoo codes — cryptic and near-duplicates
# Currency/Country). Keys must match the frontend's ALLOCATION_VIEWS array
# (locked by test_allocation_ui.py::test_js_dimension_keys_match_backend_whitelist).
ALLOCATION_DIMENSIONS = {
    "sector":      {"label": "By Sector",      "field": "sector"},
    "country":     {"label": "By Country",     "field": "country"},
    "type":        {"label": "By Type",        "field": "quote_type"},
    "asset_class": {"label": "By Asset Class", "field": "asset_mix"},
    "cap":         {"label": "By Company Size", "field": "market_cap"},
    "currency":    {"label": "By Trading Currency", "field": None},  # from quote
}

# Dimensions a person can classify by hand (#62). The key is the carousel/API
# key; the value is the DB `classification_overrides.dimension` value. These
# are the dimensions where a fund's look-through can be missing (country) or
# not applicable (sector/asset of a non-equity instrument), so an override can
# replace the n/a/Unknown wedge. `type`, `cap`, and `currency` stay derived.
_OVERRIDE_DIM = {
    "country": "country",
    "sector": "sector",
    "asset_class": "asset",
}


# ---------------------------------------------------------------------------
# ALLOCATION DONUT — multi-dimension slicing of the portfolio value.
#
# The dashboard's donut card offers 7 views: By Ticker (the summary's
# holdings slice) plus sector, country, type, asset class, company size
# and trading currency here. Every view partitions ONE base: the CAD value
# of priced, positive, open-long holdings. The base is computed before any
# metadata lookup, so a profile failure moves a holding to Unknown rather
# than shrinking the denominator.
#
# Each slice carries a status: "classified" (real key), "unknown" (the
# characteristic applies but data is missing) or "not_applicable" (the
# characteristic does not fit the instrument). Synthetic keys are the
# canonical "Unknown" and "n/a"; the status is what distinguishes them
# from a provider category that happens to share the name.
#
# DATA SOURCE: trading currency classifies off the quote's own currency
# (zero extra network). The other dimensions consult get_profile()
# (market_data.py) — one Ticker.info call per ticker, process-lifetime
# cached (the name-cache pattern). Missing metadata becomes a visible
# synthetic wedge with a plain reason, never a fabricated category.
#
# COMPANY SIZE: USD market caps convert at the live rate so all buckets
# are CAD-consistent. Thresholds: Large ≥ $10B CAD, Mid $2–10B,
# Small < $2B. Only direct equities use a company cap; known non-equity
# instruments are n/a (an ETF's AUM or crypto's cap is not a company
# size), and an unknown type or a stock without a cap is Unknown.
#
# EXCLUDED LIST: only a long holding without a usable CAD value (dead
# quote, unsupported currency, missing USD rate, nonpositive/nonfinite
# value) lands in `excluded` with {ticker, reason}. Flat/short positions
# are filtered out before quote work and never appear. Priced holdings
# with a missing/inapplicable share land in `unclassified` instead.
# ---------------------------------------------------------------------------

# Market-cap bucket thresholds (CAD). USD caps convert at the live rate
# before bucketing, so the thresholds are currency-agnostic.
_CAP_LARGE = 10_000_000_000   # ≥ $10B CAD
_CAP_MID = 2_000_000_000      # ≥ $2B CAD
# Small = everything below $2B CAD


def _cap_bucket(market_cap_cad):
    """Classify a CAD-converted market cap into a human-readable bucket.
    Returns the bucket label, or None if the cap is missing."""
    if market_cap_cad is None:
        return None
    if market_cap_cad >= _CAP_LARGE:
        return "Large"
    if market_cap_cad >= _CAP_MID:
        return "Mid"
    return "Small"


# The two synthetic wedge labels for dimensions where a holding cannot be
# cleanly classified. `n/a` = the concept does not apply to the instrument
# (a commodity fund has no country; crypto has no sector); `Unknown` = the
# concept applies but the data is missing (an ETF's country). Both are real,
# visible slices so a wedge never silently drops a holding the way the old
# "excluded" path did. Country/Sector/Asset class can also be assigned by
# hand; Type/Company size/Trading currency stay derived.
NA_WEDGE = "n/a"
UNKNOWN_WEDGE = "Unknown"

# The status is what makes the synthetic wedges machine-readable. A real
# label named "Unknown" (a user override, say) still becomes the canonical
# synthetic key; the status distinguishes the reason from a provider's own
# category name.
CLASSIFIED_STATUS = "classified"
UNKNOWN_STATUS = "unknown"
NOT_APPLICABLE_STATUS = "not_applicable"

_FUND_TYPES = frozenset(("ETF", "MUTUALFUND"))
_KNOWN_NON_EQUITY_TYPES = frozenset((
    "ETF", "MUTUALFUND", "CRYPTOCURRENCY", "FUTURE", "CURRENCY",
    "INDEX", "BOND",
))
# Asset-mix labels that prove a non-stock sleeve for the Sector view.
# Preferred / Real Estate / Other are deliberately absent: they are not
# proof that a holding is outside the Sector definition.
_CONFIRMED_NON_STOCK_MIX_LABELS = (
    "Bonds", "Cash", "Convertible", "Commodities", "Crypto",
)
# Fund sleeves with no country at all. A fund's own reported country is a
# domicile, never an issuer country, and is ignored.
_COUNTRYLESS_MIX_LABELS = ("Commodities", "Crypto")
_ASSET_CLASS_DIRECT_MAP = {
    "EQUITY": "Stocks", "CRYPTOCURRENCY": "Crypto",
    "FUTURE": "Commodities", "CURRENCY": "Cash", "BOND": "Bonds",
}
_SYNTHETIC_OVERRIDE_LABELS = {
    "unknown": (UNKNOWN_WEDGE, UNKNOWN_STATUS),
    "n/a": (NA_WEDGE, NOT_APPLICABLE_STATUS),
    "not applicable": (NA_WEDGE, NOT_APPLICABLE_STATUS),
}
_MIX_EPSILON = 1e-9
# Yahoo reports fractions; a tiny cumulative rounding overage is shaved,
# a material one is not. The market-data layer already validates this, but
# the route defends itself against a malformed injected profile too.
_MIX_ROUNDING_CEILING = 1.001


def _override_parts(override):
    """A stored override ({label: fraction}) as
    [(key, fraction, status, reason)].

    Defensive: a non-numeric or non-positive entry is dropped so a corrupted
    row can never inject a NaN weight into the donut. Manual labels are
    trimmed and case-folded only to find the reserved synthetic names; other
    labels keep the existing whole-mix semantics (the route normalizes them
    to 1 before storage).
    """
    if not override:
        return None
    parts = []
    for label, fraction in override.items():
        if (isinstance(fraction, bool)
                or not isinstance(fraction, (int, float))
                or not math.isfinite(fraction)
                or fraction <= 0):
            continue
        if not isinstance(label, str):
            continue
        clean = label.strip()
        synthetic = _SYNTHETIC_OVERRIDE_LABELS.get(clean.casefold())
        if synthetic is not None:
            parts.append((synthetic[0], float(fraction), synthetic[1], None))
        elif clean:
            parts.append((clean, float(fraction), CLASSIFIED_STATUS, None))
    return parts or None


def _validated_mix(raw):
    """Return `(parts, invalid)` for a provider/reported mix.

    `parts` is {label: fraction} with positive finite weights summing to
    1 or less, or None when the mix is absent/empty. `invalid` is True
    when a populated cell is malformed, negative, non-finite, or the raw
    total is materially above 1. A tiny rounding overage (≤ 0.1%) is
    scaled down; a deficit is never scaled up.
    """
    if raw is None or raw == {}:
        return None, False
    if not isinstance(raw, dict):
        return None, True
    parts = {}
    total = 0.0
    for label, weight in raw.items():
        if not isinstance(label, str) or not label.strip():
            return None, True
        if (isinstance(weight, bool)
                or not isinstance(weight, (int, float))
                or not math.isfinite(weight)
                or weight < 0):
            return None, True
        if weight > 0:
            parts[label] = parts.get(label, 0.0) + float(weight)
            total += float(weight)
    if not parts or total <= 0:
        return None, False
    if total > _MIX_ROUNDING_CEILING:
        return None, True
    if total > 1.0:
        parts = {label: weight / total
                 for label, weight in parts.items()}
    return parts, False


def _fund_asset_class_parts(asset_mix):
    mix, invalid = _validated_mix(asset_mix)
    if invalid:
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                 "unusable fund asset-class data")]
    if not mix:
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                 "no asset-class data")]
    parts = [(label, weight, CLASSIFIED_STATUS, None)
             for label, weight in mix.items()]
    total = sum(weight for _, weight, _, _ in parts)
    if total < 1.0 - _MIX_EPSILON:
        parts.append((UNKNOWN_WEDGE, 1.0 - total, UNKNOWN_STATUS,
                      "incomplete asset-class data"))
    return parts


def _fund_country_parts(asset_mix):
    mix, invalid = _validated_mix(asset_mix)
    if invalid:
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                 "unusable fund asset-class data")]
    if not mix:
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS, "no country data")]
    countryless = sum(mix.get(label, 0.0)
                      for label in _COUNTRYLESS_MIX_LABELS)
    parts = []
    if countryless > _MIX_EPSILON:
        parts.append((NA_WEDGE, countryless, NOT_APPLICABLE_STATUS,
                      "country not applicable"))
    remainder = 1.0 - countryless
    if remainder > _MIX_EPSILON:
        parts.append((UNKNOWN_WEDGE, remainder, UNKNOWN_STATUS,
                      "no country data"))
    return parts or [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                      "no country data")]


def _fund_sector_parts(asset_mix, sector_mix):
    mix, invalid = _validated_mix(asset_mix)
    if invalid:
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                 "unusable fund asset-class data")]
    if not mix:
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                 "no asset-class data")]
    stock_sleeve = mix.get("Stocks", 0.0)
    non_stock = sum(mix.get(label, 0.0)
                    for label in _CONFIRMED_NON_STOCK_MIX_LABELS)
    sector, sector_invalid = _validated_mix(sector_mix)
    parts = []
    classified_stock = 0.0
    sector_reason = None
    if sector_invalid:
        sector_reason = "unusable fund sector data"
    elif sector:
        for label, weight in sector.items():
            share = weight * stock_sleeve
            if share > _MIX_EPSILON:
                parts.append((label, share, CLASSIFIED_STATUS, None))
                classified_stock += share
        if stock_sleeve - classified_stock > _MIX_EPSILON:
            sector_reason = "incomplete sector data"
    elif stock_sleeve > _MIX_EPSILON:
        sector_reason = "no sector data"
    # The part of the stock sleeve the sector report did not cover.
    stock_gap = stock_sleeve - classified_stock
    if stock_gap > _MIX_EPSILON and sector_reason is not None:
        parts.append((UNKNOWN_WEDGE, stock_gap, UNKNOWN_STATUS,
                      sector_reason))
    # Confirmed non-stock sleeves are outside the Sector definition.
    if non_stock > _MIX_EPSILON:
        parts.append((NA_WEDGE, non_stock, NOT_APPLICABLE_STATUS,
                      "sector not applicable to non-equity holdings"))
    # Whatever is left is neither a confirmed stock nor a confirmed
    # non-stock sleeve: Preferred / Real Estate / Other, or an unreported
    # part of the fund.
    remainder = 1.0 - stock_sleeve - non_stock
    if remainder > _MIX_EPSILON:
        parts.append((UNKNOWN_WEDGE, remainder, UNKNOWN_STATUS,
                      "incomplete asset-class data"))
    return parts or [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                      "no sector data")]


def _classify_company_size(profile, currency, live_rate):
    """Company-size (cap) parts for one priced long."""
    import app as _app_mod
    quote_type = profile.get("quote_type")
    if quote_type == "EQUITY":
        market_cap = profile.get("market_cap")
        if (market_cap is not None
                and not isinstance(market_cap, bool)
                and isinstance(market_cap, (int, float))
                and math.isfinite(market_cap)
                and market_cap > 0):
            if currency == "USD" and _app_mod._usable_fx_rate(live_rate):
                market_cap = market_cap * live_rate
            bucket = _cap_bucket(market_cap)
            if bucket is not None:
                return [(bucket, 1.0, CLASSIFIED_STATUS, None)]
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                 "no market-cap data")]
    if quote_type in _KNOWN_NON_EQUITY_TYPES:
        return [(NA_WEDGE, 1.0, NOT_APPLICABLE_STATUS,
                 "company size not applicable")]
    return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS, "no company-size data")]


def _classify_holding(by, profile, override):
    """Classify one priced long holding for a wedge dimension.

    Returns a non-empty list of `(key, fraction, status, reason)` parts.
    `reason` is a plain human string for a synthetic part (None for a
    classified part). An owner override always wins, before any lookup
    failure. `by` is one of sector/country/asset_class/type; company size
    and currency are handled by their own helpers.
    """
    import app as _app_mod
    override_parts = _override_parts(override)
    if override_parts is not None:
        return override_parts
    if profile is None:
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                 "couldn't fetch profile")]

    quote_type = profile.get("quote_type")
    asset_mix = profile.get("asset_mix")
    sector_mix = profile.get("sector_mix")

    if by == "type":
        if not quote_type:
            return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS, "no type data")]
        return [(_app_mod._quote_type_label(quote_type), 1.0,
                 CLASSIFIED_STATUS, None)]

    if by == "asset_class":
        if quote_type in _FUND_TYPES:
            return _fund_asset_class_parts(asset_mix)
        mapped = _ASSET_CLASS_DIRECT_MAP.get(quote_type)
        if mapped:
            return [(mapped, 1.0, CLASSIFIED_STATUS, None)]
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                 "no asset-class data")]

    if by == "country":
        if quote_type in _FUND_TYPES:
            return _fund_country_parts(asset_mix)
        if quote_type == "EQUITY":
            country = profile.get("country")
            if country:
                return [(country, 1.0, CLASSIFIED_STATUS, None)]
            return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                     "no country data")]
        if quote_type in ("CRYPTOCURRENCY", "FUTURE", "CURRENCY"):
            return [(NA_WEDGE, 1.0, NOT_APPLICABLE_STATUS,
                     "country not applicable")]
        return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS, "no country data")]

    # by == "sector"
    if quote_type in _FUND_TYPES:
        return _fund_sector_parts(asset_mix, sector_mix)
    if quote_type in _KNOWN_NON_EQUITY_TYPES:
        return [(NA_WEDGE, 1.0, NOT_APPLICABLE_STATUS,
                 "sector not applicable")]
    sector = profile.get("sector")
    if sector:
        return [(sector, 1.0, CLASSIFIED_STATUS, None)]
    return [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS, "no sector data")]


def portfolio_allocation():
    """Return per-dimension allocation slices for the donut carousel.

    Every view partitions ONE base: the CAD value of priced, positive,
    open-long holdings. The base is priced BEFORE any metadata lookup, so a
    profile failure can move a holding between classified and Unknown but
    can never change the denominator. Flat/short positions are filtered out
    before quote work; `excluded[]` is only for long holdings without a
    usable CAD value (dead quote, unsupported currency, missing USD rate,
    nonpositive/nonfinite value).

    Shape of the reply:

        by              the dimension key ("sector", "currency", ...)
        currency        "CAD" — all values are CAD
        slices[]        stable value-desc then key:
            key         the dimension value ("Technology", "USD", ...) or
                        the canonical synthetic "n/a"/"Unknown"
            value       this wedge's share of the priced-long CAD base
            weight      value ÷ coverage.priced_value (null at zero base)
            status      "classified" | "unknown" | "not_applicable"
        coverage        {priced_value, classified_weight, unknown_weight,
                         not_applicable_weight}; priced_value is always
                         numeric (0 when there is no base), the three
                         fractions are null when there is no denominator
        unclassified[]  one {ticker, reason} per priced holding with a
                        missing/inapplicable share; reasons are deduped and
                        joined with "; "
        excluded[]      one {ticker, reason} per long holding that could not
                        be valued in CAD

    A fund's value is split across its real composition; a missing or
    non-applicable dimension becomes an n/a/Unknown wedge instead of
    silently dropping the holding. Slices may be [] when every holding is
    excluded — that's honest, not an error. Empty ledger/only flat/short
    positions → empty slices with a zero-base coverage object.
    """
    import app as _app_mod
    # Validate the dimension key BEFORE doing any work — the same
    # "fail early, fail friendly" pattern as portfolio_history's period
    # validation.
    by = request.args.get("by", "sector").lower()
    if by not in ALLOCATION_DIMENSIONS:
        options = ", ".join(sorted(ALLOCATION_DIMENSIONS))
        return jsonify({"error": f"by must be one of: {options}"}), 400

    dimension = ALLOCATION_DIMENSIONS[by]
    profile_field = dimension["field"]  # None for currency

    def zero_base_reply(excluded):
        return jsonify({
            "by": by,
            "currency": "CAD",
            "slices": [],
            "unclassified": [],
            "excluded": sorted(excluded, key=lambda e: e["ticker"]),
            "coverage": {
                "priced_value": 0.0,
                "classified_weight": None,
                "unknown_weight": None,
                "not_applicable_weight": None,
            },
        })

    # ── PASS 1: fold transactions into per-ticker net quantities ─────────
    transactions = db.get_transactions(g.portfolio_id)
    net_qty = {}
    # symbol -> first unsupported STORED currency (mirrors the summary's
    # unsupported_tx_currency dict, incl. its reason wording below).
    _unsupported_stored_alloc = {}
    for tx in transactions:
        symbol = tx["ticker"]
        if tx.get("currency") not in ("USD", "CAD"):
            _unsupported_stored_alloc.setdefault(symbol, tx.get("currency"))
        sign = 1 if tx["transaction_type"] == "BUY" else -1
        net_qty[symbol] = net_qty.get(symbol, 0) + sign * tx["qty"]

    # Allocation is open-long-only. Filter BEFORE quote work: a dead short
    # or flat position earns no quote call, no excluded entry, no wedge.
    # Fractional residue (0.1 + 0.2 - 0.3) is not a holding either, so the
    # filter uses FLAT_QTY_TOL, not a bare > 0.
    longs = {symbol: held for symbol, held in net_qty.items()
             if held > _app_mod.FLAT_QTY_TOL}
    if not longs:
        return zero_base_reply([])

    # ── PASS 2: quote the long candidates and price the CAD base ─────────
    def fetch_alloc_quote(symbol):
        try:
            return symbol, _app_mod.get_quote(symbol), None
        except Exception as exc:
            return symbol, None, type(exc).__name__

    def fetch_alloc_profile(symbol):
        try:
            return symbol, _app_mod.get_profile(symbol), None
        except Exception as exc:
            return symbol, None, type(exc).__name__

    quotes = {}
    quote_failures = []
    profiles = {}
    profile_failures_all = []
    # Stored unsupported-currency longs are excluded BEFORE any quote/
    # profile/FX task: the summary excludes them on the stored currency
    # alone whatever a live quote would say, so allocation must never
    # quote/profile them, count them in the base/coverage, or miscount
    # them in profile degradation logging. Reason matches summary.
    _pre_excluded_alloc = [
        {"ticker": s,
         "reason": f"unsupported currency: {_unsupported_stored_alloc[s]}"}
        for s in sorted(longs) if s in _unsupported_stored_alloc
    ]
    ordered_longs = [s for s in sorted(longs)
                     if s not in _unsupported_stored_alloc]
    _profile_candidates_alloc = (
        [s for s in ordered_longs
         if profile_field is not None and s not in _unsupported_stored_alloc]
        if profile_field is not None else [])
    _fx_needed_alloc = any(
        tx.get("currency") == "USD" and tx["ticker"] in longs
        and tx["ticker"] not in _unsupported_stored_alloc
        for tx in transactions)
    live_rate = None
    _fx_error_alloc = None
    _fx_prefetched_alloc = False
    _total_tasks_alloc = (len(ordered_longs) + len(_profile_candidates_alloc)
                          + (1 if _fx_needed_alloc else 0))
    with ThreadPoolExecutor(
        max_workers=max(1, min(8, _total_tasks_alloc))
    ) as pool:
        _fx_fut_alloc = (_app_mod._submit(pool, _app_mod._fetch_live_fx)
                         if _fx_needed_alloc else None)
        if _fx_needed_alloc:
            _fx_prefetched_alloc = True
        _quote_futs_alloc = {}
        _profile_futs_alloc = {}
        # Interleave quote/profile submissions so neither starves.
        _qi = 0
        _pi = 0
        while _qi < len(ordered_longs) or _pi < len(_profile_candidates_alloc):
            if _qi < len(ordered_longs):
                _s = ordered_longs[_qi]; _qi += 1
                _quote_futs_alloc[_s] = _app_mod._submit(
                    pool, fetch_alloc_quote, _s)
            if _pi < len(_profile_candidates_alloc):
                _s2 = _profile_candidates_alloc[_pi]; _pi += 1
                _profile_futs_alloc[_s2] = _app_mod._submit(
                    pool, fetch_alloc_profile, _s2)
        for symbol in ordered_longs:
            _sym, quote, error_type = _quote_futs_alloc[symbol].result()
            quotes[_sym] = quote
            if error_type is not None:
                quote_failures.append((_sym, error_type))
        for symbol, _pfut in _profile_futs_alloc.items():
            _sym2, profile, error_type2 = _pfut.result()
            profiles[_sym2] = profile
            if error_type2 is not None:
                profile_failures_all.append((_sym2, error_type2))
        if _fx_fut_alloc is not None:
            live_rate, _fx_error_alloc = _fx_fut_alloc.result()
    if _fx_prefetched_alloc:
        _app_mod._log_fx_degraded(
            "allocation", g.request_id, _fx_error_alloc)

    _app_mod._log_aggregate_degradation(
        "market_quotes_degraded", "allocation", len(ordered_longs),
        len(ordered_longs) - len(quote_failures), quote_failures,
    )

    needs_live_rate = any(
        quote is not None and quote.get("currency") == "USD"
        for quote in quotes.values()
    )
    if needs_live_rate and not _fx_prefetched_alloc:
        live_rate, _fx_err_alloc = _app_mod._fetch_live_fx()
        _app_mod._log_fx_degraded("allocation", g.request_id, _fx_err_alloc)

    base = []
    excluded = list(_pre_excluded_alloc)
    for symbol in ordered_longs:
        value, reason = _app_mod._cad_long_value(
            longs[symbol], quotes.get(symbol), live_rate)
        if value is None:
            # No per-view warning for an unsupported quote currency: the
            # summary already logs that condition, and repeating it for
            # every carousel view would flood the log without new facts.
            excluded.append({"ticker": symbol, "reason": reason})
        else:
            base.append({"ticker": symbol, "value": value,
                         "quote": quotes[symbol]})

    if not base:
        return zero_base_reply(excluded)

    # Profiles were prefetched alongside quotes/FX above. Log degradation
    # only for base members (the historical attempted/succeeded meaning).
    if profile_field is not None and base:
        _base_tickers_alloc = {e["ticker"] for e in base}
        _profile_failures_base = [
            f for f in profile_failures_all if f[0] in _base_tickers_alloc]
        _app_mod._log_aggregate_degradation(
            "market_profile_degraded", "allocation", len(_base_tickers_alloc),
            len(_base_tickers_alloc) - len(_profile_failures_base),
            _profile_failures_base, dimension=by,
        )

    # ── PASS 2.7: manual overrides (assignable dimensions only) ─────────
    # One query for the whole dimension — the table is tiny and install-wide.
    # An override always wins, even when the profile lookup failed.
    overrides = {}
    if by in _OVERRIDE_DIM:
        for row in db.get_classification_overrides(_OVERRIDE_DIM[by]):
            overrides[row["symbol"]] = row["weights"]

    # ── PASS 3: classify + aggregate by (status, key) ────────────────────
    slices = {}            # {(status, key): CAD value}
    unclassified_reasons = {}  # {ticker: set(reasons)}
    fund_degraded = 0      # profiles whose fund look-through fetch failed

    for entry in base:
        symbol = entry["ticker"]
        value = entry["value"]
        quote = entry["quote"]

        if by == "currency":
            parts = [(quote["currency"], 1.0, CLASSIFIED_STATUS, None)]
        elif by == "cap":
            profile = profiles.get(symbol)
            if profile is None:
                parts = [(UNKNOWN_WEDGE, 1.0, UNKNOWN_STATUS,
                          "couldn't fetch profile")]
            else:
                parts = _classify_company_size(
                    profile, quote["currency"], live_rate)
        else:
            profile = profiles.get(symbol)
            if (by in _OVERRIDE_DIM and profile is not None
                    and profile.get("fund_degraded")):
                fund_degraded += 1
            parts = _classify_holding(by, profile, overrides.get(symbol))

        for key, fraction, status, reason in parts:
            if fraction <= _MIX_EPSILON or not math.isfinite(fraction):
                continue
            bucket = (status, key)
            slices[bucket] = slices.get(bucket, 0.0) + value * fraction
            if status != CLASSIFIED_STATUS and reason:
                unclassified_reasons.setdefault(symbol, set()).add(reason)

    if fund_degraded:
        _app_mod.app.logger.warning(
            "event=market_fund_degraded request_id=%s operation=allocation "
            "dimension=%s degraded=%d total=%d",
            g.request_id, by, fund_degraded, len(base),
        )

    # ── PASS 4: build the response ──────────────────────────────────────
    priced_value = sum(entry["value"] for entry in base)

    def _weight(part):
        return max(0.0, min(1.0, part / priced_value))

    status_values = {
        CLASSIFIED_STATUS: 0.0,
        UNKNOWN_STATUS: 0.0,
        NOT_APPLICABLE_STATUS: 0.0,
    }
    for (status, _key), value in slices.items():
        status_values[status] = status_values.get(status, 0.0) + value

    result_slices = [
        {"key": key, "value": value, "weight": _weight(value),
         "status": status}
        for (status, key), value in sorted(
            slices.items(),
            key=lambda item: (-item[1], item[0][1], item[0][0]),
        )
    ]

    coverage = {
        "priced_value": priced_value,
        "classified_weight": _weight(status_values[CLASSIFIED_STATUS]),
        "unknown_weight": _weight(status_values[UNKNOWN_STATUS]),
        "not_applicable_weight": _weight(
            status_values[NOT_APPLICABLE_STATUS]),
    }

    unclassified = [
        {"ticker": symbol, "reason": "; ".join(sorted(reasons))}
        for symbol, reasons in sorted(unclassified_reasons.items())
    ]

    return jsonify({
        "by": by,
        "currency": "CAD",
        "slices": result_slices,
        "unclassified": unclassified,
        "excluded": excluded,
        "coverage": coverage,
    })


# ---------------------------------------------------------------------------
# MANUAL FUND CLASSIFICATION (#62) — install-wide overrides.
#
# Yahoo has no country/region breakdown for funds, and some dimensions do not
# apply to some instruments (crypto has no sector). Rather than fabricate a
# value, the donut shows an n/a/Unknown wedge; a signed-in person can replace
# it with real weights from here. These rows are OBJECTIVE REFERENCE DATA (the
# same global category as the market overview/search/stock detail), so they are
# OWNERLESS and shared by every account — the documented exception to the
# "every row belongs to one account" rule.
#
# The frontend edits ONE dimension at a time on the stock page. Validation is
# route policy (the db layer stores what it is handed): dimensions are
# whitelisted, labels bounded and unique case-insensitively, weights finite
# 0–100 with at least one positive, and the surviving weights are normalized
# to fractions before storage so the resolver never re-normalizes.
# ---------------------------------------------------------------------------

_CLASSIFICATION_SYMBOL_RE = re.compile(r"^[A-Z0-9.\-=^]{1,20}$")
_CLASSIFICATION_DIMENSIONS = frozenset(("country", "sector", "asset"))
_MAX_OVERRIDE_LABELS = 50


def _canonical_classification_symbol(raw):
    """Uppercase + validate a ticker from the URL; None when invalid."""
    symbol = (raw or "").strip().upper()
    return symbol if _CLASSIFICATION_SYMBOL_RE.match(symbol) else None


def _validated_override_weights(weights):
    """Validate a {label: percent} mapping and normalize it to fractions.

    Raises ValueError with a human message on any invalid input; the route
    turns that into a 400. Zero-weight labels are dropped; if none survive
    (or the total is not positive) the mapping is rejected.
    """
    if not isinstance(weights, dict) or not weights:
        raise ValueError("weights must be a non-empty object")
    normalized = {}
    seen = set()
    total = 0.0
    for raw_label, raw_value in weights.items():
        if not isinstance(raw_label, str):
            raise ValueError("labels must be strings")
        label = raw_label.strip()
        if not label or len(label) > 40:
            raise ValueError("labels must be 1–40 characters")
        if label.casefold() in seen:
            raise ValueError("labels must be unique")
        seen.add(label.casefold())
        if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
            raise ValueError("weights must be numbers")
        value = float(raw_value)
        if not math.isfinite(value) or value < 0 or value > 100:
            raise ValueError("weights must be between 0 and 100")
        if value > 0:
            normalized[label] = value
            total += value
    if not normalized or total <= 0:
        raise ValueError("at least one weight must be positive")
    if len(normalized) > _MAX_OVERRIDE_LABELS:
        raise ValueError(f"too many labels (max {_MAX_OVERRIDE_LABELS})")
    return {label: value / total for label, value in normalized.items()}


def get_fund_classification(symbol):
    """Every stored override for one symbol: {dimension: {weights, ...}}."""
    canonical = _canonical_classification_symbol(symbol)
    if canonical is None:
        return jsonify({"error": "invalid symbol"}), 400
    overrides = {}
    for row in db.get_classification_overrides(symbol=canonical):
        overrides[row["dimension"]] = {
            "weights": row["weights"],
            "as_of": row["as_of"],
            "updated_at": row["updated_at"],
        }
    return jsonify({"symbol": canonical, "overrides": overrides})


def put_fund_classification(symbol):
    """Insert or replace one dimension's override for one symbol.
    OWNER ONLY: this table is install-wide reference data, so changing it
    is an installation-level action. Checked before the body is parsed."""
    import app as _app_mod
    denied = _app_mod._require_owner()
    if denied is not None:
        return denied
    canonical = _canonical_classification_symbol(symbol)
    if canonical is None:
        return jsonify({"error": "invalid symbol"}), 400

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "JSON body required"}), 400

    dimension = body.get("dimension")
    if (not isinstance(dimension, str)
            or dimension.lower() not in _CLASSIFICATION_DIMENSIONS):
        return jsonify({
            "error": "dimension must be one of: asset, country, sector",
        }), 400
    dimension = dimension.lower()

    try:
        normalized = _validated_override_weights(body.get("weights"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    as_of = body.get("as_of")
    if as_of is not None:
        if not isinstance(as_of, str):
            return jsonify({"error": "as_of must be an ISO date"}), 400
        try:
            date.fromisoformat(as_of)
        except ValueError:
            return jsonify({"error": "as_of must be an ISO date"}), 400

    db.set_classification_override(canonical, dimension, normalized, as_of)
    _app_mod.app.logger.info(
        "event=classification_override_set request_id=%s symbol=%s "
        "dimension=%s", g.request_id, canonical, dimension,
    )
    return jsonify({
        "symbol": canonical,
        "dimension": dimension,
        "weights": normalized,
        "as_of": as_of,
    })


def delete_fund_classification(symbol):
    """Delete one dimension's override, or all of them when none is named.
    OWNER ONLY, checked before any lookup. GET stays shared."""
    import app as _app_mod
    denied = _app_mod._require_owner()
    if denied is not None:
        return denied
    canonical = _canonical_classification_symbol(symbol)
    if canonical is None:
        return jsonify({"error": "invalid symbol"}), 400

    dimension = request.args.get("dimension")
    if dimension is None:
        deleted = db.delete_classification_overrides(canonical)
    else:
        dimension = dimension.lower()
        if dimension not in _CLASSIFICATION_DIMENSIONS:
            return jsonify({
                "error": "dimension must be one of: asset, country, sector",
            }), 400
        deleted = 1 if db.delete_classification_override(
            canonical, dimension) else 0

    _app_mod.app.logger.info(
        "event=classification_override_deleted request_id=%s symbol=%s "
        "dimension=%s deleted=%d",
        g.request_id, canonical, dimension or "all", deleted,
    )
    return jsonify({"deleted": deleted})


def register_routes(flask_app) -> None:
    flask_app.add_url_rule(
        "/api/portfolio/allocation",
        endpoint="portfolio_allocation",
        view_func=portfolio_allocation,
        methods=["GET"],
    )
    flask_app.add_url_rule(
        "/api/fund-classification/<symbol>",
        endpoint="get_fund_classification",
        view_func=get_fund_classification,
        methods=["GET"],
    )
    flask_app.add_url_rule(
        "/api/fund-classification/<symbol>",
        endpoint="put_fund_classification",
        view_func=put_fund_classification,
        methods=["PUT"],
    )
    flask_app.add_url_rule(
        "/api/fund-classification/<symbol>",
        endpoint="delete_fund_classification",
        view_func=delete_fund_classification,
        methods=["DELETE"],
    )
