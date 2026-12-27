package com.portfoliarr.app.widget

import org.json.JSONArray
import org.json.JSONObject
import kotlin.math.roundToInt

/**
 * The completeness contract for a cached /api/widget/watchlist body (#59).
 *
 * The factory paints rows straight from this parse, and the worker decides
 * from the same parse whether a fresh body is worth caching, so there is
 * exactly one place that decides what a quote row means. Only raw `opt`
 * values are read — never a coercing getter — so a quoted number or a
 * boolean can never masquerade as a price: it simply fails the finite-
 * number check and renders as unavailable. A body whose `symbols` member
 * is missing, not an array, or holds a non-string element is wholly
 * invalid (null), never partially painted; a missing quote for one symbol
 * is fine and yields an all-null row.
 */
object WatchlistPayload {

    data class Row(
        val symbol: String,
        val price: Double?,
        val change: Double?,
        val changePct: Double?,
        val currency: String?,
    )

    data class Parsed(
        val symbols: List<String>,
        val rows: List<Row>,
        val truncatedCount: Int,
        // Additive server freshness (Wave 1): served_at epoch SECONDS
        // converted to millis, and the SWR stale flag. Both stay at their
        // defaults on an older server that does not send them.
        val servedAtMs: Long? = null,
        val stale: Boolean = false,
    ) {
        /** Shared cacheability rule: an empty watchlist is genuine, and a
         *  non-empty one is cacheable only when at least one row carries
         *  both a price and a currency. */
        fun isCacheable(): Boolean =
            rows.isEmpty() || rows.any { it.price != null && it.currency != null }
    }

    fun parse(payloadJson: String?): Parsed? {
        if (payloadJson.isNullOrBlank()) return null
        val json: JSONObject = try {
            JSONObject(payloadJson)
        } catch (e: Exception) {
            return null
        }

        val symbolsArray = json.opt("symbols") as? JSONArray ?: return null
        val symbols = ArrayList<String>(symbolsArray.length())
        val seenSymbols = HashSet<String>()
        for (i in 0 until symbolsArray.length()) {
            val symbol = symbolsArray.opt(i) as? String ?: return null
            // Blank symbols would paint blank rows: skip them. Duplicate
            // symbols keep only their first occurrence.
            if (symbol.isBlank()) continue
            if (!seenSymbols.add(symbol)) continue
            symbols.add(symbol)
        }

        val quotesArray = json.opt("quotes") as? JSONArray
        val bySymbol = HashMap<String, JSONObject>()
        if (quotesArray != null) {
            for (i in 0 until quotesArray.length()) {
                val quote = quotesArray.opt(i) as? JSONObject ?: continue
                val symbol = quote.opt("symbol") as? String ?: continue
                // First quote for a symbol wins; later duplicates are noise.
                if (!bySymbol.containsKey(symbol)) {
                    bySymbol[symbol] = quote
                }
            }
        }

        val truncatedCount =
            ((json.opt("truncated_count") as? Number)?.toDouble()
                ?.takeIf { it.isFinite() }
                ?.coerceIn(0.0, Int.MAX_VALUE.toDouble())
                ?.roundToInt() ?: 0)

        val rows = symbols.map { symbol ->
            val quote = bySymbol[symbol]
            if (quote == null) {
                Row(symbol, null, null, null, null)
            } else {
                Row(
                    symbol = symbol,
                    price = finiteNumber(quote.opt("price"))
                        ?.takeIf { it > 0.0 },
                    change = finiteNumber(quote.opt("change")),
                    changePct = finiteNumber(quote.opt("change_pct")),
                    currency = (quote.opt("currency") as? String)
                        ?.trim()?.uppercase()
                        ?.takeIf { it.isNotEmpty() && it.length <= 8 },
                )
            }
        }

        // Optional freshness fields: absent stays backward-compatible
        // (servedAtMs null, stale false); mistyped values are ignored.
        val servedAtMs = (json.opt("served_at") as? Number)
            ?.toDouble()
            ?.takeIf { it.isFinite() && it > 0.0 }
            ?.let { (it * 1000.0).toLong() }
        val stale = json.opt("stale") as? Boolean ?: false

        return Parsed(symbols, rows, truncatedCount, servedAtMs, stale)
    }

    /** Accept only real finite JSON numbers; strings and booleans fail. */
    private fun finiteNumber(value: Any?): Double? =
        (value as? Number)?.toDouble()?.takeIf { it.isFinite() }
}
