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
 * widget_watchlist.json, whose values tests/test_widget_watchlist_token.py
 * asserts /api/widget/watchlist produces exactly (201 seeded symbols, one
 * failed symbol omitted from quotes, truncated_count 1). build.gradle.kts
 * passes its path as the widgetWatchlistFixturePath system property.
 *
 * `previous_close` is part of the live quote shape but the widget Row has
 * no field for it: the parser must tolerate (ignore) it — present, missing
 * or mistyped — never sink the row or the payload.
 */
class WatchlistPayloadContractTest {

    private fun fixtureText(): String {
        val path = System.getProperty("widgetWatchlistFixturePath")
        assertTrue(
            "widgetWatchlistFixturePath system property must be set by testOptions",
            !path.isNullOrBlank(),
        )
        val file = File(path)
        assertTrue("watchlist fixture must exist at $path", file.isFile)
        return file.readText()
    }

    @Test
    fun fixtureParsesToTheExpectedRowsAndFreshness() {
        val parsed = WatchlistPayload.parse(fixtureText())!!
        assertNotNull(parsed)
        assertEquals(200, parsed.symbols.size)
        assertEquals(listOf("AAPL", "DEAD", "SHOP.TO"), parsed.symbols.take(3))
        assertEquals("S199", parsed.symbols.last())
        assertEquals(1, parsed.truncatedCount)
        assertEquals(1767225600L * 1000L, parsed.servedAtMs)
        assertEquals(false, parsed.stale)

        val bySymbol = parsed.rows.associateBy { it.symbol }
        val aapl = bySymbol.getValue("AAPL")
        assertEquals(105.0, aapl.price!!, 0.0)
        assertEquals(5.0, aapl.change!!, 0.0)
        assertEquals(5.0, aapl.changePct!!, 0.0)
        assertEquals("USD", aapl.currency)

        val shop = bySymbol.getValue("SHOP.TO")
        assertEquals(120.0, shop.price!!, 0.0)
        assertEquals(2.0, shop.change!!, 0.0)
        assertEquals(1.694915254237288, shop.changePct!!, 0.0)
        assertEquals("CAD", shop.currency)

        // DEAD is in symbols but its quote failed server-side: an
        // all-null row, in place, never a missing/shifted row.
        val dead = bySymbol.getValue("DEAD")
        assertNull(dead.price)
        assertNull(dead.change)
        assertNull(dead.changePct)
        assertNull(dead.currency)
    }

    @Test
    fun fixtureQuotesCarryPreviousCloseAndTheParserToleratesIt() {
        val fixture = JSONObject(fixtureText())
        val quotes = fixture.getJSONArray("quotes")
        assertEquals(2, quotes.length())
        // The live shape really does send previous_close...
        assertEquals(100.0, quotes.getJSONObject(0).getDouble("previous_close"), 0.0)
        assertEquals(118.0, quotes.getJSONObject(1).getDouble("previous_close"), 0.0)
        assertTrue(fixture.has("served_at") && fixture.has("stale"))
        assertTrue(fixture.get("served_at") is Number)
        assertEquals(false, fixture.getBoolean("stale"))

        // ...and every previous_close variant parses identically.
        for (variant in listOf("100.0", "null", "\"100\"", "-5")) {
            val json = """{"symbols":["AAA"],"quotes":[{"symbol":"AAA","price":105.0,"previous_close":$variant,"change":5.0,"change_pct":5.0,"currency":"USD"}],"truncated_count":0}"""
            val parsed = WatchlistPayload.parse(json)
            assertNotNull("previous_close=$variant must not sink the parse", parsed)
            assertEquals(105.0, parsed!!.rows[0].price!!, 0.0)
            assertEquals(5.0, parsed.rows[0].changePct!!, 0.0)
        }
        val missing = WatchlistPayload.parse(
            """{"symbols":["AAA"],"quotes":[{"symbol":"AAA","price":105.0,"change":5.0,"change_pct":5.0,"currency":"USD"}],"truncated_count":0}""",
        )
        assertNotNull(missing)
        assertEquals(105.0, missing!!.rows[0].price!!, 0.0)
    }
}
