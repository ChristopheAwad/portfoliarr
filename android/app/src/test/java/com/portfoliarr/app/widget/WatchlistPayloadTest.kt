package com.portfoliarr.app.widget

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * JVM tests for the watchlist payload parser. The server shape is
 * {"symbols": [...], "quotes": [{symbol, price, change, change_pct,
 * currency}], "truncated_count": N}; symbols are the source of truth for
 * row order and existence, quotes only fill numbers in. Anything mistyped
 * degrades per-field to null (paint "—") — only a broken symbols list
 * sinks the whole payload.
 */
class WatchlistPayloadTest {

    private fun quote(symbol: String, extra: String = ""): String =
        """{"symbol":"$symbol","price":182.5,"change":2.25,"change_pct":1.25,"currency":"USD"$extra}"""

    @Test
    fun validPayloadKeepsSymbolOrderAndValues() {
        val json = """{"symbols":["BBB","AAA"],"quotes":[${quote("AAA")},${quote("BBB")}],"truncated_count":3}"""
        val parsed = WatchlistPayload.parse(json)!!
        assertNotNull(parsed)
        assertEquals(listOf("BBB", "AAA"), parsed.symbols)
        assertEquals(listOf("BBB", "AAA"), parsed.rows.map { it.symbol })
        assertEquals(3, parsed.truncatedCount)
        val row = parsed.rows[1]
        assertEquals(182.5, row.price!!, 0.0)
        assertEquals(2.25, row.change!!, 0.0)
        assertEquals(1.25, row.changePct!!, 0.0)
        assertEquals("USD", row.currency)
    }

    @Test
    fun missingQuoteLeavesANullsRow() {
        val parsed = WatchlistPayload.parse(
            """{"symbols":["AAA","ZZZ"],"quotes":[${quote("AAA")}],"truncated_count":0}"""
        )
        assertNotNull(parsed)
        val row = parsed!!.rows[1]
        assertEquals("ZZZ", row.symbol)
        assertNull(row.price)
        assertNull(row.change)
        assertNull(row.changePct)
        assertNull(row.currency)
    }

    @Test
    fun missingOrMistypedPriceBecomesNull() {
        val cases = listOf(
            """{"symbol":"AAA","change":1.0,"change_pct":0.5,"currency":"USD"}""",
            """{"symbol":"AAA","price":null,"change":1.0,"change_pct":0.5,"currency":"USD"}""",
            """{"symbol":"AAA","price":"182.5","change":1.0,"change_pct":0.5,"currency":"USD"}""",
            """{"symbol":"AAA","price":true,"change":1.0,"change_pct":0.5,"currency":"USD"}""",
        )
        for (q in cases) {
            val parsed = WatchlistPayload.parse(
                """{"symbols":["AAA"],"quotes":[$q],"truncated_count":0}"""
            )
            assertNotNull(parsed)
            assertNull("price must be null for $q", parsed!!.rows[0].price)
            // The rest of the row survives a bad price.
            assertEquals(1.0, parsed!!.rows[0].change!!, 0.0)
        }
    }

    @Test
    fun nonFinitePricesBecomeNull() {
        // org.json reads these literals as non-finite doubles (or strings);
        // either way the finite guard must null the price, never paint it.
        for (literal in listOf("NaN", "Infinity")) {
            val parsed = WatchlistPayload.parse(
                """{"symbols":["AAA"],"quotes":[{"symbol":"AAA","price":$literal,"currency":"USD"}],"truncated_count":0}"""
            )
            assertNotNull(parsed)
            assertNull("price $literal must be null", parsed!!.rows[0].price)
        }
    }

    @Test
    fun explicitNullAndMissingChangePctAreBothNull() {
        val explicitNull = WatchlistPayload.parse(
            """{"symbols":["AAA"],"quotes":[{"symbol":"AAA","price":10.0,"change":0.5,"change_pct":null,"currency":"USD"}],"truncated_count":0}"""
        )
        val missing = WatchlistPayload.parse(
            """{"symbols":["AAA"],"quotes":[{"symbol":"AAA","price":10.0,"change":0.5,"currency":"USD"}],"truncated_count":0}"""
        )
        assertNotNull(explicitNull)
        assertNotNull(missing)
        assertNull(explicitNull!!.rows[0].changePct)
        assertNull(missing!!.rows[0].changePct)
        assertEquals(10.0, explicitNull!!.rows[0].price!!, 0.0)
    }

    @Test
    fun mistypedChangeBecomesNull() {
        val parsed = WatchlistPayload.parse(
            """{"symbols":["AAA"],"quotes":[{"symbol":"AAA","price":10.0,"change":"0.5","change_pct":1.0,"currency":"USD"}],"truncated_count":0}"""
        )
        assertNotNull(parsed)
        assertNull(parsed!!.rows[0].change)
        assertEquals(1.0, parsed!!.rows[0].changePct!!, 0.0)
    }

