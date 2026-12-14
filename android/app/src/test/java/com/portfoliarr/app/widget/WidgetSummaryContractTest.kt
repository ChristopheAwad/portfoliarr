package com.portfoliarr.app.widget

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

/**
 * Contract test against the REAL server body: tests/fixtures/
 * widget_summary.json, whose values tests/test_widget_token.py asserts
 * /api/widget/summary produces exactly. build.gradle.kts passes its path
 * as the widgetFixturePath system property, and org.json:json (test-only)
 * gives this suite a real JSON parser on the JVM — unlike the Android
 * stub, which cannot parse. If the server shape drifts, the Python pin
 * and this test fail together.
 */
class WidgetSummaryContractTest {

    private fun fixtureText(): String {
        val path = System.getProperty("widgetFixturePath")
        assertTrue(
            "widgetFixturePath system property must be set by testOptions",
            !path.isNullOrBlank(),
        )
        val file = File(path)
        assertTrue("widget fixture must exist at $path", file.isFile)
        return file.readText()
    }

    @Test
    fun fixtureParsesToTheExpectedSnapshot() {
        val snapshot = WidgetSummary.readPayload(fixtureText())!!
        assertNotNull(snapshot)
        assertEquals(294.0, snapshot.totalValue, 0.0)
        assertEquals(14.0, snapshot.dayGain, 0.0)
        assertEquals(5.0, snapshot.dayGainPct!!, 0.0)
        assertEquals(34.0, snapshot.totalGain, 0.0)
        assertEquals(13.076923076923078, snapshot.totalGainPct!!, 0.0)
        assertEquals("CAD", snapshot.currency)
        assertEquals("Main", snapshot.portfolioName)
    }

    @Test
    fun stringTypedTotalValueIsRejected() {
        val json = JSONObject(fixtureText())
        json.put("total_value", "294.0")
        assertNull(WidgetSummary.readPayload(json.toString()))
    }

    @Test
    fun explicitNullPercentagesAreAccepted() {
        val json = JSONObject(fixtureText())
        json.put("day_gain_pct", JSONObject.NULL)
        json.put("total_gain_pct", JSONObject.NULL)
        val snapshot = WidgetSummary.readPayload(json.toString())!!
        assertNotNull(snapshot)
        assertNull(snapshot.dayGainPct)
        assertNull(snapshot.totalGainPct)
        assertEquals(294.0, snapshot.totalValue, 0.0)
    }

    @Test
    fun missingPortfolioNameStillParsesWithNullName() {
        val json = JSONObject(fixtureText())
        json.remove("portfolio_name")
        val snapshot = WidgetSummary.readPayload(json.toString())
        assertNotNull(snapshot)
        assertNull(snapshot!!.portfolioName)
    }

    @Test
    fun malformedTextIsIncomplete() {
        assertNull(WidgetSummary.readPayload("not json"))
        assertNull(WidgetSummary.readPayload(""))
        assertNull(WidgetSummary.readPayload(null))
    }
}
