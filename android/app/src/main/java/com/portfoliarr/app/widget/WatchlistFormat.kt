package com.portfoliarr.app.widget

import java.math.BigDecimal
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
 * Decimals pin Locale.US symbols, matching WidgetFormat. Values that ROUND
 * to 0.00 at 2dp (negative zero, and tiny values such as -0.001) are
 * normalized to unsigned zero and count as flat/up, never "-0.00%" in red
 * (see WidgetFormat). Prices use the grouped money formatter; percentages
 * use the ungrouped percent formatter.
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
        val abs = kotlin.math.abs(v)
        val maxDecimals = when {
            abs >= 1.0 -> 2
            abs >= 0.01 -> 4
            else -> 6
        }
        if (maxDecimals == 2) return "${WidgetFormat.formatMoney(v)} $currency"
        val pattern = "#,##0." + "0".repeat(maxDecimals)
        val formatted = DecimalFormat(pattern, DecimalFormatSymbols(Locale.US)).apply {
            roundingMode = RoundingMode.HALF_UP
        }.format(v)
        // Trim trailing zeros beyond the second decimal, keeping >=2dp.
        val dot = formatted.indexOf('.')
        if (dot < 0) return "$formatted $currency"
        var end = formatted.length
        while (end > dot + 3 && formatted[end - 1] == '0') end--
        return "${formatted.substring(0, end)} $currency"
    }

    /** Non-finite input becomes plain zero; exact -0.0 becomes +0.0. */
    private fun sanitize(value: Double): Double =
        if (!value.isFinite() || value == 0.0) 0.0 else value

    /**
     * True when [value] rounds to 0.00 at 2dp (e.g. -0.001, -0.0): such
     * values display unsigned and flat/up. Mirrors WidgetFormat.
     */
    private fun roundsToZero(value: Double): Boolean {
        val v = sanitize(value)
        return BigDecimal.valueOf(v).setScale(2, RoundingMode.HALF_UP)
            .compareTo(BigDecimal.ZERO) == 0
    }

    /** [value] with the sign dropped when it rounds to 0.00 (or non-finite). */
    private fun normalized(value: Double): Double {
        val v = sanitize(value)
        return if (roundsToZero(v)) 0.0 else v
    }

    /** "+1.30%", "-0.50%", or "" when the server sent no base (null). */
    fun changePercentText(pct: Double?): String {
        if (pct == null) return ""
        val v = normalized(pct)
        val sign = if (v >= 0) "+" else ""
        return "$sign${percent().format(v)}%"
    }

    /** Flat (rounds to 0.00) counts as up, matching the painted colour. */
    fun isUp(change: Double): Boolean = normalized(change) >= 0
}
