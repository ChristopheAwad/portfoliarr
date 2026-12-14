package com.portfoliarr.app.widget

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * JVM tests for WidgetStore's generation-guarded writes. The store sits
 * behind a KeyValueStore so these run on a plain JVM with a HashMap fake:
 * no android.* imports, no SharedPreferences stub.
 *
 * The guard contract: saveResultIfCurrent / markFailedIfCurrent /
 * clearTokenIfCurrent / updatePortfolioNameIfCurrent only write when the
 * caller's generation, token and origin still match the stored snapshot.
 * A worker that fetched with a since-replaced config must never clobber
 * the newer config (or resurrect a cleared token).
 */
class WidgetStoreTest {

    private class FakeKeyValueStore : KeyValueStore {
        val map = HashMap<String, String>()

        override fun getString(key: String): String? = map[key]

        override fun transact(puts: Map<String, String>, removes: Set<String>) {
            for (key in removes) map.remove(key)
            map.putAll(puts)
        }

        override fun keys(): Set<String> = map.keys.toSet()
    }

    private val originA = "http://192.168.1.10:9967"
    private val originB = "https://example.com"

    private fun storeWith(id: Int = 7): Pair<FakeKeyValueStore, WidgetStore> {
        val kv = FakeKeyValueStore()
        return kv to WidgetStore(kv)
    }

    private fun configured(id: Int = 7): Pair<WidgetStore, WidgetStore.WidgetSnapshot> {
        val (_, store) = storeWith(id)
        store.saveConfig(id, "tok-a", 11, "Main", originA)
        return store to store.snapshot(id)
    }

    @Test
    fun snapshotDefaultsForAMissingId() {
        val (_, store) = storeWith()
        val snap = store.snapshot(99)
        assertNull(snap.token)
        assertEquals(-1, snap.tokenId)
        assertNull(snap.portfolioName)
        assertNull(snap.origin)
        assertNull(snap.payload)
        assertEquals(0L, snap.fetchedAt)
        assertFalse(snap.attemptFailed)
        assertEquals(0, snap.generation)
    }

    @Test
    fun saveConfigSetsFieldsGenerationOneAndClearsPayload() {
        val (_, store) = storeWith()
        store.saveConfig(7, "tok-a", 11, "Main", originA)
        var snap = store.snapshot(7)
        assertEquals("tok-a", snap.token)
        assertEquals(11, snap.tokenId)
        assertEquals("Main", snap.portfolioName)
        assertEquals(originA, snap.origin)
        assertEquals(1, snap.generation)

        assertTrue(store.saveResultIfCurrent(7, 1, "tok-a", originA, "{}", 1234L))
        assertEquals("{}", store.snapshot(7).payload)

        // Reconfiguring bumps the generation and drops the old payload:
        // the previous portfolio's numbers must never paint under the new name.
        store.saveConfig(7, "tok-b", 12, "Other", originB)
        snap = store.snapshot(7)
        assertEquals(2, snap.generation)
        assertEquals("tok-b", snap.token)
        assertEquals("Other", snap.portfolioName)
        assertNull(snap.payload)
        assertEquals(0L, snap.fetchedAt)
        assertFalse(snap.attemptFailed)
    }

    @Test
    fun saveResultIfCurrentWritesWhenCurrent() {
        val (store, snap) = configured()
        assertTrue(
            store.saveResultIfCurrent(
                7, snap.generation, snap.token!!, snap.origin!!, "{\"v\":1}", 4242L,
            )
        )
        val after = store.snapshot(7)
        assertEquals("{\"v\":1}", after.payload)
        assertEquals(4242L, after.fetchedAt)
        assertFalse(after.attemptFailed)
        assertEquals("tok-a", after.token)
    }

    @Test
    fun saveResultIfCurrentRejectsStaleGenerationTokenAndOrigin() {
        val (store, snap) = configured()
        // Stale generation.
        assertFalse(store.saveResultIfCurrent(7, snap.generation + 1, "tok-a", originA, "x", 1L))
        // Stale token.
        assertFalse(store.saveResultIfCurrent(7, snap.generation, "tok-old", originA, "x", 1L))
        // Stale origin.
        assertFalse(store.saveResultIfCurrent(7, snap.generation, "tok-a", originB, "x", 1L))
        // Nothing landed.
        val after = store.snapshot(7)
        assertNull(after.payload)
        assertEquals(0L, after.fetchedAt)
        assertEquals("tok-a", after.token)
    }

    @Test
    fun markFailedIfCurrentMarksAndRejectsStale() {
        val (store, snap) = configured()
        assertTrue(store.saveResultIfCurrent(7, 1, "tok-a", originA, "{}", 10L))
        assertTrue(store.markFailedIfCurrent(7, snap.generation, "tok-a", originA))
        assertTrue(store.snapshot(7).attemptFailed)
        assertEquals("{}", store.snapshot(7).payload)

        // A stale caller cannot clear the failure flag behind our back.
        assertFalse(store.markFailedIfCurrent(7, snap.generation + 9, "tok-a", originA))
        assertTrue(store.snapshot(7).attemptFailed)
    }

