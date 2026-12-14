package com.portfoliarr.app.widget

import org.json.JSONArray
import org.json.JSONObject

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
    )

    fun parse(payloadJson: String?): Parsed? {
        if (payloadJson.isNullOrBlank()) return null
        val json: JSONObject = try {
            JSONObject(payloadJson)
        } catch (e: Exception) {
            return null
        }

        val symbolsArray = json.opt("symbols") as? JSONArray ?: return null
        val symbols = ArrayList<String>(symbolsArray.length())
        for (i in 0 until symbolsArray.length()) {
            val symbol = symbolsArray.opt(i) as? String ?: return null
            // An empty symbol would paint a blank row; the old factory
            // dropped those, so keep the same visible behavior.
            if (symbol.isEmpty()) continue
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
            (json.opt("truncated_count") as? Number)?.toInt()?.coerceAtLeast(0) ?: 0

        val rows = symbols.map { symbol ->
            val quote = bySymbol[symbol]
            if (quote == null) {
                Row(symbol, null, null, null, null)
            } else {
                Row(
                    symbol = symbol,
                    price = finiteNumber(quote.opt("price")),
                    change = finiteNumber(quote.opt("change")),
                    changePct = finiteNumber(quote.opt("change_pct")),
                    currency = (quote.opt("currency") as? String)
                        ?.takeIf { it.isNotEmpty() },
                )
            }
        }

        return Parsed(symbols, rows, truncatedCount)
    }

    /** Accept only real finite JSON numbers; strings and booleans fail. */
    private fun finiteNumber(value: Any?): Double? =
        (value as? Number)?.toDouble()?.takeIf { it.isFinite() }
}
