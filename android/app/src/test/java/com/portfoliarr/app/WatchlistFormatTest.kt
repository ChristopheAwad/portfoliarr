package com.portfoliarr.app

import com.portfoliarr.app.widget.WatchlistFormat
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.Locale

/**
 * JVM tests for the watchlist widget's pure presentation helpers (#59).
 * They run in CI (`./gradlew test`) because WatchlistFormat carries no
 * android.* imports — the rest of the widget is covered by pytest source
 * pins and the on-device gate.
 */
class WatchlistFormatTest {

    @Test
    fun priceTextIsLabeledWithItsNativeCurrency() {
        assertEquals("182.50 USD", WatchlistFormat.priceText(182.5, "USD"))
        assertEquals("1,234.00 CAD",
            WatchlistFormat.priceText(1234.0, "CAD"))
    }

    @Test
    fun changePercentIsSignedAndTwoDecimals() {
        assertEquals("+1.30%", WatchlistFormat.changePercentText(1.3012))
        assertEquals("-0.50%", WatchlistFormat.changePercentText(-0.5))
        assertEquals("+0.00%", WatchlistFormat.changePercentText(0.0))
    }

    @Test
    fun changePercentIsEmptyWhenThereIsNoBase() {
        assertEquals("", WatchlistFormat.changePercentText(null))
    }

    @Test
    fun percentIsNeverGroupedAndNegativeZeroIsNormalized() {
        assertEquals("+1234.50%", WatchlistFormat.changePercentText(1234.5))
        assertEquals("-1234.50%", WatchlistFormat.changePercentText(-1234.5))
        assertEquals("+0.00%", WatchlistFormat.changePercentText(-0.0))
        assertTrue(WatchlistFormat.isUp(-0.0))
    }

    @Test
    fun roundsHalfUpAtTheBoundary() {
        assertEquals("0.125 USD", WatchlistFormat.priceText(0.125, "USD"))
        assertEquals("+0.13%", WatchlistFormat.changePercentText(0.125))
    }

    @Test
    fun subCentAndSubDollarPricesUseAdaptivePrecision() {
        assertEquals("182.50 USD", WatchlistFormat.priceText(182.5, "USD"))
        assertEquals("1.00 USD", WatchlistFormat.priceText(1.0, "USD"))
        assertEquals("0.10 USD", WatchlistFormat.priceText(0.1, "USD"))
        assertEquals("0.50 USD", WatchlistFormat.priceText(0.5, "USD"))
        assertEquals("0.1235 USD", WatchlistFormat.priceText(0.12345, "USD"))
        assertEquals("0.01 USD", WatchlistFormat.priceText(0.01, "USD"))
        assertEquals("0.0099 USD", WatchlistFormat.priceText(0.0099, "USD"))
        assertEquals("0.004 USD", WatchlistFormat.priceText(0.004, "USD"))
        assertEquals("0.0004 USD", WatchlistFormat.priceText(0.0004, "USD"))
        assertEquals("0.00004 USD", WatchlistFormat.priceText(0.00004, "USD"))
        assertEquals("-0.0004 USD", WatchlistFormat.priceText(-0.0004, "USD"))
        assertEquals("0.00 USD", WatchlistFormat.priceText(0.0, "USD"))
    }

    @Test
    fun germanDefaultLocaleDoesNotChangeUsFormatting() {
        val original = Locale.getDefault()
        try {
            Locale.setDefault(Locale.GERMANY)
            assertEquals(
                "12,345.60 USD",
                WatchlistFormat.priceText(12345.6, "USD"),
            )
            assertEquals("+1234.50%", WatchlistFormat.changePercentText(1234.5))
        } finally {
            Locale.setDefault(original)
        }
    }

    @Test
    fun signComesFromTheMoneyValueAndZeroCountsAsUp() {
        assertTrue(WatchlistFormat.isUp(0.0))
        assertTrue(WatchlistFormat.isUp(0.01))
        assertFalse(WatchlistFormat.isUp(-0.01))
    }
}
