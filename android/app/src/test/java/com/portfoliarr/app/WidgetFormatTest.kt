package com.portfoliarr.app

import com.portfoliarr.app.widget.WidgetFormat
import com.portfoliarr.app.widget.WidgetLayout
import com.portfoliarr.app.widget.WidgetStatus
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.Calendar
import java.util.Locale
import java.util.TimeZone

/**
 * JVM tests for the widget's pure presentation helpers. They run in CI
 * (`./gradlew test`) because WidgetFormat carries no android.* imports —
 * the rest of the widget is covered by pytest source pins and the
 * on-device gate.
 */
class WidgetFormatTest {

    @Test
    fun wideLayoutStartsWhereTheNameLineFits() {
        assertFalse(WidgetFormat.isWide(110))
        assertFalse(WidgetFormat.isWide(259))
        assertFalse(WidgetFormat.isWide(260))
        assertFalse(WidgetFormat.isWide(319))
        assertTrue(WidgetFormat.isWide(320))
        assertTrue(WidgetFormat.isWide(400))
    }

    @Test
    fun layoutBucketsBreakAtTheMediumAndWideWidths() {
        assertEquals(WidgetLayout.SMALL, WidgetFormat.layoutForWidth(110))
        assertEquals(WidgetLayout.SMALL, WidgetFormat.layoutForWidth(259))
        assertEquals(WidgetLayout.MEDIUM, WidgetFormat.layoutForWidth(260))
        assertEquals(WidgetLayout.MEDIUM, WidgetFormat.layoutForWidth(319))
        assertEquals(WidgetLayout.WIDE, WidgetFormat.layoutForWidth(320))
        assertFalse(WidgetFormat.isMedium(259))
        assertTrue(WidgetFormat.isMedium(260))
        assertTrue(WidgetFormat.isMedium(319))
        assertFalse(WidgetFormat.isMedium(320))
    }

    @Test
    fun effectiveWidthPicksTheSideMatchingTheOrientation() {
        // Portrait sizes to the min side, landscape to the max side.
        assertEquals(110, WidgetFormat.effectiveWidthDp(110, 250, portrait = true))
        assertEquals(250, WidgetFormat.effectiveWidthDp(110, 250, portrait = false))
        // A missing (non-positive) preferred side falls back to the other.
        assertEquals(250, WidgetFormat.effectiveWidthDp(0, 250, portrait = true))
        assertEquals(110, WidgetFormat.effectiveWidthDp(110, 0, portrait = false))
        assertEquals(0, WidgetFormat.effectiveWidthDp(0, 0, portrait = true))
        assertEquals(0, WidgetFormat.effectiveWidthDp(0, 0, portrait = false))
    }

    @Test
    fun moneyIsGroupedAndAlwaysTwoDecimals() {
        assertEquals("12,345.60", WidgetFormat.formatMoney(12345.6))
        assertEquals("0.00", WidgetFormat.formatMoney(0.0))
        assertEquals("-1,234.50", WidgetFormat.formatMoney(-1234.5))
    }

    @Test
    fun signedMoneyCarriesThePlusForZeroAndUp() {
        assertEquals("+12.30", WidgetFormat.formatSignedMoney(12.3))
        assertEquals("-7.10", WidgetFormat.formatSignedMoney(-7.1))
        assertEquals("+0.00", WidgetFormat.formatSignedMoney(0.0))
    }

    @Test
    fun valueIsLabeledWithItsCurrency() {
        assertEquals("1,000.00 CAD",
            WidgetFormat.valueWithCurrency(1000.0, "CAD"))
    }

    @Test
    fun changeTextDropsThePercentWhenThereIsNoBase() {
        assertEquals("+123.45", WidgetFormat.changeText(123.45, null))
    }

    @Test
    fun changeTextMatchesTheDashboardsShape() {
        assertEquals("+123.45 (+1.02%)", WidgetFormat.changeText(123.45, 1.02))
        assertEquals("-123.45 (-1.02%)", WidgetFormat.changeText(-123.45, -1.02))
    }

    @Test
    fun zeroCountsAsUp() {
        assertTrue(WidgetFormat.isUp(0.0))
        assertFalse(WidgetFormat.isUp(-0.01))
    }

