package com.portfoliarr.app.widget

import java.math.RoundingMode
import java.text.DecimalFormat
import java.text.DecimalFormatSymbols
import java.text.SimpleDateFormat
import java.util.Calendar
import java.util.Date
import java.util.Locale
import java.util.TimeZone

/**
 * Which message the widget should paint. Integer-free on purpose: the
 * decision is a pure function of what the renderer knows, so it is JVM
 * testable and the renderer cannot invent a state.
 */
enum class WidgetStatus { READY, NO_SERVER, NO_TOKEN, NO_DATA }

/**
 * Which portfolio layout a widget width maps to. SMALL is value + day
 * change only, MEDIUM adds the total-return line, WIDE adds the portfolio
 * name as well. The renderer must never touch a view id the chosen layout
 * does not contain, so this bucket is the one place that decides.
 */
enum class WidgetLayout { SMALL, MEDIUM, WIDE }

/**
 * The widget's presentation math and layout choice. PURE: no android.* /
 * androidx.* imports, so WidgetFormatTest runs on a plain JVM in CI — the
 * only automated coverage this feature can have outside pytest source pins.
 *
 * Width buckets are measured, not counted in cells: below
 * [MEDIUM_MIN_WIDTH_DP]dp (SMALL) the value and day lines share the
 * space; from there up (MEDIUM) the total-return line fits; from
 * [WIDE_MIN_WIDTH_DP]dp up (WIDE) the portfolio name fits too. The
 * launcher reports a min/max width pair per orientation; [effectiveWidthDp]
 * picks the side that matches the current orientation so a portrait phone
 * and its landscape twin do not swap layouts mid-resize.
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

    // The buckets are sized from the MEASURED content budget, not the cell
    // count: the 48dp refresh rail, 16dp padding and 12sp floor leave
    // (width - 68dp) for text. Below ~260dp the value/day/as-of rows fit
    // only as weighted, ellipsized text; MEDIUM adds the total-return line
    // once that fits; WIDE adds the portfolio name from ~320dp.
    const val MEDIUM_MIN_WIDTH_DP = 260
    const val WIDE_MIN_WIDTH_DP = 320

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

    fun layoutForWidth(widthDp: Int): WidgetLayout = when {
        widthDp >= WIDE_MIN_WIDTH_DP -> WidgetLayout.WIDE
        widthDp >= MEDIUM_MIN_WIDTH_DP -> WidgetLayout.MEDIUM
        else -> WidgetLayout.SMALL
    }

    /** Compat for older callers: true only for the WIDE bucket now. */
    fun isWide(widthDp: Int): Boolean =
        layoutForWidth(widthDp) == WidgetLayout.WIDE

    fun isMedium(widthDp: Int): Boolean =
        layoutForWidth(widthDp) == WidgetLayout.MEDIUM

    /**
     * The launcher reports both a min and a max width: portrait widgets
     * size to the min side and landscape to the max side. A non-positive
     * reported side falls back to the other one, so a missing option never
     * collapses the widget to the smallest layout by accident.
     */
    fun effectiveWidthDp(
        minWidthDp: Int,
        maxWidthDp: Int,
        portrait: Boolean,
    ): Int = if (portrait) {
        if (minWidthDp > 0) minWidthDp else maxWidthDp
    } else {
        if (maxWidthDp > 0) maxWidthDp else minWidthDp
    }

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
        formatAsOf(epochMillis, TimeZone.getDefault())

    fun formatAsOf(epochMillis: Long, timeZone: TimeZone): String =
        SimpleDateFormat("HH:mm", Locale.US).apply {
            this.timeZone = timeZone
        }.format(Date(epochMillis))

    /**
     * Human freshness label for a fetch timestamp, relative to [nowMillis]
     * in [timeZone]: "" when nothing was ever fetched, "HH:mm" on the same
     * local day, "yesterday HH:mm" on the previous local calendar day,
     * "MMM d, HH:mm" elsewhere in the same year, and "MMM d yyyy, HH:mm"
     * across years. Calendar-day comparison (not a 24h window) is what
     * makes "yesterday" mean yesterday near midnight.
     */
    fun ageText(
        fetchedAtMillis: Long,
        nowMillis: Long,
        timeZone: TimeZone = TimeZone.getDefault(),
    ): String {
        if (fetchedAtMillis <= 0L) return ""
        val fetched = Calendar.getInstance(timeZone, Locale.US).apply {
            timeInMillis = fetchedAtMillis
        }
        val now = Calendar.getInstance(timeZone, Locale.US).apply {
            timeInMillis = nowMillis
        }
        val sameDay = fetched.get(Calendar.YEAR) == now.get(Calendar.YEAR) &&
            fetched.get(Calendar.DAY_OF_YEAR) == now.get(Calendar.DAY_OF_YEAR)
        if (sameDay) {
            return formatAsOf(fetchedAtMillis, timeZone)
        }
        val yesterday = (now.clone() as Calendar).apply {
            add(Calendar.DAY_OF_YEAR, -1)
        }
        val isYesterday =
            fetched.get(Calendar.YEAR) == yesterday.get(Calendar.YEAR) &&
                fetched.get(Calendar.DAY_OF_YEAR) ==
                yesterday.get(Calendar.DAY_OF_YEAR)
        val pattern = when {
            isYesterday -> "'yesterday' HH:mm"
            fetched.get(Calendar.YEAR) == now.get(Calendar.YEAR) ->
                "MMM d, HH:mm"
            else -> "MMM d yyyy, HH:mm"
        }
        return SimpleDateFormat(pattern, Locale.US).apply {
            this.timeZone = timeZone
        }.format(Date(fetchedAtMillis))
    }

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