    @Test
    fun clearTokenIfCurrentDropsTokenAndPayloadButKeepsName() {
        val (store, snap) = configured()
        assertTrue(store.saveResultIfCurrent(7, 1, "tok-a", originA, "{}", 10L))

        assertFalse(store.clearTokenIfCurrent(7, snap.generation, "tok-other", originA))
        assertEquals("tok-a", store.snapshot(7).token)

        assertTrue(store.clearTokenIfCurrent(7, snap.generation, "tok-a", originA))
        val after = store.snapshot(7)
        assertNull(after.token)
        assertNull(after.payload)
        assertEquals("Main", after.portfolioName)
        assertEquals(2, after.generation)
    }

    @Test
    fun updatePortfolioNameIfCurrentRenamesOnlyWhenCurrent() {
        val (store, snap) = configured()
        assertFalse(
            store.updatePortfolioNameIfCurrent(7, snap.generation + 1, "tok-a", originA, "Nope")
        )
        assertEquals("Main", store.snapshot(7).portfolioName)

        assertTrue(
            store.updatePortfolioNameIfCurrent(7, snap.generation, "tok-a", originA, "Renamed")
        )
        assertEquals("Renamed", store.snapshot(7).portfolioName)
        assertEquals("tok-a", store.snapshot(7).token)
    }

    @Test
    fun storedWidgetIdsParsesEveryConfiguredId() {
        val (_, store) = storeWith()
        store.saveConfig(3, "tok-3", 1, "Main", originA)
        store.saveConfig(17, "tok-17", 2, "Main", originA)
        assertTrue(store.saveResultIfCurrent(3, 1, "tok-3", originA, "{}", 1L))
        assertEquals(setOf(3, 17), store.storedWidgetIds())
    }

    @Test
    fun removeOrphansRemovesOnlyInactiveIds() {
        val (_, store) = storeWith()
        store.saveConfig(1, "tok-1", 1, "Main", originA)
        store.saveConfig(2, "tok-2", 2, "Main", originA)
        // Id 9 stands in for the other widget type sharing this prefs
        // file: preserved while it is in the active set the caller passes.
        store.saveConfig(9, "tok-9", 3, "Watchlist", originA)

        store.removeOrphans(setOf(1, 9))

        assertEquals(setOf(1, 9), store.storedWidgetIds())
        assertEquals("tok-1", store.snapshot(1).token)
        assertEquals("tok-9", store.snapshot(9).token)
        assertNull(store.snapshot(2).token)
    }

    @Test
    fun migrateWidgetIdCopiesConfigAndDropsTheOldId() {
        val (_, store) = storeWith()
        store.saveConfig(5, "tok-a", 11, "Main", originA)
        assertTrue(store.saveResultIfCurrent(5, 1, "tok-a", originA, "payload", 77L))

        store.migrateWidgetId(5, 6)

        assertEquals(setOf(6), store.storedWidgetIds())
        val moved = store.snapshot(6)
        assertEquals("tok-a", moved.token)
        assertEquals(11, moved.tokenId)
        assertEquals("Main", moved.portfolioName)
        assertEquals(originA, moved.origin)
        assertEquals("payload", moved.payload)
        assertEquals(77L, moved.fetchedAt)
        assertEquals(1, moved.generation)
        assertNull(store.snapshot(5).token)
    }

    @Test
    fun migrateWidgetIdIgnoresUnrelatedKeysWithTheSameSuffix() {
        val (kv, store) = storeWith()
        store.saveConfig(5, "tok-a", 11, "Main", originA)
        kv.transact(mapOf("unrelated_5" to "keep"), emptySet())

        store.migrateWidgetId(5, 6)

        assertEquals("keep", kv.getString("unrelated_5"))
        assertEquals(null, kv.getString("unrelated_6"))
        assertEquals("tok-a", store.snapshot(6).token)
    }

    @Test
    fun removeDeletesEveryKeyForTheId() {
        val (store, _) = configured()
        store.remove(7)
        assertEquals(emptySet<Int>(), store.storedWidgetIds())
        assertNull(store.snapshot(7).token)
        assertEquals(0, store.snapshot(7).generation)
    }

    @Test
    fun legacyGettersAgreeWithTheSnapshot() {
        val (store, _) = configured()
        assertTrue(store.saveResultIfCurrent(7, 1, "tok-a", originA, "{}", 1234L))
        assertTrue(store.markFailedIfCurrent(7, 1, "tok-a", originA))

        assertEquals("tok-a", store.token(7))
        assertEquals(11, store.tokenId(7))
        assertEquals("Main", store.portfolioName(7))
        assertEquals(originA, store.origin(7))
        assertEquals("{}", store.payload(7))
        assertEquals(1234L, store.fetchedAt(7))
        assertTrue(store.attemptFailed(7))
    }
}