    @Test
    fun statusPicksTheFirstMissingPiece() {
        assertEquals(WidgetStatus.NO_SERVER,
            WidgetFormat.status(false, false, false))
        assertEquals(WidgetStatus.NO_TOKEN,
            WidgetFormat.status(true, false, false))
        assertEquals(WidgetStatus.NO_DATA,
            WidgetFormat.status(true, true, false))
        assertEquals(WidgetStatus.READY,
            WidgetFormat.status(true, true, true))
    }

    @Test
    fun negativeZeroIsNormalizedToPositiveZero() {
        // A server -0.0 must not paint "-0.00" or read as down: -0.0 >= 0
        // is true, so the sign is "+", and the digits are plain 0.00.
        assertEquals("0.00", WidgetFormat.formatMoney(-0.0))
        assertEquals("+0.00", WidgetFormat.formatSignedMoney(-0.0))
        assertEquals("+0.00 (+0.00%)", WidgetFormat.changeText(-0.0, -0.0))
        assertTrue(WidgetFormat.isUp(-0.0))
    }

    @Test
    fun moneyRoundsHalfUpAtTheBoundary() {
        assertEquals("0.13", WidgetFormat.formatMoney(0.125))
        assertEquals("0.38", WidgetFormat.formatMoney(0.375))
        assertEquals("-0.13", WidgetFormat.formatMoney(-0.125))
    }

    @Test
    fun percentIsNeverGrouped() {
        assertEquals(
            "+1,234.50 (+1234.50%)",
            WidgetFormat.changeText(1234.5, 1234.5),
        )
        assertEquals(
            "-1,234.50 (-1234.50%)",
            WidgetFormat.changeText(-1234.5, -1234.5),
        )
    }

    @Test
    fun germanDefaultLocaleDoesNotChangeUsFormatting() {
        // The widget pins Locale.US: a device set to German must still
        // group with commas and point with dots, never "12.345,60".
        val original = Locale.getDefault()
        try {
            Locale.setDefault(Locale.GERMANY)
            assertEquals("12,345.60", WidgetFormat.formatMoney(12345.6))
            assertEquals("-1,234.50", WidgetFormat.formatSignedMoney(-1234.5))
            assertEquals(
                "+1,234.50 (+1234.50%)",
                WidgetFormat.changeText(1234.5, 1234.5),
            )
        } finally {
            Locale.setDefault(original)
        }
    }

    @Test
    fun asOfFormatsAsClockTime() {
        assertTrue(WidgetFormat.formatAsOf(0L).matches(Regex("""\d{2}:\d{2}""")))
    }

    @Test
    fun formatAsOfUsesTheGivenTimeZone() {
        // 09:05 in Toronto on a March EDT day is 13:05 UTC: the overload
        // must honor the zone it is handed, not the device default.
        val toronto = TimeZone.getTimeZone("America/Toronto")
        val fetched = millisIn(toronto, 2026, Calendar.MARCH, 15, 9, 5)
        assertEquals("09:05", WidgetFormat.formatAsOf(fetched, toronto))
        assertEquals(
            "13:05",
            WidgetFormat.formatAsOf(fetched, TimeZone.getTimeZone("UTC")))
    }

    @Test
    fun ageTextIsPlainClockTimeOnTheSameDay() {
        val toronto = TimeZone.getTimeZone("America/Toronto")
        val now = millisIn(toronto, 2026, Calendar.MARCH, 15, 14, 30)
        val fetched = millisIn(toronto, 2026, Calendar.MARCH, 15, 9, 5)
        assertEquals("09:05", WidgetFormat.ageText(fetched, now, toronto))
    }

    @Test
    fun ageTextSaysYesterdayOnThePreviousCalendarDay() {
        val toronto = TimeZone.getTimeZone("America/Toronto")
        val now = millisIn(toronto, 2026, Calendar.MARCH, 15, 14, 30)
        val fetched = millisIn(toronto, 2026, Calendar.MARCH, 14, 9, 5)
        assertEquals(
            "yesterday 09:05", WidgetFormat.ageText(fetched, now, toronto))
    }

    @Test
    fun ageTextSaysYesterdayAcrossNewYear() {
        val toronto = TimeZone.getTimeZone("America/Toronto")
        val now = millisIn(toronto, 2026, Calendar.JANUARY, 1, 8, 15)
        val fetched = millisIn(toronto, 2025, Calendar.DECEMBER, 31, 22, 40)
        assertEquals(
            "yesterday 22:40", WidgetFormat.ageText(fetched, now, toronto))
    }

