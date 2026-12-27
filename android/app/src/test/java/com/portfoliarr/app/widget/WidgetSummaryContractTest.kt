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

    private fun fixtureText(property: String = "widgetFixturePath"): String {
        val path = System.getProperty(property)
        assertTrue(
            "$property system property must be set by testOptions",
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
    fun unpricedFixtureIsRejectedAsIncomplete() {
        // tests/fixtures/widget_summary_unpriced.json: the live body when
        // "CM" has no quote (unpriced ["CM"], null percentages). A non-empty
        // unpriced list means a partial valuation, however complete the
        // rest looks — WidgetWorker marks the attempt failed and keeps the
        // last good snapshot instead of caching this as fresh.
        val text = fixtureText("widgetSummaryUnpricedFixturePath")
        val json = JSONObject(text)
        assertEquals(1, json.getJSONArray("unpriced").length())
        assertEquals("CM", json.getJSONArray("unpriced").getString(0))
        assertEquals(JSONObject.NULL, json.get("day_gain_pct"))
        assertEquals(JSONObject.NULL, json.get("total_gain_pct"))
        assertNull(WidgetSummary.readPayload(text))
    }

    @Test
    fun freshnessFieldsParseWhenPresentAndDefaultWhenAbsent() {
        val json = JSONObject(fixtureText())
        // The priced fixture is byte-stable and carries no freshness fields.
        val plain = WidgetSummary.readPayload(json.toString())!!
        assertNull(plain.servedAtMs)
        assertEquals(false, plain.stale)

        json.put("served_at", 1767225600)
        json.put("stale", true)
        val fresh = WidgetSummary.readPayload(json.toString())!!
        assertNotNull(fresh)
        assertEquals(1767225600L * 1000L, fresh.servedAtMs)
        assertEquals(true, fresh.stale)
    }

    @Test
    fun malformedTextIsIncomplete() {
        assertNull(WidgetSummary.readPayload("not json"))
        assertNull(WidgetSummary.readPayload(""))
        assertNull(WidgetSummary.readPayload(null))
    }
}