    @Test
    fun emptyOrMissingCurrencyBecomesNull() {
        for (q in listOf(
            """{"symbol":"AAA","price":10.0,"currency":""}""",
            """{"symbol":"AAA","price":10.0}""",
            """{"symbol":"AAA","price":10.0,"currency":null}""",
        )) {
            val parsed = WatchlistPayload.parse(
                """{"symbols":["AAA"],"quotes":[$q],"truncated_count":0}"""
            )
            assertNotNull(parsed)
            assertNull("currency must be null for $q", parsed!!.rows[0].currency)
            assertEquals(10.0, parsed!!.rows[0].price!!, 0.0)
        }
    }

    @Test
    fun brokenSymbolsSinkTheWholeParse() {
        for (json in listOf(
            """{"quotes":[]}""",
            """{"symbols":"AAA","quotes":[],"truncated_count":0}""",
            """{"symbols":[123],"quotes":[],"truncated_count":0}""",
            """{"symbols":[null],"quotes":[],"truncated_count":0}""",
            """{"symbols":[["AAA"]],"quotes":[],"truncated_count":0}""",
        )) {
            assertNull("must not parse: $json", WatchlistPayload.parse(json))
        }
    }

    @Test
    fun emptySymbolsAreSkippedNotPaintedBlank() {
        val parsed = WatchlistPayload.parse(
            """{"symbols":["","AAA",""],"quotes":[],"truncated_count":0}""")
        assertNotNull(parsed)
        assertEquals(listOf("AAA"), parsed!!.rows.map { it.symbol })
    }

    @Test
    fun missingQuotesStillYieldsNullsRows() {
        val parsed = WatchlistPayload.parse("""{"symbols":["AAA","BBB"],"truncated_count":2}""")
        assertNotNull(parsed)
        assertEquals(listOf("AAA", "BBB"), parsed!!.rows.map { it.symbol })
        assertTrue(parsed!!.rows.all { it.price == null && it.currency == null })
        assertEquals(2, parsed!!.truncatedCount)
    }

    @Test
    fun duplicateQuoteSymbolFirstWins() {
        val json = """{"symbols":["AAA"],"quotes":[""" +
            """{"symbol":"AAA","price":100.0,"currency":"USD"},""" +
            """{"symbol":"AAA","price":200.0,"currency":"USD"}],"truncated_count":0}"""
        val parsed = WatchlistPayload.parse(json)
        assertNotNull(parsed)
        assertEquals(100.0, parsed!!.rows[0].price!!, 0.0)
    }

    @Test
    fun missingTruncatedCountDefaultsToZero() {
        val parsed = WatchlistPayload.parse(
            """{"symbols":["AAA"],"quotes":[${quote("AAA")}]}"""
        )
        assertNotNull(parsed)
        assertEquals(0, parsed!!.truncatedCount)
    }

    @Test
    fun nonPositivePricesBecomeNull() {
        for (literal in listOf("0", "0.0", "-1.5")) {
            val parsed = WatchlistPayload.parse(
                """{"symbols":["AAA"],"quotes":[{"symbol":"AAA","price":$literal,"change":1.0,"currency":"USD"}],"truncated_count":0}"""
            )
            assertNotNull(parsed)
            assertNull("price $literal must be null", parsed!!.rows[0].price)
            assertEquals(1.0, parsed!!.rows[0].change!!, 0.0)
        }
    }

    @Test
    fun blankSymbolsAreSkippedAndDuplicatesDeduped() {
        val parsed = WatchlistPayload.parse(
            """{"symbols":["AAA","   ","AAA","BBB","BBB",""],"quotes":[],"truncated_count":0}""")
        assertNotNull(parsed)
        assertEquals(listOf("AAA", "BBB"), parsed!!.symbols)
        assertEquals(listOf("AAA", "BBB"), parsed!!.rows.map { it.symbol })
    }

    @Test
    fun currencyIsTrimmedUppercasedAndLengthChecked() {
        fun currencyOf(currencyJson: String): String? {
            val parsed = WatchlistPayload.parse(
                """{"symbols":["AAA"],"quotes":[{"symbol":"AAA","price":10.0,"currency":$currencyJson}],"truncated_count":0}"""
            )
            assertNotNull(parsed)
            return parsed!!.rows[0].currency
        }
        assertEquals("USD", currencyOf("\" usd \""))
        assertEquals("CAD", currencyOf("\"cad\""))
        assertNull(currencyOf("\"   \""))
        assertNull(currencyOf("\"ABCDEFGHI\""))
        assertEquals("ABCDEFGH", currencyOf("\" abcdefgh \""))
    }

    @Test
    fun truncatedCountRoundsAndClamps() {
        fun truncatedOf(value: String): Int {
            val parsed = WatchlistPayload.parse(
                """{"symbols":["AAA"],"quotes":[],"truncated_count":$value}"""
            )
            assertNotNull(parsed)
            return parsed!!.truncatedCount
        }
        assertEquals(3, truncatedOf("2.6"))
        assertEquals(2, truncatedOf("2.4"))
        assertEquals(0, truncatedOf("-3"))
        assertEquals(0, truncatedOf("-0.4"))
    }

    @Test
    fun nullBlankAndMalformedPayloadsDoNotParse() {
        assertNull(WatchlistPayload.parse(null))
        assertNull(WatchlistPayload.parse(""))
        assertNull(WatchlistPayload.parse("not json"))
        assertNull(WatchlistPayload.parse("{}"))
    }
}
