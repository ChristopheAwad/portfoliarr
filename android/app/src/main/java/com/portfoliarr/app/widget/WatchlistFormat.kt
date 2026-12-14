package com.portfoliarr.app.widget

import java.math.RoundingMode
import java.text.DecimalFormat
import java.text.DecimalFormatSymbols
import java.util.Locale

/**
 * The watchlist widget's presentation math (#59). PURE: no android.* /
 * androidx.* imports, so WatchlistFormatTest runs on a plain JVM in CI —
 * the only automated coverage this feature can have outside pytest source
 * pins.
 *
 * The sign rule mirrors the web app: the up/down color comes from the MONEY
 * change, never from the percentage, and zero counts as up (WidgetFormat).
 *
 * Decimals pin Locale.US symbols, matching WidgetFormat. Negative zero is
 * normalized at the entry of every public format function; tiny negatives
 * such as -0.001 keep their sign and may render as "-0.00" (see
 * WidgetFormat). Prices use the grouped money formatter; percentages use
 * the ungrouped percent formatter.
 */
object WatchlistFormat {

    // Created per call, like WidgetFormat's: DecimalFormat is not
    // thread-safe and painters run on more than one thread.
    private fun percent(): DecimalFormat =
        DecimalFormat("#0.00", DecimalFormatSymbols(Locale.US)).apply {
            roundingMode = RoundingMode.HALF_UP
        }

    fun priceText(price: Double, currency: String): String {
        val v = if (price == 0.0) 0.0 else price
        return "${WidgetFormat.formatMoney(v)} $currency"
    }

    /** "+1.30%", "-0.50%", or "" when the server sent no base (null). */
    fun changePercentText(pct: Double?): String {
        if (pct == null) return ""
        val v = if (pct == 0.0) 0.0 else pct
        val sign = if (v >= 0) "+" else ""
        return "$sign${percent().format(v)}%"
    }

    fun isUp(change: Double): Boolean = change >= 0
}
