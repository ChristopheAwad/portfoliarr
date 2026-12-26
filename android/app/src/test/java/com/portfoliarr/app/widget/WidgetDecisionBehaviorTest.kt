package com.portfoliarr.app.widget

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Pure-JVM decision tests for the logic the workers branch on. The workers
 * themselves need Android (WorkManager, AppWidgetManager), but their
 * accept/reject decisions are pure functions of the two parsers:
 *
 *   * WatchlistWidgetWorker caches a watchlist body iff it parses AND
 *     [WatchlistPayload.Parsed.isCacheable] holds (rows is empty OR at
 *     least one row has both a price and a currency); an all-null
 *     non-empty watchlist is degraded — markFailed, never cached as fresh.
 *   * WidgetWorker caches a summary iff WidgetSummary.readPayload returns
 *     non-null (non-empty unpriced is rejected there).
 *   * Both workers take fetchedAt from the server served_at (epoch
 *     seconds -> ms) when present and tint stale-served payloads from the
 *     stale flag; absent/mistyped freshness fields must not sink an
 *     otherwise complete payload.
 *
 * The watchlist predicate below calls the shared isCacheable() the worker
 * uses, so a drift in that rule fails here or in the source pins.
 */
class WidgetDecisionBehaviorTest {

    private fun summaryJson(extra: String): String =
        """{"portfolio_name":"Main","currency":"CAD","total_value":294.0,""" +
            """"day_gain":14.0,"day_gain_pct":5.0,"total_gain":34.0,""" +
            """"total_gain_pct":13.076923076923078,"unpriced":[]$extra}"""

    // ── Watchlist worker decisions ───────────────────────────────────────

    @Test
    fun allNullWatchlistRowsAreRejectedAsDegraded() {
        val parsed = WatchlistPayload.parse(
            """{"symbols":["AAA","BBB"],"quotes":[],"truncated_count":0}""",
        )!!
        assertNotNull(parsed)
        assertTrue(parsed.rows.all { it.price == null })
        assertFalse(parsed.isCacheable())
    }

    @Test
    fun partialNullWatchlistRowsAreAccepted() {
        val parsed = WatchlistPayload.parse(
            """{"symbols":["AAA","ZZZ"],"quotes":[{"symbol":"AAA","price":10.0,"change":0.5,"change_pct":1.0,"currency":"USD"}],"truncated_count":0}""",
        )!!
        assertNull(parsed.rows[1].price)
        assertTrue(parsed.isCacheable())
    }

    @Test
    fun emptyWatchlistIsAccepted() {
        val parsed = WatchlistPayload.parse(
            """{"symbols":[],"quotes":[],"truncated_count":0}""",
        )!!
        assertTrue(parsed.rows.isEmpty())
        assertTrue(parsed.isCacheable())
    }

    @Test
    fun unparseableWatchlistIsRejected() {
        assertNull(WatchlistPayload.parse("not json"))
        assertNull(WatchlistPayload.parse("{}"))
    }

    // ── Summary freshness parsing ────────────────────────────────────────

    @Test
    fun summaryServedAtAndStaleParse() {
        val snapshot = WidgetSummary.readPayload(
            summaryJson(""","served_at":1767225600,"stale":true"""),
        )!!
        assertNotNull(snapshot)
        assertEquals(1767225600L * 1000L, snapshot.servedAtMs)
        assertEquals(true, snapshot.stale)
    }

    @Test
    fun summaryFreshnessDefaultsWhenAbsent() {
        val snapshot = WidgetSummary.readPayload(summaryJson(""))!!
        assertNull(snapshot.servedAtMs)
        assertFalse(snapshot.stale)
    }

    @Test
    fun summaryMistypedFreshnessIsIgnoredNotFatal() {
        for (extra in listOf(
            ""","served_at":"1767225600","stale":123""",
            ""","served_at":0,"stale":1""",
            ""","served_at":-5""",
            ""","served_at":null,"stale":null""",
        )) {
            val snapshot = WidgetSummary.readPayload(summaryJson(extra))
            assertNotNull("freshness $extra must not sink a complete payload", snapshot)
            assertNull(snapshot!!.servedAtMs)
            assertFalse(snapshot.stale)
        }
    }

    @Test
    fun summaryNonEmptyUnpricedIsRejectedForCaching() {
        val json = summaryJson("").replace("\"unpriced\":[]", "\"unpriced\":[\"CM\"]")
        assertNull(WidgetSummary.readPayload(json))
    }

    // ── Watchlist freshness parsing ──────────────────────────────────────

    @Test
    fun watchlistServedAtAndStaleParse() {
        val parsed = WatchlistPayload.parse(
            """{"symbols":["AAA"],"quotes":[{"symbol":"AAA","price":10.0,"currency":"USD"}],"truncated_count":0,"served_at":1767225600,"stale":true}""",
        )!!
        assertEquals(1767225600L * 1000L, parsed.servedAtMs)
        assertEquals(true, parsed.stale)
        assertTrue(parsed.isCacheable())
    }

    @Test
    fun watchlistFreshnessDefaultsWhenAbsent() {
        val parsed = WatchlistPayload.parse(
            """{"symbols":["AAA"],"quotes":[],"truncated_count":0}""",
        )!!
        assertNull(parsed.servedAtMs)
        assertFalse(parsed.stale)
    }

    @Test
    fun watchlistMistypedFreshnessIsIgnoredNotFatal() {
        for (extra in listOf(
            ""","served_at":"1767225600","stale":123""",
            ""","served_at":0,"stale":1""",
            ""","served_at":null,"stale":null""",
        )) {
            val parsed = WatchlistPayload.parse(
                """{"symbols":["AAA"],"quotes":[],"truncated_count":0$extra}""",
            )
            assertNotNull("freshness $extra must not sink the payload", parsed)
            assertNull(parsed!!.servedAtMs)
            assertFalse(parsed.stale)
        }
    }
}
