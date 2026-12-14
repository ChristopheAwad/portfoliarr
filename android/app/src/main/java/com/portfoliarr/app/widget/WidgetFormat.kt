package com.portfoliarr.app.widget

import java.math.RoundingMode
import java.text.DecimalFormat
import java.text.DecimalFormatSymbols
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Which message the widget should paint. Integer-free on purpose: the
 * decision is a pure function of what the renderer knows, so it is JVM
 * testable and the renderer cannot invent a state.
 */
enum class WidgetStatus { READY, NO_SERVER, NO_TOKEN, NO_DATA }

/**
 * The widget's presentation math and layout choice. PURE: no android.* /
 * androidx.* imports, so WidgetFormatTest runs on a plain JVM in CI — the
 * only automated coverage this feature can have outside pytest source pins.
 *
 * The sign rules mirror the web app's paintChange (static/js/common.js):
 * the sign comes from the MONEY value, never from the percentage, and zero
 * counts as up. That is what keeps the widget and the dashboard strip
 * reading the same way.
 *
 * All decimals pin Locale.US symbols so grouping and the minus sign never
 * depend on the device locale. Negative zero is normalized at the entry of
 * every public format function (`-0.0` would otherwise print as "-0.00"
 * and read as a loss); tiny negative values such as -0.001 keep their sign
 * and may therefore still render as "-0.00" — that is deliberate, the value
 * really is below zero.
 */
object WidgetFormat {

    // 2 launcher cells is ~110dp, 4 cells ~250dp; the midpoint switches to
    // the layout that also carries the total-return column.
    const val WIDE_MIN_WIDTH_DP = 180

    // Formatters are created per call: DecimalFormat and SimpleDateFormat
    // are NOT thread-safe, and a widget repaint can come from the main
    // thread (onUpdate) and a WorkManager thread at the same time. These
    // calls are rare, so the small allocation is the cheap correct answer.
    private fun money(): DecimalFormat =
        DecimalFormat("#,##0.00", DecimalFormatSymbols(Locale.US)).apply {
            roundingMode = RoundingMode.HALF_UP
        }

    // Percentages are ungrouped on purpose: only the money formatter
    // groups thousands, so a large pct reads "1234.50%", never "1,234.50%".
    private fun percent(): DecimalFormat =
        DecimalFormat("#0.00", DecimalFormatSymbols(Locale.US)).apply {
            roundingMode = RoundingMode.HALF_UP
        }

    fun isWide(minWidthDp: Int): Boolean = minWidthDp >= WIDE_MIN_WIDTH_DP

    fun formatMoney(value: Double): String {
        val v = if (value == 0.0) 0.0 else value
        return money().format(v)
    }

    fun formatSignedMoney(value: Double): String {
        val v = if (value == 0.0) 0.0 else value
        return (if (v >= 0) "+" else "") + formatMoney(v)
    }

    fun valueWithCurrency(value: Double, currency: String): String {
        val v = if (value == 0.0) 0.0 else value
        return "${formatMoney(v)} $currency"
    }

    /**
     * "+123.45 (+1.02%)" — the dollar amount always, the percentage only
     * when a base exists (the server sends null otherwise). The percent's
     * sign follows the dollar sign, matching the web.
     */
    fun changeText(value: Double, pct: Double?): String {
        val v = if (value == 0.0) 0.0 else value
        val sign = if (v >= 0) "+" else ""
        val amount = formatSignedMoney(v)
        if (pct == null) return amount
        val p = if (pct == 0.0) 0.0 else pct
        return "$amount ($sign${percent().format(p)}%)"
    }

    fun isUp(value: Double): Boolean = value >= 0

    fun formatAsOf(epochMillis: Long): String =
        SimpleDateFormat("HH:mm", Locale.US).format(Date(epochMillis))

    fun status(
        hasServerUrl: Boolean,
        hasToken: Boolean,
        hasPayload: Boolean,
    ): WidgetStatus = when {
        !hasServerUrl -> WidgetStatus.NO_SERVER
        !hasToken -> WidgetStatus.NO_TOKEN
        !hasPayload -> WidgetStatus.NO_DATA
        else -> WidgetStatus.READY
    }
}