    @Test
    fun ageTextNamesTheDateEarlierInTheSameYear() {
        val toronto = TimeZone.getTimeZone("America/Toronto")
        val now = millisIn(toronto, 2026, Calendar.MARCH, 15, 14, 30)
        val fetched = millisIn(toronto, 2026, Calendar.JANUARY, 5, 9, 5)
        assertEquals("Jan 5, 09:05", WidgetFormat.ageText(fetched, now, toronto))
    }

    @Test
    fun ageTextIncludesTheYearAcrossYears() {
        val toronto = TimeZone.getTimeZone("America/Toronto")
        val now = millisIn(toronto, 2026, Calendar.MARCH, 15, 14, 30)
        val fetched = millisIn(toronto, 2025, Calendar.DECEMBER, 31, 9, 5)
        assertEquals(
            "Dec 31 2025, 09:05", WidgetFormat.ageText(fetched, now, toronto))
    }

    @Test
    fun valuesRoundingToZeroRenderUnsignedAndFlat() {
        // -0.001 rounds to 0.00 at 2dp: no minus sign, flat/up colour.
        assertEquals("0.00", WidgetFormat.formatMoney(-0.001))
        assertEquals("+0.00", WidgetFormat.formatSignedMoney(-0.001))
        assertEquals("+0.00 (+0.00%)", WidgetFormat.changeText(-0.001, -0.001))
        assertTrue(WidgetFormat.isUp(-0.001))
        assertEquals("0.00 CAD", WidgetFormat.valueWithCurrency(-0.001, "CAD"))
        // -0.01 genuinely rounds below zero and stays down.
        assertEquals("-0.01", WidgetFormat.formatMoney(-0.01))
        assertFalse(WidgetFormat.isUp(-0.01))
    }

    @Test
    fun percentSignComesFromThePercentItself() {
        // Money sign and percent sign are independent: no "(+-..%)",
        // no missing "+" when the money is down but the pct is up.
        assertEquals("+10.00 (-5.00%)", WidgetFormat.changeText(10.0, -5.0))
        assertEquals("-10.00 (+5.00%)", WidgetFormat.changeText(-10.0, 5.0))
    }

    @Test
    fun nonFiniteInputsAreGuardedToZero() {
        assertEquals("0.00", WidgetFormat.formatMoney(Double.NaN))
        assertEquals("0.00", WidgetFormat.formatMoney(Double.POSITIVE_INFINITY))
        assertEquals("0.00", WidgetFormat.formatMoney(Double.NEGATIVE_INFINITY))
        assertEquals("+0.00", WidgetFormat.formatSignedMoney(Double.NaN))
        assertEquals("+0.00", WidgetFormat.changeText(Double.NaN, null))
        // A non-finite pct is dropped rather than printed.
        assertEquals("+1.00", WidgetFormat.changeText(1.0, Double.NaN))
        assertEquals("+1.00", WidgetFormat.changeText(1.0, Double.POSITIVE_INFINITY))
    }

    @Test
    fun futureFetchedAtIsClampedToNow() {
        val toronto = TimeZone.getTimeZone("America/Toronto")
        val now = millisIn(toronto, 2026, Calendar.MARCH, 15, 14, 30)
        val future = millisIn(toronto, 2026, Calendar.MARCH, 16, 9, 5)
        assertEquals("14:30", WidgetFormat.ageText(future, now, toronto))
    }

    @Test
    fun ageTextIsEmptyWhenNothingWasFetched() {
        val toronto = TimeZone.getTimeZone("America/Toronto")
        val now = millisIn(toronto, 2026, Calendar.MARCH, 15, 14, 30)
        assertEquals("", WidgetFormat.ageText(0L, now, toronto))
        assertEquals("", WidgetFormat.ageText(-1L, now, toronto))
    }

    /** Millis for a local wall-clock time in [timeZone] (month is Calendar's). */
    private fun millisIn(
        timeZone: TimeZone,
        year: Int,
        month: Int,
        day: Int,
        hour: Int,
        minute: Int,
    ): Long = Calendar.getInstance(timeZone, Locale.US).apply {
        clear()
        set(year, month, day, hour, minute, 0)
    }.timeInMillis
}
